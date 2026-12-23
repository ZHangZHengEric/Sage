"""Online shadow build and explicit, verified per-Session promotion."""

import asyncio
import hashlib
import json
import uuid
from tempfile import TemporaryFile
from .resource_staging import read_source, staging

from .resource_codec import resources


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).digest()


def expected_records(compact):
    return {(kind, keys): fingerprint(row) for kind, keys, row in resources(compact)}


async def verify_resources(store, cursor, sid, compact):
    expected = await asyncio.to_thread(expected_records, compact)
    count = len(expected)
    async for kind, keys, value, _ in store._resource_rows(cursor, sid):
        if expected.pop((kind, keys), None) != await asyncio.to_thread(
            fingerprint, value
        ):
            raise ValueError(f"Resource read-back mismatch in {kind}")
    if expected:
        raise ValueError("Incomplete resource snapshot")
    # Event payloads remain in place. Check every referenced ledger boundary.
    await cursor.execute(
        f"SELECT run_id,MIN(run_sequence),MAX(run_sequence),COUNT(*) "
        f"FROM {store._table('run_events')} WHERE session_id=%s GROUP BY run_id",
        (sid,),
    )
    ledgers = {rid: (lo, hi, n) for rid, lo, hi, n in await cursor.fetchall()}

    def check_ledgers():
        for receipt in compact["command_results"]:
            bound = ledgers.get(receipt["run_id"], (0, 0, 0))[1]
            if any(
                n < 1 or n > bound for n in receipt["result"].get("event_sequences", ())
            ):
                raise ValueError("Command receipt outside event ledger")
        for run in compact["runs"]:
            if run["session_id"] != sid:
                raise ValueError("Run belongs to another Session")
            n = run["last_run_sequence"]
            if n and ledgers.pop(run["run_id"], None) != (1, n, n):
                raise ValueError("Run ledger gap during upgrade")

    await asyncio.to_thread(check_ledgers)
    if ledgers:
        raise ValueError("Unreferenced event ledger")
    return count


async def upgrade(store, sid, *, promote=False):
    with TemporaryFile() as scratch:
        return await _upgrade(store, sid, promote, scratch)


async def _upgrade(store, sid, promote, scratch):
    """Use a stable read view. Only promote previously shadowed, unchanged data."""
    await store._ensure_ready()
    if not store._resources_available:
        raise ValueError("Missing MySQL resource table")
    sessions = store._table("sessions")
    table = store._table("session_resources")
    async with store._reader_connection() as connection:
        await store._begin_snapshot(connection)
        async with connection.cursor() as cursor:
            await cursor.execute(
                f"SELECT revision,last_sequence,compact_state,created_at,updated_at "
                f"FROM {sessions} WHERE session_id=%s",
                (sid,),
            )
            source = await cursor.fetchone()
            if not source:
                raise ValueError("Session does not exist")
            rev, last, base, created, updated = source
            mode = await store._resource_status(cursor, sid)
            if mode == "primary":
                return dict(mode=mode, revision=rev)
            if promote and mode != "shadow":
                raise ValueError("Verified shadow required before promotion")
            if promote:
                await cursor.execute(
                    f"SELECT checksum FROM {table} WHERE session_id=%s AND kind='manifest'",
                    (sid,),
                )
                (generation,) = await cursor.fetchone()
            compact = await read_source(store, cursor, sid, base, rev, last, scratch)
            del base, source
            if compact["sessions"][0]["session_id"] != sid:
                raise ValueError("Invalid session identity")
            if compact.get("coordinator_command_results"):
                raise ValueError("Unsupported coordinator receipts")
            if promote:
                count = await verify_resources(store, cursor, sid, compact)
    name = "`stage_" + uuid.uuid4().hex + "`"
    async with store._writer_connection() as connection, connection.cursor() as cursor:
        try:
            async with staging(store, connection, cursor, name) as stage:
                if not promote:
                    await stage._replace_resources(cursor, sid, compact, "shadow")
                    count = await verify_resources(stage, cursor, sid, compact)
                    await connection.commit()
                await cursor.execute(
                    f"SELECT revision,last_sequence,created_at,updated_at FROM {sessions} "
                    "WHERE session_id=%s FOR UPDATE",
                    (sid,),
                )
                if await cursor.fetchone() != (rev, last, created, updated):
                    raise ValueError("Session changed during upgrade")
                if await store._resource_status(cursor, sid, lock=True) != mode:
                    raise ValueError("Session storage changed during upgrade")
                if promote:
                    await cursor.execute(
                        f"SELECT checksum FROM {table} WHERE session_id=%s AND kind='manifest'",
                        (sid,),
                    )
                    if await cursor.fetchone() != (generation,):
                        raise ValueError("Shadow replaced during verification")
                    await store._publish_resources(
                        cursor, sid, compact["sessions"][0], "primary"
                    )
                    await cursor.execute(
                        f"DELETE FROM {store._table('session_mutations')} WHERE session_id=%s",
                        (sid,),
                    )
                    await store._clear_legacy_execution(cursor, sid)
                else:
                    await cursor.execute(
                        f"DELETE FROM {table} WHERE session_id=%s", (sid,)
                    )
                    await cursor.execute(f"INSERT INTO {table} SELECT * FROM {name}")
            await connection.commit()
        except BaseException:
            await connection.rollback()
            raise
    return dict(
        mode="primary" if promote else "shadow",
        revision=rev,
        resources=count,
        runs=len(compact["runs"]),
        events=last,
        checkpoints=len(compact["checkpoints"]),
    )
