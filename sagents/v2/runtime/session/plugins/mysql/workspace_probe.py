"""Read current Run states without expanding every historical JSON document."""
import json

from sagents.v2.contracts.run_state import RunState, TERMINAL_RUN_STATES
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error

NAMESPACE = 'sage.workspace.lifecycle.v1'
_STATE_VALUES = frozenset(state.value for state in RunState)


async def write_projection(cursor, table, sid, revision, states):
    value = json.dumps({'revision': revision, 'states': states}, separators=(',', ':'))
    # A concurrent revision/deletion makes this read repair a no-op. Normal
    # writers call it inside the transaction that publishes that revision.
    await cursor.execute(f"""
        INSERT INTO {table('derived_state')} (session_id, namespace, `key`, value)
        SELECT session_id, %s, 'runs', CAST(%s AS JSON)
        FROM {table('sessions')} WHERE session_id = %s AND revision = %s
        ON DUPLICATE KEY UPDATE value = VALUES(value)
    """, (NAMESPACE, value, sid, revision))


def _rows(encoded):
    return (json.loads(encoded) if isinstance(encoded, (str, bytes)) else encoded) or ()


async def has_nonterminal_sessions(store, session_ids, *, include_descendants):
    return bool(await _matching_sessions(store, session_ids, include_descendants, suspended_only=False))


async def suspended_sessions(store, session_ids):
    return await _matching_sessions(store, session_ids, False, suspended_only=True)


