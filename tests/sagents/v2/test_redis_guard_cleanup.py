"""Shared Redis storage must settle guard cleanup before cancellation escapes."""

import asyncio

import fakeredis.aioredis
import pytest

from sagents.v2.runtime.distributed.redis_coordination import RedisGuard


async def test_repeated_cancellation_does_not_leave_a_live_session_guard():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = redis.pipeline

    def pipeline(*args, **kwargs):
        pipe = original(*args, **kwargs)
        original_execute = pipe.execute

        async def execute(*args, **kwargs):
            cleaning.set()
            await release.wait()
            return await original_execute(*args, **kwargs)

        pipe.execute = execute
        return pipe

    redis.pipeline = pipeline

    async def operation():
        async with RedisGuard(redis, "guard", ttl_seconds=30):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(operation())
    await entered.wait()
    task.cancel()
    await cleaning.wait()
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not await redis.exists("guard")
    await redis.aclose()


async def test_guard_release_retries_watch_race_and_never_deletes_a_successor():
    from redis.exceptions import WatchError

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    original = redis.pipeline
    raced = False

    def pipeline(*args, **kwargs):
        pipe = original(*args, **kwargs)
        original_execute = pipe.execute

        async def execute(*args, **kwargs):
            nonlocal raced
            if not raced:
                raced = True
                raise WatchError("TTL renewal raced with release")
            return await original_execute(*args, **kwargs)

        pipe.execute = execute
        return pipe

    async with RedisGuard(redis, "guard", ttl_seconds=30):
        redis.pipeline = pipeline
    assert raced
    assert not await redis.exists("guard")
    async with RedisGuard(redis, "guard", ttl_seconds=30):
        await redis.set("guard", "successor")
    assert await redis.get("guard") == "successor"
    await redis.aclose()


async def test_timeout_identifies_holder_and_release_timings_without_exposing_token(monkeypatch):
    from unittest.mock import MagicMock
    from sagents.v2.contracts.errors import SageV2Error
    from sagents.v2.runtime.distributed import redis_coordination

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    logs = MagicMock()
    monkeypatch.setattr(redis_coordination, "get_logger", lambda _: logs)
    async with RedisGuard(redis, "guard", operation="commit_run", identity="session:one") as owner:
        async with asyncio.timeout(2):
            with pytest.raises(SageV2Error) as failure:
                async with RedisGuard(redis, "guard", operation="publish_stream_preview",
                                      identity="session:one", wait_seconds=0.12):
                    pytest.fail("contender acquired a held guard")
        assert failure.value.info.code == "runtime.coordination_busy"
    timeout = logs.warning.call_args.kwargs
    released = logs.info.call_args.kwargs
    assert timeout["guard"] == released["guard"] == "session:one"
    assert timeout["holder_operation"] == released["operation"] == "commit_run"
    assert timeout["operation"] == "publish_stream_preview"
    assert timeout["holder_id"] == released["holder_id"]
    assert released["held_ms"] >= timeout["wait_ms"] >= 120
    assert owner.token not in str(logs.mock_calls)
    await redis.aclose()
