"""MySQL dialect for the shared revision-bounded SQL archive."""
import asyncio
import os

from .._shared.archive import SqlSessionArchive, _MAX_ARCHIVE_COMPACTION_REVISIONS
from .._shared import archive_history_index
from .._shared.aggregate import SessionJournalReplay, _decode_json, _json
from sagents.v2.contracts.principals import ActorRef
from sagents.v2.contracts.run_state import TERMINAL_RUN_STATES
from sagents.v2.runtime.session.journal import RunRowSnapshot
from .state import _MysqlSessionState
from .segments import SerialSegments

_RUN_NAMESPACE = "sage.session.archived-run.v1"
_EARLY_EXECUTION_HEAD_RUNS = 8


class MysqlSessionArchive(SerialSegments, SqlSessionArchive, _MysqlSessionState):
    async def _rollback_archive_write(self, connection, error):
        # A rejected packet (1153) can close the socket. A secondary 2013
        # must not replace the actual write failure or recycle this connection.
        try:
            await connection.rollback()
        except Exception as cleanup_error:
            connection.close()
            error.add_note(f"MySQL archive rollback failed: {type(cleanup_error).__name__}")

    async def _read_compaction_base(self, cursor, sid):
        # Avoid downloading and replaying a near-limit snapshot on every
        # batch. Binary JSON size is only a heuristic, not a wire-size check.
        await cursor.execute(
            "SELECT JSON_STORAGE_SIZE(compact_state), @@SESSION.max_allowed_packet "
            f"FROM {self._table('sessions')} WHERE session_id = %s", (sid,),
        )
        stored, limit = await cursor.fetchone()
        if stored * 4 >= limit * 3:
            return None
        return await super()._read_compaction_base(cursor, sid)

    async def _compaction_packet_limit(self, cursor):
        await cursor.execute("SELECT @@SESSION.max_allowed_packet")
        limit, = await cursor.fetchone()
        return limit

    async def _try_compaction_update(self, cursor, statement, params):
        limit = await self._compaction_packet_limit(cursor)
        # aiomysql uses the text protocol. Count the COM_QUERY byte and
        # the driver's actual escaping, including quotes and multibyte text.
        def render():
            if len(params[0]) >= limit:
                return None
            sql = cursor.mogrify(statement, params)
            return sql if 1 + len(sql.encode("utf-8")) < limit else None

        sql = await asyncio.to_thread(render)
        if sql is None:
            return False
        await cursor.execute(sql)
        return True

    def _archive_attachment_sql(self):
        return f"INSERT IGNORE INTO {self._table('attachments')} (session_id, artifact_id, payload) VALUES (%s, %s, UNHEX(%s))"

    @staticmethod
    def _archive_attachment_params(sid, artifact_id, content):
        return sid, artifact_id, content.hex()

    def _archive_locations_sql(self):
        return f"INSERT INTO {self._table('locations')} (kind, identity, session_id) VALUES (%s, %s, %s) ON DUPLICATE KEY UPDATE session_id = VALUES(session_id)"

    def _archive_starts_sql(self):
        return f"INSERT INTO {self._table('start_idempotency')} (tenant_id, principal_id, idempotency_key, session_id, run_id, request_digest) VALUES (%s, %s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE session_id = VALUES(session_id), run_id = VALUES(run_id), request_digest = VALUES(request_digest)"

    async def _fetch_execution_session_for_install(self, session_id):
        payload = await super()._fetch_execution_session_for_install(session_id)
        if (not payload or payload.get("_mutation_count", 0) < 512
                or payload.get("_archived_serial_prefix") or payload.get("_deferred_run_events")
                or payload["sessions"][0]["last_sequence"] >= 512):
            return payload
        # Legacy checkpoint churn can produce hundreds of MiB with only a
        # handful of events. Reuse this already-validated replay on restart.
        # Only publish derived rows, never replace the source journal on read.
        head, = payload["sessions"]
        compact = self._compact_state(payload)
        execution = archive_history_index.execution_snapshot(compact, long_journal=True)
        if execution is None or execution["runs"]:
            return payload
        index = archive_history_index.from_snapshot(compact)
        for events in payload["run_events"].values():
            for event in events:
                archive_history_index.add_event(index, event, len(_json(event).encode()))
        revision = head["revision"]
        async with self._writer_connection() as connection:
            try:
                async with connection.cursor() as cursor:
                    await cursor.execute(
                        "SELECT revision, last_sequence, CAST(compact_state->>'$.sessions[0].revision' AS UNSIGNED) "
                        f"FROM {self._table('sessions')} WHERE session_id = %s FOR UPDATE", (session_id,),
                    )
                    current = await cursor.fetchone()
                    # Old stores can retain rows already folded into compact_state.
                    # Compare the actual base, not the oldest surviving mutation.
                    expected = (revision, head["last_sequence"], revision - payload["_mutation_count"])
                    if current and tuple(current) == expected:
                        await self._write_execution_snapshot(cursor, session_id, compact, long_journal=True)
                        await self._write_archive_history_index(cursor, session_id, index)
                await connection.commit()
            except BaseException:
                await connection.rollback()
                raise
        return payload

    async def _write_execution_snapshot(self, cursor, sid, compact, *, append=False, long_journal=False):
        # The execution head certifies all indexed terminal rows as a unit.
        # Full replacements invalidate the previous generation in this transaction.
        if not append:
            await cursor.execute(
                f"DELETE FROM {self._table('derived_state')} WHERE session_id = %s AND namespace IN (%s, %s)",
                (sid, _RUN_NAMESPACE, archive_history_index.EXECUTION_NAMESPACE),
            )
        # A Redis-backed Session can be evicted as soon as its archive catches
        # up. Publish the sparse head before the event-count threshold so that
        # admitting the next Run does not load and validate all retired Runs.
        use_early_head = (
            len(compact["runs"]) >= _EARLY_EXECUTION_HEAD_RUNS
            and os.environ.get("SAGE_V2_REDIS_ARCHIVE_BASE_REFERENCES") == "1"
        )
        execution = archive_history_index.execution_snapshot(
            compact, long_journal=long_journal or append or use_early_head,
        )
        if execution is None:
            return
        await self._insert_batches(
            cursor,
            f"INSERT INTO {self._table('derived_state')} (session_id, namespace, `key`, value) "
            "VALUES (%s,%s,%s,CAST(%s AS JSON))",
            ((sid, _RUN_NAMESPACE, run["run_id"], _json(run))
             for run in compact["runs"] if run["state"] in TERMINAL_RUN_STATES),
        )
        await cursor.execute(self._derived_upsert_sql(), (
            sid, archive_history_index.EXECUTION_NAMESPACE, archive_history_index.EXECUTION_KEY, _json(execution),
        ))

    async def _read_session_owner(self, cursor, session_id):
        found, owner = await self._indexed_owner(cursor, session_id)
        if found:
            return owner
        # Selecting compact_state even in the fallback arm of COALESCE can
        # force InnoDB to read a multi-MiB overflow column on every poll.
        # The current delta contains the entire head. A JSON null owner is
        # authoritative, unlike a missing path in a legacy mutation.
        await cursor.execute(
            "SELECT JSON_EXTRACT(m.mutation, '$.upserts.sessions[0].owner') "
            f"FROM {self._table('sessions')} s JOIN {self._table('session_mutations')} m "
            "ON m.session_id=s.session_id AND m.revision=s.revision WHERE s.session_id=%s",
            (session_id,),
        )
        row = await cursor.fetchone()
        if row is None or row[0] is None:
            return await super()._read_session_owner(cursor, session_id)
        owner = _decode_json(row[0])
        return ActorRef.model_validate(owner) if owner is not None else None

    async def _read_run_row(self, cursor, sid, run_id, *, include_command=False):
        if await self._use_resources(cursor, sid):
            return await super()._read_run_row(
                cursor, sid, run_id, include_command=include_command
            )
        payload = "r.value" if include_command else "JSON_REMOVE(r.value, '$.start_command', '$.request_context')"
        await cursor.execute(
            f"SELECT {payload}, s.revision, CAST(d.value->>'$.sessions[0].revision' AS UNSIGNED) "
            f"FROM {self._table('derived_state')} r "
            f"JOIN {self._table('derived_state')} d ON d.session_id = r.session_id "
            "AND d.namespace = %s AND d.`key` = %s "
            f"JOIN {self._table('sessions')} s ON s.session_id = r.session_id "
            "WHERE r.session_id = %s AND r.namespace = %s AND r.`key` = %s "
            "AND CAST(r.value->>'$.accepted_session_revision' AS UNSIGNED) "
            "<= CAST(d.value->>'$.sessions[0].revision' AS UNSIGNED)",
            (archive_history_index.EXECUTION_NAMESPACE, archive_history_index.EXECUTION_KEY,
             sid, _RUN_NAMESPACE, run_id),
        )
        record = await cursor.fetchone()
        if record is not None:
            raw, current, boundary = record

            def decode():
                return RunRowSnapshot.model_validate(_decode_json(raw))

            row = await asyncio.to_thread(decode) if include_command else decode()
            if row.session_id == sid and row.run_id == run_id and row.state in TERMINAL_RUN_STATES:
                if current == boundary:
                    return row
                if (boundary is not None and row.accepted_session_revision <= boundary < current
                        and await self._unchanged_archived_run(cursor, sid, run_id, boundary, current)):
                    return row
        # Active serial work may already be in the current execution snapshot.
        await cursor.execute(
            f"SELECT JSON_EXTRACT(d.value,'$.runs') FROM {self._table('derived_state')} d JOIN {self._table('sessions')} s "
            "ON s.session_id=d.session_id WHERE d.session_id=%s AND d.namespace=%s AND d.`key`=%s "
            "AND CAST(d.value->>'$.sessions[0].revision' AS UNSIGNED)=s.revision "
            "AND CAST(d.value->>'$.sessions[0].session_id' AS BINARY)=CAST(s.session_id AS BINARY) "
            "AND JSON_LENGTH(d.value,'$.runs')>0",
            (
                sid,
                archive_history_index.EXECUTION_NAMESPACE,
                archive_history_index.EXECUTION_KEY,
            ),
        )
        active = await cursor.fetchone()
        if active:
            for item in await asyncio.to_thread(_decode_json, active[0]):
                if item["run_id"] == run_id and item["session_id"] == sid:
                    if not include_command:
                        item.pop("start_command", None)
                        item.pop("request_context", None)
                    return RunRowSnapshot.model_validate(item)
        return await super()._read_run_row(cursor, sid, run_id, include_command=include_command)

    async def _unchanged_archived_run(self, cursor, sid, run_id, boundary, current):
        # Compaction can lag by many Runs. Certify only the intervening range
        # in this same repeatable-read snapshot. The primary key makes counting
        # unchanged revisions sufficient to detect both gaps and edits.
        await cursor.execute(
            f"SELECT COUNT(*) FROM {self._table('session_mutations')} "
            "WHERE session_id=%s AND revision>%s AND revision<=%s "
            "AND NOT COALESCE(JSON_CONTAINS(mutation, JSON_OBJECT('run_id', %s), '$.upserts.runs'),0) "
            "AND NOT COALESCE(JSON_CONTAINS(mutation, JSON_OBJECT('run_id', %s), '$.patches.runs'),0) "
            "AND NOT COALESCE(JSON_CONTAINS(mutation, JSON_QUOTE(%s), '$.deletes.runs'),0)",
            (sid, boundary, current, run_id, run_id, run_id),
        )
        count, = await cursor.fetchone()
        return count == current - boundary

    async def _legacy_execution_row(self, cursor, sid):
        """Project an old, fully settled serial snapshot inside MySQL."""
        await cursor.execute(
            f"""SELECT JSON_SET(JSON_EXTRACT(s.compact_state, '$.sessions[0]'),
                       '$.revision_sequences', JSON_OBJECT('0', 0, CAST(s.revision AS CHAR), s.last_sequence)),
                       s.revision, s.last_sequence
                FROM {self._table('sessions')} s
                WHERE s.session_id = %s AND s.last_sequence >= 512
                  AND s.revision = CAST(s.compact_state->>'$.sessions[0].revision' AS UNSIGNED)
                  AND JSON_TYPE(s.compact_state->'$.sessions[0].owner') = 'OBJECT'
                  AND COALESCE(JSON_LENGTH(s.compact_state, '$.interactions'), 0) = 0
                  AND COALESCE(JSON_LENGTH(s.compact_state, '$.interaction_resolutions'), 0) = 0
                  AND COALESCE(JSON_LENGTH(s.compact_state, '$.suspensions'), 0) = 0
                  AND COALESCE(JSON_LENGTH(s.compact_state, '$.execution_resources'), 0) = 0
                  AND COALESCE(JSON_LENGTH(s.compact_state, '$.session_commit_proposals'), 0) = 0
                  AND COALESCE(JSON_LENGTH(s.compact_state, '$.session_commit_command_results'), 0) = 0
                  AND NOT EXISTS (
                      SELECT 1 FROM JSON_TABLE(s.compact_state, '$.runs[*]' COLUMNS (
                          state VARCHAR(32) PATH '$.state', mode_name VARCHAR(32) PATH '$.concurrency_mode'
                      )) r WHERE COALESCE(r.mode_name, '') <> 'serial'
                        OR COALESCE(r.state, '') NOT IN ('completed', 'failed', 'cancelled')
                  )""", (sid,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        head = _decode_json(row[0])
        if head.get("active_serial_run_id") or head.get("session_id") != sid:
            return None
        return {"sessions": [head], "runs": []}, row[1], row[2], 1

    async def _archive_replay_boundary(self, cursor, sid, current):
        await cursor.execute(
            f"SELECT value FROM {self._table('derived_state')} WHERE session_id = %s "
            f"AND namespace = %s AND {self.key_column} = %s",
            (sid, archive_history_index.EXECUTION_NAMESPACE, archive_history_index.EXECUTION_KEY),
        )
        row = await cursor.fetchone()
        if row:
            view = _decode_json(row[0])
            boundary = view["sessions"][0]["revision"]
            if boundary == current:
                return boundary
            if boundary < current:
                await cursor.execute(
                    f"SELECT 1 FROM {self._table('session_mutations')} WHERE session_id = %s AND revision = %s",
                    (sid, boundary + 1),
                )
                if await cursor.fetchone():
                    return boundary
        legacy = await self._legacy_execution_row(cursor, sid)
        if legacy is not None:
            await cursor.execute(self._derived_upsert_sql(), (
                sid, archive_history_index.EXECUTION_NAMESPACE, archive_history_index.EXECUTION_KEY, _json(legacy[0]),
            ))
            return current
        return await super()._archive_replay_boundary(cursor, sid, current)

    async def _compact_serial_suffix(self, cursor, sid, revision, compact_revision, through_revision):
        """Fold only a closed serial suffix, keeping the durable journal replayable."""
        await cursor.execute(
            f"SELECT value FROM {self._table('derived_state')} WHERE session_id = %s "
            f"AND namespace = %s AND {self.key_column} = %s",
            (sid, archive_history_index.EXECUTION_NAMESPACE, archive_history_index.EXECUTION_KEY),
        )
        row = await cursor.fetchone()
        if not row:
            return False
        base = _decode_json(row[0])
        if base["sessions"][0]["revision"] != compact_revision or base["runs"]:
            return False

        # Replaying the same truncated prefix under the writer lock cannot
        # reach a long Run's terminal row. Hand it to the snapshot reader.
        if (revision - compact_revision > _MAX_ARCHIVE_COMPACTION_REVISIONS
                and self._segment_pending is not None):
            return True

        replay = SessionJournalReplay(base)
        admitted, checkpoints = set(), set()

        def apply_page(rows):
            for number, encoded in rows:
                delta = _decode_json(encoded)
                if not self._new_serial_rows(delta, admitted, checkpoints):
                    return False
                replay.apply_rows(((number, delta),))
            return True

        async for rows in self._journal_pages(cursor, sid, replay, through_revision):
            if not await asyncio.to_thread(apply_page, rows):
                return False
            del rows
        compact = self._compact_state(replay.finish(through_revision, replay.last_sequence))
        if not admitted:
            return False
        if any(run["state"] not in TERMINAL_RUN_STATES for run in compact["runs"]):
            # Keep an independently admitted Run outside the sparse head
            # until it closes, even when the full base would still fit.
            return self._segment_pending is not None
        return await self._publish_segment(cursor, sid, compact_revision, through_revision, compact)

    async def _publish_segment(self, cursor, sid, compact_revision, through_revision, compact, *, projection_only=False):
        # Foreground archival may continue if the optional projection cannot fit.
        execution = archive_history_index.execution_snapshot(compact, long_journal=True)
        if execution is None or execution["runs"]:
            return False
        await cursor.execute("SAVEPOINT serial_projection")
        for run in compact["runs"]:
            if not await self._try_compaction_update(
                cursor,
                f"INSERT INTO {self._table('derived_state')} (value, session_id, namespace, `key`) "
                "VALUES (CAST(%s AS JSON),%s,%s,%s)",
                (await asyncio.to_thread(_json, run), sid, _RUN_NAMESPACE, run["run_id"]),
            ):
                await cursor.execute("ROLLBACK TO SAVEPOINT serial_projection")
                return False
        if not projection_only:
            await self._fold_segment(cursor, sid, compact_revision, through_revision, compact)
        if not await self._try_compaction_update(
            cursor,
            f"UPDATE {self._table('derived_state')} SET value=CAST(%s AS JSON) "
            f"WHERE session_id=%s AND namespace=%s AND {self.key_column}=%s",
            (_json(execution), sid, archive_history_index.EXECUTION_NAMESPACE, archive_history_index.EXECUTION_KEY),
        ):
            await cursor.execute("ROLLBACK TO SAVEPOINT serial_projection")
            return False
        return True

    async def _fold_segment(self, cursor, sid, compact_revision, through_revision, compact):
        # Older readers replay the same contiguous revision numbers. Retain
        # each revision head and place the final rows of the newly admitted
        # Runs in the last mutation, including the original receipt references.
        # Intermediate heads need only their sequence boundary. The closing
        # head carries the full attachment manifest. Blob rows never change.
        # No command or checkpoint belonging to the prefix is overwritten.
        upserts = {key: value for key, value in compact.items() if isinstance(value, list) and value}
        replacements = {key: compact[key] for key in ("steer_inbox", "fork_base_events") if compact.get(key)}
        final = await asyncio.to_thread(_json, {"upserts": upserts, "replacements": replacements,
                       "patches": {}, "deletes": {}, "appends": {}, "map_deletes": {}})
        # Write the replacement first. If it cannot fit, keep every original
        # journal row, including the rows that would otherwise be stripped.
        if await self._try_compaction_update(
            cursor,
            f"UPDATE {self._table('session_mutations')} SET mutation = CAST(%s AS JSON) "
            "WHERE session_id = %s AND revision = %s", (final, sid, through_revision),
        ):
            await cursor.execute(
                f"UPDATE {self._table('session_mutations')} SET mutation = JSON_OBJECT("
                "'upserts', JSON_OBJECT('sessions', JSON_REMOVE(JSON_EXTRACT(mutation, '$.upserts.sessions'), "
                "'$[0].attachments')), "
                "'patches', JSON_OBJECT(), 'deletes', JSON_OBJECT(), 'appends', JSON_OBJECT(), "
                "'replacements', JSON_OBJECT(), 'map_deletes', JSON_OBJECT()) "
                "WHERE session_id = %s AND revision > %s AND revision < %s",
                (sid, compact_revision, through_revision),
            )

    @staticmethod
    def _new_serial_rows(delta, admitted, checkpoints):
        """Reject edits to older identities and cross-Run relationships."""
        upserts = delta["upserts"]
        for run in upserts.get("runs", ()):
            if (run["concurrency_mode"] != "serial"
                    or run["accepted_session_revision"] != upserts["sessions"][0]["revision"]):
                return False
            admitted.add(run["run_id"])
        for operation in ("upserts", "patches"):
            for collection, rows in delta.get(operation, {}).items():
                if collection == "sessions":
                    continue
                if collection not in {"runs", "start_idempotency", "command_results", "checkpoints",
                                       "execution_resources", "execution_resource_command_results"}:
                    return False
                for row in rows:
                    if collection == "checkpoints" and operation == "patches":
                        if row["checkpoint_id"] not in checkpoints:
                            return False
                    elif row.get("run_id") not in admitted:
                        return False
                    elif collection == "checkpoints":
                        checkpoints.add(row["checkpoint_id"])
        for collection, keys in delta.get("deletes", {}).items():
            if collection != "checkpoints" or any(key[0] not in checkpoints for key in keys):
                return False
        return all(
            collection in {"steer_inbox", "fork_base_events"} and admitted.issuperset(values)
            for operation in ("appends", "replacements", "map_deletes")
            for collection, values in delta.get(operation, {}).items()
        )
