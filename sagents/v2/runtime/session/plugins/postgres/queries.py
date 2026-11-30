"""Trusted topology and lifecycle probes, plus PostgreSQL read projections."""

from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.contracts.run_state import TERMINAL_RUN_STATES
from sagents.v2.runtime.session.child_heads import child_heads
from .metadata import (
    PostgresRunMetadataQueries, postgres_metadata_cte, postgres_run_changes_cte,
    decode_metadata,
)
from .read_views import PostgresSessionReadQueries, SUSPENDED_MUTATION, SUSPENDED_SNAPSHOT
from .history import PostgresHistoryQueries

DISPATCH_STALE = """(has_dispatchable_run IS NULL
    OR dispatch_projection_revision IS DISTINCT FROM revision)"""


class PostgresSessionQueries(
    PostgresRunMetadataQueries, PostgresSessionReadQueries, PostgresHistoryQueries
):
    async def _dispatchable_session_page(self, after):
        async with self._reader_connection() as connection:
            cursor = await connection.execute(
                f"""SELECT session_id
                FROM {self._table("sessions")}
                WHERE session_id > %s AND has_dispatchable_run IS TRUE
                ORDER BY session_id LIMIT 128""",
                (after,),
            )
            ids = [row[0] for row in await cursor.fetchall()]
        return (ids[-1] if ids else None), ids

    async def _repair_stale_dispatch_projections(self):
        # Check scalar head columns only. Keeping the revision out of the
        # candidate index predicate preserves HOT updates for unchanged flags.
        after = ""
        while True:
            async with self._reader_connection() as connection:
                cursor = await connection.execute(
                    f"""SELECT session_id FROM {self._table("sessions")}
                    WHERE session_id > %s AND {DISPATCH_STALE}
                    ORDER BY session_id LIMIT 128""",
                    (after,),
                )
                ids = [row[0] for row in await cursor.fetchall()]
            if not ids:
                return
            await self._repair_dispatch_projection(ids)
            after = ids[-1]

    async def _repair_dispatch_projection(self, session_ids):
        changes = postgres_run_changes_cte(
            self._table, "SELECT session_id FROM stale", recovery=True
        ).removeprefix("WITH ")
        async with self._writer_connection() as connection:
            await connection.execute(
                f"""
                WITH stale AS MATERIALIZED (
                    SELECT session_id, revision FROM {self._table("sessions")}
                    WHERE session_id = ANY(%s::varchar[])
                      AND {DISPATCH_STALE}
                ), {changes}, latest_runs AS (
                    SELECT session_id,
                        (array_agg(state ORDER BY revision DESC, phase DESC))[1] state,
                        (array_agg(payload ORDER BY revision DESC)
                            FILTER (WHERE phase = 1))[1] payload
                    FROM run_changes GROUP BY session_id, run_id
                ), dispatchable AS (
                    SELECT DISTINCT session_id FROM latest_runs
                    WHERE state = ANY(%s::text[])
                      AND payload->>'request_context' IS NOT NULL
                      AND payload->>'start_command' IS NOT NULL
                      AND payload #>> '{{start_command,parent_run_id}}' IS NULL
                ) UPDATE {self._table("sessions")} AS head SET
                    dispatch_projection_revision=stale.revision,
                    has_dispatchable_run=(dispatchable.session_id IS NOT NULL)
                FROM stale LEFT JOIN dispatchable USING (session_id)
                WHERE head.session_id=stale.session_id AND head.revision=stale.revision
                """,
                (session_ids, [state.value for state in self._dispatchable_run_states]),
            )
            await connection.commit()

    async def list_direct_child_session_ids(self, session_id):
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"SELECT session_id FROM {self._table('sessions')} WHERE parent_session_id = %s",
                    (session_id,),
                )
                return [row[0] for row in await cursor.fetchall()]

    async def list_workspace_descendant_ids(self, session_ids):
        ids = tuple(dict.fromkeys(session_ids))
        found = set()
        for offset in range(0, len(ids), 128):
            batch = ids[offset : offset + 128]
            marks = ",".join(["%s"] * len(batch))
            async with self._reader_connection() as connection:
                async with connection.cursor() as cursor:
                    await cursor.execute(
                        f"""WITH RECURSIVE tree AS (
                        SELECT session_id FROM {self._table("sessions")} WHERE parent_session_id IN ({marks})
                        UNION
                        SELECT child.session_id FROM {self._table("sessions")} child
                        JOIN tree parent ON child.parent_session_id = parent.session_id
                    ) SELECT session_id FROM tree""",
                        batch,
                    )
                    found.update(row[0] for row in await cursor.fetchall())
        return sorted(found - set(ids))

    async def suspended_candidate_page(self, *, after=None, through=None, limit=201):
        """Use indexed canonical snapshots and deltas to find possible suspensions."""
        sessions = self._table("sessions")
        mutations = self._table("session_mutations")
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"""
                    WITH boundary AS (
                        SELECT COALESCE(%s, (SELECT session_id FROM {sessions}
                            ORDER BY session_id DESC LIMIT 1)) AS through
                    ), candidates AS (
                        (SELECT session_id FROM {sessions}
                         WHERE (%s::varchar IS NULL OR session_id>%s)
                           AND session_id<=(SELECT through FROM boundary)
                           AND {SUSPENDED_SNAPSHOT} ORDER BY session_id LIMIT %s)
                        UNION
                        (SELECT DISTINCT session_id FROM {mutations}
                         WHERE (%s::varchar IS NULL OR session_id>%s)
                           AND session_id<=(SELECT through FROM boundary)
                           AND {SUSPENDED_MUTATION} ORDER BY session_id LIMIT %s)
                    )
                    SELECT through, ARRAY(SELECT session_id FROM candidates
                        ORDER BY session_id LIMIT %s) FROM boundary
                    """,
                    (through, after, after, limit, after, after, limit, limit),
                )
                result = await cursor.fetchone()
        return result if result is not None else (None, [])

    async def _state_probe(self, session_ids, *, states=None):
        ids = tuple(dict.fromkeys(session_ids))
        selected = set()
        for offset in range(0, len(ids), 128):
            batch = ids[offset : offset + 128]
            if states is None:
                clause = (
                    "state NOT IN ("
                    + ",".join(["%s"] * len(TERMINAL_RUN_STATES))
                    + ")"
                )
                values = tuple(state.value for state in TERMINAL_RUN_STATES)
            else:
                clause = "state IN (" + ",".join(["%s"] * len(states)) + ")"
                values = tuple(states)
            # The durable location roster is authoritative even when an old or
            # corrupt JSON snapshot has lost its Run row. Missing state must
            # block workspace deletion, just as the MySQL lifecycle probe does.
            query = f"""
                SELECT requested.session_id, probe.incomplete, probe.matches
                FROM unnest(%s::varchar[]) AS requested(session_id)
                CROSS JOIN LATERAL (
                    {postgres_run_changes_cte(self._table, "requested.session_id")},
                    observations AS (
                        SELECT run_id, revision, phase, state, false AS located
                        FROM run_changes
                        UNION ALL
                        SELECT identity, NULL, NULL, NULL, true
                        FROM {self._table("locations")}
                        WHERE kind = 'run_id' AND session_id = requested.session_id
                    ), roster AS (
                        SELECT CASE WHEN bool_or(phase = 1) THEN NULLIF(
                            (array_agg(state ORDER BY revision DESC, phase DESC)
                                FILTER (WHERE NOT located))[1], '__deleted__'
                        ) END AS state
                        FROM observations GROUP BY run_id HAVING bool_or(located)
                    )
                    SELECT bool_or(state IS NULL) AS incomplete, bool_or({clause}) AS matches
                    FROM roster HAVING count(*) > 0
                ) probe
                """
            async with self._reader_connection() as connection:
                async with connection.cursor() as cursor:
                    await cursor.execute(query, (list(batch), *values))
                    for sid, incomplete, matches in await cursor.fetchall():
                        if incomplete:
                            raise SageV2Error(
                                RuntimeErrorInfo(
                                    code="session_store.workspace_state_missing",
                                    category=ErrorCategory.RESOURCE_LOST,
                                    message="Workspace Run state is missing",
                                    safe_to_resume=False,
                                )
                            )
                        if matches:
                            selected.add(sid)
        return selected

    async def has_nonterminal_session_trees(self, session_ids):
        ids = tuple(session_ids)
        descendants = await self.list_workspace_descendant_ids(ids)
        return bool(await self._state_probe((*ids, *descendants)))

    async def has_nonterminal_sessions(self, session_ids):
        return bool(await self._state_probe(session_ids))

    async def filter_suspended_session_ids(self, session_ids):
        return await self._state_probe(session_ids, states=("suspended",))

    async def managed_session_heads(self, run_id):
        await self._ensure_ready()
        sid = await self._locate_session("run_id", run_id)
        if sid is None:
            raise self._not_found("run.not_found", run_id)
        query = f"WITH direct_children AS (SELECT session_id FROM {self._table('sessions')} WHERE parent_session_id = %s), "
        query += postgres_metadata_cte(
            self._table, "SELECT session_id FROM direct_children"
        ).removeprefix("WITH ")
        query += """, ranked AS (
            SELECT metadata.*,
              ROW_NUMBER() OVER (PARTITION BY session_id ORDER BY created_at,run_id) first_position,
              ROW_NUMBER() OVER (PARTITION BY session_id ORDER BY created_at DESC,run_id DESC) latest_position
            FROM metadata
        ) SELECT session_id,run_id,created_at,state,agent_id,invocation_mode,task_name,
                 admitted_agent_id,session_created_at,parent_session_id
          FROM ranked WHERE first_position = 1 OR latest_position = 1"""
        async with self._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(query, (sid,))
                return child_heads(
                    tuple(decode_metadata(row) for row in await cursor.fetchall())
                )
