"""Bounded Run metadata and authorization directly over PostgreSQL JSONB."""

from datetime import datetime
from sagents.v2.runtime.session.run_metadata import RunMetadata
from sagents.v2.contracts.run_state import RunState


def postgres_run_changes_cte(table, marks, *, recovery=False):
    # Read the compact revision once per Session, before expanding its Run array.
    # Within a revision aggregate replay applies upserts, patches, then deletes.
    revision_path = "compact_state #> '{sessions,0,revision}'"
    revision = "(compact_state #>> '{sessions,0,revision}')::bigint"
    if recovery:
        # One malformed snapshot must not prevent startup discovery for other
        # Sessions. The full hydration still validates every chosen aggregate.
        revision = (
            f"CASE WHEN jsonb_typeof({revision_path})='number' "
            f"THEN ({revision_path} #>> '{{}}')::numeric END"
        )

    def array(expression):
        if recovery:
            expression = f"CASE WHEN jsonb_typeof({expression})='array' THEN {expression} END"
        return f"jsonb_array_elements({expression})"

    return f"""WITH snapshot_rows AS MATERIALIZED (
      SELECT session_id, created_at, parent_session_id, compact_state->'runs' runs,
        {revision} revision
      FROM {table("sessions")} WHERE session_id IN ({marks})
    ), mutation_rows AS MATERIALIZED (
      SELECT session_id, revision, mutation FROM {table("session_mutations")}
      WHERE session_id IN ({marks})
    ), run_changes AS (
      SELECT s.session_id, r.payload->>'run_id' run_id, s.revision, 1 phase,
        r.payload->>'state' state, r.payload
      FROM snapshot_rows s CROSS JOIN LATERAL {array("s.runs")} r(payload)
      {"WHERE s.revision IS NOT NULL" if recovery else ""}
      UNION ALL
      SELECT m.session_id, r.payload->>'run_id', m.revision, 1, r.payload->>'state', r.payload
      FROM mutation_rows m
      CROSS JOIN LATERAL {array("m.mutation #> '{upserts,runs}'")} r(payload)
      UNION ALL
      SELECT m.session_id, r.payload->>'run_id', m.revision, 2, r.payload->>'state', NULL::jsonb
      FROM mutation_rows m
      CROSS JOIN LATERAL {array("m.mutation #> '{patches,runs}'")} r(payload)
      WHERE r.payload->>'state' IS NOT NULL
      UNION ALL
      SELECT m.session_id, r.payload->>0, m.revision, 3, '__deleted__', NULL::jsonb
      FROM mutation_rows m
      CROSS JOIN LATERAL {array("m.mutation #> '{deletes,runs}'")} r(payload)
    )"""


def postgres_metadata_cte(table, marks):
    return postgres_run_changes_cte(table, marks) + """,
    latest_runs AS (
      SELECT session_id, run_id,
        (array_agg(state ORDER BY revision DESC, phase DESC))[1] state,
        (array_agg(payload ORDER BY revision DESC) FILTER (WHERE phase = 1))[1] payload
      FROM run_changes GROUP BY session_id, run_id
    ), metadata AS (
      SELECT a.session_id,a.run_id,a.payload->>'created_at' created_at,a.state,
        CASE WHEN a.payload #>> '{start_command,parent_run_id}' IS NULL THEN
          COALESCE(NULLIF(a.payload #>> '{start_command,config,metadata,server_v2.execution,agent_id}',''),
                   NULLIF(a.payload #>> '{start_command,config,metadata,server_v2.composition,agent,id}',''),
                   a.payload #>> '{start_command,agent_id}')
          ELSE a.payload #>> '{start_command,agent_id}' END agent_id,
        COALESCE(a.payload #>> '{start_command,invocation_mode}','') invocation_mode,
        a.payload #> '{start_command,config,metadata,task_name}' task_name,
        a.payload #>> '{start_command,agent_id}' admitted_agent_id,
        head.created_at session_created_at,head.parent_session_id
      FROM latest_runs a JOIN snapshot_rows head ON head.session_id=a.session_id
      WHERE a.payload IS NOT NULL AND a.state <> '__deleted__'
    ) """


def decode_metadata(row):
    values = list(row)
    values[2] = datetime.fromisoformat(values[2])
    values[3] = RunState(values[3])
    values[6] = values[6] if values[6] is not None else ""
    return RunMetadata(*values)


