"""Bounded replay of serial Runs longer than the foreground archive window."""
import asyncio
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest

from sagents.v2.contracts.run_state import RunState
from sagents.v2.runtime.session.plugins._shared import archive_history_index
from sagents.v2.runtime.session.plugins._shared.aggregate import _decode_json, _reference_command_events
from sagents.v2.runtime.session.plugins.mysql.distributed_archive import DistributedMysqlSessionArchive
from sagents.v2.runtime.session.plugins.mysql.segments import page_ranges
from tests.sagents.v2.test_mysql_session_store_matrix import CONTEXT, command
from tests.sagents.v2.test_redis_mysql_session_store import Archive, store, transition


def test_segment_pages_bound_bytes_and_isolate_oversized_rows():
    assert list(page_ranges([])) == []
    assert list(page_ranges([(1, 23), (2, 4), (3, 5 << 20), (4, 1), (5, 4 << 20)])) == [
        (1, 2), (3, 3), (4, 4), (5, 5),
    ]


@pytest.mark.asyncio
async def test_segment_crosses_128_stops_at_terminal_and_rejects_partial_or_foreign_rows():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, Archive())
    archive = DistributedMysqlSessionArchive("mysql://unused/test")
    try:
        first = await value.create_run(command("base"), CONTEXT)
        sid = first.handle.session_id
        await transition(value, first, RunState.CANCELLED, "stop")
        snapshot = archive._compact_state(await value.export_session_state(sid))
        base = archive_history_index.execution_snapshot(snapshot, long_journal=True)
        start = base["sessions"][0]["revision"]
        created = await value.create_run(command("next").model_copy(update={"session_id": sid}), CONTEXT)
        mid_run = archive_history_index.execution_snapshot(
            archive._compact_state(await value.export_session_state(sid)), long_journal=True,
        )
        for i in range(130):
            await transition(value, created, RunState.RUNNING, f"running-{i}")
        await transition(value, created, RunState.CANCELLED, "terminal")
        expected = await value.export_session_state(sid)
        end = expected["sessions"][0]["revision"]
        rows = []
        async for number, raw, _ in value._archive_delta_rows(value._session_key(sid), sid, start, end):
            delta = _decode_json(raw)
            for op in ("appends", "replacements", "map_deletes"):
                delta.get(op, {}).pop("run_events", None)
            _reference_command_events(delta["upserts"])
            rows.append((number, delta))
        assert len(rows) > 128

        async def read(items, source_base=base):
            cursor = AsyncMock()
            pages = []
            for i in range(0, len(items), 128):
                chunk = items[i:i+128]
                pages.extend(([(n, 1) for n, _ in chunk], chunk))
            cursor.fetchall.side_effect = [*pages, []]
            source = (end, expected["sessions"][0]["last_sequence"], None, source_base)
            return await archive._read_segment(cursor, sid, source)

        assert not await read(rows[:-1])
        result = await read([*rows, (end + 1, {})])
        assert result["runs"] == expected["runs"][1:]
        assert result["sessions"][0]["revision"] == end
        assert not await read(rows[1:-1], mid_run)
        inherited = await read(rows[1:], mid_run)
        assert inherited["runs"] == result["runs"]
        mid_run["sessions"][0]["active_serial_run_id"] = "unrelated"
        assert not await read(rows[1:], mid_run)
        rows[0][1]["upserts"]["runs"][0]["concurrency_mode"] = "fork"
        assert not await read(rows)
    finally:
        await value.close()
        await archive.close()


@pytest.mark.asyncio
async def test_cold_install_limits_distinct_sessions_and_shares_one_seed():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    stores = [store(redis, archive) for _ in range(2)]
    active = peak = 0
    seeds = []

    async def fetch(sid):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.03)
        active -= 1
        return {"sessions": [{"session_id": sid}]}

    async def seed(sid, payload):
        seeds.append(sid)
        await redis.hset(stores[0]._session_key(sid), mapping={"revision": "1"})
        return payload

    archive._fetch_session_for_install = fetch
    try:
        for value in stores:
            await value._ensure_ready()
            value._seed_archived_session = seed
            value._read_archived_session_for_install = AsyncMock(return_value={"sessions": []})
        await asyncio.gather(*(stores[0]._fetch_session_for_install(str(i)) for i in range(6)))
        assert peak == 2
        await asyncio.gather(*(v._fetch_session_for_install("shared") for v in stores))
        assert seeds.count("shared") == 1
    finally:
        for value in stores:
            await value.close()


@pytest.mark.asyncio
async def test_stale_segment_plan_never_publishes(monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import MagicMock

    archive = DistributedMysqlSessionArchive("mysql://unused/test")
    connection = MagicMock()
    connection.rollback = AsyncMock()
    connection.commit = AsyncMock()

    @asynccontextmanager
    async def lease(*args):
        yield connection

    for name in ("_reader_connection", "_writer_connection", "session_guard"):
        monkeypatch.setattr(archive, name, lease)
    for name in ("_ensure_ready", "_begin_snapshot", "_publish_segment"):
        monkeypatch.setattr(archive, name, AsyncMock())
    old = {"sessions": [{"revision": 5}]}
    monkeypatch.setattr(archive, "_segment_source", AsyncMock(side_effect=[
        (140, 280, "created", old), (141, 281, "created", old),
    ]))
    monkeypatch.setattr(archive, "_read_segment", AsyncMock(return_value={"sessions": [{"revision": 140}]}))
    assert await archive.advance_serial_segment("sid") == 0
    archive._publish_segment.assert_not_awaited()
    connection.rollback.assert_awaited_once()
    connection.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["run", "mutation", "head"])
async def test_segment_packet_overflow_preserves_replayable_source(monkeypatch, failure):
    archive = DistributedMysqlSessionArchive("mysql://unused/test")
    cursor = AsyncMock()
    compact = {
        "sessions": [{"owner": {}, "revision": 140, "revision_sequences": {"140": 50}}],
        "runs": [{"run_id": "closed", "concurrency_mode": "serial", "state": "cancelled"}],
    }
    writes = AsyncMock(side_effect=[item != failure for item in ("run", "mutation", "head")])
    monkeypatch.setattr(archive, "_try_compaction_update", writes)
    published = await archive._publish_segment(cursor, "sid", 1, 140, compact)
    statements = [call.args[0] for call in cursor.execute.await_args_list]
    if failure == "mutation":
        # A sparse head is still useful when the original journal must stay intact.
        assert published
        assert not any("UPDATE" in sql for sql in statements)
    else:
        assert not published
        assert statements[-1] == "ROLLBACK TO SAVEPOINT serial_projection"


@pytest.mark.asyncio
async def test_inherited_run_publishes_index_without_rewriting_mutations(monkeypatch):
    archive = DistributedMysqlSessionArchive("mysql://unused/test")
    cursor = AsyncMock()
    compact = {
        "sessions": [{"owner": {}, "revision": 140, "revision_sequences": {"140": 50}}],
        "runs": [{"run_id": "inherited", "concurrency_mode": "serial", "state": "failed"}],
    }
    writes = AsyncMock(return_value=True)
    monkeypatch.setattr(archive, "_try_compaction_update", writes)
    monkeypatch.setattr(archive, "_fold_segment", AsyncMock())
    assert await archive._publish_segment(cursor, "sid", 1, 140, compact, projection_only=True)
    archive._fold_segment.assert_not_awaited()
    assert writes.await_count == 2
    assert all("derived_state" in call.args[1] for call in writes.await_args_list)
