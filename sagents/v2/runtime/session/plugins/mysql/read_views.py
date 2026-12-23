"""Batch small Session read views from the existing compact state and journal."""

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from sagents.v2.runtime.session.plugins.mysql.state import _MysqlSessionState

import asyncio
import json

from .._shared.read_views import replay_view_rows as replay_view_rows

from sagents.v2.runtime.session.read_views import (
    validate_view_ids, views_from_payload, legacy_owner_sessions,
)


def _json(value):
    return json.loads(value) if isinstance(value,(str,bytes)) else value


def _projection(source, path=''):
    entries = ','.join(f"'{name}',COALESCE(JSON_EXTRACT({source},'$.{path}{name}'),JSON_ARRAY())"
                       for name in ('sessions','runs','suspensions','interactions'))
    return f'JSON_OBJECT({entries})'





class MysqlSessionReadQueries:
    async def read_session_views(self, session_ids, **options):
        store = cast("_MysqlSessionState", self)
        ids = validate_view_ids(session_ids,options.get('run_ids'))
        if not ids:
            return {}
        async with store._reader_connection() as connection:
            await store._begin_snapshot(connection)
            return await store._read_session_views_on_connection(connection,ids,**options)

    async def _read_session_views_on_connection(self, connection, session_ids, **options):
        """Reuse the caller's read snapshot for legacy metadata authorization."""
        store = cast("_MysqlSessionState", self)
        ids = validate_view_ids(session_ids,options.get('run_ids'))
        if not ids:
            return {}
        marks = ','.join(['%s']*len(ids))
        async with connection.cursor() as cursor:
            await cursor.execute(f"SELECT session_id,{_projection('compact_state')},revision,last_sequence "
                f"FROM {store._table('sessions')} WHERE session_id IN ({marks})",ids)
            bases = list(await cursor.fetchall())
            if store._resources_available:
                for i, (sid, _, rev, last) in enumerate(bases):
                    if await store._resource_status(cursor, sid) == "primary":
                        state, _ = await store._resource_snapshot(
                            cursor, sid, view=options
                        )
                        bases[i] = (sid, state, rev, last)
            delta = 'JSON_OBJECT(' + ','.join(f"'{op}',{_projection('mutation',op+'.')}" for op in ('upserts','patches','deletes')) + ')'
            await cursor.execute(f"SELECT session_id,revision,{delta} FROM {store._table('session_mutations')} "
                f"WHERE session_id IN ({marks}) ORDER BY session_id,revision",ids)
            mutations = await cursor.fetchall()
            states = await asyncio.to_thread(replay_view_rows,bases,mutations,**options)
            legacy = legacy_owner_sessions(states)
            conditions, params = [], []
            if options.get('include_events') and states and (options.get('run_ids') is None or options['run_ids']):
                conditions.append(f"session_id IN ({marks})")
                params.extend(ids)
                run_ids = options.get('run_ids')
                if run_ids is not None:
                    conditions[-1] += ' AND run_id IN (' + ','.join(['%s']*len(run_ids)) + ')'
                    params.extend(run_ids)
            if legacy:
                conditions.append('session_id IN (' + ','.join(['%s']*len(legacy)) + ") AND JSON_UNQUOTE(JSON_EXTRACT(event,'$.type')) = 'run.accepted'")
                params.extend(legacy)
            events = ()
            if conditions:
                await cursor.execute(f"SELECT session_id,run_id,session_sequence,run_sequence,event FROM {store._table('run_events')} WHERE "
                    + ' OR '.join('('+clause+')' for clause in conditions), tuple(params))
                events = await cursor.fetchall()
        def decode():
            # Match MySQL's ascending NULL-first order for legacy rows.
            for sid, rid, _, _, raw in sorted(events, key=lambda row: (row[2] is not None, row[2], row[3])):
                if sid in states:
                    states[sid]['run_events'].setdefault(rid, []).append(_json(raw))
            result = {}
            for state in states.values():
                result.update(views_from_payload(state,**options))
            return result
        return await asyncio.to_thread(decode)
