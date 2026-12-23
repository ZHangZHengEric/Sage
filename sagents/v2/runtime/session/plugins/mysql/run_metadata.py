"""Small Run metadata projected from existing compact/journal JSON."""

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from sagents.v2.runtime.session.plugins.mysql.state import _MysqlSessionState

def _admissions_cte(table, marks):
    fields = """run_id VARCHAR(128) PATH '$.run_id', created_at VARCHAR(64) PATH '$.created_at',
       state VARCHAR(32) PATH '$.state', agent_id VARCHAR(191) PATH '$.start_command.agent_id',
       grant_agent_id VARCHAR(191) PATH '$.start_command.config.metadata.\"server_v2.execution\".agent_id',
       composition_agent_id VARCHAR(191) PATH '$.start_command.config.metadata.\"server_v2.composition\".agent.id',
       invocation_mode VARCHAR(64) PATH '$.start_command.invocation_mode',
       task_name JSON PATH '$.start_command.config.metadata.task_name',
       parent_run_id VARCHAR(128) PATH '$.start_command.parent_run_id'"""
    extra = ""
    if getattr(getattr(table, "__self__", None), "_resources_available", False):
        extra = f"""UNION ALL
          SELECT a.session_id, r.*, a.revision
          FROM selected_sessions a JOIN {table("session_resources")} h
            ON h.session_id=a.session_id AND h.kind='manifest' AND h.flag='primary' AND h.ordinal=a.revision
          JOIN {table("session_resources")} x ON x.session_id=a.session_id AND x.kind='runs' AND x.part=0
          JOIN JSON_TABLE(x.summary, '$' COLUMNS ({fields})) r ON TRUE"""
    return f"""WITH selected_sessions AS (
      SELECT session_id,revision FROM {table("sessions")} WHERE session_id IN ({marks})
    ), sources AS (
      SELECT s.session_id, r.*, CAST(JSON_UNQUOTE(JSON_EXTRACT(s.compact_state,'$.sessions[0].revision')) AS UNSIGNED) revision
      FROM {table("sessions")} s, JSON_TABLE(s.compact_state, '$.runs[*]' COLUMNS ({fields})) r
      WHERE s.session_id IN (SELECT session_id FROM selected_sessions)
      {extra}
      UNION ALL
      SELECT m.session_id, r.*, m.revision FROM {table("session_mutations")} m,
        JSON_TABLE(m.mutation, '$.upserts.runs[*]' COLUMNS ({fields})) r WHERE m.session_id IN ({marks})
    ), admissions AS (
      SELECT *, ROW_NUMBER() OVER (PARTITION BY session_id,run_id ORDER BY revision DESC) admission_position FROM sources
    ) """


def mysql_metadata_cte(table, marks):
    return _admissions_cte(table, marks) + f""", state_sources AS (
      SELECT session_id,run_id,state,revision FROM sources
      UNION ALL
      SELECT m.session_id,r.run_id,r.state,m.revision FROM {table('session_mutations')} m,
        JSON_TABLE(m.mutation, '$.patches.runs[*]' COLUMNS (
          run_id VARCHAR(128) PATH '$.run_id', state VARCHAR(32) PATH '$.state')) r
        WHERE m.session_id IN ({marks}) AND r.state IS NOT NULL
      UNION ALL
      SELECT m.session_id,r.run_id,'__deleted__',m.revision FROM {table('session_mutations')} m,
        JSON_TABLE(m.mutation, '$.deletes.runs[*]' COLUMNS (run_id VARCHAR(128) PATH '$[0]')) r
        WHERE m.session_id IN ({marks})
    ), latest_states AS (
      SELECT *, ROW_NUMBER() OVER (PARTITION BY session_id,run_id ORDER BY revision DESC) state_position FROM state_sources
    ), metadata AS (
      SELECT a.session_id,a.run_id,a.created_at,s.state,
             CASE WHEN a.parent_run_id IS NULL THEN COALESCE(NULLIF(a.grant_agent_id,''),NULLIF(a.composition_agent_id,''),a.agent_id) ELSE a.agent_id END agent_id,
             COALESCE(a.invocation_mode,'') invocation_mode,a.task_name,
             a.agent_id admitted_agent_id,head.created_at session_created_at,head.parent_session_id
      FROM admissions a JOIN latest_states s ON s.session_id=a.session_id AND s.run_id=a.run_id
      JOIN {table('sessions')} head ON head.session_id=a.session_id
      WHERE a.admission_position=1 AND s.state_position=1 AND s.state <> '__deleted__'
    ) """


def decode_metadata(row):
    import json
    from datetime import datetime, timezone
    from sagents.v2.runtime.session.run_metadata import RunMetadata
    from sagents.v2.contracts.run_state import RunState
    values = list(row)
    values[2] = datetime.fromisoformat(values[2])
    values[3] = RunState(values[3])
    values[6] = json.loads(values[6]) if values[6] is not None else ''
    values[8] = values[8].replace(tzinfo=timezone.utc) if values[8].tzinfo is None else values[8]
    return RunMetadata(*values)


