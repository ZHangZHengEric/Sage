"""Parameterized SQL reads and projections shared by durable backends."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any
from .aggregate import (
    _DEFER_TERMINAL_EVENT_COUNT,
    _LARGE_AGGREGATE_EVENT_COUNT,
    _json,
    _decode_json,
    _principal_lookup_key,
    SessionStoreCorruptionError,
)
from .cache import cached_session_operation
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo
from sagents.v2.contracts.events import RuntimeEvent
from sagents.v2.contracts.run_state import TERMINAL_RUN_STATES
from sagents.v2.runtime.session.journal import expand_command_event_references

from .commit import SqlSessionCommit
from .run_reads import SqlRunReads
from . import archive_history_index


class SqlSessionPersistence(SqlSessionCommit, SqlRunReads):
    _decode_derived_value = staticmethod(_decode_json)

    @asynccontextmanager
    async def _indexed_reader(self, identity_key, identity):
        await self._ensure_ready()
        yield self if self._pool is not None else None

    async def _canonical_report_metadata(self, cursor, batch):
        sessions = tuple(dict.fromkeys(sid for sid, _ in batch))
        ids = tuple(rid for _, rid in batch)
        marks = ','.join(['%s'] * len(sessions))
        run_marks = ','.join(['%s'] * len(ids))
        await cursor.execute(
            self._metadata_cte(self._table, marks) +
            f"SELECT session_id,run_id,created_at,state,agent_id FROM metadata WHERE run_id IN ({run_marks})",
            (*(sessions * 4), *ids),
        )
        return await cursor.fetchall()

    _report_metadata_rows = _canonical_report_metadata

    async def report_business_events(
        self, *, start, end, agent_id="", max_runs=10000, max_events=100000, exclude_sessions=(),
    ):
        from .reporting import replay_sql

        return await replay_sql(
            self, start=start, end=end, agent_id=agent_id, max_runs=max_runs, max_events=max_events,
            exclude_sessions=exclude_sessions,
        )

    async def _read_attachment_bytes(self, session_id, artifact_id):
        if (session_id, artifact_id) in self._attachment_payloads:
            return self._attachment_payloads[(session_id, artifact_id)]
        await self._ensure_ready()
        async with self._writer_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT payload FROM {self._table('attachments')} WHERE session_id = %s AND artifact_id = %s",
                    (session_id, artifact_id),
                )
                row = await cursor.fetchone()
        if row is None:
            raise self._attachment_error(
                "artifact.not_found", "Session attachment bytes were not found."
            )
        return bytes(row[0])

    @cached_session_operation
    async def get_derived_state(
        self, session_id: str, namespace: str, key: str
    ) -> Any | None:
        await self._ensure_session_loaded(session_id)
        await super().get_session(session_id)
        assert self._pool is not None
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"""
                    SELECT value FROM {self._table("derived_state")}
                    WHERE session_id = %s AND namespace = %s AND {self.key_column} = %s
                    """,
                    (session_id, namespace, key),
                )
                row = await cursor.fetchone()
        if row is None:
            return None
        return self._decode_derived_value(row[0])

    @cached_session_operation
    async def put_derived_state(
        self, session_id: str, namespace: str, key: str, value: Any
    ) -> None:
        await self._ensure_session_loaded(session_id)
        # SQL is authoritative for derived state. Keeping the coordinator's
        # unused copy would bypass the Session cache byte budget.
        await super().get_session(session_id)
        await self._ensure_ready()
        async with self._writer_connection() as connection:
            try:
                async with connection.cursor() as cursor:
                    await cursor.execute(
                        self._derived_upsert_sql(),
                        (session_id, namespace, key, _json(value)),
                    )
                await connection.commit()
            except Exception:
                try:
                    await connection.rollback()
                except Exception as rollback_error:
                    self._storage_logger.exception(
                        f"session.{self.backend}.rollback_failed",
                        "SQL session rollback failed",
                        rollback_error,
                    )
                raise

    @cached_session_operation
    async def delete_derived_state(
        self, session_id: str, namespace: str, key: str
    ) -> None:
        await self._ensure_session_loaded(session_id)
        await super().get_session(session_id)
        await self._ensure_ready()
        async with self._writer_connection() as connection:
            try:
                async with connection.cursor() as cursor:
                    await cursor.execute(
                        f"""
                        DELETE FROM {self._table("derived_state")}
                        WHERE session_id = %s AND namespace = %s AND {self.key_column} = %s
                        """,
                        (session_id, namespace, key),
                    )
                await connection.commit()
            except Exception:
                try:
                    await connection.rollback()
                except Exception as rollback_error:
                    self._storage_logger.exception(
                        f"session.{self.backend}.rollback_failed",
                        "SQL session rollback failed",
                        rollback_error,
                    )
                raise

    async def forget_session(self, session_id: str) -> None:
        await super().forget_session(session_id)
        await self._ensure_ready()
        async with self._writer_connection() as connection:
            try:
                async with connection.cursor() as cursor:
                    await cursor.execute(
                        f"DELETE FROM {self._table('derived_state')} WHERE session_id = %s",
                        (session_id,),
                    )
                await connection.commit()
            except Exception:
                try:
                    await connection.rollback()
                except Exception as rollback_error:
                    self._storage_logger.exception(
                        f"session.{self.backend}.rollback_failed",
                        "SQL session rollback failed",
                        rollback_error,
                    )
                raise

    async def _locate_session(self, identity_key: str, identity: str) -> str | None:
        if identity_key == "run_id" and identity in self._runs:
            return self._runs[identity].session_id
        assert self._pool is not None
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"""
                    SELECT session_id FROM {self._table("locations")}
                    WHERE kind = %s AND identity = %s
                    """,
                    (identity_key, identity),
                )
                row = await cursor.fetchone()
        return None if row is None else row[0]

    async def _read_start_lookup(self, command, context) -> str | None:
        assert self._pool is not None
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"""
                    SELECT session_id FROM {self._table("start_idempotency")}
                    WHERE tenant_id = %s AND principal_id IN (%s, %s)
                      AND idempotency_key = %s
                    """,
                    (
                        str(context.actor.tenant_id or ""),
                        _principal_lookup_key(
                            context.actor.principal_type.value,
                            context.actor.principal_id,
                        ),
                        context.actor.principal_id,
                        command.idempotency_key,
                    ),
                )
                row = await cursor.fetchone()
        return None if row is None else row[0]

    async def export_session_state(self, session_id: str) -> dict[str, Any]:
        """Read one durable aggregate, including replayed mutations and Run events.

        Trusted host export tooling must authorize the Session before calling.
        This intentionally excludes unrelated Sessions and derived caches.
        """
        await self._ensure_ready()
        payload = await self._fetch_session(session_id)
        if payload is None:
            raise self._not_found("session.not_found", session_id)
        payload.pop("_mutation_count", None)
        return expand_command_event_references(payload)

    async def _fetch_session_for_install(self, session_id: str) -> dict[str, Any] | None:
        return await self._fetch_session(
            session_id, validate_events=True, defer_terminal_events=True,
        )

    async def _prepare_session_access(self, session_id: str) -> None:
        if session_id in self._stale_session_ids:
            fetch = (
                self._refresh_deferred_session
                if session_id in self._deferred_run_events else self._fetch_complete_session
            )
            await self._reload_session_from_storage_locked(session_id, fetch=fetch)
            self._stale_session_ids.discard(session_id)

    async def _refresh_deferred_session(self, session_id: str) -> dict[str, Any] | None:
        # A read already selected the local path before taking the Session
        # lock. Keep its previously materialized Run ledgers available.
        resident_runs = self._persisted_session_runs[session_id] - self._deferred_run_events[session_id]
        return await self._fetch_session(
            session_id, validate_events=True, defer_terminal_events=True, resident_runs=resident_runs,
        )

    async def _ensure_session_history_loaded(self, session_id: str) -> None:
        if session_id not in self._deferred_run_events:
            return
        async with self._session_read(session_id):
            await self._materialize_session_history_locked(session_id)

    async def _prepare_run_event_access_locked(self, session_id: str, run_id: str) -> None:
        if run_id in self._deferred_run_events.get(session_id, ()):
            await self._materialize_session_history_locked(session_id)

    def _history_event_reader(self):
        return self

    async def _materialize_session_history_locked(self, session_id: str) -> None:
        deferred = self._deferred_run_events.get(session_id)
        if not deferred:
            return
        payload: dict[str, Any] = {
            "runs": [
                {"run_id": run_id, "last_run_sequence": self._runs[run_id].last_run_sequence}
                for run_id in deferred
            ],
            "run_events": {},
        }
        reader = self._history_event_reader()
        async with reader._reader_connection() as connection:
            await reader._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                byte_count = await reader._load_session_event_pages(
                    cursor, session_id, payload, validate_events=True, measure_bytes=True,
                )
        stored = payload["run_events"]
        history = list(self._session_events[session_id])
        for run_id in deferred:
            events = stored.setdefault(run_id, [])
            if (
                len(events) != self._runs[run_id].last_run_sequence
                or any(
                    (event.run_id, event.session_id, event.run_sequence) != (run_id, session_id, sequence)
                    for sequence, event in enumerate(events, 1)
                )
            ):
                raise self._event_sequence_corrupt("run", run_id)
            history.extend(event for event in events if event.session_sequence is not None)
        history.sort(key=lambda event: event.session_sequence or 0)
        if (
            len(history) != self._sessions[session_id].last_sequence
            or any(event.session_sequence != sequence for sequence, event in enumerate(history, 1))
        ):
            raise self._event_sequence_corrupt("session", session_id)
        if session_id in self._deferred_command_receipts:
            archived = await reader._fetch_session_for_install(session_id)
            if archived is None or not deferred.issubset({row["run_id"] for row in archived["runs"]}):
                raise self._event_sequence_corrupt("session", session_id)
            receipts = {}
            for row in archived["command_results"]:
                key = (row["run_id"], row["idempotency_key"])
                if row["run_id"] in deferred and key not in self._command_results:
                    receipts[key] = (self._decode_command_receipt(row["result"]), row["request_digest"])
            self._command_results.update({key: value for key, (value, _) in receipts.items()})
            self._command_digests.update({key: digest for key, (_, digest) in receipts.items()})
            self._deferred_command_receipts.remove(session_id)
        self._run_events.update(stored)
        self._session_events[session_id] = history
        self._deferred_run_events.pop(session_id)
        self._session_cache.touch(session_id, charge=4 * byte_count)

    @staticmethod
    def _event_sequence_corrupt(resource, identity):
        return SessionStoreCorruptionError(RuntimeErrorInfo(
            code="session_store.corrupt_sequence",
            category=ErrorCategory.CORRUPT_STATE,
            message=f"{resource} {identity!r} event sequence is corrupt",
        ))

    async def _fetch_complete_session(self, session_id: str) -> dict[str, Any] | None:
        return await self._fetch_session(session_id, validate_events=True)

    async def _dump_session_backup_state_locked(self, session_id):
        if session_id in self._deferred_run_events:
            return await self.export_session_state(session_id)
        return await super()._dump_session_backup_state_locked(session_id)

    async def _fetch_session(
        self, session_id: str, *, validate_events: bool = False, defer_terminal_events: bool = False,
        resident_runs: set[str] | None = None, execution_view: bool = False,
    ) -> dict[str, Any] | None:
        assert self._pool is not None
        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                if execution_view:
                    await cursor.execute(
                        f"SELECT COALESCE(view_head.value, src.compact_state), src.revision, src.last_sequence, "
                        f"view_head.value IS NOT NULL FROM {self._table('sessions')} src "
                        f"LEFT JOIN {self._table('derived_state')} view_head ON view_head.session_id = src.session_id "
                        f"AND view_head.namespace = %s AND view_head.{self.key_column} = %s "
                        f"AND {self._compact_revision_expression('view_head.value')} = {self._compact_revision_expression()} "
                        "WHERE src.session_id = %s",
                        (archive_history_index.EXECUTION_NAMESPACE, archive_history_index.EXECUTION_KEY, session_id),
                    )
                else:
                    await cursor.execute(
                        f"SELECT compact_state, revision, last_sequence FROM {self._table('sessions')} WHERE session_id = %s",
                        (session_id,),
                    )
                row = await cursor.fetchone()
                if row is None:
                    return None
                await cursor.execute(
                    f"""
                    SELECT revision, mutation FROM {self._table("session_mutations")}
                    WHERE session_id = %s ORDER BY revision
                    """,
                    (session_id,),
                )
                mutation_rows = await cursor.fetchall()
                event_count = int(row[2])
                if (event_count >= _LARGE_AGGREGATE_EVENT_COUNT
                        or defer_terminal_events and event_count >= _DEFER_TERMINAL_EVENT_COUNT):
                    payload = await asyncio.to_thread(
                        self._decode_session_rows, row, mutation_rows, (),
                    )
                    del mutation_rows
                    if defer_terminal_events and payload["sessions"][0].get("owner") is not None:
                        terminal = {state.value for state in TERMINAL_RUN_STATES}
                        retained = resident_runs or set()
                        deferred = [
                            run["run_id"] for run in payload["runs"]
                            if run["state"] in terminal and run["run_id"] not in retained
                        ]
                        if deferred:
                            payload["_deferred_run_events"] = deferred
                            if execution_view and row[3]:
                                payload["_deferred_command_receipts"] = True
                    # The default drivers buffer a full SQL result. Read each
                    # Run by its indexed sequence to avoid a second, unbounded
                    # buffer of raw history beside the reconstructed state.
                    await self._load_session_event_pages(
                        cursor, session_id, payload, validate_events=validate_events,
                    )
                    return payload
                await cursor.execute(
                    f"""
                    SELECT run_id, run_sequence, event FROM {self._table("run_events")}
                    WHERE session_id = %s
                    """,
                    (session_id,),
                )
                event_rows = await cursor.fetchall()
        return await asyncio.to_thread(
            self._decode_session_rows, row, mutation_rows, event_rows
        )

    async def _load_session_event_pages(
        self, cursor, session_id, payload, *, validate_events, measure_bytes=False,
    ):
        page_size = 256
        ledger = payload["run_events"]
        byte_count = 0
        event_column = "event"
        if validate_events:
            # Skip the driver's intermediate JSON dictionaries entirely.
            event_column = "event::text" if self.json_type == "JSONB" else "CAST(event AS CHAR)"
        decode = RuntimeEvent.model_validate_json if validate_events else _decode_json
        deferred = set(payload.get("_deferred_run_events", ()))
        for run in payload["runs"]:
            run_id = run["run_id"]
            if run_id in deferred:
                continue
            sequence = 0
            through = int(run["last_run_sequence"])
            while sequence < through:
                page_end = min(sequence + page_size, through)
                await cursor.execute(
                    f"SELECT run_sequence, {event_column} FROM {self._table('run_events')} "
                    "WHERE run_id = %s AND session_id = %s AND run_sequence > %s AND run_sequence <= %s "
                    "ORDER BY run_sequence LIMIT %s",
                    (run_id, session_id, sequence, page_end, page_size),
                )
                rows = await cursor.fetchall()
                if not rows:
                    break
                if measure_bytes:
                    byte_count += sum(len(raw.encode("utf-8")) for _, raw in rows)
                ledger.setdefault(run_id, []).extend(decode(raw) for _, raw in rows)
                sequence = int(rows[-1][0])
        return byte_count

    async def _fetch_sessions(self, session_ids) -> dict[str, dict[str, Any]]:
        """Read canonical aggregates with three SELECTs per 128 Session IDs."""
        ids = tuple(dict.fromkeys(session_ids))
        result = {}
        if not ids:
            return result
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await self._begin_snapshot(connection)
                for start in range(0, len(ids), 128):
                    batch = ids[start : start + 128]
                    marks = ",".join(["%s"] * len(batch))
                    await cursor.execute(
                        f"SELECT session_id, compact_state, revision, last_sequence "
                        f"FROM {self._table('sessions')} WHERE session_id IN ({marks})",
                        batch,
                    )
                    bases = await cursor.fetchall()
                    await cursor.execute(
                        f"SELECT session_id, revision, mutation FROM {self._table('session_mutations')} "
                        f"WHERE session_id IN ({marks}) ORDER BY session_id, revision",
                        batch,
                    )
                    mutations = await cursor.fetchall()
                    await cursor.execute(
                        f"SELECT session_id, run_id, run_sequence, event FROM {self._table('run_events')} "
                        f"WHERE session_id IN ({marks})",
                        batch,
                    )
                    events = await cursor.fetchall()

                    def decode():
                        mutation_rows, event_rows = {}, {}
                        for sid, revision, mutation in mutations:
                            mutation_rows.setdefault(sid, []).append(
                                (revision, mutation)
                            )
                        for sid, rid, sequence, event in events:
                            event_rows.setdefault(sid, []).append((rid, sequence, event))
                        decoded = {}
                        for sid, *row in bases:
                            payload = self._decode_session_rows(
                                row, mutation_rows.get(sid, ()), event_rows.get(sid, ())
                            )
                            if payload["sessions"][0]["session_id"] != sid:
                                raise SessionStoreCorruptionError(
                                    RuntimeErrorInfo(
                                        code="session_store.aggregate_corrupt",
                                        category=ErrorCategory.CORRUPT_STATE,
                                        message="SQL Session snapshot identity disagrees with its row",
                                        safe_to_resume=False,
                                    )
                                )
                            decoded[sid] = payload
                        return decoded

                    result.update(await asyncio.to_thread(decode))
        return result
