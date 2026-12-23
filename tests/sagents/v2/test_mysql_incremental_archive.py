
from typing import cast

import asyncio
import os
import uuid

import fakeredis.aioredis
import pytest

from sagents.v2.contracts.events import RunEventData
from sagents.v2.contracts.commands import InputItem
from sagents.v2.contracts.items import TextBlock
from sagents.v2.contracts.run_state import RunState
from sagents.v2.runtime.session.contracts import EventDraft
from sagents.v2.runtime.session.journal import expand_command_event_references
from sagents.v2.runtime.session.plugins.mysql.distributed_archive import DistributedMysqlSessionArchive as MysqlSessionArchive
from sagents.v2.runtime.session.plugins.mysql.state import _SCHEMA_TABLES
from sagents.v2.runtime.session.plugins._shared.aggregate import _decode_json
from sagents.v2.runtime.session.plugins.mysql.redis import RedisMysqlSessionStore
from tests.sagents.v2.test_mysql_session_store_matrix import CONTEXT, command
from tests.sagents.v2.test_redis_mysql_session_store import store, transition


@pytest.fixture(params=["mysql", "postgres"])
async def mysql_archive(request):
    dsn = os.environ.get("SAGE_V2_TEST_" + request.param.upper() + "_DSN", "").strip()
    if not dsn:
        pytest.skip("set the SQL backend test DSN for live archive parity tests")
    if request.param == "postgres":
        from sagents.v2.runtime.session.plugins.postgres.distributed_archive import DistributedPostgresSessionArchive
        factory = DistributedPostgresSessionArchive
    else:
        factory = MysqlSessionArchive
    prefix = f"sage_v2_{uuid.uuid4().hex[:12]}"
    archive = factory(dsn, table_prefix=prefix)
    try:
        yield archive
    finally:
        cleanup = factory(dsn, table_prefix=prefix)
        try:
            async with cleanup._writer_connection() as connection:
                async with connection.cursor() as cursor:
                    for name in reversed(_SCHEMA_TABLES):
                        await cursor.execute(f"DROP TABLE IF EXISTS {cleanup._table(name)}")
                await connection.commit()
        finally:
            await cleanup.close()
            await archive.close()


