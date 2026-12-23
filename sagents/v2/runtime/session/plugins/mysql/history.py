"""Bounded authorized read projections over the existing MySQL event journal."""
from __future__ import annotations

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from sagents.v2.runtime.session.plugins.mysql.state import _MysqlSessionState


import json
from contextlib import asynccontextmanager

from sagents.v2.contracts.commands import StartRun
from sagents.v2.contracts.events import RuntimeEvent
from sagents.v2.contracts.principals import ActorRef
from sagents.v2.runtime.session.contracts import SessionEventPage


def _decode(value):
    return json.loads(value) if isinstance(value, (str, bytes, bytearray)) else value


class MysqlHistoryQueries:
    # Redis's MySQL journal is an asynchronous archive, so Redis must use its
    # authoritative coordinator view instead of reading a stale archive page.
    durable_history_pages = True

    @asynccontextmanager
    async def _history_query(self, session_id, context):
        store = cast("_MysqlSessionState", self)
        async with store._reader_connection() as connection:
            await store._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                if await store._use_resources(cursor, session_id):
                    head = await store._resource_get(
                        cursor, session_id, "sessions", (session_id,)
                    )
                    owner = head.get("owner")
                    if owner is not None or "session.admin" in context.actor.scopes:
                        store._authorize_session_owner(
                            ActorRef.model_validate(owner) if owner else None, context
                        )
                        yield cursor, head["last_sequence"]
                    else:
                        yield None, head["last_sequence"]
                    return
                await cursor.execute(
                    f"SELECT JSON_EXTRACT(compact_state, '$.sessions[0].owner'), last_sequence "
                    f"FROM {store._table('sessions')} WHERE session_id = %s", (session_id,),
                )
                row = await cursor.fetchone()
                if row is None:
                    raise store._not_found("session.not_found", session_id)
                owner = _decode(row[0])
                # Only legacy owner-less snapshots need the existing full
                # derivation path. New snapshots never install execution state.
                if owner is not None or "session.admin" in context.actor.scopes:
                    store._authorize_session_owner(ActorRef.model_validate(owner) if owner else None, context)
                    yield cursor, int(row[1])
                else:
                    yield None, int(row[1])

    async def read_authorized_session_page(self, session_id, context, *, after_sequence, limit):
        store = cast("_MysqlSessionState", self)
        if store.durable_history_pages:
            async with store._history_query(session_id, context) as (cursor, total):
                if cursor is not None:
                    start = max(0, total - limit) if after_sequence is None else after_sequence
                    await cursor.execute(
                        f"SELECT event FROM {store._table('run_events')} WHERE session_id = %s "
                        "AND session_sequence > %s AND session_sequence <= %s "
                        "ORDER BY session_sequence LIMIT %s", (session_id, start, total, limit),
                    )
                    rows = await cursor.fetchall()
                    events = tuple(RuntimeEvent.model_validate(_decode(row[0])) for row in rows)
                    return SessionEventPage(events, total, start)
        await store.authorize_session_actor(session_id, context)
        session = await store.get_session(session_id)
        start = max(0, session.last_sequence - limit) if after_sequence is None else after_sequence
        events = await store.read_session_events(session_id, after_sequence=start, limit=limit)
        return SessionEventPage(tuple(events), session.last_sequence, start)

    async def latest_authorized_session_command(self, session_id, context):
        store = cast("_MysqlSessionState", self)
        if store.durable_history_pages:
            async with store._history_query(session_id, context) as (cursor, _):
                if cursor is not None:
                    if await store._use_resources(cursor, session_id):
                        await cursor.execute(
                            f"SELECT run_id FROM {store._table('session_resources')} "
                            "WHERE session_id=%s AND kind='runs' AND part=0 "
                            "ORDER BY CAST(summary->>'$.accepted_session_revision' AS UNSIGNED) DESC,"
                            "summary->>'$.created_at' DESC,run_id DESC LIMIT 1",
                            (session_id,),
                        )
                        last = await cursor.fetchone()
                        if not last:
                            return None
                        command = await store._resource_get(
                            cursor, session_id, "commands", (last[0],)
                        )
                        return (
                            StartRun.model_validate(command["start_command"])
                            if command.get("start_command")
                            else None
                        )
                    # New Runs are journal upserts. Existing Run patches never
                    # change their admitted command. Only one command crosses
                    # the transport, regardless of the Session's history size.
                    await cursor.execute(f"""
                        SELECT mutation_revision, pos FROM (
                          SELECT NULL AS mutation_revision, r.pos,
                                 r.accepted_revision, r.created_at, r.run_id
                          FROM {store._table('sessions')} s, JSON_TABLE(s.compact_state, '$.runs[*]'
                            COLUMNS (pos FOR ORDINALITY,
                                     accepted_revision BIGINT PATH '$.accepted_session_revision',
                                     created_at VARCHAR(64) PATH '$.created_at',
                                     run_id VARCHAR(128) PATH '$.run_id')) r
                          WHERE s.session_id = %s
                          UNION ALL
                          SELECT m.revision, r.pos,
                                 r.accepted_revision, r.created_at, r.run_id
                          FROM {store._table('session_mutations')} m, JSON_TABLE(m.mutation, '$.upserts.runs[*]'
                            COLUMNS (pos FOR ORDINALITY,
                                     accepted_revision BIGINT PATH '$.accepted_session_revision',
                                     created_at VARCHAR(64) PATH '$.created_at',
                                     run_id VARCHAR(128) PATH '$.run_id')) r
                          WHERE m.session_id = %s
                        ) commands ORDER BY accepted_revision DESC, created_at DESC, run_id DESC LIMIT 1
                    """, (session_id, session_id))
                    location = await cursor.fetchone()
                    if location is None:
                        return None
                    revision, pos = location
                    # Both reads share the authorized repeatable-read snapshot,
                    # so compaction cannot invalidate this array position.
                    if revision is None:
                        await cursor.execute(
                            f"SELECT JSON_EXTRACT(compact_state, %s) FROM {store._table('sessions')} "
                            "WHERE session_id = %s",
                            (f"$.runs[{pos - 1}].start_command", session_id),
                        )
                    else:
                        await cursor.execute(
                            f"SELECT JSON_EXTRACT(mutation, %s) FROM {store._table('session_mutations')} "
                            "WHERE session_id = %s AND revision = %s",
                            (f"$.upserts.runs[{pos - 1}].start_command", session_id, revision),
                        )
                    row = await cursor.fetchone()
                    return StartRun.model_validate(_decode(row[0])) if row and row[0] is not None else None
        await store.authorize_session_actor(session_id, context)
        return await super().latest_authorized_session_command(session_id, context)
