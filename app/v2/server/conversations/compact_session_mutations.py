"""Compact Sage Server v2 SQL Session journals with workers offline."""

import argparse
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv

from app.v2.server.config.settings import ServerSettings
from sagents.v2.runtime.session.plugins.mysql.archive import MysqlSessionArchive
from sagents.v2.runtime.session.plugins.postgres.archive import PostgresSessionArchive


@asynccontextmanager
async def _read_cursor(archive):
    async with archive._reader_connection() as connection, connection.cursor() as cursor:
        await cursor.execute("START TRANSACTION READ ONLY" if archive.backend == "mysql" else "SET TRANSACTION READ ONLY")
        yield cursor


async def _ensure_redis_namespace_retired(settings, dsn, prefix, mysql):
    from redis.asyncio import Redis
    from sagents.v2.runtime.session.plugins.mysql.redis import RedisMysqlSessionStore
    from sagents.v2.runtime.session.plugins.postgres.redis import RedisPostgresSessionStore

    key_prefix = settings.session_store_key_prefix
    if key_prefix and prefix:
        key_prefix = f"{key_prefix}:{prefix}"
    factory = RedisMysqlSessionStore if mysql else RedisPostgresSessionStore
    store = factory(dsn, redis_url=settings.redis_url, table_prefix=prefix, key_prefix=key_prefix)
    try:
        namespace = "".join("\\" + ch if ch in "\\*?[]" else ch for ch in store.key_prefix)
        async with Redis.from_url(settings.redis_url) as redis:
            async for _ in redis.scan_iter(match=namespace + ":*", count=100):
                raise ValueError("Archive and retire the Redis Session namespace before applying compaction")
    finally:
        await store.close()


async def run(args, settings):
    if bool(settings.mysql_url) == bool(settings.postgres_url):
        raise ValueError("Configure exactly one SQL SessionStore")
    if args.apply and not args.offline:
        raise ValueError("Stop all Sage workers before applying Session compaction")
    mysql = bool(settings.mysql_url)
    dsn = settings.mysql_url or settings.postgres_url
    factory = MysqlSessionArchive if mysql else PostgresSessionArchive
    archive = factory(dsn, table_prefix=args.table_prefix, provision_schema=False)
    schema = (args.schema or args.database) if mysql else (args.schema or "public")
    try:
        async with _read_cursor(archive) as cursor:
            await cursor.execute("SELECT DATABASE(), DATABASE()" if mysql else "SELECT current_database(), current_schema()")
            if tuple(await cursor.fetchone()) != (args.database, schema):
                raise ValueError("Configured database or schema does not match the explicit target")
            names = tuple(archive._physical_table(name) for name in (
                "sessions", "session_mutations", "locations", "derived_state",
            ))
            marks = ", ".join(["%s"] * len(names))
            await cursor.execute(
                "SELECT count(*) FROM information_schema.tables "
                f"WHERE table_schema = %s AND table_name IN ({marks}) AND table_type = 'BASE TABLE'",
                (schema, *names),
            )
            if (await cursor.fetchone())[0] != len(names):
                raise ValueError("Sage Session tables are missing from the explicit target")
        if args.apply and settings.redis_session_store:
            await _ensure_redis_namespace_retired(settings, dsn, args.table_prefix, mysql)

        after = ""
        sessions = mutations = 0
        while True:
            async with _read_cursor(archive) as cursor:
                await cursor.execute(
                    f"SELECT s.session_id FROM {archive._table('sessions')} s WHERE s.session_id > %s "
                    f"AND EXISTS (SELECT 1 FROM {archive._table('session_mutations')} m "
                    "WHERE m.session_id = s.session_id) ORDER BY s.session_id LIMIT 100",
                    (after,),
                )
                ids = [row[0] for row in await cursor.fetchall()]
            if not ids:
                break
            sessions += len(ids)
            if args.apply:
                for session_id in ids:
                    while count := await archive.compact_session_mutations(session_id):
                        mutations += count
            after = ids[-1]
        print(f"database={args.database} schema={schema} prefix={args.table_prefix} "
              f"sessions={sessions} mutations_removed={mutations} apply={args.apply}")
    finally:
        await archive.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    parser.add_argument("--schema", help="PostgreSQL schema (defaults to public)")
    parser.add_argument("--table-prefix", default="", help="Table prefix for a managed Session namespace")
    parser.add_argument("--apply", action="store_true", help="Apply changes. Default is read-only inventory.")
    parser.add_argument("--offline", action="store_true", help="Confirm that Sage Server workers are stopped.")
    args = parser.parse_args()
    if args.apply and not args.offline:
        parser.error("--apply requires --offline")
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
    asyncio.run(run(args, ServerSettings.from_env()))


if __name__ == "__main__":
    main()