@pytest.fixture
def mysql_dsn(mysql_archive):
    return mysql_archive.dsn


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["rows", "bytes"])
async def test_incremental_archive_retries_after_a_committed_prefix_without_duplicate_events(mysql_archive, limit):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, mysql_archive)
    created = await value.create_run(command(), CONTEXT)
    sid, rid = created.handle.session_id, created.handle.run_id
    original = mysql_archive.archive_batch
    batches = []
    failed = False
    try:
        for number in range(5):
            current = await value.get_run(rid)
            await value.commit_run(run_id=rid, expected_revision=current.revision,
                expected_states={current.state}, new_state=RunState.RUNNING,
                drafts=(EventDraft(type="run.started", data=RunEventData(state="running")),),
                context=CONTEXT, idempotency_key=f"step:{number}")
        await transition(value, created, RunState.CANCELLED, "cancel")
        expected = await value.export_session_state(sid)
        fields = await redis.hgetall(value._session_key(sid))
        sizes = [len(getattr(encoded, 'encode')("utf-8")) for key, encoded in fields.items() if cast(str, key).startswith("d:")]
        value.archive_batch_rows = 2 if limit == "rows" else 32
        value.archive_batch_bytes = 1024 * 1024 if limit == "rows" else max(sizes) + 1

        async def fail_second_batch(session_id, mutations):
            nonlocal failed
            rows = list(mutations)
            batches.append(rows)
            if len(batches) == 2 and not failed:
                failed = True
                raise OSError("second archive batch unavailable")
            return await original(session_id, rows)

        mysql_archive.archive_batch = fail_second_batch
        await value.archive_pending()

        assert failed
        assert await mysql_archive.revision(sid) == batches[0][-1][0]
        assert await redis.sismember(value._key("pending"), sid)
        committed_prefix = await mysql_archive._fetch_session(sid)
        assert committed_prefix["sessions"][0]["revision"] < expected["sessions"][0]["revision"]

        await value.archive_pending()

        assert not await redis.sismember(value._key("pending"), sid)
        actual = await mysql_archive._fetch_session(sid)
        actual.pop("_mutation_count")
        assert any("event_sequences" in receipt["result"] for receipt in actual["command_results"])
        assert expand_command_event_references(actual) == expected
        assert len(batches) >= 3
        for batch in batches:
            assert len(batch) <= value.archive_batch_rows
            byte_count = sum(len(encoded.encode("utf-8")) for _, encoded in batch)
            assert byte_count <= value.archive_batch_bytes or len(batch) == 1
        async with mysql_archive._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(f"SELECT COUNT(*), COUNT(DISTINCT run_sequence) "
                    f"FROM {mysql_archive._table('run_events')} WHERE session_id = %s AND run_id = %s", (sid, rid))
                total, distinct = await cursor.fetchone()
        assert total == distinct == len(expected["run_events"][rid])

        revision = expected["sessions"][0]["revision"]
        async with mysql_archive._writer_connection() as connection:
            async with connection.cursor() as cursor:
                compact = await mysql_archive._compact_archive_metadata(cursor, sid, revision, revision - 1)
                assert compact["sessions"][0]["revision"] == revision - 1
            await connection.commit()
        tail = await mysql_archive._fetch_session(sid)
        assert tail.pop("_mutation_count") == 1
        assert expand_command_event_references(tail) == expected
    finally:
        mysql_archive.archive_batch = original
        await value.close()


@pytest.mark.asyncio
async def test_cold_suspended_filter_uses_latest_delta_without_installing_history(mysql_archive, mysql_dsn):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, mysql_archive)
    cold_archive = type(mysql_archive)(mysql_dsn, table_prefix=mysql_archive.table_prefix)
    cold = store(fakeredis.aioredis.FakeRedis(decode_responses=True), cold_archive)
    try:
        created = await value.create_run(command(), CONTEXT)
        sid = created.handle.session_id
        await transition(value, created, RunState.SUSPENDED, "suspended")
        suspended_base = await value.export_session_state(sid)
        await mysql_archive.archive_session(suspended_base, {})
        assert await cold.filter_suspended_session_ids([sid]) == {sid}

        await transition(value, created, RunState.COMPLETED, "complete")
        await value.archive_pending()

        async with mysql_archive._reader_connection() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(f"SELECT compact_state FROM {mysql_archive._table('sessions')} WHERE session_id = %s", (sid,))
                compact, = await cursor.fetchone()
                await cursor.execute(f"SELECT COUNT(*) FROM {mysql_archive._table('session_mutations')} WHERE session_id = %s", (sid,))
                mutation_count, = await cursor.fetchone()
        assert _decode_json(compact)["runs"][0]["state"] == "suspended"
        assert mutation_count == 1

        async def reject_history_load(*args, **kwargs):
            raise AssertionError("Candidate filtering must not load full Session history")

        cold_archive._fetch_session = reject_history_load
        cold._ensure_session_loaded = reject_history_load
        assert await cold.filter_suspended_session_ids([sid, "missing_session"]) == set()
        assert not cold._sessions
        assert not cold_archive._sessions
    finally:
        await cold.close()
        await value.close()


@pytest.fixture
def live_redis_url():
    url = os.environ.get("SAGE_V2_TEST_REDIS_URL", "").strip()
    if not url:
        pytest.skip("set SAGE_V2_TEST_REDIS_URL to run live Redis and MySQL tests")
    return url