async def _matching_sessions(store, session_ids, include_descendants, *, suspended_only):
    ids = tuple(dict.fromkeys(session_ids))
    selected = set()
    if not ids:
        return selected
    repairs = []
    # locations and journal writes commit together. Keep the roster, reverse
    # journal pages and compact fallback in one snapshot, including compaction.
    async with store._reader_connection() as connection:
        await store._begin_snapshot(connection)
        async with connection.cursor() as cursor:
            for offset in range(0, len(ids), 128):
                batch = ids[offset:offset + 128]
                marks = ','.join(['%s'] * len(batch))
                descendants = f"""
                    UNION DISTINCT
                    SELECT child.session_id FROM {store._table('sessions')} child
                    JOIN tree parent ON child.parent_session_id = parent.session_id
                """ if include_descendants else ""
                await cursor.execute(f"""
                    WITH RECURSIVE tree AS (
                        SELECT session_id FROM {store._table('sessions')}
                        WHERE session_id IN ({marks})
                        {descendants}
                    ) SELECT s.session_id, s.revision, d.value
                    FROM tree JOIN {store._table('sessions')} s ON s.session_id = tree.session_id
                    LEFT JOIN {store._table('derived_state')} d ON d.session_id = s.session_id
                      AND d.namespace = '{NAMESPACE}' AND d.`key` = 'runs'
                """, batch)
                heads = {
                    sid: (revision, json.loads(encoded) if isinstance(encoded, (str, bytes)) else encoded)
                    for sid, revision, encoded in await cursor.fetchall()
                }
                # Joining the projection to each Run transfers the full state
                # map N times. Fetch each roster once in the same snapshot.
                pending_by_session = {}
                sessions = tuple(heads)
                for first in range(0, len(sessions), 128):
                    session_ids = sessions[first:first + 128]
                    placeholders = ",".join(["%s"] * len(session_ids))
                    await cursor.execute(
                        f"SELECT session_id, identity FROM {store._table('locations')} "
                        f"WHERE kind = 'run_id' AND session_id IN ({placeholders})", session_ids,
                    )
                    for sid, run_id in await cursor.fetchall():
                        pending_by_session.setdefault(sid, set()).add(run_id)
                for sid, pending in pending_by_session.items():
                    revision, projection = heads[sid]
                    if (isinstance(projection, dict) and projection.get('revision') == revision
                            and isinstance(projection.get('states'), dict)
                            and projection['states'].keys() == pending
                            and all(isinstance(value, str) and value in _STATE_VALUES
                                    for value in projection['states'].values())):
                        states = projection['states'].values()
                        if suspended_only:
                            if 'suspended' in states:
                                selected.add(sid)
                        elif any(state not in TERMINAL_RUN_STATES for state in states):
                            return {sid}
                        continue
                    if await store._use_resources(cursor, sid):
                        await cursor.execute(
                            f"SELECT run_id,summary->>'$.state' FROM {store._table('session_resources')} "
                            "WHERE session_id=%s AND kind='runs' AND part=0",
                            (sid,),
                        )
                        states = dict(await cursor.fetchall())
                        if states.keys() != pending or any(
                            s not in _STATE_VALUES for s in states.values()
                        ):
                            raise ValueError("Invalid workspace resource roster")
                        if suspended_only:
                            if "suspended" in states.values():
                                selected.add(sid)
                        elif any(s not in TERMINAL_RUN_STATES for s in states.values()):
                            return {sid}
                        continue
                    resolved = {}
                    before = None
                    page_size = 1
                    while pending:
                        bound = '' if before is None else ' AND revision < %s'
                        parameters = (sid,) if before is None else (sid, before)
                        await cursor.execute(f"""
                            SELECT revision,
                                JSON_EXTRACT(mutation, '$.patches.runs'),
                                JSON_EXTRACT(mutation, '$.upserts.runs')
                            FROM {store._table('session_mutations')}
                            WHERE session_id = %s {bound}
                            ORDER BY revision DESC LIMIT {page_size}
                        """, parameters)
                        rows = await cursor.fetchall()
                        if not rows:
                            break
                        for revision, patches, upserts in rows:
                            # Patches supersede upserts at the same revision;
                            # patches without state cannot resolve a Run.
                            for encoded in (patches, upserts):
                                for change in _rows(encoded):
                                    run_id, state = change.get('run_id'), change.get('state')
                                    if run_id in pending and state is not None:
                                        if not suspended_only and state not in TERMINAL_RUN_STATES:
                                            return {sid}
                                        resolved[run_id] = state
                                        pending.remove(run_id)
                            if not pending:
                                break
                        before = rows[-1][0]
                        if len(rows) < page_size:
                            break
                        page_size = min(page_size * 4, 32)
                    if pending:
                        await cursor.execute(f"""
                            SELECT JSON_ARRAYAGG(JSON_OBJECT('run_id', r.run_id, 'state', r.state))
                            FROM {store._table('sessions')} s, JSON_TABLE(s.compact_state,
                                '$.runs[*]' COLUMNS (run_id VARCHAR(128) PATH '$.run_id',
                                                    state VARCHAR(32) PATH '$.state')) r
                            WHERE s.session_id = %s
                        """, (sid,))
                        row = await cursor.fetchone()
                        for run in _rows(row[0] if row else None):
                            if run['run_id'] in pending:
                                if not suspended_only and run.get('state') not in TERMINAL_RUN_STATES:
                                    return {sid}
                                resolved[run['run_id']] = run['state']
                                pending.remove(run['run_id'])
                        if pending:
                            # Never authorize deletion from incomplete state.
                            raise SageV2Error(RuntimeErrorInfo(
                                code='session_store.workspace_state_missing',
                                category=ErrorCategory.RESOURCE_LOST,
                                message='Workspace Run state is missing',
                                safe_to_resume=False,
                            ))
                    if suspended_only and 'suspended' in resolved.values():
                        selected.add(sid)
                    repairs.append((sid, heads[sid][0], resolved))
    if repairs:
        async with store._writer_connection() as connection:
            try:
                async with connection.cursor() as cursor:
                    for sid, revision, states in repairs:
                        await write_projection(cursor, store._table, sid, revision, states)
                await connection.commit()
            except BaseException:
                await connection.rollback()
                raise
    return selected
