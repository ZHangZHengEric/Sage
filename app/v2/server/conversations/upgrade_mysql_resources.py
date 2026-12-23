"""Explicit, per-session MySQL resource migration for a V2 deployment."""

import argparse
import asyncio
import json

from app.v2.server.config.settings import ServerSettings
from sagents.v2.runtime.session.plugins.mysql.distributed_archive import (
    DistributedMysqlSessionArchive,
)
from sagents.v2.runtime.session.plugins.mysql.resource_upgrade import upgrade
from sagents.v2.runtime.session.plugins.mysql.state import parse_mysql_dsn


async def run(options):
    settings = ServerSettings.from_env()
    if (
        not settings.mysql_url
        or parse_mysql_dsn(settings.mysql_url)["db"] != options.database
    ):
        raise ValueError("Expected the configured MySQL database")
    archive = DistributedMysqlSessionArchive(
        settings.mysql_url,
        table_prefix=options.table_prefix,
        provision_schema=options.action == "provision",
    )
    try:
        await archive._ensure_ready()
        if options.action == "provision":
            return
        for sid in options.session_id:
            if options.action == "status":
                async with (
                    archive._reader_connection() as connection,
                    connection.cursor() as cursor,
                ):
                    status = {
                        "mode": await archive._resource_status(cursor, sid) or "legacy"
                    }
            else:
                status = await upgrade(
                    archive, sid, promote=options.action == "promote"
                )
            print(json.dumps({"session_id": sid, **status}), flush=True)
    finally:
        await archive.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("provision", "status", "shadow", "promote"))
    parser.add_argument("--database", required=True)
    parser.add_argument("--table-prefix", default="")
    parser.add_argument("--session-id", action="append", default=[])
    parser.add_argument(
        "--retire-legacy",
        action="store_true",
        help="Legacy readers drained and backup verified",
    )
    options = parser.parse_args()
    if options.action != "provision" and not options.session_id:
        parser.error("Pass one or more --session-id")
    if options.action == "promote" and not options.retire_legacy:
        parser.error(
            "Promotion replaces the legacy journal. Verify backup and drain legacy readers first, then pass --retire-legacy"
        )
    asyncio.run(run(options))


if __name__ == "__main__":
    main()