@pytest.mark.asyncio
async def test_live_chunked_snapshot_survives_hot_and_cold_reopen_and_active_run_persists_chunks(
    live_redis_url, mysql_archive, mysql_dsn,
):
    from redis.asyncio import Redis

    key_prefix = f"sage:test:{{{mysql_archive.table_prefix}}}"
    monitor = Redis.from_url(live_redis_url, decode_responses=True)
    opened = []

    def reopen():
        if mysql_archive.backend == "postgres":
            from sagents.v2.runtime.session.plugins.postgres.redis import RedisPostgresSessionStore
            factory = RedisPostgresSessionStore
        else:
            factory = RedisMysqlSessionStore
        value = factory(mysql_dsn, redis_url=live_redis_url,
            table_prefix=mysql_archive.table_prefix, key_prefix=key_prefix,
            archive_interval_seconds=0.05, retention_seconds=60)
        value.snapshot_interval = 2
        opened.append(value)
        return value

    try:
        first = reopen()
        start = command().model_copy(update={"input": (
            InputItem(role="user", content=(TextBlock(text="large snapshot " * 2000),)),
        )})
        created = await first.create_run(start, CONTEXT)
        sid = created.handle.session_id
        header_key = first._session_key(sid)
        assert await monitor.hget(header_key, "base_snapshot") is None
        await transition(first, created, RunState.RUNNING, "running")
        await transition(first, created, RunState.CANCELLED, "cancel")

        # Exercise the real background worker, including staging and publication.
        async with asyncio.timeout(10):
            while True:
                fields = await monitor.hgetall(header_key)
                if (fields.get("base_snapshot") and fields.get("archived_revision") == fields.get("revision")
                    and await monitor.ttl(header_key) > 0):
                    break
                await asyncio.sleep(0.02)
        assert int(fields["base_parts"]) > 1
        token = fields["base_snapshot"]
        snapshot_key = first._key(f"snapshot:{token}")
        assert await monitor.hlen(snapshot_key) == int(fields["base_parts"])
        assert await monitor.ttl(snapshot_key) > 0
        expected = await first.export_session_state(sid)
        await first.close()

        hot = reopen()
        assert await hot.export_session_state(sid) == expected
        assert await monitor.ttl(snapshot_key) > 0
        await hot.close()

        # Evict this session's archived cache to exercise MySQL restoration.
        await monitor.delete(header_key, snapshot_key)
        cold = reopen()
        assert await cold.export_session_state(sid) == expected
        restored = await monitor.hgetall(header_key)
        restored_key = cold._key(f"snapshot:{restored['base_snapshot']}")
        assert await monitor.ttl(restored_key) > 0

        following = await cold.create_run(command("following").model_copy(update={"session_id": sid}), CONTEXT)
        await transition(cold, following, RunState.RUNNING, "following-running")
        assert await monitor.ttl(header_key) == -1
        assert await monitor.ttl(restored_key) == -1
        assert (await cold.get_run(following.handle.run_id)).state == RunState.RUNNING
    finally:
        for value in opened:
            await value.close()
        keys = [key async for key in monitor.scan_iter(match=f"{key_prefix}:*")]
        if keys:
            await monitor.delete(*keys)
        await monitor.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mysql_archive", ["mysql"], indirect=True)
