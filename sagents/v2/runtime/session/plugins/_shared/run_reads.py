"""Read individual durable Run records and event ranges from SQL projections."""

from contextlib import asynccontextmanager

from sagents.v2.contracts.checkpoint import Checkpoint, Suspension
from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.contracts.events import RuntimeEvent
from sagents.v2.contracts.interactions import InteractionRequest
from sagents.v2.contracts.principals import ActorRef
from sagents.v2.contracts.run_state import RunState
from sagents.v2.runtime.session.contracts import RunRecoveryState, SessionEventPage
from sagents.v2.runtime.session.journal import RunRowSnapshot
from sagents.v2.runtime.session.run_result import RunResultBuilder

from .aggregate import _decode_json, _principal_lookup_key
import sagents.v2.runtime.session.plugins._shared.archive_history_index as archive_history_index

_PAGE_SIZE = 128


class SqlRunReads:
    async def _read_run_history_at_revision(self, sid, revision, boundaries, *, include_receipts):
        """Read affected ledgers from the same generation as the execution projection."""
        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT revision FROM {self._table('sessions')} WHERE session_id = %s", (sid,),
                )
                head = await cursor.fetchone()
                if head is None or int(head[0]) != revision:
                    return None
                result = {}
                for run_id, through in boundaries.items():
                    events = [
                        event.model_dump(mode="json")
                        async for event in self._run_event_rows(cursor, sid, run_id, through=through)
                    ]
                    receipts = (
                        await self._read_run_command_receipts(cursor, sid, run_id)
                        if include_receipts else ()
                    )
                    result[run_id] = (events, receipts)
                return result

    async def _query_revision_sequence(self, session_id, revision):
        """Find one historical boundary by primary key, including compacted revisions."""
        if self.json_type == "JSONB":
            compact = "s.compact_state #>> ARRAY['sessions','0','revision_sequences',%s]"
            delta = "m.mutation #>> ARRAY['upserts','sessions','0','revision_sequences',%s]"
        else:
            compact = "JSON_UNQUOTE(JSON_EXTRACT(s.compact_state, %s))"
            delta = "JSON_UNQUOTE(JSON_EXTRACT(m.mutation, %s))"
        # Only the exact mutation's head can fill a missing legacy entry.
        if self.json_type == "JSONB":
            boundary = "m.mutation #>> '{upserts,sessions,0,last_sequence}'"
            head_revision = "m.mutation #>> '{upserts,sessions,0,revision}'"
            head_sid = "m.mutation #>> '{upserts,sessions,0,session_id}'"
            expected = "CAST(m.revision AS TEXT)"
        else:
            boundary = "m.mutation->>'$.upserts.sessions[0].last_sequence'"
            head_revision = "m.mutation->>'$.upserts.sessions[0].revision'"
            head_sid = "m.mutation->>'$.upserts.sessions[0].session_id'"
            expected = "CAST(m.revision AS CHAR)"
        fallback = f"CASE WHEN {head_revision} = {expected} AND {head_sid} = s.session_id THEN {boundary} END"
        key = str(revision)
        paths = (
            (key, key) if self.json_type == "JSONB" else (
                f'$.upserts.sessions[0].revision_sequences."{key}"',
                f'$.sessions[0].revision_sequences."{key}"',
            )
        )
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                if getattr(
                    self, "_resources_available", False
                ) and await self._resource_status(cursor, session_id):
                    return await self._resource_get(
                        cursor, session_id, "positions", (key,)
                    )
                await cursor.execute(
                    f"SELECT COALESCE({delta}, {compact}, {fallback}) FROM {self._table('sessions')} s "
                    f"LEFT JOIN {self._table('session_mutations')} m "
                    "ON m.session_id = s.session_id AND m.revision = %s "
                    "WHERE s.session_id = %s AND s.revision >= %s",
                    (*paths, revision, session_id, revision),
                )
                row = await cursor.fetchone()
        return int(row[0]) if row is not None and row[0] is not None else None

    async def _query_has_session_event_prefix(self, session_id, minimum_revision, through_sequence):
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT 1 FROM {self._table('sessions')} "
                    "WHERE session_id = %s AND revision >= %s AND last_sequence >= %s",
                    (session_id, minimum_revision, through_sequence),
                )
                return await cursor.fetchone() is not None

    @asynccontextmanager
    async def _run_read_cursor(self, identity_key, identity):
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT session_id FROM {self._table('locations')} WHERE kind = %s AND identity = %s",
                    (identity_key, identity),
                )
                row = await cursor.fetchone()
                if row is None:
                    raise self._not_found(f"{identity_key}.not_found", identity)
                yield cursor, row[0]

    def _project_resource(self, source, path, identity_key, *, omit_run_payload):
        if self.json_type == "JSONB":
            json_path = ",".join(path)
            join = f"LATERAL jsonb_array_elements({source} #> '{{{json_path}}}') selected(payload)"
            payload = "selected.payload"
            if omit_run_payload:
                payload += " - 'start_command' - 'request_context'"
            return join, f"selected.payload->>'{identity_key}'", payload
        json_path = "$." + ".".join(path)
        join = (
            f"JSON_TABLE({source}, '{json_path}[*]' COLUMNS ("
            f"ordinal FOR ORDINALITY, resource_id VARCHAR(128) PATH '$.{identity_key}')) selected"
        )
        payload = f"JSON_EXTRACT({source}, CONCAT('{json_path}[', selected.ordinal - 1, ']'))"
        if omit_run_payload:
            payload = f"JSON_REMOVE({payload}, '$.start_command', '$.request_context')"
        return join, "selected.resource_id", payload

    def _compact_revision_expression(self, column="src.compact_state"):
        if self.json_type == "JSONB":
            return f"{column} #>> '{{sessions,0,revision}}'"
        return f"JSON_UNQUOTE(JSON_EXTRACT({column}, '$.sessions[0].revision'))"

    async def _read_run_command_receipts(self, cursor, sid, run_id):
        """Replay receipt changes for one Run inside the caller's SQL snapshot."""
        collection = "command_results"
        options = {"omit_run_payload": False}
        base, match, value = self._project_resource(
            "src.compact_state", (collection,), "run_id", **options,
        )
        await cursor.execute(
            f"SELECT {self._compact_revision_expression()}, src.revision, {value} "
            f"FROM {self._table('sessions')} src LEFT JOIN {base} ON {match} = %s "
            "WHERE src.session_id = %s",
            (run_id, sid),
        )
        rows = await cursor.fetchall()
        if not rows:
            raise self._not_found("session.not_found", sid)
        revision, end = map(int, rows[0][:2])
        receipts = {}
        for _, _, raw in rows:
            if raw is not None:
                receipt = _decode_json(raw)
                receipts[receipt["idempotency_key"]] = receipt

        upserts, match, value = self._project_resource(
            "src.mutation", ("upserts", collection), "run_id", **options,
        )
        if self.json_type == "JSONB":
            deletes = "LATERAL jsonb_array_elements(src.mutation #> '{deletes,command_results}') removed(identity)"
            deleted_run, deleted_key = "removed.identity->>0", "removed.identity->>1"
        else:
            deletes = (
                "JSON_TABLE(src.mutation, '$.deletes.command_results[*]' COLUMNS ("
                "run_id VARCHAR(128) PATH '$[0]', ordinal FOR ORDINALITY)) removed"
            )
            deleted_run = "removed.run_id"
            deleted_key = (
                "JSON_UNQUOTE(JSON_EXTRACT(src.mutation, "
                "CONCAT('$.deletes.command_results[', removed.ordinal - 1, '][1]')))"
            )
        while revision < end:
            upper = min(end, revision + 32)
            await cursor.execute(
                f"SELECT src.revision,{value} FROM {self._table('session_mutations')} src "
                f"JOIN {upserts} ON {match} = %s "
                "WHERE src.session_id = %s AND src.revision > %s AND src.revision <= %s",
                (run_id, sid, revision, upper),
            )
            changes = await cursor.fetchall()
            await cursor.execute(
                f"SELECT src.revision,{deleted_key} FROM {self._table('session_mutations')} src "
                f"JOIN {deletes} ON {deleted_run} = %s "
                "WHERE src.session_id = %s AND src.revision > %s AND src.revision <= %s",
                (run_id, sid, revision, upper),
            )
            removed = await cursor.fetchall()
            # Upserts precede deletions at the same revision, like journal replay.
            ordered = [(int(rev), False, row) for rev, row in changes]
            ordered.extend((int(rev), True, key) for rev, key in removed)
            for _, deleted, raw in sorted(ordered, key=lambda item: item[:2]):
                if deleted:
                    receipts.pop(raw, None)
                else:
                    receipt = _decode_json(raw)
                    receipts[receipt["idempotency_key"]] = receipt
            revision = upper
        return tuple(receipts.values())

    async def _read_resource_row(self, cursor, sid, collection, identity_key, identity, *, omit_run_payload=False):
        options = {"omit_run_payload": omit_run_payload}
        base, match, columns = self._project_resource("src.compact_state", (collection,), identity_key, **options)
        await cursor.execute(
            f"SELECT {self._compact_revision_expression()},{columns} "
            f"FROM {self._table('sessions')} src LEFT JOIN {base} ON {match} = %s "
            "WHERE src.session_id = %s",
            (identity, sid),
        )
        row = await cursor.fetchone()
        if row is None:
            raise self._not_found("session.not_found", sid)
        revision, raw = row
        payload = _decode_json(raw)
        upserts, match, columns = self._project_resource("src.mutation", ("upserts", collection), identity_key, **options)
        await cursor.execute(
            f"SELECT src.revision,{columns} FROM {self._table('session_mutations')} src JOIN {upserts} ON TRUE "
            f"WHERE src.session_id = %s AND src.revision > %s AND {match} = %s "
            "ORDER BY src.revision DESC LIMIT 1",
            (sid, int(revision), identity),
        )
        row = await cursor.fetchone()
        if row:
            revision, raw = row
            payload = _decode_json(raw)
        if payload is None:
            raise self._not_found(f"{identity_key}.not_found", identity)
        patches, match, columns = self._project_resource("src.mutation", ("patches", collection), identity_key, **options)
        while True:
            await cursor.execute(
                f"SELECT src.revision,{columns} FROM {self._table('session_mutations')} src JOIN {patches} ON TRUE "
                f"WHERE src.session_id = %s AND src.revision > %s AND {match} = %s "
                "ORDER BY src.revision LIMIT %s",
                (sid, int(revision), identity, _PAGE_SIZE),
            )
            rows = await cursor.fetchall()
            for revision, raw in rows:
                payload.update(_decode_json(raw))
            if len(rows) < _PAGE_SIZE:
                return payload

    async def _read_run_row(self, cursor, sid, run_id, *, include_command=False):
        row = RunRowSnapshot.model_validate(await self._read_resource_row(
            cursor, sid, "runs", "run_id", run_id, omit_run_payload=not include_command,
        ))
        if row.run_id != run_id or row.session_id != sid:
            raise self._not_found("run.not_found", run_id)
        return row

    async def _query_get_run(self, run_id, *, context=None):
        async with self._run_read_cursor("run_id", run_id) as (cursor, sid):
            if context is not None:
                owner = await self._read_session_owner(cursor, sid)
                if owner is None:
                    return None
                self._authorize_session_owner(owner, context)
            return self._run_snapshot(await self._read_run_row(cursor, sid, run_id))

    async def _query_get_start_command(self, run_id):
        async with self._run_read_cursor("run_id", run_id) as (cursor, sid):
            row = await self._read_run_row(cursor, sid, run_id, include_command=True)
            if row.start_command is None:
                raise self._not_found("run.header_not_found", run_id)
            return row.start_command

    async def _query_run_context_in_session(self, sid, run_id):
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                row = await self._read_run_row(cursor, sid, run_id, include_command=True)
                if row.request_context is None:
                    raise self._attachment_error("session.owner_unknown", "Run has no durable request context.")
                return row.request_context

    async def _query_get_run_result(self, run_id, *, context=None):
        async with self._run_read_cursor("run_id", run_id) as (cursor, sid):
            if context is not None:
                owner = await self._read_session_owner(cursor, sid)
                if owner is None:
                    return None
                self._authorize_session_owner(owner, context)
            run = self._run_snapshot(await self._read_run_row(cursor, sid, run_id))
            result = RunResultBuilder(run)
            async for event in self._run_event_rows(cursor, sid, run_id, through=run.last_run_sequence):
                result.add(event)
            return result.finish()

    async def _run_event_rows(self, cursor, sid, run_id, *, through, after=0, limit=None):
        remaining = min(through - after, limit) if limit is not None else through - after
        while remaining > 0:
            size = min(remaining, _PAGE_SIZE)
            await cursor.execute(
                f"SELECT event FROM {self._table('run_events')} "
                "WHERE run_id = %s AND session_id = %s AND run_sequence > %s AND run_sequence <= %s "
                "ORDER BY run_sequence LIMIT %s",
                (run_id, sid, after, after + size, size),
            )
            rows = await cursor.fetchall()
            if len(rows) != size:
                raise ValueError("SQL Run event range has a sequence gap")
            for (raw,) in rows:
                event = RuntimeEvent.model_validate(_decode_json(raw))
                after += 1
                if (event.run_sequence, event.run_id, event.session_id) != (after, run_id, sid):
                    raise ValueError("SQL Run event does not match its indexed position")
                yield event
            remaining -= size

    async def _read_short_run_ledgers(self, cursor, sid, boundaries):
        """Read several small archived Runs in one bounded query without sorting JSON in SQL."""
        clauses = " OR ".join("(run_id = %s AND run_sequence BETWEEN 1 AND %s)" for _ in boundaries)
        params = [value for entry in boundaries.items() for value in entry]
        await cursor.execute(
            f"SELECT run_id, run_sequence, event FROM {self._table('run_events')} "
            f"WHERE session_id = %s AND ({clauses})", (sid, *params),
        )
        runs = {rid: [] for rid in boundaries}
        for rid, sequence, raw in await cursor.fetchall():
            event = RuntimeEvent.model_validate(_decode_json(raw))
            if (event.run_id, event.session_id, event.run_sequence) != (rid, sid, sequence):
                raise ValueError("SQL Run event does not match its indexed position")
            runs[rid].append(event)
        for rid, events in runs.items():
            events.sort(key=lambda event: event.run_sequence)
            if len(events) != boundaries[rid] or any(
                event.run_sequence != sequence for sequence, event in enumerate(events, 1)
            ):
                raise ValueError("SQL Run event range has a sequence gap")
        return runs

    async def _query_read_events(self, run_id, *, after_sequence=0, limit=None):
        if after_sequence < 0 or (limit is not None and limit < 1):
            raise ValueError("invalid Run event page")
        async with self._run_read_cursor("run_id", run_id) as (cursor, sid):
            run = await self._read_run_row(cursor, sid, run_id)
            return tuple([event async for event in self._run_event_rows(
                cursor, sid, run_id, through=run.last_run_sequence, after=after_sequence, limit=limit,
            )])

    async def _query_get_latest_checkpoint(self, run_id):
        async with self._run_read_cursor("run_id", run_id) as (cursor, sid):
            run = await self._read_run_row(cursor, sid, run_id)
            if run.checkpoint_id is None:
                raise self._not_found("checkpoint.not_found_for_run", run_id)
            return await self._checkpoint_for_run(cursor, run)

    async def _checkpoint_for_run(self, cursor, run):
        checkpoint = Checkpoint.model_validate(await self._read_resource_row(
            cursor, run.session_id, "checkpoints", "checkpoint_id", run.checkpoint_id,
        ))
        if (checkpoint.run_id, checkpoint.session_id) != (run.run_id, run.session_id):
            raise self._not_found("checkpoint.not_found_for_run", run.run_id)
        return checkpoint

    async def _query_interrupted_run_recovery_state(self, run_id):
        async with self._run_read_cursor("run_id", run_id) as (cursor, sid):
            row = await self._read_run_row(cursor, sid, run_id, include_command=True)
            run = self._run_snapshot(row)
            if run.state not in {RunState.RUNNING, RunState.SUSPEND_REQUESTED}:
                return RunRecoveryState(run)
            if row.start_command is None:
                raise self._not_found("run.header_not_found", run_id)
            checkpoint = await self._checkpoint_for_run(cursor, run) if run.checkpoint_id else None
            return RunRecoveryState(run, row.start_command, checkpoint)

    async def _query_recovery_base(self, session_id, run_id):
        """Read the SQL revision and the Run's recovery records in one snapshot."""
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT revision FROM {self._table('sessions')} WHERE session_id = %s",
                    (session_id,),
                )
                head = await cursor.fetchone()
                if head is None:
                    return None
                try:
                    payload = await self._read_resource_row(cursor, session_id, "runs", "run_id", run_id)
                except SageV2Error as exc:
                    if exc.info.code not in {"run.not_found", "run_id.not_found"}:
                        raise
                    return int(head[0]), None, None
                row = RunRowSnapshot.model_validate(payload)
                if (row.session_id, row.run_id) != (session_id, run_id):
                    raise self._not_found("run.not_found", run_id)
                checkpoint = await self._checkpoint_for_run(cursor, row) if row.checkpoint_id else None
                return int(head[0]), payload, checkpoint

    async def _query_get_checkpoint(self, checkpoint_id):
        async with self._run_read_cursor("checkpoint_id", checkpoint_id) as (cursor, sid):
            return Checkpoint.model_validate(await self._read_resource_row(
                cursor, sid, "checkpoints", "checkpoint_id", checkpoint_id
            ))

    async def _query_get_suspension(self, suspension_id):
        async with self._run_read_cursor("suspension_id", suspension_id) as (cursor, sid):
            return Suspension.model_validate(await self._read_resource_row(
                cursor, sid, "suspensions", "suspension_id", suspension_id
            ))

    async def _query_get_interaction(self, interaction_id):
        async with self._run_read_cursor("interaction_id", interaction_id) as (cursor, sid):
            return InteractionRequest.model_validate(await self._read_resource_row(
                cursor, sid, "interactions", "interaction_id", interaction_id
            ))

    async def _query_context_canonical_run_ids(self, session_id, through_sequence):
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                return await self._read_context_canonical_run_ids(cursor, session_id, through_sequence)

    async def _read_context_canonical_run_ids(self, cursor, session_id, through_sequence):
        base, base_id, base_payload = self._project_resource(
            "src.compact_state", ("runs",), "run_id", omit_run_payload=False,
        )
        journal, journal_id, journal_payload = self._project_resource(
            "src.mutation", ("upserts", "runs"), "run_id", omit_run_payload=False,
        )
        if self.json_type == "JSONB":
            base_mode = f"{base_payload}->>'concurrency_mode'"
            journal_mode = f"{journal_payload}->>'concurrency_mode'"
            publication = "event->>'type'"
            admitted_identity = "admitted.run_id"
        else:
            base_mode = f"JSON_UNQUOTE(JSON_EXTRACT({base_payload}, '$.concurrency_mode'))"
            journal_mode = f"JSON_UNQUOTE(JSON_EXTRACT({journal_payload}, '$.concurrency_mode'))"
            publication = "JSON_UNQUOTE(JSON_EXTRACT(event, '$.type'))"
            # JSON_TABLE columns use the database default collation, which
            # can differ from the collation of an existing locations table.
            admitted_identity = "CAST(admitted.run_id AS BINARY)"
        await cursor.execute(
                    f"SELECT DISTINCT admitted.run_id FROM ("
                    f"SELECT {base_id} AS run_id, {base_mode} AS mode FROM {self._table('sessions')} src "
                    f"JOIN {base} ON TRUE WHERE src.session_id = %s "
                    f"UNION ALL SELECT {journal_id}, {journal_mode} FROM {self._table('session_mutations')} src "
                    f"JOIN {journal} ON TRUE WHERE src.session_id = %s"
                    f") admitted JOIN {self._table('locations')} loc "
                    f"ON loc.kind = 'run_id' AND loc.identity = {admitted_identity} AND loc.session_id = %s "
                    "WHERE admitted.mode <> 'snapshot_isolated' OR EXISTS ("
                    f"SELECT 1 FROM {self._table('run_events')} publication "
                    f"WHERE publication.run_id = loc.identity AND publication.session_id = loc.session_id "
                    f"AND publication.session_sequence <= %s AND {publication} = 'session.commit.published')",
                    (session_id, session_id, session_id, through_sequence),
        )
        return {run_id for (run_id,) in await cursor.fetchall()}

    async def _query_session_event_page(
        self, session_id, *, after_sequence=None, before_sequence=None, limit, context=None,
    ):
        if (after_sequence is not None and after_sequence < 0) or limit < 1:
            raise ValueError("invalid Session event page")
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                if context is not None:
                    owner = await self._read_session_owner(cursor, session_id)
                    if owner is None:
                        return None
                    self._authorize_session_owner(owner, context)
                await cursor.execute(
                    f"SELECT last_sequence FROM {self._table('sessions')} WHERE session_id = %s",
                    (session_id,),
                )
                head = await cursor.fetchone()
                if head is None:
                    raise self._not_found("session.not_found", session_id)
                total = int(head[0])
                end = min(total, before_sequence - 1) if before_sequence is not None else total
                start = max(0, end - limit) if after_sequence is None else after_sequence
                events = await self._read_session_event_page_rows(
                    cursor, session_id, start, end, limit, context_only=False,
                )
                return SessionEventPage(events, total, start)

    async def _query_fork_prefix(self, sid, through, *, minimum_revision, maximum_revision):
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT revision, last_sequence FROM {self._table('sessions')} WHERE session_id = %s", (sid,),
                )
                head = await cursor.fetchone()
                if head is None or not minimum_revision <= int(head[0]) <= maximum_revision or int(head[1]) < through:
                    return None
                prefix = []
                for start in range(0, through, _PAGE_SIZE):
                    end = min(start + _PAGE_SIZE, through)
                    rows = await self._read_session_event_page_rows(cursor, sid, start, end, end - start, context_only=False)
                    if len(rows) != end - start or any(
                        event.session_sequence != sequence for sequence, event in enumerate(rows, start + 1)
                    ):
                        raise ValueError("Archived Session fork prefix has a sequence gap")
                    prefix.extend(rows)
                return tuple(prefix)

    def _context_event_fields(self):
        def extract(*path):
            if self.json_type == "JSONB":
                return f"event #>> '{{{','.join(path)}}}'"
            return f"JSON_UNQUOTE(JSON_EXTRACT(event, '$.{'.'.join(path)}'))"

        event_type = extract("type")
        kind, operation = extract("data", "kind"), extract("data", "operation")
        item = f"({kind} = 'item' AND {operation} IN ('completed','snapshot'))"
        lifecycle = ", ".join(f"'{name}'" for name in archive_history_index.CONTEXT_EVENTS)
        visible = f"({event_type} IN ({lifecycle}) OR {item})"
        return visible, item, extract

    async def _read_archive_history_index(self, cursor, session_id, revision, *, key=archive_history_index.KEY):
        await cursor.execute(
            f"SELECT value FROM {self._table('derived_state')} WHERE session_id = %s "
            f"AND namespace = %s AND {self.key_column} = %s",
            (session_id, archive_history_index.NAMESPACE, key),
        )
        row = await cursor.fetchone()
        index = _decode_json(row[0]) if row else None
        return index if isinstance(index, dict) and index.get("revision") == revision else None

    async def _archive_history_is_serial(self, cursor, session_id):
        def nonserial(source, path):
            join, _, value = self._project_resource(source, path, "run_id", omit_run_payload=False)
            mode = (f"{value}->>'concurrency_mode'" if self.json_type == "JSONB"
                    else f"JSON_UNQUOTE(JSON_EXTRACT({value}, '$.concurrency_mode'))")
            return join, f"COALESCE({mode}, '') <> 'serial'"

        base_join, base_filter = nonserial("src.compact_state", ("runs",))
        tail_join, tail_filter = nonserial("src.mutation", ("upserts", "runs"))
        await cursor.execute(
            f"SELECT 1 FROM {self._table('sessions')} src JOIN {base_join} ON TRUE "
            f"WHERE src.session_id = %s AND {base_filter} "
            f"UNION ALL SELECT 1 FROM {self._table('session_mutations')} src JOIN {tail_join} ON TRUE "
            f"WHERE src.session_id = %s AND {tail_filter} LIMIT 1",
            (session_id, session_id),
        )
        return await cursor.fetchone() is None

    async def _group_context_events(self, cursor, session_id, through_sequence):
        visible, item, extract = self._context_event_fields()
        role = extract("data", "item", "data", "role")
        cast_type = "TEXT" if self.json_type == "JSONB" else "CHAR"
        await cursor.execute(
            f"SELECT run_id, MIN(session_sequence), MAX(session_sequence), "
            f"SUM(OCTET_LENGTH(CAST(event AS {cast_type}))), "
            f"MAX(CASE WHEN {item} AND {role} = 'developer' THEN 1 ELSE 0 END) "
            f"FROM {self._table('run_events')} WHERE session_id = %s "
            f"AND session_sequence <= %s AND {visible} "
            "GROUP BY run_id ORDER BY MIN(session_sequence) DESC",
            (session_id, through_sequence),
        )
        return await cursor.fetchall()

    async def _query_recent_context_window(
        self, session_id, through_sequence, max_turns, max_bytes, *, resident_serial_ids=None,
    ):
        """Select a suffix of complete, non-interleaved Run turns in SQL."""
        if through_sequence == 0:
            return (), frozenset()
        await self._ensure_ready()
        visible = self._context_event_fields()[0]
        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT revision, last_sequence FROM {self._table('sessions')} WHERE session_id = %s",
                    (session_id,),
                )
                head = await cursor.fetchone()
                if head is None or int(head[1]) < through_sequence:
                    return None
                recent = await self._read_archive_history_index(
                    cursor, session_id, int(head[0]), key=archive_history_index.RECENT_KEY,
                )
                groups = archive_history_index.groups_at(recent, through_sequence)
                if not groups or not (
                    (max_turns is not None and len(groups) >= max_turns)
                    or sum(group[3] for group in groups) > max_bytes
                ):
                    index = await self._read_archive_history_index(cursor, session_id, int(head[0]))
                    groups = archive_history_index.groups_at(index, through_sequence)
                if groups is None:
                    canonical = resident_serial_ids
                    if canonical is None:
                        canonical = await self._read_context_canonical_run_ids(cursor, session_id, through_sequence)
                    groups = [row for row in await self._group_context_events(cursor, session_id, through_sequence)
                              if row[0] in canonical]
                # The original projector handles trusted historical developer
                # instructions and interleaved published Runs.
                previous_start = through_sequence + 1
                for _, first, last, _, developer in groups:
                    if developer or last >= previous_start:
                        return None
                    previous_start = first

                start, used, selected = through_sequence, 0, []
                for run_id, first, _, byte_count, _ in groups:
                    if max_turns is not None and len(selected) == max_turns:
                        break
                    if used + byte_count > max_bytes:
                        if max_turns is None and used < max_bytes:
                            tail = await self._recent_context_run_tail(
                                cursor, run_id, through_sequence, max_bytes - used, visible,
                            )
                            if tail is not None:
                                selected.append(run_id)
                                start = tail - 1
                        break
                    selected.append(run_id)
                    used += byte_count
                    start = first - 1
                if not selected:
                    return (), frozenset()
                placeholders = ", ".join(["%s"] * len(selected))
                await cursor.execute(
                    f"SELECT event FROM {self._table('run_events')} WHERE session_id = %s "
                    f"AND session_sequence > %s AND session_sequence <= %s AND {visible} "
                    f"AND run_id IN ({placeholders}) ORDER BY session_sequence",
                    (session_id, start, through_sequence, *selected),
                )
                rows = await cursor.fetchall()
                events = tuple(RuntimeEvent.model_validate(_decode_json(raw)) for (raw,) in rows)
                return events, frozenset(selected)

    async def _recent_context_run_tail(self, cursor, run_id, through_sequence, budget, visible):
        """Bound an oversized Run by complete recent steps using its event index."""
        cast_type = "TEXT" if self.json_type == "JSONB" else "CHAR"
        _, _, extract = self._context_event_fields()
        before = 2**63 - 1
        selected = []
        while True:
            await cursor.execute(
                f"SELECT run_sequence, session_sequence, {extract('step_id')}, "
                f"OCTET_LENGTH(CAST(event AS {cast_type})) FROM {self._table('run_events')} "
                f"WHERE run_id = %s AND run_sequence < %s AND session_sequence <= %s AND {visible} "
                "ORDER BY run_sequence DESC LIMIT 64",
                (run_id, before, through_sequence),
            )
            rows = await cursor.fetchall()
            if not rows:
                break
            for before, sequence, step_id, size in rows:
                if size > budget:
                    while step_id not in (None, "null") and selected and selected[-1][1] == step_id:
                        selected.pop()
                    return selected[-1][0] if selected else None
                selected.append((sequence, step_id))
                budget -= size
        return selected[-1][0] if selected else None

    async def _read_session_event_page_rows(self, cursor, session_id, start, end, limit, *, context_only):
        visible = f"AND {self._context_event_fields()[0]} " if context_only else ""
        await cursor.execute(
            f"SELECT event FROM {self._table('run_events')} WHERE session_id = %s "
            "AND session_sequence > %s AND session_sequence <= %s "
            f"{visible}ORDER BY session_sequence LIMIT %s",
            (session_id, start, end, limit),
        )
        rows = await cursor.fetchall()
        if context_only:
            return tuple(
                RuntimeEvent.model_validate_json(raw) if isinstance(raw, (str, bytes, bytearray))
                else RuntimeEvent.model_validate(raw)
                for (raw,) in rows
            )
        return tuple(RuntimeEvent.model_validate(_decode_json(raw)) for (raw,) in rows)

    async def _serial_context_pages(self, sid, start_revision, end_revision, through, page_size, *, after_sequence=0):
        """Prove the serial prefix and read its pages in one SQL snapshot."""
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                revision, serial = (
                    ("value->>'revision'", "value->>'serial'") if self.json_type == "JSONB" else
                    ("JSON_UNQUOTE(JSON_EXTRACT(value, '$.revision'))",
                     "JSON_UNQUOTE(JSON_EXTRACT(value, '$.serial'))")
                )
                await cursor.execute(
                    f"SELECT s.revision, s.last_sequence, {revision}, {serial} "
                    f"FROM {self._table('sessions')} s JOIN {self._table('derived_state')} d "
                    "ON s.session_id = d.session_id WHERE s.session_id = %s "
                    f"AND d.namespace = %s AND d.{self.key_column} IN (%s, %s) "
                    f"AND {revision} = CAST(s.revision AS {'TEXT' if self.json_type == 'JSONB' else 'CHAR'}) LIMIT 1",
                    (sid, archive_history_index.NAMESPACE, archive_history_index.RECENT_KEY, archive_history_index.KEY),
                )
                head = await cursor.fetchone()
                if (not head or not start_revision <= int(head[0]) <= end_revision
                        or int(head[1]) < through or str(head[0]) != head[2] or head[3] != "true"):
                    yield None
                    return
                after = after_sequence
                while after < through:
                    events = await self._read_session_event_page_rows(
                        cursor, sid, after, through, page_size, context_only=True,
                    )
                    if not events:
                        break
                    after = events[-1].session_sequence
                    yield events

    async def _query_context_event_pages(
        self, session_id, through_sequence, page_size, *, after_sequence=0,
    ):
        if through_sequence < 0 or after_sequence < 0 or page_size < 1:
            raise ValueError("invalid context history range")
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                after = after_sequence
                while after < through_sequence:
                    events = await self._read_session_event_page_rows(
                        cursor, session_id, after, through_sequence, page_size, context_only=True,
                    )
                    if not events:
                        break
                    last = events[-1].session_sequence
                    if last is None or not after < last <= through_sequence:
                        raise ValueError("context event page did not advance within its Session range")
                    yield events
                    after = last

    async def _read_session_owner(self, cursor, session_id):
        if self.json_type == "JSONB":
            owner = "COALESCE(m.mutation #> '{upserts,sessions,0,owner}', s.compact_state #> '{sessions,0,owner}')"
        else:
            owner = "COALESCE(JSON_EXTRACT(m.mutation, '$.upserts.sessions[0].owner'), JSON_EXTRACT(s.compact_state, '$.sessions[0].owner'))"
        await cursor.execute(
            f"SELECT {owner} FROM {self._table('sessions')} s "
            f"LEFT JOIN {self._table('session_mutations')} m ON m.session_id = s.session_id AND m.revision = s.revision "
            "WHERE s.session_id = %s",
            (session_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            raise self._not_found("session.not_found", session_id)
        raw = _decode_json(row[0])
        return ActorRef.model_validate(raw) if raw is not None else None

    async def _query_authorize_session_actor(self, session_id, context):
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                owner = await self._read_session_owner(cursor, session_id)
        if owner is None:
            # Owner-less legacy Sessions derive ownership from durable admissions.
            return False
        self._authorize_session_owner(owner, context)
        return True

    async def _archived_start_receipt(self, sid, key, actor):
        """Read the original request digest and Run handle in the same SQL snapshot."""
        principal = _principal_lookup_key(actor.principal_type.value, actor.principal_id)
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT run_id, request_digest FROM {self._table('start_idempotency')} "
                    "WHERE tenant_id = %s AND principal_id = %s AND idempotency_key = %s AND session_id = %s",
                    (str(actor.tenant_id or ""), principal, key, sid),
                )
                receipt = await cursor.fetchone()
                if receipt is None:
                    return None
                row = await self._read_run_row(cursor, sid, receipt[0])
                return receipt[1], self._handle(row)

    async def _query_find_start_run(self, session_id, idempotency_key, context):
        actor = context.actor
        principal = _principal_lookup_key(actor.principal_type.value, actor.principal_id)
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT principal_id,run_id FROM {self._table('start_idempotency')} "
                    "WHERE tenant_id = %s AND principal_id IN (%s, %s) AND idempotency_key = %s AND session_id = %s",
                    (str(actor.tenant_id or ""), principal, actor.principal_id, idempotency_key, session_id),
                )
                rows = await cursor.fetchall()
                if not rows:
                    return True, None
                for key, run_id in rows:
                    if key == principal:
                        owner = await self._read_session_owner(cursor, session_id)
                        if owner is not None:
                            run = await self._read_run_row(cursor, session_id, run_id, include_command=True)
                            if run.start_command is None:
                                return True, None
                            self._authorize_session_owner(owner, context)
                            return True, (self._run_snapshot(run), run.start_command)
        return False, None
