"""Revision-fenced reads sharing the caller's repeatable-read snapshot."""

import time

from sagents.v2.contracts.principals import ActorRef
from sagents.v2.runtime.observability.logs import get_logger
from .._shared.aggregate import _decode_json
from .resource_codec import FORMAT
from .resources import ResourceStore


class ResourceReads(ResourceStore):
    async def _read_resource_row(
        self, cursor, sid, collection, identity_key, identity, *, omit_run_payload=False
    ):
        if await self._use_resources(cursor, sid):
            row = await self._resource_get(cursor, sid, collection, (identity,))
            if row is None or row[identity_key] != identity:
                raise self._not_found(f"{identity_key}.not_found", identity)
            if collection == "runs" and not omit_run_payload:
                row.update(
                    await self._resource_get(cursor, sid, "commands", (identity,))
                )
            return row
        started = time.monotonic()
        try:
            return await super()._read_resource_row(
                cursor,
                sid,
                collection,
                identity_key,
                identity,
                omit_run_payload=omit_run_payload,
            )
        finally:
            elapsed = time.monotonic() - started
            if elapsed >= 1:
                get_logger(__name__).warning(
                    "session.mysql.legacy_resource_scan",
                    "Slow legacy Session resource lookup",
                    session_id=sid,
                    attributes={
                        "collection": collection,
                        "duration_ms": round(elapsed * 1000, 2),
                    },
                )

    async def _read_run_command_receipts(self, cursor, sid, run_id):
        if await self._use_resources(cursor, sid):
            return tuple(
                [
                    row
                    async for _, _, row, _ in self._resource_rows(
                        cursor, sid, kinds=("command_results",), run_id=run_id
                    )
                ]
            )
        return await super()._read_run_command_receipts(cursor, sid, run_id)

    async def _read_context_canonical_run_ids(
        self, cursor, session_id, through_sequence
    ):
        if await self._use_resources(cursor, session_id):
            await cursor.execute(
                f"SELECT r.run_id FROM {self._table('session_resources')} r "
                "WHERE r.session_id=%s AND r.kind='runs' AND r.part=0 AND "
                "(r.summary->>'$.concurrency_mode'<>'snapshot_isolated' OR EXISTS ("
                f"SELECT 1 FROM {self._table('run_events')} e WHERE e.session_id=r.session_id "
                "AND e.run_id=r.run_id AND e.session_sequence<=%s AND e.event->>'$.type'='session.commit.published'))",
                (session_id, through_sequence),
            )
            return {rid for (rid,) in await cursor.fetchall()}
        return await super()._read_context_canonical_run_ids(
            cursor, session_id, through_sequence
        )

    async def _archive_history_is_serial(self, cursor, session_id):
        if await self._use_resources(cursor, session_id):
            await cursor.execute(
                f"SELECT 1 FROM {self._table('session_resources')} WHERE session_id=%s "
                "AND kind='runs' AND flag='full' LIMIT 1",
                (session_id,),
            )
            return await cursor.fetchone() is None
        return await super()._archive_history_is_serial(cursor, session_id)

    async def _resource_load_row(self, cursor, sid, execution):
        if not await self._use_resources(cursor, sid):
            return None
        compact, sparse = await self._resource_snapshot(
            cursor, sid, execution=execution
        )
        await cursor.execute(
            f"SELECT revision,last_sequence FROM {self._table('sessions')} WHERE session_id=%s",
            (sid,),
        )
        rev, last = await cursor.fetchone()
        return compact, rev, last, int(sparse)

    async def _load_session_row(self, cursor, session_id, row, **kwargs):
        if (
            isinstance(row[0], str)
            and FORMAT in row[0]
            and _decode_json(row[0]).get("resource_format") == FORMAT
        ):
            row = await self._resource_load_row(
                cursor, session_id, kwargs.get("execution_view", False)
            )
            if row is None:
                raise ValueError("Session resource manifest unavailable")
        return await super()._load_session_row(cursor, session_id, row, **kwargs)

    async def _indexed_owner(self, cursor, sid):
        if await self._use_resources(cursor, sid):
            head = await self._resource_get(cursor, sid, "sessions", (sid,))
            if head["session_id"] != sid:
                raise ValueError("Invalid resource owner identity")
            return True, ActorRef.model_validate(head["owner"]) if head.get(
                "owner"
            ) else None
        await cursor.execute(
            f"SELECT JSON_EXTRACT(d.value,'$.sessions[0].owner') FROM {self._table('sessions')} s "
            f"JOIN {self._table('derived_state')} d ON d.session_id=s.session_id "
            "WHERE s.session_id=%s AND d.namespace='sage.session.execution-head.v2' AND d.`key`='head' "
            "AND CAST(d.value->>'$.sessions[0].revision' AS UNSIGNED)=s.revision "
            "AND CAST(d.value->>'$.sessions[0].session_id' AS BINARY)=CAST(s.session_id AS BINARY)",
            (sid,),
        )
        row = await cursor.fetchone()
        if not row or row[0] is None:
            return False, None
        owner = _decode_json(row[0])
        return True, ActorRef.model_validate(owner) if owner is not None else None

    async def _query_resource_runs(self, sid):
        from sagents.v2.runtime.session.journal import RunRowSnapshot

        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                if not await self._use_resources(cursor, sid):
                    return None
                rows = []
                async for _, keys, value, _ in self._resource_rows(
                    cursor, sid, kinds=("runs",)
                ):
                    run = RunRowSnapshot.model_validate(value)
                    if run.session_id != sid or (run.run_id,) != keys:
                        raise ValueError("Run resource identity mismatch")
                    rows.append(self._run_snapshot(run))
                return tuple(sorted(rows, key=lambda run: (run.created_at, run.run_id)))
