"""Parameterized SQL reads and projections shared by durable backends."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any
from .aggregate import (
    _DEFER_TERMINAL_EVENT_COUNT,
    _LARGE_AGGREGATE_EVENT_COUNT,
    _json,
    _decode_json,
    _principal_lookup_key,
    SessionStoreCorruptionError,
    SessionJournalReplay,
)
from .cache import cached_session_operation
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.contracts.events import RuntimeEvent
from sagents.v2.contracts.run_state import TERMINAL_RUN_STATES
from sagents.v2.runtime.session.journal import expand_command_event_references

from .commit import SqlSessionCommit
from .run_reads import SqlRunReads
import sagents.v2.runtime.session.plugins._shared.archive_history_index as archive_history_index


class SqlSessionPersistence(SqlSessionCommit, SqlRunReads):
    _decode_derived_value = staticmethod(_decode_json)

    async def list_background_delivery_sessions(self):
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT session_id FROM {self._table('locations')} WHERE kind = %s ORDER BY session_id",
                    ("background_delivery",),
                )
                return tuple(row[0] for row in await cursor.fetchall())

    async def mark_background_delivery_settled(self, session_id):
        async with self._writer_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"DELETE FROM {self._table('locations')} WHERE kind = %s AND identity = %s",
                    ("background_delivery", session_id),
                )
            await connection.commit()

    @cached_session_operation
    async def list_dispatchable_runs(self):
        for session_id in await self.list_background_delivery_sessions():
            await self._ensure_session_loaded(session_id, missing_ok=True)
        return await super().list_dispatchable_runs()

    @asynccontextmanager
    async def _indexed_reader(self, identity_key, identity):
        await self._ensure_ready()
        yield self if self._pool is not None else None

    def _pending_attachment_batches(self, session_id, *, max_bytes):
        batch = []
        size = 0
        for artifact_id, payload in self._pending_attachments(session_id):
            # Include identifier and parameter overhead in the batch budget.
            cost = len(payload) + 1024
            if batch and (len(batch) == 128 or size + cost > max_bytes):
                yield batch
                batch = []
                size = 0
            batch.append((artifact_id, payload))
            size += cost
        if batch:
            yield batch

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
        async with self._reader_connection() as connection:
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

    async def _iter_attachment_bytes(self, session_id, artifacts):
        batch = []
        size = 0
        for artifact_id, size_bytes in artifacts:
            if batch and (len(batch) == 128 or size + size_bytes > 4 << 20):
                async for item in self._yield_attachment_batch(session_id, batch):
                    yield item
                batch = []
                size = 0
            batch.append(artifact_id)
            size += size_bytes
        if batch:
            async for item in self._yield_attachment_batch(session_id, batch):
                yield item

    async def _yield_attachment_batch(self, session_id, ids):
        payloads = {key: self._attachment_payloads[(session_id, key)]
                    for key in ids if (session_id, key) in self._attachment_payloads}
        missing = [key for key in ids if key not in payloads]
        if missing:
            loaded = await self._read_attachment_batch(session_id, missing)
            payloads.update((key, loaded[key]) for key in missing if key in loaded)
        for key in ids:
            if key in payloads:
                yield key, payloads[key]
            else:
                # Keep the point read's missing-row error and database collation.
                yield key, await self._read_attachment_bytes(session_id, key)

    async def _read_attachment_batch(self, session_id, ids):
        marks = ", ".join(["%s"] * len(ids))
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT artifact_id, payload FROM {self._table('attachments')} "
                    f"WHERE session_id = %s AND artifact_id IN ({marks})",
                    (session_id, *ids),
                )
                return {artifact_id: bytes(payload) for artifact_id, payload in await cursor.fetchall()}

    async def _iter_backup_attachments(self, artifacts):
        batch = []
        size = 0
        for owner, artifact_id, size_bytes in artifacts:
            if batch and (len(batch) == 128 or size + size_bytes > 4 << 20):
                async for item in self._yield_backup_batch(batch):
                    yield item
                batch = []
                size = 0
            batch.append((owner, artifact_id))
            size += size_bytes
        if batch:
            async for item in self._yield_backup_batch(batch):
                yield item

    async def _yield_backup_batch(self, keys):
        payloads = {key: self._attachment_payloads[key] for key in keys if key in self._attachment_payloads}
        missing = [key for key in keys if key not in payloads]
        if missing:
            loaded = await self._read_backup_attachment_batch(missing)
            payloads.update((key, loaded[key]) for key in missing if key in loaded)
        for owner, artifact_id in keys:
            payload = payloads.get((owner, artifact_id))
            if payload is None:
                payload = await self._read_attachment_bytes(owner, artifact_id)
            yield owner, artifact_id, payload

    async def _read_backup_attachment_batch(self, keys):
        marks = ", ".join(["(%s, %s)"] * len(keys))
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT session_id, artifact_id, payload FROM {self._table('attachments')} "
                    f"WHERE (session_id, artifact_id) IN ({marks})",
                    tuple(value for key in keys for value in key),
                )
                return {(owner, key): bytes(payload) for owner, key, payload in await cursor.fetchall()}

    async def _validate_backup_destinations(self, ordered):
        # Use bounded read-lock groups for preflight. Each later write still
        # takes its own Session lock and verifies the current destination.
        for offset in range(0, len(ordered), 32):
            batch = ordered[offset:offset + 32]
            async with AsyncExitStack() as locks:
                for sid in sorted(entry[0] for entry in batch):
                    await locks.enter_async_context(self._session_read(sid))
                await self._check_backup_group_locked(batch, stop_at_missing=False)

    async def _check_backup_group_locked(self, batch, *, stop_at_missing):
        existing = {}
        conflict = None
        for sid, state, probe, payloads in batch:
            try:
                present = await self._check_backup_identity(sid, state, probe)
            except SageV2Error as exc:
                if exc.info.code != "session.backup_conflict":
                    raise
                conflict = exc
                break
            if present:
                existing[sid] = payloads
            elif stop_at_missing:
                break
        artifacts = (
            (sid, key, len(payload)) for sid, payloads in existing.items()
            for key, payload in payloads.items()
        )
        async for sid, key, current in self._iter_backup_attachments(artifacts):
            self._check_backup_attachment(current, existing[sid][key])
        # Report the first conflicting Session in backup order, including
        # attachment errors before a later Session's identity conflict.
        if conflict is not None:
            raise conflict
        return len(existing)

    async def _restore_backup_entries(self, ordered):
        index = 0
        while index < len(ordered):
            # Only group a contiguous run of apparent no-ops. A missing
            # Session must commit before we inspect any later destination.
            end = index
            while end < min(index + 32, len(ordered)) and ordered[end][0] in self._sessions:
                end += 1
            if end == index:
                await self._restore_backup_entry(*ordered[index])
                index += 1
                continue

            batch = ordered[index:end]
            async with AsyncExitStack() as locks:
                for sid in sorted(entry[0] for entry in batch):
                    await locks.enter_async_context(self._session_read(sid))
                # This is a fresh read. Both the check and the decision to
                # skip each restored Session are made with its lock held.
                index += await self._check_backup_group_locked(batch, stop_at_missing=True)
            if index < end:
                # A Session disappeared before we acquired its lock. Recheck
                # it through the normal single-Session write transaction.
                await self._restore_backup_entry(*ordered[index])
                index += 1

    async def _load_backup_destinations(self, ordered):
        await self._ensure_sessions_loaded(sid for sid, _, _, _ in ordered)
        from types import SimpleNamespace
        from sagents.v2.contracts.principals import RequestContext
        for sid, _, probe, _ in ordered:
            context = RequestContext(actor=probe._sessions[sid].owner)
            for scope in probe._start_idempotency:
                existing = await self._read_start_lookup(SimpleNamespace(idempotency_key=scope[3]), context)
                if existing is not None:
                    await self._ensure_session_loaded(existing)
        run_ids = [run_id for _, _, probe, _ in ordered for run_id in probe._runs]
        owners = await self._backup_run_owners([run_id for run_id in run_ids if run_id not in self._runs])
        await self._ensure_sessions_loaded(owners)
        # A failed PostgreSQL write can leave an already-loaded owner stale.
        # Refresh it under its Session lock before testing backup identities.
        stale = getattr(self, "_stale_session_ids", ())
        for owner in owners | {self._runs[rid].session_id for rid in run_ids if rid in self._runs}:
            if owner in stale:
                async with self._session_read(owner):
                    pass

    async def _backup_run_owners(self, ids):
        owners = set()
        if not ids:
            return owners
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                for offset in range(0, len(ids), 128):
                    batch = ids[offset:offset + 128]
                    marks = ", ".join(["%s"] * len(batch))
                    await cursor.execute(
                        f"SELECT DISTINCT session_id FROM {self._table('locations')} "
                        f"WHERE kind = 'run_id' AND identity IN ({marks})",
                        tuple(batch),
                    )
                    owners.update(owner for owner, in await cursor.fetchall())
        return owners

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
            await self._materialize_session_history_locked(session_id, run_id=run_id)

    def _history_event_reader(self):
        return self

    async def _materialize_session_history_locked(self, session_id: str, *, run_id: str | None = None) -> None:
        deferred = self._deferred_run_events.get(session_id)
        if not deferred:
            return
        selected = deferred if run_id is None else deferred.intersection((run_id,))
        remaining = deferred - selected
        if not selected:
            return
        payload: dict[str, Any] = {
            "runs": [
                {"run_id": run_id, "last_run_sequence": self._runs[run_id].last_run_sequence}
                for run_id in selected
            ],
            "run_events": {},
        }
        reader = self._history_event_reader()
        targeted_receipts = None
        async with reader._reader_connection() as connection:
            await reader._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                byte_count = await reader._load_session_event_pages(
                    cursor, session_id, payload, validate_events=True, measure_bytes=True,
                )
                if run_id is not None and session_id in self._deferred_command_receipts:
                    targeted_receipts = await reader._read_run_command_receipts(
                        cursor, session_id, run_id,
                    )
        stored = payload["run_events"]
        history = list(self._session_events[session_id])
        for run_id in selected:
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
        last_sequence = self._sessions[session_id].last_sequence
        sequences = (event.session_sequence for event in history)
        previous = 0
        for sequence in sequences:
            if sequence is None or not previous < sequence <= last_sequence:
                raise self._event_sequence_corrupt("session", session_id)
            previous = sequence
        partial = session_id in getattr(self, "_archived_serial_prefix", ())
        if not remaining and not partial and len(history) != last_sequence:
            raise self._event_sequence_corrupt("session", session_id)
        if session_id in self._deferred_command_receipts:
            if targeted_receipts is None:
                archived = await reader._fetch_session_for_install(session_id)
                if archived is None or not selected.issubset({row["run_id"] for row in archived["runs"]}):
                    raise self._event_sequence_corrupt("session", session_id)
                targeted_receipts = archived["command_results"]
            receipts = {}
            for row in targeted_receipts:
                key = (row["run_id"], row["idempotency_key"])
                if row["run_id"] in selected and key not in self._command_results:
                    receipts[key] = (self._decode_command_receipt(row["result"]), row["request_digest"])
            self._command_results.update({key: value for key, (value, _) in receipts.items()})
            self._command_digests.update({key: digest for key, (_, digest) in receipts.items()})
            if not remaining:
                self._deferred_command_receipts.remove(session_id)
        self._run_events.update(stored)
        self._session_events[session_id] = history
        if remaining or partial:
            self._deferred_run_events[session_id] = remaining
        else:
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
                row = None
                if getattr(self, "_resources_available", False):
                    row = await self._resource_load_row(
                        cursor, session_id, execution_view
                    )
                if row is None and execution_view:
                    # A matching head can be read without touching the large
                    # compact JSON column. A suffix must start exactly where
                    # this projection ends, even during mixed-version rollout.
                    await cursor.execute(
                        f"SELECT d.value, s.revision, s.last_sequence, 1 FROM {self._table('sessions')} s "
                        f"JOIN {self._table('derived_state')} d ON d.session_id = s.session_id "
                        f"AND d.namespace = %s AND d.{self.key_column} = %s "
                        "WHERE s.session_id = %s",
                        (archive_history_index.EXECUTION_NAMESPACE, archive_history_index.EXECUTION_KEY, session_id),
                    )
                    row = await cursor.fetchone()
                    if row is not None:
                        projection = _decode_json(row[0])
                        head, = projection["sessions"]
                        if head["revision"] != int(row[1]):
                            await cursor.execute(
                                f"SELECT 1 FROM {self._table('session_mutations')} "
                                "WHERE session_id = %s AND revision = %s",
                                (session_id, head["revision"] + 1),
                            )
                            if head["revision"] > int(row[1]) or await cursor.fetchone() is None:
                                row = None
                if row is None and execution_view:
                    legacy = getattr(self, "_legacy_execution_row", None)
                    if legacy is not None:
                        row = await legacy(cursor, session_id)
                if row is None:
                    await cursor.execute(
                        f"SELECT compact_state, revision, last_sequence, 0 FROM {self._table('sessions')} WHERE session_id = %s",
                        (session_id,),
                    )
                    row = await cursor.fetchone()
                if row is None:
                    return None
                return await self._load_session_row(
                    cursor, session_id, row, validate_events=validate_events,
                    defer_terminal_events=defer_terminal_events,
                    resident_runs=resident_runs, execution_view=execution_view,
                )

    async def _replay_sql_journal(self, cursor, session_id, compact, through_revision):
        replay = await asyncio.to_thread(SessionJournalReplay, compact)
        async for rows in self._journal_pages(cursor, session_id, replay, through_revision):
            await asyncio.to_thread(replay.apply_rows, rows)
            del rows
        return replay

    async def _journal_pages(self, cursor, session_id, replay, through_revision):
        while replay.revision < through_revision:
            page_end = min(replay.revision + 32, through_revision)
            await cursor.execute(
                f"SELECT revision, mutation FROM {self._table('session_mutations')} "
                "WHERE session_id = %s AND revision > %s AND revision <= %s ORDER BY revision",
                (session_id, replay.revision, page_end),
            )
            rows = await cursor.fetchall()
            if not rows:
                break  # finish() reports a missing journal suffix.
            yield rows
            del rows

    async def _load_session_row(
        self, cursor, session_id, row, *, validate_events=False,
        defer_terminal_events=False, resident_runs=None, execution_view=False,
    ):
        revision, event_count = int(row[1]), int(row[2])
        replay = await self._replay_sql_journal(cursor, session_id, row[0], revision)
        payload = await asyncio.to_thread(replay.finish, revision, event_count)
        if execution_view and row[3]:
            payload["_archived_serial_prefix"] = revision
        payload["_mutation_count"] = replay.count
        payload["run_events"] = {}
        del replay
        if payload["sessions"][0]["session_id"] != session_id:
            raise SessionStoreCorruptionError(
                RuntimeErrorInfo(
                    code="session_store.aggregate_corrupt",
                    category=ErrorCategory.CORRUPT_STATE,
                    message="SQL Session snapshot identity disagrees with its row",
                    safe_to_resume=False,
                )
            )
        paged = bool(payload.get("_archived_serial_prefix")) or event_count >= _LARGE_AGGREGATE_EVENT_COUNT or (
            defer_terminal_events and event_count >= _DEFER_TERMINAL_EVENT_COUNT
        )
        if paged:
            if defer_terminal_events and payload["sessions"][0].get("owner") is not None:
                retained = resident_runs or set()
                deferred = [
                    run["run_id"] for run in payload["runs"]
                    if run["state"] in TERMINAL_RUN_STATES and run["run_id"] not in retained
                ]
                if deferred:
                    payload["_deferred_run_events"] = deferred
                    if execution_view:
                        # A derived compact snapshot omits older receipts, but
                        # replay can add more after that snapshot. All receipts
                        # for these SQL-archived Run IDs can be loaded on demand.
                        deferred_ids = frozenset(deferred)
                        payload["command_results"] = [
                            receipt for receipt in payload["command_results"]
                            if receipt["run_id"] not in deferred_ids
                        ]
                        payload["_deferred_command_receipts"] = True
            await self._load_session_event_pages(
                cursor, session_id, payload, validate_events=validate_events,
            )
        else:
            await cursor.execute(
                f"SELECT run_id, run_sequence, event FROM {self._table('run_events')} "
                "WHERE session_id = %s",
                (session_id,),
            )
            rows = await cursor.fetchall()
            payload["run_events"] = await asyncio.to_thread(self._decode_event_rows, rows)
        return payload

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
        """Read canonical aggregates within a shared SQL snapshot."""
        ids = tuple(dict.fromkeys(session_ids))
        if not ids:
            return {}
        result = {}
        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                for sid in ids:
                    await cursor.execute(
                        f"SELECT compact_state, revision, last_sequence FROM {self._table('sessions')} "
                        "WHERE session_id = %s",
                        (sid,),
                    )
                    row = await cursor.fetchone()
                    if row is not None:
                        result[sid] = await self._load_session_row(cursor, sid, row)
        return result
