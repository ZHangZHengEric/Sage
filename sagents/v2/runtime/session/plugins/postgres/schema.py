"""Transactional PostgreSQL schema bootstrap, serialized across starters."""


from sagents.v2.contracts.common import IDENTIFIER_MAX_LENGTH
from .read_views import SUSPENDED_MUTATION, SUSPENDED_SNAPSHOT


def dispatch_projection_statements(sessions, index):
    return (
        f"""ALTER TABLE {sessions}
            ADD COLUMN IF NOT EXISTS dispatch_projection_revision BIGINT,
            ADD COLUMN IF NOT EXISTS has_dispatchable_run BOOLEAN""",
        f"""COMMENT ON COLUMN {sessions}.dispatch_projection_revision IS
            '生成可派发 Run 投影的会话修订号，空值表示尚未生成'""",
        f"""COMMENT ON COLUMN {sessions}.has_dispatchable_run IS
            '投影修订时是否有可派发的根 Run，空值表示尚未生成'""",
        f"CREATE INDEX IF NOT EXISTS {index} ON {sessions} (session_id) WHERE has_dispatchable_run IS TRUE",
    )


async def bootstrap(store, connection):
    table = store._table
    # PostgreSQL DDL is transactional. The xact lock covers inspection and DDL.
    # https://www.postgresql.org/docs/current/explicit-locking.html#ADVISORY-LOCKS
    await connection.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(current_database() || ':' || current_schema() || ':' || %s, 0))",
        (store.table_prefix,),
    )
    statements = {
        "sessions": f"""CREATE TABLE IF NOT EXISTS {table("sessions")} (
            session_id VARCHAR(128) PRIMARY KEY,
            parent_session_id VARCHAR(128), revision BIGINT NOT NULL,
            last_sequence BIGINT NOT NULL, created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL, compact_state JSONB NOT NULL)""",
        "session_mutations": f"""CREATE TABLE IF NOT EXISTS {table("session_mutations")} (
            session_id VARCHAR(128) NOT NULL REFERENCES {table("sessions")} ON DELETE CASCADE,
            revision BIGINT NOT NULL, mutation JSONB NOT NULL,
            PRIMARY KEY (session_id, revision))""",
        "run_events": f"""CREATE TABLE IF NOT EXISTS {table("run_events")} (
            session_id VARCHAR(128) NOT NULL REFERENCES {table("sessions")} ON DELETE CASCADE,
            run_id VARCHAR(128) NOT NULL, run_sequence BIGINT NOT NULL,
            session_sequence BIGINT, event JSONB NOT NULL,
            PRIMARY KEY (run_id, run_sequence))""",
        "locations": f"""CREATE TABLE IF NOT EXISTS {table("locations")} (
            kind VARCHAR(64) NOT NULL, identity VARCHAR(128) NOT NULL,
            session_id VARCHAR(128) NOT NULL REFERENCES {table("sessions")} ON DELETE CASCADE,
            PRIMARY KEY (kind, identity))""",
        "start_idempotency": f"""CREATE TABLE IF NOT EXISTS {table("start_idempotency")} (
            tenant_id VARCHAR(128) NOT NULL DEFAULT '', principal_id VARCHAR(128) NOT NULL,
            idempotency_key VARCHAR({IDENTIFIER_MAX_LENGTH}) NOT NULL,
            session_id VARCHAR(128) NOT NULL REFERENCES {table("sessions")} ON DELETE CASCADE,
            run_id VARCHAR(128) NOT NULL, request_digest VARCHAR(128) NOT NULL,
            PRIMARY KEY (tenant_id, principal_id, idempotency_key))""",
        "derived_state": f"""CREATE TABLE IF NOT EXISTS {table("derived_state")} (
            session_id VARCHAR(128) NOT NULL REFERENCES {table("sessions")} ON DELETE CASCADE,
            namespace VARCHAR(128) NOT NULL, "key" VARCHAR(128) NOT NULL,
            value JSONB NOT NULL, PRIMARY KEY (session_id, namespace, "key"))""",
        "attachments": f"""CREATE TABLE IF NOT EXISTS {table("attachments")} (
            session_id VARCHAR(128) NOT NULL REFERENCES {table("sessions")} ON DELETE CASCADE,
            artifact_id VARCHAR(128) NOT NULL, payload BYTEA NOT NULL,
            PRIMARY KEY (session_id, artifact_id))""",
    }
    async with connection.cursor() as cursor:
        await cursor.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"
        )
        existing = {row[0] for row in await cursor.fetchall()}
        created = []
        for name, statement in statements.items():
            if store._physical_table(name) not in existing:
                await cursor.execute(statement)
                created.append(store._physical_table(name))
        if store._physical_table("start_idempotency") in existing:
            await cursor.execute(
                """SELECT character_maximum_length FROM information_schema.columns
                   WHERE table_schema = current_schema() AND table_name = %s
                   AND column_name = 'idempotency_key' AND data_type = 'character varying'""",
                (store._physical_table("start_idempotency"),),
            )
            column = await cursor.fetchone()
            if column and column[0] is not None and column[0] < IDENTIFIER_MAX_LENGTH:
                await cursor.execute(
                    f"ALTER TABLE {table('start_idempotency')} ALTER COLUMN "
                    f"idempotency_key TYPE VARCHAR({IDENTIFIER_MAX_LENGTH})"
                )
        for name, suffix, columns in (
            ("sessions", "parent_idx", "parent_session_id"),
            ("run_events", "session_seq_idx", "session_id, session_sequence"),
            ("locations", "session_idx", "session_id"),
            ("start_idempotency", "session_idx", "session_id"),
        ):
            index = store._table(name + "_" + suffix)
            await cursor.execute(
                f"CREATE INDEX IF NOT EXISTS {index} ON {table(name)} ({columns})"
            )
        for name, predicate in (
            ("sessions", SUSPENDED_SNAPSHOT),
            ("session_mutations", SUSPENDED_MUTATION),
        ):
            index = store._table(name + "_suspended_idx")
            await cursor.execute(
                f"CREATE INDEX IF NOT EXISTS {index} ON {table(name)} (session_id) WHERE {predicate}"
            )
        for statement in dispatch_projection_statements(
            table("sessions"), table("sessions_dispatch_idx"),
        ):
            await cursor.execute(statement)
    await connection.commit()
    return tuple(created)
