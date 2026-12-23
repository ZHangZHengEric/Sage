"""Slow archive reads must not own the Session writer's distributed guard."""
import asyncio
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest
import pytest_asyncio

from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.runtime.session.plugins.mysql.archive import MysqlSessionArchive
from tests.sagents.v2.test_mysql_session_store_matrix import CONTEXT
from tests.sagents.v2.test_redis_mysql_session_store import Archive, store


@pytest_asyncio.fixture
async def readers():
    server = fakeredis.FakeServer()
    archive = Archive()
    archive._query_get_run = AsyncMock()
    archive._query_recovery_base = AsyncMock()
    archive._locate_session = AsyncMock(return_value="sid")
    values = [store(fakeredis.aioredis.FakeRedis(server=server, decode_responses=True), archive,
                    key_prefix="read-test") for _ in range(2)]
    for value in values:
        await value._ensure_ready()
        value.coordination_wait_seconds = 0.15
    try:
        yield values
    finally:
        for value in values:
            await value.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("operation", "query", "args", "kwargs"), [
    ("get_authorized_run_result", "_query_get_run_result", ("rid", CONTEXT), {}),
    ("get_authorized_run_view", "_query_get_run", ("rid", CONTEXT), {}),
    ("get_run_result", "_query_get_run_result", ("rid",), {}),
    ("get_start_command", "_query_get_start_command", ("rid",), {}),
    ("read_events", "_query_read_events", ("rid",), {"limit": 20}),
    ("read_run_history_anchor", "_query_get_run", ("rid",), {}),
    ("get_latest_checkpoint", "_query_get_latest_checkpoint", ("rid",), {}),
    ("get_checkpoint", "_query_get_checkpoint", ("ck",), {}),
    ("get_interaction", "_query_get_interaction", ("interaction",), {}),
    ("get_suspension", "_query_get_suspension", ("suspension",), {}),
    ("read_indexed_session_page", "_query_session_event_page", ("sid", CONTEXT), {"limit": 20}),
    ("read_context_canonical_run_ids", "_query_context_canonical_run_ids", ("sid",), {"through_sequence": 5}),
    ("read_interrupted_run_recovery_state", "_query_interrupted_run_recovery_state", ("rid",), {}),
])
async def test_blocked_mysql_allows_other_instance_to_claim_guard(readers, operation, query, args, kwargs):
    reader, writer = readers
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(*args, **kwargs):
        entered.set()
        await release.wait()
        return "answer"

    setattr(reader._archive, query, slow)
    task = asyncio.create_task(getattr(reader, operation)(*args, **kwargs))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        async with writer._guard("session:sid", "concurrent_write"):
            assert not task.done()
    finally:
        release.set()
        result = await task
    assert result == "answer"


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_error", [False, True])
async def test_same_revision_restore_discards_stale_answer_or_error(readers, stale_error):
    reader, writer = readers
    key = reader._session_key("sid")
    head = {"revision": "4014", "archived_revision": "4014", "commit_id": "same"}
    await writer._redis.hset(key, mapping=head)
    calls = []

    async def query(*args, **kwargs):
        calls.append(kwargs["context"])
        if len(calls) == 1:
            await writer._redis.delete(key)
            await writer._redis.hset(key, mapping=head)
            if stale_error:
                raise reader._not_found("run.not_found", "rid")
            return "obsolete"
        return "current"

    reader._archive._query_get_run_result = query
    assert await reader.get_authorized_run_result("rid", CONTEXT) == "current"
    assert calls == [CONTEXT, CONTEXT]


@pytest.mark.asyncio
async def test_tombstone_during_read_never_returns_old_result(readers):
    reader, writer = readers

    async def query(*args, **kwargs):
        await writer._redis.hset(writer._session_key("sid"), "deleted", "1")
        return "obsolete"

    reader._archive._query_get_run_result = AsyncMock(side_effect=query)
    with pytest.raises(SageV2Error) as failure:
        await reader.get_authorized_run_result("rid", CONTEXT)
    assert failure.value.info.code == "run.not_found"
    reader._archive._query_get_run_result.assert_awaited_once()


@pytest.mark.asyncio
async def test_churn_has_a_bounded_retry_and_cancellation_leaves_no_guard(readers):
    reader, writer = readers

    async def churn(*args, **kwargs):
        await writer._redis.hincrby(writer._session_key("sid"), "generation", 1)
        return "obsolete"

    reader._archive._query_get_run = AsyncMock(side_effect=churn)
    with pytest.raises(SageV2Error) as failure:
        await reader.get_authorized_run_view("rid", CONTEXT)
    assert failure.value.info.code == "runtime.coordination_busy"
    assert failure.value.info.retryable
    assert reader._archive._query_get_run.await_count == 2
    entered = asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    reader._archive._query_get_run = blocked
    task = asyncio.create_task(reader.get_authorized_run_view("rid", CONTEXT))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with writer._guard("session:sid"):
        assert not reader._guards.get()


@pytest.mark.asyncio
async def test_mysql_owner_uses_latest_delta_and_only_reads_base_for_missing_path():
    archive = MysqlSessionArchive("mysql://unused/test")
    cursor = AsyncMock()
    owner = CONTEXT.actor.model_dump_json()
    cursor.fetchone.side_effect = [None, (owner,), None, ("null",), None, (None,), (owner,)]
    assert await archive._read_session_owner(cursor, "sid") == CONTEXT.actor
    assert await archive._read_session_owner(cursor, "sid") is None
    assert await archive._read_session_owner(cursor, "sid") == CONTEXT.actor
    statements = [call.args[0] for call in cursor.execute.await_args_list]
    assert all("compact_state" not in sql for sql in statements[:6])
    assert "compact_state" in statements[6]


@pytest.mark.asyncio
async def test_context_stream_reopens_changed_snapshot_before_exposing_pages(readers):
    reader, writer = readers
    key = reader._session_key("sid")
    closed = []
    opened = []

    async def pages(*args):
        attempt = len(opened)
        opened.append(attempt)
        try:
            if not attempt:
                await writer._redis.hset(key, mapping={"revision": "8", "archived_revision": "8"})
            yield (attempt, 1)
            await writer._redis.hset(key, mapping={"revision": "9", "archived_revision": "9"})
            yield (attempt, 2)
        finally:
            closed.append(attempt)

    reader._archive._query_context_event_pages = pages
    result = [page async for page in reader.iter_context_session_event_pages("sid", through_sequence=9, page_size=1)]
    assert result == [(1, 1), (1, 2)]
    assert opened == closed == [0, 1]


@pytest.mark.asyncio
async def test_unarchived_or_missing_resident_head_never_serves_stale_sql(readers):
    reader, writer = readers
    key = reader._session_key("sid")
    await writer._redis.hset(key, mapping={"revision": "9", "archived_revision": "8"})
    assert await reader.get_authorized_run_view("rid", CONTEXT) is None
    await writer._redis.sadd(writer._key("resident"), "sid")
    await writer._redis.delete(key)
    assert await reader.get_authorized_run_view("rid", CONTEXT) is None
    reader._archive._query_get_run.assert_not_awaited()