async def test_mysql_packet_limited_compaction_preserves_archive_and_cold_replay(mysql_archive, monkeypatch):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, mysql_archive)
    monkeypatch.setenv("SAGE_V2_REDIS_ARCHIVE_BASE_REFERENCES", "1")
    packet_limit = mysql_archive._compaction_packet_limit

    async def test_limit(cursor):
        return min(await packet_limit(cursor), 1 << 20)

    monkeypatch.setattr(mysql_archive, "_compaction_packet_limit", test_limit)
    try:
        created = await value.create_run(command("base"), CONTEXT)
        sid = created.handle.session_id
        await transition(value, created, RunState.CANCELLED, "stop-base")
        await value._archive_session(sid)
        # Keep the first 16 journal rows in the same compaction window.
        # Each individual SQL mutation fits, the full escaped UPDATE does not.
        value.archive_batch_rows = 32
        for number in range(6):
            start = command(f"large-{number}").model_copy(update={
                "session_id": sid,
                "input": (InputItem(role="user", content=(TextBlock(text="'" * 115_000),)),),
            })
            created = await value.create_run(start, CONTEXT)
            await transition(value, created, RunState.RUNNING, f"start-{number}")
            await transition(value, created, RunState.CANCELLED, f"stop-{number}")
        expected = await value.export_session_state(sid)
        revision = expected["sessions"][0]["revision"]
        await value._archive_session(sid)
        assert await mysql_archive.revision(sid) == revision
        assert not await redis.sismember(value._key("pending"), sid)
        restored = await mysql_archive._fetch_session(sid)
        assert restored.pop("_mutation_count") >= 16
        assert expand_command_event_references(restored) == expected
    finally:
        await value.close()


@pytest.mark.asyncio
async def test_large_mysql_base_skips_replay_before_loading_json():
    from unittest.mock import AsyncMock

    archive = MysqlSessionArchive("mysql://unused/test")
    cursor = AsyncMock()
    cursor.fetchone.return_value = (64_388_973, 64 << 20)
    assert await archive._compact_archive_metadata(cursor, "sid", 4628, 4628) is None
    cursor.execute.assert_awaited_once()
    assert "JSON_STORAGE_SIZE(compact_state)" in cursor.execute.await_args.args[0]


@pytest.mark.asyncio
async def test_mysql_compaction_counts_escaped_utf8_and_preserves_the_prefix():
    from unittest.mock import AsyncMock, Mock

    archive = MysqlSessionArchive("mysql://unused/test")
    cursor = AsyncMock()
    # Quotes double on the wire. The driver also sends one COM_QUERY byte.
    rendered = "UPDATE sessions SET compact_state = '中文" + "''" * 128 + "'"
    cursor.mogrify = Mock(return_value=rendered)
    size = len(rendered.encode("utf-8")) + 1
    cursor.fetchone.return_value = (size,)
    args = (cursor, "sid", 32, 16, "中文" + "'" * 128)
    assert not await archive._write_compacted_prefix(*args)
    cursor.execute.assert_awaited_once_with("SELECT @@SESSION.max_allowed_packet")
    cursor.fetchone.return_value = (size + 1,)
    assert await archive._write_compacted_prefix(*args)
    assert cursor.execute.await_args_list[-2].args == (rendered,)
    assert cursor.execute.await_args.args[0].startswith("DELETE FROM")
    assert cursor.execute.await_args.args[1] == ("sid", 16)


