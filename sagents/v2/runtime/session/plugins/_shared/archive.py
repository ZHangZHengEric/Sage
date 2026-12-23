"""Revision-bounded SQL archival with backend-owned SQL expressions."""

import asyncio
from sagents.v2.contracts.checkpoint import SuspensionStatus
from sagents.v2.contracts.run_state import RunState, TERMINAL_RUN_STATES
from .aggregate import _json, _decode_json, _LOCATION_KINDS, _principal_lookup_key, _reference_command_events
import sagents.v2.runtime.session.plugins._shared.archive_history_index as archive_history_index

NAMESPACE = "sage.workspace.lifecycle.v1"
_COMPACT_ARCHIVE_EVERY = 16
_MAX_ARCHIVE_COMPACTION_REVISIONS = 128
_ARCHIVE_DEADLOCK_ATTEMPTS = 4


class SqlSessionArchive:
    batch_rows = 128
    batch_bytes = 256 * 1024

    async def compact_session_mutations(self, sid: str) -> int:
        """Fold one prefix and release completed checkpoints with workers offline."""
        async with self._writer_connection() as connection, connection.cursor() as cursor:
            await cursor.execute(
                f"SELECT revision, last_sequence, compact_state FROM {self._table('sessions')} "
                "WHERE session_id = %s FOR UPDATE", (sid,),
            )
            row = await cursor.fetchone()
            if row is None:
                await connection.rollback()
                return 0
            revision, last_sequence, base = row
            if getattr(
                self, "_resources_available", False
            ) and await self._resource_status(cursor, sid):
                await connection.rollback()
                return 0
            await cursor.execute(
                f"SELECT revision FROM {self._table('session_mutations')} "
                "WHERE session_id = %s ORDER BY revision LIMIT %s",
                (sid, _MAX_ARCHIVE_COMPACTION_REVISIONS),
            )
            batch = await cursor.fetchall()
            if not batch:
                await connection.rollback()
                return 0
            through = batch[-1][0]
            base_head, = _decode_json(base)["sessions"]
            if base_head["session_id"] != sid or base_head["revision"] > revision or through > revision:
                raise ValueError("Session snapshot or mutation boundary does not match its stored head")
            if through < base_head["revision"]:
                # The stored snapshot already covers these legacy rows.
                await self._delete_compacted_prefix(cursor, sid, through)
            else:
                replay = await self._replay_sql_journal(cursor, sid, base, through)
                compact, encoded, removed, released = await asyncio.to_thread(
                    self._compact_offline_prefix, replay, through, revision, last_sequence,
                )
                if not await self._write_compacted_prefix(cursor, sid, revision, through, encoded):
                    await connection.rollback()
                    return 0
                for start in range(0, len(removed), self.batch_rows):
                    ids = removed[start:start + self.batch_rows]
                    placeholders = ", ".join(["%s"] * len(ids))
                    await cursor.execute(
                        f"DELETE FROM {self._table('locations')} WHERE session_id = %s "
                        f"AND kind = 'checkpoint_id' AND identity IN ({placeholders})",
                        (sid, *ids),
                    )
                if removed or released:
                    # MySQL also serves terminal Run rows from derived state.
                    await self._write_execution_snapshot(cursor, sid, compact)
            await connection.commit()
            return len(batch)

    def _compact_offline_prefix(self, replay, through, revision, last_sequence):
        compact = self._compact_state(replay.finish(
            through, last_sequence if through == revision else replay.last_sequence,
        ))
        if through < revision:
            return compact, _json(compact), [], False
        completed = {run["run_id"] for run in compact["runs"] if run["state"] == RunState.COMPLETED}
        pinned = {row["checkpoint_id"] for row in compact["suspensions"]
                  if row["status"] in {SuspensionStatus.PENDING, SuspensionStatus.RESOLVING}}
        removed = {row["checkpoint_id"] for row in compact["checkpoints"]
                   if row["run_id"] in completed and row["checkpoint_id"] not in pinned}
        compact["checkpoints"] = [row for row in compact["checkpoints"] if row["checkpoint_id"] not in removed]
        released = False
        for run in compact["runs"]:
            if run["run_id"] in completed and run.get("checkpoint_id") is not None:
                run["checkpoint_id"] = None
                released = True
        return compact, _json(compact), sorted(removed), released

    async def _rollback_archive_write(self, connection, error):
        await connection.rollback()

    async def _retry_archive_deadlock(self, operation, *args):
        for attempt in range(_ARCHIVE_DEADLOCK_ATTEMPTS):
            try:
                return await operation(*args)
            except Exception as exc:
                # MySQL can deadlock two first-time archives on their absent
                # primary keys. Retry only a transaction known to be aborted.
                mysql_deadlock = self.json_type != "JSONB" and exc.args and exc.args[0] == 1213
                postgres_deadlock = getattr(exc, "sqlstate", None) == "40P01"
                if not (mysql_deadlock or postgres_deadlock) or attempt + 1 == _ARCHIVE_DEADLOCK_ATTEMPTS:
                    raise
                await asyncio.sleep(0.02 * 2 ** attempt)

    async def revision(self, sid):
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT revision FROM {self._table('sessions')} WHERE session_id = %s",
                    (sid,),
                )
                row = await cursor.fetchone()
        return None if row is None else int(row[0])

    async def revisions(self, session_ids):
        """Read archive watermarks in bounded pages before serial archival writes."""
        ids = tuple(dict.fromkeys(session_ids))
        result = {}
        if not ids:
            return result
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                for start in range(0, len(ids), self.batch_rows):
                    batch = ids[start : start + self.batch_rows]
                    placeholders = ", ".join(["%s"] * len(batch))
                    await cursor.execute(
                        f"SELECT session_id, revision FROM {self._table('sessions')} "
                        f"WHERE session_id IN ({placeholders})",
                        batch,
                    )
                    result.update(
                        (sid, int(revision))
                        for sid, revision in await cursor.fetchall()
                    )
        return result

    async def archived_cleanup_head(self, sid):
        """Return the latest owner's JSON and whether the Session has no attachments."""
        # Every current delta upserts a complete Session head. A legacy or
        # incomplete head cannot certify deletion and falls back to loading.
        if self.json_type == "JSONB":
            head = "CASE WHEN m.revision IS NULL THEN s.compact_state #> '{sessions,0}' ELSE m.mutation #> '{upserts,sessions,0}' END"
            fields = "head->>'revision', head->'owner', head->'attachments' = '{}'::jsonb"
        else:
            head = "CASE WHEN m.revision IS NULL THEN JSON_EXTRACT(s.compact_state, '$.sessions[0]') ELSE JSON_EXTRACT(m.mutation, '$.upserts.sessions[0]') END"
            fields = """JSON_UNQUOTE(JSON_EXTRACT(head, '$.revision')), JSON_EXTRACT(head, '$.owner'),
                        JSON_TYPE(JSON_EXTRACT(head, '$.attachments')) = 'OBJECT' AND JSON_LENGTH(head, '$.attachments') = 0"""
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(f"""
                    SELECT revision, {fields} FROM (
                        SELECT s.revision, {head} AS head FROM {self._table('sessions')} s
                        LEFT JOIN {self._table('session_mutations')} m
                        ON s.session_id = m.session_id AND s.revision = m.revision
                        WHERE s.session_id = %s
                    ) latest
                """, (sid,))
                row = await cursor.fetchone()
        if row is None or str(row[0]) != str(row[1]):
            return None
        return (_decode_json(row[2]) if row[2] is not None else None), bool(row[3])

    async def archived_cleanup_lookups(self, sid):
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(f"SELECT kind, identity FROM {self._table('locations')} WHERE session_id = %s", (sid,))
                locations = [_json(list(row)) for row in await cursor.fetchall()]
                await cursor.execute(f"SELECT tenant_id, principal_id, idempotency_key FROM {self._table('start_idempotency')} WHERE session_id = %s", (sid,))
                starts = [_json(list(row)) for row in await cursor.fetchall()]
        return locations, starts

    async def archived_attachment_ids(self, sid, candidates=None):
        # For small hot sets, probe the composite primary key. For large sets,
        # one session range scan avoids many round trips after a cold start.
        predicate = "session_id = %s"
        params = (sid,)
        if candidates is not None and len(candidates) <= self.batch_rows:
            if not candidates:
                return set()
            predicate += " AND artifact_id IN (" + ", ".join(["%s"] * len(candidates)) + ")"
            params = (sid, *candidates)
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT artifact_id FROM {self._table('attachments')} WHERE {predicate}",
                    params,
                )
                return {row[0] for row in await cursor.fetchall()}

    async def archive_attachments(self, sid, attachments):
        # Attachments are immutable. Persist each before publishing revisions
        # which reference it, without one transaction spanning all blobs.
        for artifact_id, content in attachments.items():
            async with self._writer_connection() as connection:
                try:
                    async with connection.cursor() as cursor:
                        await cursor.execute(
                            self._archive_attachment_sql(),
                            self._archive_attachment_params(sid, artifact_id, content),
                        )
                    await connection.commit()
                except BaseException as exc:
                    await self._rollback_archive_write(connection, exc)
                    raise

    async def _insert_batches(self, cursor, statement, rows):
        batch, size = [], 0
        for row in rows:
            # Include escaping and SQL framing; one indivisible record may exceed
            # the byte target, but must not pull the following records into it.
            row_size = sum(len(str(value).encode("utf-8")) * 2 + 32 for value in row)
            if batch and (
                len(batch) >= self.batch_rows or size + row_size > self.batch_bytes
            ):
                await cursor.executemany(statement, batch)
                batch, size = [], 0
            batch.append(row)
            size += row_size
        if batch:
            await cursor.executemany(statement, batch)

    async def archive_batch(self, sid, mutations):
        return await self._retry_archive_deadlock(self._archive_batch_once, sid, mutations)

    async def _archive_batch_once(self, sid, mutations):
        """Commit contiguous revisions and their events together; retries skip committed prefixes."""

        def prepare():
            result = []
            for revision, encoded in mutations:
                delta = _decode_json(encoded)
                head = delta["upserts"]["sessions"][0]
                if int(head["revision"]) != revision:
                    raise ValueError("archive mutation has an invalid revision")
                appended = delta.get("appends", {}).pop("run_events", {})
                replaced = delta.get("replacements", {}).pop("run_events", {})
                deleted = set(delta.get("map_deletes", {}).pop("run_events", ()))
                removed = deleted | replaced.keys()
                _reference_command_events(delta["upserts"])
                event_rows = {**appended, **replaced}
                events, facts = [], []
                for run_id, rows in event_rows.items():
                    if run_id in deleted:
                        continue
                    for row in rows:
                        encoded_event = _json(row)
                        events.append((sid, run_id, row["run_sequence"], row.get("session_sequence"), encoded_event))
                        facts.append((row, len(encoded_event.encode("utf-8"))))
                result.append((revision, head, delta, _json(delta), events, removed, facts))
            return result

        prepared = await asyncio.to_thread(prepare)
        async with self._writer_connection() as connection:
            try:
                async with connection.cursor() as cursor:
                    await cursor.execute(
                        f"SELECT revision FROM {self._table('sessions')} WHERE session_id = %s FOR UPDATE",
                        (sid,),
                    )
                    row = await cursor.fetchone()
                    if row is None:
                        raise ValueError("Session archive base is missing")
                    current = int(row[0])
                    mode = (
                        await self._resource_write_mode(cursor, sid)
                        if getattr(self, "_resources_available", False)
                        else None
                    )
                    compact_revision = (
                        current
                        if mode == "primary"
                        else await self._archive_replay_boundary(cursor, sid, current)
                    )
                    index = await self._read_archive_history_index(
                        cursor, sid, current, key=archive_history_index.RECENT_KEY,
                    )
                    if not archive_history_index.can_extend_recent(index, prepared, current):
                        index = await self._read_archive_history_index(cursor, sid, current)
                    patch_states = self.json_type == "JSON" and bool(index and index.get("suffix_only"))
                    if patch_states:
                        states = {}
                    else:
                        await cursor.execute(
                            f"SELECT value FROM {self._table('derived_state')} WHERE session_id = %s AND namespace = %s AND {self.key_column} = 'runs'",
                            (sid, NAMESPACE),
                        )
                        cached = await cursor.fetchone()
                        projection = _decode_json(cached[0]) if cached else None
                        states = (
                            dict(projection["states"])
                            if (
                                isinstance(projection, dict)
                                and projection.get("revision") == current
                                and isinstance(projection.get("states"), dict)
                            )
                            else None
                        )
                    initial_revision = current
                    closed_revision = None
                    mutations_to_insert = []
                    last_head = None
                    for revision, head, delta, encoded, events, removed, facts in prepared:
                        if revision <= current:
                            continue
                        if revision != current + 1:
                            raise ValueError("non-contiguous archive revisions")
                        for run_id in removed:
                            await cursor.execute(
                                f"DELETE FROM {self._table('run_events')} WHERE session_id = %s AND run_id = %s",
                                (sid, run_id),
                            )
                        await self._insert_batches(
                            cursor,
                            f"INSERT INTO {self._table('run_events')} (session_id, run_id, run_sequence, session_sequence, event) VALUES (%s, %s, %s, %s, CAST(%s AS {self.json_type}))",
                            events,
                        )
                        if mode != "primary":
                            mutations_to_insert.append((sid, revision, encoded))
                        locations = sorted(self._location_rows(sid, delta["upserts"]))
                        await self._insert_batches(
                            cursor, self._archive_locations_sql(), locations
                        )
                        for collection, kind in _LOCATION_KINDS:
                            for identity in delta["deletes"].get(collection, ()):
                                await cursor.execute(
                                    f"DELETE FROM {self._table('locations')} WHERE kind = %s AND identity = %s AND session_id = %s",
                                    (kind, str(identity[0]), sid),
                                )
                        starts = sorted(self._start_key_rows(sid, delta["upserts"]))
                        await self._insert_batches(
                            cursor, self._archive_starts_sql(), starts
                        )
                        for tenant, principal_type, principal_id, key in delta[
                            "deletes"
                        ].get("start_idempotency", ()):
                            await cursor.execute(
                                f"DELETE FROM {self._table('start_idempotency')} WHERE tenant_id = %s AND principal_id = %s AND idempotency_key = %s AND session_id = %s",
                                (
                                    tenant or "",
                                    _principal_lookup_key(
                                        principal_type or "", principal_id
                                    ),
                                    key,
                                    sid,
                                ),
                            )
                        current, last_head = revision, head
                        if any(
                            row.get("state") in TERMINAL_RUN_STATES
                            for collection in ("upserts", "patches")
                            for row in delta[collection].get("runs", ())
                            if "state" in row
                        ):
                            closed_revision = revision
                        if index is not None:
                            archive_history_index.advance(index, current, delta, facts, removed)
                        if states is not None:
                            for run in delta.get("upserts", {}).get("runs", ()):
                                states[run["run_id"]] = run["state"]
                            for run in delta.get("patches", {}).get("runs", ()):
                                if run.get("state") is not None:
                                    states[run["run_id"]] = run["state"]
                            for identity in delta.get("deletes", {}).get("runs", ()):
                                states.pop(identity[0], None)
                    if last_head is not None:
                        for start in range(0, len(mutations_to_insert), 512):
                            rows = mutations_to_insert[start : start + 512]
                            values = ",".join([f"(%s,%s,CAST(%s AS {self.json_type}))"] * len(rows))
                            await cursor.execute(
                                f"INSERT INTO {self._table('session_mutations')} (session_id,revision,mutation) VALUES {values}",
                                tuple(value for row in rows for value in row),
                            )
                        await cursor.execute(
                            f"UPDATE {self._table('sessions')} SET parent_session_id=%s, revision=%s, last_sequence=%s, updated_at=%s WHERE session_id=%s",
                            (
                                last_head.get("parent_session_id"), current,
                                last_head["last_sequence"], self._storage_datetime(last_head["updated_at"]), sid,
                            ),
                        )
                    if mode and current > initial_revision:
                        await self._apply_resources(
                            cursor,
                            sid,
                            (
                                delta
                                for number, _, delta, *_ in prepared
                                if number > initial_revision
                            ),
                            mode,
                        )
                    if patch_states and current > initial_revision:
                        # can_extend_recent excluded deletions. Only transfer
                        # changed states and preserve the complete roster in SQL.
                        await cursor.execute(
                            f"UPDATE {self._table('derived_state')} "
                            "SET value = JSON_MERGE_PATCH(value, CAST(%s AS JSON)) "
                            f"WHERE session_id = %s AND namespace = %s AND {self.key_column} = 'runs' "
                            "AND CAST(value->>'$.revision' AS UNSIGNED) = %s",
                            (_json({"revision": current, "states": states}), sid, NAMESPACE, initial_revision),
                        )
                    elif states is not None and not patch_states:
                        await self._write_workspace_projection(cursor, sid, current, states)
                    if current > initial_revision:
                        journal_size = current - compact_revision
                        if mode != "primary" and (
                            journal_size >= _COMPACT_ARCHIVE_EVERY
                            or closed_revision
                            and last_head["last_sequence"] >= 512
                        ):
                            # A batch may contain acceptance of the next Run.
                            # Keep that mutable suffix outside the archived prefix.
                            through_revision = min(closed_revision or current, compact_revision + _MAX_ARCHIVE_COMPACTION_REVISIONS)
                            appended = await self._compact_serial_suffix(
                                cursor, sid, current, compact_revision, through_revision,
                            )
                            if not appended:
                                durable = await SqlSessionArchive._archive_replay_boundary(self, cursor, sid, current)
                                await self._compact_archive_metadata(
                                    cursor, sid, current, min(through_revision, durable + _MAX_ARCHIVE_COMPACTION_REVISIONS),
                                )
                        if index is None:
                            # Backfill once during archival even if a legacy
                            # metadata journal exceeds the compaction budget.
                            index = {"revision": current, "serial": await self._archive_history_is_serial(cursor, sid),
                                     "turns": {}}
                            if index["serial"]:
                                index["turns"] = {
                                    rid: [first, last, int(size), bool(developer)]
                                    for rid, first, last, size, developer in await self._group_context_events(
                                        cursor, sid, head["last_sequence"],
                                    )
                                }
                        await self._write_archive_history_index(cursor, sid, index)
                await connection.commit()
            except BaseException as exc:
                await self._rollback_archive_write(connection, exc)
                raise
        # The snapshot reader must see the committed terminal mutation.
        if closed_revision and current - compact_revision > _MAX_ARCHIVE_COMPACTION_REVISIONS:
            self._schedule_segment(sid)
        return current

    def _schedule_segment(self, sid):
        pass

    async def _archive_replay_boundary(self, cursor, sid, current):
        # The first journal row follows the compact snapshot immediately.
        await cursor.execute(
            f"SELECT MIN(revision) FROM {self._table('session_mutations')} WHERE session_id = %s", (sid,),
        )
        first, = await cursor.fetchone()
        return int(first) - 1 if first is not None else current

    async def _compact_serial_suffix(self, cursor, sid, revision, compact_revision, through_revision):
        return False

    async def _read_compaction_base(self, cursor, sid):
        await cursor.execute(
            f"SELECT compact_state FROM {self._table('sessions')} WHERE session_id = %s", (sid,),
        )
        base, = await cursor.fetchone()
        return base

    async def _compact_archive_metadata(self, cursor, sid, revision, through_revision):
        # Compaction is optional. The committed base and contiguous mutation
        # journal remain authoritative until the replacement fits and is stored.
        base = await self._read_compaction_base(cursor, sid)
        if base is None:
            return None
        replay = await self._replay_sql_journal(cursor, sid, base, through_revision)
        if not replay.count and replay.revision >= through_revision:
            return None

        def compact_prefix(replay):
            compact = self._compact_state(replay.finish(through_revision, replay.last_sequence))
            return compact, _json(compact)

        compact, compact_json = await asyncio.to_thread(compact_prefix, replay)
        del replay
        if not await self._write_compacted_prefix(cursor, sid, revision, through_revision, compact_json):
            return None
        await self._write_execution_snapshot(cursor, sid, compact)
        return compact

    async def _try_compaction_update(self, cursor, statement, params):
        await cursor.execute(statement, params)
        return True

    async def _write_compacted_prefix(self, cursor, sid, revision, through_revision, compact_json):
        written = await self._try_compaction_update(
            cursor,
            f"UPDATE {self._table('sessions')} SET compact_state = CAST(%s AS {self.json_type}) "
            "WHERE session_id = %s AND revision = %s", (compact_json, sid, revision),
        )
        if not written:
            return False
        await self._delete_compacted_prefix(cursor, sid, through_revision)
        return True

    async def _delete_compacted_prefix(self, cursor, sid, through_revision):
        await cursor.execute(
            f"DELETE FROM {self._table('session_mutations')} WHERE session_id = %s AND revision <= %s",
            (sid, through_revision),
        )

    async def _write_execution_snapshot(self, cursor, sid, compact):
        execution = archive_history_index.execution_snapshot(compact)
        if execution is not None:
            await cursor.execute(self._derived_upsert_sql(), (
                sid, archive_history_index.EXECUTION_NAMESPACE, archive_history_index.EXECUTION_KEY, _json(execution),
            ))

    async def _fetch_execution_session_for_install(self, session_id):
        return await self._fetch_session(
            session_id, validate_events=True, defer_terminal_events=True, execution_view=True,
        )

    async def _write_archive_history_index(self, cursor, sid, index):
        recent = archive_history_index.recent_index(index)
        if recent is not None:
            await cursor.execute(self._derived_upsert_sql(), (
                sid, archive_history_index.NAMESPACE, archive_history_index.RECENT_KEY, _json(recent),
            ))
        if not index.get("suffix_only"):
            await cursor.execute(
                self._derived_upsert_sql(), (sid, archive_history_index.NAMESPACE, archive_history_index.KEY, _json(index)),
            )

    async def _fetch_session(self, session_id, **options):
        await self._ensure_ready()
        return await super()._fetch_session(session_id, **options)

    async def _locate_session(self, kind, identity):
        await self._ensure_ready()
        return await super()._locate_session(kind, identity)

    async def _read_start_lookup(self, command, context):
        await self._ensure_ready()
        return await super()._read_start_lookup(command, context)

    async def _list_descendant_ids(self, session_id):
        await self._ensure_ready()
        return await super()._list_descendant_ids(session_id)

    async def archive_session(self, payload, attachments):
        return await self._retry_archive_deadlock(self._archive_session_once, payload, attachments)

    async def _archive_session_once(self, payload, attachments):
        """Publish a complete aggregate and its events in one SQL transaction.

        A locked revision comparison makes retry after an ambiguous commit safe
        and prevents an older archive from overwriting a newer Session.
        """
        await self._ensure_ready()
        head = payload["sessions"][0]
        sid, revision = head["session_id"], int(head["revision"])
        async with self._writer_connection() as connection:
            try:
                async with connection.cursor() as cursor:
                    await cursor.execute(
                        f"SELECT revision FROM {self._table('sessions')} WHERE session_id = %s FOR UPDATE",
                        (sid,),
                    )
                    previous = await cursor.fetchone()
                    if previous is not None and int(previous[0]) >= revision:
                        await connection.rollback()
                        return
                    mode = (
                        await self._resource_write_mode(
                            cursor, sid, new=previous is None
                        )
                        if getattr(self, "_resources_available", False)
                        else None
                    )
                    compact = (
                        self._resource_envelope(head)
                        if mode == "primary"
                        else await asyncio.to_thread(
                            lambda: _json(self._compact_state(payload))
                        )
                    )
                    if previous is None:
                        await cursor.execute(
                            f"INSERT INTO {self._table('sessions')} "
                            "(session_id, parent_session_id, revision, last_sequence, created_at, updated_at, compact_state) "
                            f"VALUES (%s, %s, %s, %s, %s, %s, CAST(%s AS {self.json_type}))",
                            (
                                sid,
                                head.get("parent_session_id"),
                                revision,
                                head["last_sequence"],
                                self._storage_datetime(head["created_at"]),
                                self._storage_datetime(head["updated_at"]),
                                compact,
                            ),
                        )
                    else:
                        await cursor.execute(
                            f"UPDATE {self._table('sessions')} SET parent_session_id = %s, revision = %s, "
                            f"last_sequence = %s, updated_at = %s, compact_state = CAST(%s AS {self.json_type}) WHERE session_id = %s",
                            (
                                head.get("parent_session_id"),
                                revision,
                                head["last_sequence"],
                                self._storage_datetime(head["updated_at"]),
                                compact,
                                sid,
                            ),
                        )
                    await cursor.execute(
                        f"SELECT run_id, MAX(run_sequence) FROM {self._table('run_events')} "
                        "WHERE session_id = %s GROUP BY run_id",
                        (sid,),
                    )
                    offsets = {
                        run_id: int(sequence)
                        for run_id, sequence in await cursor.fetchall()
                    }
                    for run_id, events in payload.get("run_events", {}).items():
                        appended = [
                            event
                            for event in events
                            if event["run_sequence"] > offsets.get(run_id, 0)
                        ]
                        if appended:
                            await self._insert_batches(
                                cursor,
                                f"INSERT INTO {self._table('run_events')} "
                                "(session_id, run_id, run_sequence, session_sequence, event) "
                                f"VALUES (%s, %s, %s, %s, CAST(%s AS {self.json_type}))",
                                [
                                    (
                                        sid,
                                        run_id,
                                        event["run_sequence"],
                                        event.get("session_sequence"),
                                        _json(event),
                                    )
                                    for event in appended
                                ],
                            )
                    await cursor.execute(
                        f"DELETE FROM {self._table('session_mutations')} WHERE session_id = %s",
                        (sid,),
                    )
                    await cursor.execute(
                        f"DELETE FROM {self._table('locations')} WHERE session_id = %s",
                        (sid,),
                    )
                    locations = sorted(self._location_rows(sid, payload))
                    if locations:
                        await self._insert_batches(
                            cursor,
                            f"INSERT INTO {self._table('locations')} (kind, identity, session_id) VALUES (%s, %s, %s)",
                            locations,
                        )
                    await cursor.execute(
                        f"DELETE FROM {self._table('start_idempotency')} WHERE session_id = %s",
                        (sid,),
                    )
                    starts = sorted(self._start_key_rows(sid, payload))
                    if starts:
                        await self._insert_batches(
                            cursor,
                            f"INSERT INTO {self._table('start_idempotency')} "
                            "(tenant_id, principal_id, idempotency_key, session_id, run_id, request_digest) "
                            "VALUES (%s, %s, %s, %s, %s, %s)",
                            starts,
                        )
                    await self._write_workspace_projection(
                        cursor,
                        sid,
                        revision,
                        {
                            run["run_id"]: run["state"]
                            for run in payload.get("runs", ())
                        },
                    )
                    if mode:
                        await self._replace_resources(
                            cursor, sid, self._compact_state(payload), mode
                        )
                    if mode == "primary":
                        await self._clear_legacy_execution(cursor, sid)
                    else:
                        await self._write_execution_snapshot(
                            cursor, sid, self._compact_state(payload)
                        )
                    index = archive_history_index.from_snapshot(payload)
                    if index["serial"]:
                        for events in payload.get("run_events", {}).values():
                            for event in events:
                                archive_history_index.add_event(index, event, len(_json(event).encode("utf-8")))
                    await self._write_archive_history_index(cursor, sid, index)
                    for artifact_id, content in attachments.items():
                        await cursor.execute(
                            self._archive_attachment_sql(),
                            self._archive_attachment_params(sid, artifact_id, content),
                        )
                await connection.commit()
            except BaseException as exc:
                await self._rollback_archive_write(connection, exc)
                raise

    async def delete_archived_sessions(self, session_ids):
        await self._delete_storage_locked("", frozenset(session_ids))
