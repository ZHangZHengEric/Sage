"""Single-process SDK assembly with a Redis queue and local long-term memory."""

import asyncio
import os
from unittest.mock import AsyncMock
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import fakeredis
from fakeredis.aioredis import FakeRedis
import pytest
from redis.asyncio import Redis

from sagents.v2 import ActorRef, RequestContext, StartRun
from sagents.v2.composition.defaults import default_runtime
from sagents.v2.contracts.commands import InputItem
from sagents.v2.contracts.common import utc_now
from sagents.v2.contracts.items import TextBlock
from sagents.v2.contracts.principals import PrincipalType
from sagents.v2.contracts.run_state import RunState, TERMINAL_RUN_STATES
from sagents.v2.memory.contracts import MemoryQuery, MemoryRecord, MemoryScope
from sagents.v2.model.contracts import ModelEventKind, ModelResponse, ModelStreamEvent
from sagents.v2.package.manifest.runtime import CapabilitySelection
from sagents.v2.package.presets import BuiltinPackageFactory
from sagents.v2.testing.plugins import ScriptedModelProvider, ScriptedModelStep
from tests.sagents.v2.model_fixture import TEST_MODELS
from tests.sagents.v2.sdk_fixture import build_registered_app


@pytest.fixture(params=["fake", "live"])
async def redis_postgres(request, monkeypatch):
    schema = "sdk_restart_" + uuid4().hex[:12]
    namespace = f"sage:test:{{{schema}}}"
    if request.param == "fake":
        pytest.importorskip("psycopg")
        from sagents.v2.runtime.session.plugins.postgres.redis import _RedisPostgresPersistence
        from tests.sagents.v2.test_distributed_redis_mysql_session_store import Archive

        server, archive = fakeredis.FakeServer(), Archive()

        def redis_client(*args, **kwargs):
            client = FakeRedis(server=server, decode_responses=True)
            client.info = AsyncMock(return_value={"maxmemory_policy": "noeviction", "aof_enabled": 1})
            return client

        monkeypatch.setattr(Redis, "from_url", redis_client)
        monkeypatch.setattr(_RedisPostgresPersistence, "_archive_type", lambda *args, **kwargs: archive)
        yield "redis://unused/0", "postgresql://unused/test", namespace
        return

    redis_url = os.environ.get("SAGE_V2_TEST_REDIS_URL")
    dsn = os.environ.get("SAGE_V2_TEST_POSTGRES_DSN")
    if not redis_url or not dsn:
        pytest.skip("set Redis and PostgreSQL test URLs for the live SDK restart test")

    psycopg = pytest.importorskip("psycopg")
    from psycopg import sql

    parsed = urlsplit(dsn)
    options = dict(parse_qsl(parsed.query))
    options["options"] = (options.get("options", "") + f" -csearch_path={schema}").strip()
    isolated_dsn = urlunsplit(parsed._replace(query=urlencode(options)))
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as connection:
        await connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            yield redis_url, isolated_dsn, namespace
        finally:
            try:
                async with Redis.from_url(redis_url) as redis:
                    keys = [key async for key in redis.scan_iter(match=namespace + ":*")]
                    if keys:
                        await redis.delete(*keys)
            finally:
                await connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


async def test_single_instance_redis_restores_queued_run_and_local_memory(tmp_path, redis_postgres):
    redis_url, dsn, namespace = redis_postgres
    runtime = default_runtime(tmp_path)
    runtime = runtime.model_copy(update={"state_root": str(tmp_path), "capabilities": {
        **runtime.capabilities,
        "execution.scheduler": CapabilitySelection(plugin="sage.scheduler.redis-distributed", config={
            "redis_url": redis_url, "key_prefix": namespace + ":scheduler", "max_concurrent_runs": 1,
        }),
        "session.store": CapabilitySelection(plugin="sage.session.redis-postgres", config={
            "redis_url": redis_url, "key_prefix": namespace + ":sessions", "dsn": dsn,
        }),
        "agent.continuation-policy": CapabilitySelection(plugin="sage.agent.continuation.deterministic"),
    }})
    actor = ActorRef(principal_id="user", principal_type=PrincipalType.USER, tenant_id="tenant")
    context = RequestContext(actor=actor)
    scope = MemoryScope(tenant_id=actor.tenant_id, principal_id=actor.principal_id, workspace_id="assistant")
    package = BuiltinPackageFactory.create("assistant", package_id="test.redis-restart")
    app = await build_registered_app(
        tmp_path, models=TEST_MODELS, model=ScriptedModelProvider(()),
        runtime=runtime.model_copy(update={"start_workers": False}),
    )
    try:
        assert app.service("execution.scheduler").plugin_id == "sage.scheduler.redis-distributed"
        assert app.service("execution.job-runtime").plugin_id == "sage.job.ephemeral"
        now = utc_now()
        memory = MemoryRecord(
            memory_id="preference", scope=scope, content="Prefer concise responses",
            created_at=now, updated_at=now,
        )
        assert (await app.service("memory.provider").remember(memory)).created
        agent = await app.load_agent(package)
        # Persist the accepted Run before the scheduler handoff.
        pending = await app.runtime.start_run(StartRun(
            agent_id=agent.id, resolved_spec_hash=agent.composition_hash,
            input=(InputItem(role="user", content=(TextBlock(text="hello"),)),),
            idempotency_key="restart-queued",
        ), context)
        assert pending.state == RunState.QUEUED
    finally:
        await app.close()

    completion = ModelStreamEvent(
        kind=ModelEventKind.COMPLETED,
        response=ModelResponse(response_id="recovered", text="Hello", finish_reason="stop"),
    )
    model = ScriptedModelProvider((ScriptedModelStep(events=(completion,)),))
    app = await build_registered_app(tmp_path, models=TEST_MODELS, model=model, runtime=runtime)
    try:
        hits = await app.service("memory.provider").recall(MemoryQuery(scope=scope, text="concise"))
        assert [hit.record.memory_id for hit in hits] == ["preference"]
        async with asyncio.timeout(8):
            while (run := await app.runtime.get_run(pending.run_id)).state not in TERMINAL_RUN_STATES:
                await asyncio.sleep(0.02)
        assert run.state == RunState.COMPLETED
        assert run.resolved_spec_hash == pending.resolved_spec_hash
        assert [request.run_id for request in model.requests] == [pending.run_id]
    finally:
        await app.close()