@pytest.mark.asyncio
async def test_offline_packet_limit_does_not_retire_checkpoints(monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, MagicMock

    archive = MysqlSessionArchive("mysql://unused/test")
    cursor = AsyncMock()
    cursor.fetchone.side_effect = [
        (17, 34, {"sessions": [{"session_id": "sid", "revision": 16}]}),
        (1024,),
    ]
    cursor.fetchall.return_value = [(17,)]
    connection = MagicMock()
    connection.cursor.return_value.__aenter__.return_value = cursor
    connection.rollback = AsyncMock()
    connection.commit = AsyncMock()

    @asynccontextmanager
    async def writer():
        yield connection

    monkeypatch.setattr(archive, "_writer_connection", writer)
    monkeypatch.setattr(archive, "_replay_sql_journal", AsyncMock())
    monkeypatch.setattr(archive, "_compact_offline_prefix", lambda *args: (
        {}, "a" * 1024, ["retained-checkpoint"], True,
    ))
    assert await archive.compact_session_mutations("sid") == 0
    connection.rollback.assert_awaited_once()
    connection.commit.assert_not_awaited()
    assert all(call.args[0].startswith("SELECT") for call in cursor.execute.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("mysql_archive", ["mysql"], indirect=True)
async def test_mysql_closed_segment_survives_racing_backfills_and_cold_replay(mysql_archive, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setenv("SAGE_V2_REDIS_ARCHIVE_BASE_REFERENCES", "1")
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, mysql_archive)
    try:
        first = await value.create_run(command("first"), CONTEXT)
        sid = first.handle.session_id
        await transition(value, first, RunState.CANCELLED, "stop")
        await value._archive_session(sid)
        base = mysql_archive._compact_state(await value.export_session_state(sid))
        async with mysql_archive._writer_connection() as connection:
            async with connection.cursor() as cursor:
                await mysql_archive._write_execution_snapshot(cursor, sid, base, long_journal=True)
            await connection.commit()

        # Simulate a compact_state already too large to rewrite in one packet.
        monkeypatch.setattr(mysql_archive, "_read_compaction_base", AsyncMock(return_value=None))
        mysql_archive._segment_pending = {}
        mysql_archive._segment_wake = asyncio.Event()
        created = await value.create_run(command("long").model_copy(update={"session_id": sid}), CONTEXT)
        for i in range(130):
            await transition(value, created, RunState.RUNNING, f"run-{i}")
        await transition(value, created, RunState.CANCELLED, "terminal")
        expected = await value.export_session_state(sid)
        head, = expected["sessions"]
        await value._archive_session(sid)
        assert sid in mysql_archive._segment_pending
        assert (sid, 1) in await mysql_archive._segment_candidates("")
        advances = await asyncio.gather(*(mysql_archive.advance_serial_segment(sid) for _ in range(2)))
        assert sorted(advances) == [0, head["revision"]]
        assert await mysql_archive.advance_serial_segment(sid) == 0
        cold = await mysql_archive._fetch_execution_session_for_install(sid)
        assert cold["_mutation_count"] == 0 and not cold["runs"]
        assert cold["sessions"][0]["revision"] == head["revision"]
        replayed = await mysql_archive._fetch_session(sid)
        replayed.pop("_mutation_count")
        assert expand_command_event_references(replayed) == expected
        revision = head["revision"] - 50
        assert await mysql_archive._query_revision_sequence(sid, revision) == head["revision_sequences"][str(revision)]
    finally:
        await value.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mysql_archive", ["mysql"], indirect=True)
async def test_mysql_run_index_requires_contiguous_untouched_suffix(mysql_archive):
    import json

    await mysql_archive._ensure_ready()
    async with mysql_archive._writer_connection() as connection, connection.cursor() as cursor:
        try:
            await cursor.execute(
                f"INSERT INTO {mysql_archive._table('sessions')} "
                "(session_id, revision, last_sequence, created_at, updated_at, compact_state) "
                "VALUES ('sid', 4, 4, NOW(), NOW(), JSON_OBJECT())"
            )
            table = mysql_archive._table("session_mutations")
            await cursor.execute(
                f"INSERT INTO {table} (session_id,revision,mutation) VALUES "
                "('sid', 3, JSON_OBJECT()), ('sid', 4, JSON_OBJECT())"
            )
            check = mysql_archive._unchanged_archived_run
            assert await check(cursor, "sid", "run_a", 2, 4)
            for op in ("upserts", "patches", "deletes"):
                identities = ["run_b", "run_a"]
                rows = [[rid] if op == "deletes" else {"run_id": rid, "state": "completed"} for rid in identities]
                await cursor.execute(f"UPDATE {table} SET mutation=%s WHERE session_id='sid' AND revision=3",
                                     (json.dumps({op: {"runs": rows}}),))
                assert not await check(cursor, "sid", "run_a", 2, 4)
                assert await check(cursor, "sid", "run_c", 2, 4)
            await cursor.execute(f"DELETE FROM {table} WHERE session_id='sid' AND revision=3")
            assert not await check(cursor, "sid", "run_a", 2, 4)
        finally:
            await connection.rollback()