class PostgresRunMetadataQueries:
    _metadata_cte = staticmethod(postgres_metadata_cte)

    async def _report_metadata_rows(self, cursor, batch):
        sessions = tuple(dict.fromkeys(sid for sid, _ in batch))
        ids = tuple(rid for _, rid in batch)
        marks = ",".join(["%s"] * len(sessions))
        run_marks = ",".join(["%s"] * len(ids))
        await cursor.execute(
            postgres_metadata_cte(self._table, marks) +
            f"SELECT session_id,run_id,created_at,state,agent_id FROM metadata WHERE run_id IN ({run_marks})",
            (*(sessions * 2), *ids),
        )
        return await cursor.fetchall()

    async def _run_metadata_batch(self, session_ids):
        store = self
        ids = tuple(dict.fromkeys(session_ids))
        if not ids:
            return (), {}
        marks = ",".join(["%s"] * len(ids))
        async with store._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await store._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT session_id,compact_state #> '{{sessions,0,owner}}' FROM {store._table('sessions')} WHERE session_id IN ({marks})",
                    ids,
                )
                owners = {row[0]: row[1] for row in await cursor.fetchall()}
                await cursor.execute(
                    postgres_metadata_cte(store._table, marks)
                    + "SELECT * FROM metadata",
                    ids * 2,
                )
                rows = tuple(decode_metadata(row) for row in await cursor.fetchall())
            # Legacy owners are derived from existing rows/events in this same
            # snapshot, without hydrating one execution aggregate per Session.
            legacy = tuple(sid for sid, owner in owners.items() if owner is None)
            if legacy:
                views = await store._read_session_views_on_connection(
                    connection, legacy, run_ids=()
                )
                for sid, view in views.items():
                    owners[sid] = view.owner
        return rows, owners

    async def authorized_run_metadata_page(
        self, session_ids, context, *, after=None, limit=101, agent_id="", states=()
    ):
        store = self
        from sagents.v2.contracts.errors import SageV2Error, ErrorCategory
        from sagents.v2.contracts.principals import ActorRef

        if not 1 <= limit <= 201 or len(session_ids) > 200:
            raise ValueError("invalid Run metadata page")
        ids = tuple(dict.fromkeys(session_ids))
        if not ids:
            return ()
        marks = ",".join(["%s"] * len(ids))
        async with store._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await store._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT session_id,compact_state #> '{{sessions,0,owner}}' FROM {store._table('sessions')} WHERE session_id IN ({marks})",
                    ids,
                )
                allowed = set()
                legacy = []
                for sid, raw in await cursor.fetchall():
                    decoded = raw
                    if decoded is None:
                        legacy.append(sid)
                        continue
                    try:
                        store._authorize_session_owner(
                            ActorRef.model_validate(decoded), context
                        )
                    except SageV2Error as exc:
                        if exc.info.category != ErrorCategory.AUTHORIZATION:
                            raise
                    else:
                        allowed.add(sid)
                legacy_views = (
                    await store._read_session_views_on_connection(
                        connection, tuple(legacy), run_ids=()
                    )
                    if legacy
                    else {}
                )
                for sid, view in legacy_views.items():
                    try:
                        store._authorize_session_owner(view.owner, context)
                    except SageV2Error as exc:
                        if exc.info.category != ErrorCategory.AUTHORIZATION:
                            raise
                    else:
                        allowed.add(sid)
                if after is not None and allowed:
                    ids = ids[ids.index(after[0]):]
                selected = [sid for sid in ids if sid in allowed]
                if not selected:
                    return ()
                params = [selected]
                filters = []
                if agent_id:
                    filters.append("agent_id = %s")
                    params.append(agent_id)
                if states:
                    filters.append("state IN (" + ",".join(["%s"] * len(states)) + ")")
                    params.extend(str(getattr(state, "value", state)) for state in states)
                if after is not None:
                    sid, at, run_id = after
                    filters.append("(session_id <> %s OR (created_at, run_id) > (%s, %s))")
                    params.extend((sid, at, run_id))
                where = "WHERE " + " AND ".join(filters) if filters else ""
                # The Session order is primary. Incremental sort can stop the
                # lateral scans once preceding Sessions have filled the page.
                await cursor.execute(
                    f"""
                    SELECT page.*
                    FROM unnest(%s::varchar[]) WITH ORDINALITY AS requested(session_id, position)
                    CROSS JOIN LATERAL (
                        {postgres_metadata_cte(store._table, "requested.session_id")}
                        SELECT * FROM metadata {where}
                        ORDER BY created_at, run_id LIMIT %s
                    ) page
                    ORDER BY requested.position, page.created_at, page.run_id LIMIT %s
                    """,
                    (*params, limit, limit),
                )
                return tuple(decode_metadata(row) for row in await cursor.fetchall())