class MysqlRunMetadataQueries:
    _metadata_cte = staticmethod(mysql_metadata_cte)

    async def _report_metadata_rows(self, cursor, batch):
        from .workspace_probe import NAMESPACE, _STATE_VALUES

        sessions = tuple(dict.fromkeys(sid for sid, _ in batch))
        ids = tuple(rid for _, rid in batch)
        marks = ','.join(['%s'] * len(sessions))
        run_marks = ','.join(['%s'] * len(ids))
        table = self._table
        # Admissions contain the original command. The smaller, revision-fenced
        # lifecycle projection already has the latest state after journal patches.
        await cursor.execute(_admissions_cte(table, marks) + f"""
            SELECT a.session_id,a.run_id,a.created_at,
              JSON_UNQUOTE(JSON_EXTRACT(d.value, CONCAT('$.states.', JSON_QUOTE(a.run_id)))),
              CASE WHEN a.parent_run_id IS NULL THEN
                COALESCE(NULLIF(a.grant_agent_id,''),NULLIF(a.composition_agent_id,''),a.agent_id)
                ELSE a.agent_id END
            FROM admissions a JOIN {table('sessions')} s ON s.session_id=a.session_id
            JOIN {table('derived_state')} d ON d.session_id=s.session_id
              AND d.namespace=%s AND d.`key`='runs'
              AND JSON_EXTRACT(d.value,'$.revision')=s.revision
            WHERE a.admission_position=1 AND a.run_id IN ({run_marks})
        """, (*sessions, *sessions, NAMESPACE, *ids))
        rows = [row for row in await cursor.fetchall() if row[3] in _STATE_VALUES]
        matched = {(row[0], row[1]) for row in rows}
        pending = [(sid, rid) for sid, rid in batch if (sid, rid) not in matched]
        if pending:
            # Old writers, missing projections and deleted Runs use canonical
            # journal history, within the very same repeatable-read snapshot.
            rows.extend(await self._canonical_report_metadata(cursor, pending))
        return rows

    async def _run_metadata_batch(self, session_ids):
        store = cast("_MysqlSessionState", self)
        import json
        ids = tuple(dict.fromkeys(session_ids))
        if not ids:
            return (), {}
        marks = ','.join(['%s'] * len(ids))
        async with store._reader_connection() as connection:
            await store._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                await cursor.execute(f"SELECT session_id,JSON_EXTRACT(compact_state,'$.sessions[0].owner') FROM {store._table('sessions')} WHERE session_id IN ({marks})", ids)
                owners = {row[0]: json.loads(row[1]) if row[1] is not None else None for row in await cursor.fetchall()}
                await cursor.execute(mysql_metadata_cte(store._table, marks) + 'SELECT * FROM metadata', ids * 4)
                rows = tuple(decode_metadata(row) for row in await cursor.fetchall())
            # Legacy owners are derived from existing rows/events in this same
            # snapshot, without hydrating one execution aggregate per Session.
            legacy = tuple(sid for sid,owner in owners.items() if owner is None)
            if legacy:
                views = await store._read_session_views_on_connection(connection,legacy,run_ids=())
                for sid,view in views.items():
                    owners[sid] = view.owner
        return rows, owners

    async def authorized_run_metadata_page(self, session_ids, context, *, after=None, limit=101, agent_id='', states=()):
        store = cast("_MysqlSessionState", self)
        import json
        from sagents.v2.contracts.errors import SageV2Error, ErrorCategory
        from sagents.v2.contracts.principals import ActorRef
        if not 1 <= limit <= 201 or len(session_ids) > 200:
            raise ValueError('invalid Run metadata page')
        ids = tuple(dict.fromkeys(session_ids))
        if not ids:
            return ()
        marks = ','.join(['%s'] * len(ids))
        async with store._reader_connection() as connection:
            await store._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                await cursor.execute(f"SELECT session_id,JSON_EXTRACT(compact_state,'$.sessions[0].owner') FROM {store._table('sessions')} WHERE session_id IN ({marks})", ids)
                allowed = set()
                legacy = []
                for sid, raw in await cursor.fetchall():
                    decoded = json.loads(raw) if raw is not None else None
                    if decoded is None:
                        legacy.append(sid)
                        continue
                    try:
                        store._authorize_session_owner(ActorRef.model_validate(decoded), context)
                    except SageV2Error as exc:
                        if exc.info.category != ErrorCategory.AUTHORIZATION:
                            raise
                    else:
                        allowed.add(sid)
                legacy_views = await store._read_session_views_on_connection(connection,tuple(legacy),run_ids=()) if legacy else {}
                for sid,view in legacy_views.items():
                    try:
                        store._authorize_session_owner(view.owner, context)
                    except SageV2Error as exc:
                        if exc.info.category != ErrorCategory.AUTHORIZATION:
                            raise
                    else:
                        allowed.add(sid)
                selected = tuple(sid for sid in ids if sid in allowed)
                if not selected:
                    return ()
                marks = ','.join(['%s'] * len(selected))
                params = list(selected) * 4
                filters = ['1=1']
                if agent_id:
                    filters.append('agent_id = %s')
                    params.append(agent_id)
                if states:
                    filters.append('state IN (' + ','.join(['%s'] * len(states)) + ')')
                    params.extend(str(getattr(state, 'value', state)) for state in states)
                if after is not None:
                    sid, at, run_id = after
                    remaining = selected[selected.index(sid):] if sid in selected else tuple(item for item in selected if ids.index(item) > ids.index(sid))
                    if not remaining:
                        return ()
                    filters.append('session_id IN (' + ','.join(['%s'] * len(remaining)) + ')')
                    params.extend(remaining)
                    filters.append('(session_id <> %s OR created_at > %s OR (created_at = %s AND run_id > %s))')
                    params.extend((sid, at, at, run_id))
                ordering = 'CASE session_id ' + ' '.join('WHEN %s THEN ' + str(i) for i in range(len(selected))) + ' END'
                params.extend(selected)
                params.append(limit)
                await cursor.execute(mysql_metadata_cte(store._table, marks) + 'SELECT * FROM metadata WHERE ' + ' AND '.join(filters) + ' ORDER BY ' + ordering + ',created_at,run_id LIMIT %s', params)
                return tuple(decode_metadata(row) for row in await cursor.fetchall())
