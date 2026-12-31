
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from typing import Iterable

from unittest.mock import _Call

from copy import deepcopy
from contextlib import asynccontextmanager
import asyncio
import threading
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest

from sagents.v2.contracts.run_state import RunState
from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.runtime.session.plugins.mysql.redis import RedisMysqlSessionStore
from tests.sagents.v2.test_mysql_session_store_matrix import command, CONTEXT


class Archive:
    def __init__(self):
        self.states = {}
        self.writes = 0
        self.fail = False
        self.attachments = {}
        self._session_guards = {}

    @asynccontextmanager
    async def session_guard(self, sid):
        lock = self._session_guards.setdefault(sid, asyncio.Lock())
        async with lock:
            yield

    async def _fetch_session(self, sid):
        return deepcopy(self.states.get(sid))

    async def _fetch_sessions(self, session_ids):
        return {sid: deepcopy(self.states[sid]) for sid in session_ids if sid in self.states}

    async def revision(self, sid):
        state = self.states.get(sid)
        return None if state is None else state["sessions"][0]["revision"]

    async def revisions(self, session_ids):
        return {sid: self.states[sid]["sessions"][0]["revision"]
                for sid in session_ids if sid in self.states}

    async def archive_batch(self, sid, mutations):
        from sagents.v2.runtime.session.plugins.mysql.state import _MysqlSessionState
        if self.fail:
            raise OSError("mysql unavailable")
        rows = [(revision, encoded) for revision, encoded in mutations
                if revision > self.states[sid]["sessions"][0]["revision"]]
        if rows:
            import json
            sequence = json.loads(rows[-1][1])["upserts"]["sessions"][0]["last_sequence"]
            self.states[sid] = _MysqlSessionState._replay_mutations(
                self.states[sid], rows, rows[-1][0], sequence)

    async def archive_attachments(self, sid, attachments):
        self.attachments.update({(sid, key): value for key, value in attachments.items()})

    async def archived_attachment_ids(self, sid, candidates):
        return {identity for identity in candidates if (sid, identity) in self.attachments}

    async def archive_session(self, payload, attachments):
        if self.fail:
            raise OSError("mysql unavailable")
        sid = payload["sessions"][0]["session_id"]
        previous = self.states.get(sid)
        if previous is None or previous["sessions"][0]["revision"] < payload["sessions"][0]["revision"]:
            self.states[sid] = deepcopy(payload)
            self.attachments.update({(sid, key): value for key, value in attachments.items()})
            self.writes += 1

    async def _read_start_lookup(self, command, context):
        return None

    async def _locate_session(self, kind, identity):
        return next((sid for sid, state in self.states.items()
                     if any(row.get(kind) == identity for row in state["runs"])), None)

    async def _list_descendant_ids(self, sid):
        return []

    async def list_workspace_descendant_ids(self, session_ids):
        return [child for sid in session_ids for child in await self._list_descendant_ids(sid)]

    async def delete_archived_sessions(self, ids):
        for sid in ids:
            self.states.pop(sid, None)

    async def close(self):
        pass

    async def _read_attachment_bytes(self, sid, identity):
        return self.attachments[(sid, identity)]


STORE_CLASS = RedisMysqlSessionStore
STORE_DSN = "mysql://unused/test"


@pytest.fixture(params=["mysql", "postgres"], autouse=True)
def redis_sql_backend(request, monkeypatch):
    if request.param == "postgres":
        from sagents.v2.runtime.session.plugins.postgres.redis import RedisPostgresSessionStore
        monkeypatch.setattr(__import__(__name__, fromlist=["STORE_CLASS"]), "STORE_CLASS", RedisPostgresSessionStore)
        monkeypatch.setattr(__import__(__name__, fromlist=["STORE_DSN"]), "STORE_DSN", "postgresql://unused/test")


def store(redis, archive, *, background=False, key_prefix=None):
    redis.info = AsyncMock(side_effect=lambda section: {"maxmemory_policy": "noeviction", "aof_enabled": 1})
    factory, dsn = STORE_CLASS, STORE_DSN
    options = {}
    if getattr(archive, "backend", None) == "postgres":
        from sagents.v2.runtime.session.plugins.postgres.redis import RedisPostgresSessionStore
        factory, dsn = RedisPostgresSessionStore, archive.dsn
        options["table_prefix"] = archive.table_prefix
    value = factory(dsn, **options, redis_url="redis://unused/0",
                                   archive_interval_seconds=3600, key_prefix=key_prefix)
    value._redis = redis
    value._archive = archive
    if not background:
        async def idle():
            await asyncio.Event().wait()
        value._archive_loop = idle
    return value


async def transition(value, created, target, key):
    current = await value.get_run(created.handle.run_id)
    return await value.commit_run(run_id=current.run_id, expected_revision=current.revision,
        expected_states={current.state}, new_state=target, drafts=(), context=CONTEXT,
        idempotency_key=key)


@pytest.mark.asyncio
async def test_running_writes_only_redis_and_terminal_run_archives_once():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    value = store(redis, archive)
    created = await value.create_run(command(), CONTEXT)
    await transition(value, created, RunState.RUNNING, "running")
    assert archive.writes == 0
    await value.archive_pending()
    assert archive.writes == 0
    await transition(value, created, RunState.CANCELLED, "cancel")
    await value.archive_pending()
    assert archive.writes == 1
    assert archive.states[created.handle.session_id]["runs"][0]["state"] == "cancelled"
    await value.archive_pending()
    assert archive.writes == 1
    await value.close()


@pytest.mark.asyncio
async def test_conditional_delete_checks_incarnation_and_actor_under_redis_guards():
    from datetime import timedelta
    value = store(fakeredis.aioredis.FakeRedis(decode_responses=True), Archive())
    try:
        created = await value.create_run(command(), CONTEXT)
        await transition(value, created, RunState.CANCELLED, "cancel")
        session = await value.get_session(created.handle.session_id)
        wrong = session.model_copy(update={"created_at":session.created_at-timedelta(seconds=1)})
        with pytest.raises(SageV2Error) as stale:
            await value.delete_session(session.session_id,context=CONTEXT,expected_sessions=(wrong,))
        assert stale.value.info.code == "session.deletion_changed"
        stranger = CONTEXT.model_copy(update={"actor":CONTEXT.actor.model_copy(update={"principal_id":"stranger"})})
        with pytest.raises(SageV2Error):
            await value.delete_session(session.session_id,context=stranger,expected_sessions=(session,))
        assert await value.get_session(session.session_id)
        await value.delete_session(session.session_id,context=CONTEXT,expected_sessions=(session,))
        with pytest.raises(SageV2Error):
            await value.get_session(session.session_id)
    finally:
        await value.close()


@pytest.mark.asyncio
async def test_pending_archive_rechecks_each_session_and_preserves_all_states():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    value = store(redis, archive)
    expected = {}
    for i in range(3):
        created = await value.create_run(command(f"start-{i}"), CONTEXT)
        await transition(value, created, RunState.CANCELLED, f"cancel-{i}")
        expected[created.handle.session_id] = await value.export_session_state(created.handle.session_id)
    archive.revision = AsyncMock(wraps=archive.revision)
    archive.revisions = AsyncMock(wraps=archive.revisions)
    original = redis.execute_command
    individual_reads = []

    async def command_call(*args, **kwargs):
        if args[0] in {"HMGET", "HGETALL"}:
            individual_reads.append(args)
        return await original(*args, **kwargs)

    redis.execute_command = command_call
    try:
        await value.archive_pending()
        assert archive.states == expected
        assert {call.args[0] for call in archive.revision.await_args_list} == set(expected)
        archive.revisions.assert_not_awaited()
        assert individual_reads  # Re-read after acquiring the Session guard.
    finally:
        redis.execute_command = original
        await value.close()


@pytest.mark.asyncio
async def test_corrupt_pending_session_does_not_block_other_sessions_archiving():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    value = store(redis, archive)
    broken = await value.create_run(command("broken"), CONTEXT)
    good = await value.create_run(command("good"), CONTEXT)
    for created in (broken, good):
        await transition(value, created, RunState.CANCELLED, "cancel")
    await redis.hdel(value._session_key(broken.handle.session_id), "base")
    try:
        await value.archive_pending()
        assert set(archive.states) == {good.handle.session_id}
        assert await redis.smembers(value._key("pending")) == {broken.handle.session_id}
    finally:
        await value.close()


@pytest.mark.asyncio
async def test_mysql_outage_keeps_terminal_events_and_retries_after_restart():
    server = fakeredis.FakeServer()
    archive = Archive()
    value = store(fakeredis.aioredis.FakeRedis(server=server, decode_responses=True), archive)
    created = await value.create_run(command(), CONTEXT)
    await transition(value, created, RunState.CANCELLED, "cancel")
    archive.fail = True
    await value.archive_pending()
    assert (await value.get_run(created.handle.run_id)).state == RunState.CANCELLED
    await value.close()

    reopened = store(fakeredis.aioredis.FakeRedis(server=server, decode_responses=True), archive)
    assert (await reopened.get_run(created.handle.run_id)).state == RunState.CANCELLED
    assert (await reopened.create_run(command(), CONTEXT)).duplicate
    archive.fail = False
    await reopened.archive_pending()
    assert archive.writes == 1
    await reopened.close()


@pytest.mark.asyncio
async def test_background_worker_archives_without_blocking_terminal_commit():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    entered, release = asyncio.Event(), asyncio.Event()
    original = archive.archive_session
    async def blocked(payload, attachments):
        entered.set()
        await release.wait()
        await original(payload, attachments)
    archive.archive_session = blocked
    value = store(redis, archive, background=True)
    created = await value.create_run(command(), CONTEXT)
    await asyncio.wait_for(transition(value, created, RunState.CANCELLED, "cancel"), 1)
    await asyncio.wait_for(entered.wait(), 1)
    assert archive.writes == 0
    release.set()
    await value.archive_pending()
    assert archive.writes == 1
    await value.close()


@pytest.mark.asyncio
async def test_following_run_after_serialized_archive_stays_resident_without_ttl():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    value = store(redis, archive)
    created = await value.create_run(command(), CONTEXT)
    await transition(value, created, RunState.CANCELLED, "cancel")
    entered, release = asyncio.Event(), asyncio.Event()
    original = archive.archive_session
    async def blocked(payload, attachments):
        entered.set()
        await release.wait()
        await original(payload, attachments)
    archive.archive_session = blocked
    task = asyncio.create_task(value.archive_pending())
    await asyncio.wait_for(entered.wait(), 1)
    sid = created.handle.session_id
    following_task = asyncio.create_task(value.create_run(command("next").model_copy(update={"session_id": sid}), CONTEXT))
    release.set()
    await task
    following = await following_task
    await transition(value, following, RunState.RUNNING, "next-running")
    assert await redis.ttl(value._session_key(sid)) == -1
    await value.archive_pending()
    assert (await value.get_run(following.handle.run_id)).state == RunState.RUNNING
    assert await redis.sismember(value._key("resident"), sid)
    assert await redis.ttl(value._session_key(sid)) == -1
    await value.close()


@pytest.mark.asyncio
async def test_expired_archived_cache_can_accept_following_run_and_preserve_history():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    value = store(redis, archive)
    created = await value.create_run(command(), CONTEXT)
    await transition(value, created, RunState.CANCELLED, "cancel")
    await value.archive_pending()
    sid = created.handle.session_id
    assert await redis.ttl(value._session_key(sid)) > 0
    await redis.delete(value._session_key(sid))
    following = await value.create_run(command("next").model_copy(update={"session_id": sid}), CONTEXT)
    runs = await value.list_session_runs(sid)
    assert [run.state for run in runs] == [RunState.CANCELLED, RunState.QUEUED]
    assert (await value.get_start_command(created.handle.run_id)).idempotency_key == "start_1"
    assert (await value.get_run(following.handle.run_id)).state == RunState.QUEUED
    await value.close()


@pytest.mark.asyncio
async def test_missing_unarchived_redis_state_never_falls_back_to_old_mysql():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    value = store(redis, archive)
    created = await value.create_run(command(), CONTEXT)
    sid = created.handle.session_id
    await redis.delete(value._session_key(sid))
    with pytest.raises(SageV2Error, match="Unarchived"):
        await value.export_session_state(sid)
    with pytest.raises(SageV2Error, match="Unarchived"):
        await value._fetch_sessions([sid])
    await value.close()


@pytest.mark.asyncio
async def test_batch_session_fetch_keeps_hot_authority_and_seeds_cold_before_next_commit():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    value = store(redis, archive)
    try:
        hot = await value.create_run(command('hot'), CONTEXT)
        cold = await value.create_run(command('cold'), CONTEXT)
        deleted = await value.create_run(command('deleted'), CONTEXT)
        await transition(value, cold, RunState.CANCELLED, 'cold-cancel')
        await transition(value, deleted, RunState.CANCELLED, 'deleted-cancel')
        await value.archive_pending()
        expected = {created.handle.session_id: await value.export_session_state(created.handle.session_id)
                    for created in (hot, cold)}
        await redis.delete(value._session_key(cold.handle.session_id))
        await redis.hset(value._session_key(deleted.handle.session_id), mapping={'deleted': '1'})
        for created in (hot, cold, deleted):
            value._evict_session_locked(created.handle.session_id)
        original = value._fetch_session
        value._fetch_session = AsyncMock(side_effect=AssertionError('batch called single-session fetch'))
        archive._fetch_session = AsyncMock(side_effect=AssertionError('batch issued single-session SQL'))
        archive._fetch_sessions = AsyncMock(wraps=archive._fetch_sessions)
        assert await value._fetch_sessions([*expected, deleted.handle.session_id, 'missing']) == expected
        archive._fetch_sessions.assert_awaited_once()
        assert set(cast('_Call', archive._fetch_sessions.await_args).args[0]) == {cold.handle.session_id, 'missing'}
        async with value._session_cache.operation():
            await value._ensure_sessions_loaded([*expected, deleted.handle.session_id])
            assert set(value._sessions) == set(expected)
            assert len(value._runs) == 2
        value._fetch_session = original
        following = await value.create_run(command('next').model_copy(update={'session_id': cold.handle.session_id}), CONTEXT)
        assert (await value.get_run(following.handle.run_id)).state == RunState.QUEUED
        assert len(await value.list_session_runs(cold.handle.session_id)) == 2
    finally:
        await value.close()


@pytest.mark.asyncio
async def test_attachment_bytes_survive_reopen_and_cold_mysql_read():
    server = fakeredis.FakeServer()
    archive = Archive()
    redis = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    value = store(redis, archive)
    created = await value.create_run(command(), CONTEXT)
    sid = created.handle.session_id
    async def content():
        yield b"\x00binary\xff"
    await value.put_attachment(sid, artifact_id="image", media_type="image/jpeg", content=content(), context=CONTEXT)
    await transition(value, created, RunState.CANCELLED, "cancel")
    await value.archive_pending()
    await redis.delete(value._session_key(sid), value._key(f"attachments:{sid}"))
    await value.close()
    reopened = store(fakeredis.aioredis.FakeRedis(server=server, decode_responses=True), archive)
    _, chunks = await reopened.get_attachment(sid, "image", context=CONTEXT)
    assert b"".join([chunk async for chunk in chunks]) == b"\x00binary\xff"
    await reopened.close()


@pytest.mark.asyncio
async def test_delete_is_authoritative_during_mysql_outage_and_retried_on_reopen():
    server = fakeredis.FakeServer()
    archive = Archive()
    value = store(fakeredis.aioredis.FakeRedis(server=server, decode_responses=True), archive)
    created = await value.create_run(command(), CONTEXT)
    await transition(value, created, RunState.CANCELLED, "cancel")
    await value.archive_pending()
    original = archive.delete_archived_sessions
    async def fail(ids):
        raise OSError("offline")
    archive.delete_archived_sessions = fail
    await value.delete_session(created.handle.session_id)
    await value.archive_pending()
    assert created.handle.session_id in archive.states
    with pytest.raises(SageV2Error):
        await value.get_run(created.handle.run_id)
    await value.close()
    reopened = store(fakeredis.aioredis.FakeRedis(server=server, decode_responses=True), archive)
    with pytest.raises(SageV2Error):
        await reopened.get_session(created.handle.session_id)
    archive.delete_archived_sessions = original
    await reopened.archive_pending()
    assert created.handle.session_id not in archive.states
    await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("key_prefix", [None, "previous-single-writer-namespace"])
async def test_namespace_allows_multiple_live_writers_and_refreshes_shared_state(key_prefix):
    server = fakeredis.FakeServer()
    archive = Archive()
    first = store(fakeredis.aioredis.FakeRedis(server=server, decode_responses=True), archive, key_prefix=key_prefix)
    second = store(fakeredis.aioredis.FakeRedis(server=server, decode_responses=True), archive, key_prefix=key_prefix)
    if key_prefix is not None:
        assert first.key_prefix == second.key_prefix == key_prefix
    try:
        created = await first.create_run(command(), CONTEXT)
        assert (await second.get_run(created.handle.run_id)).state == RunState.QUEUED
        await transition(second, created, RunState.RUNNING, "running")
        assert (await first.get_run(created.handle.run_id)).state == RunState.RUNNING
    finally:
        await second.close()
        await first.close()








@pytest.mark.asyncio
@pytest.mark.parametrize("after_exec", [True, False])
async def test_ambiguous_redis_response_resolves_commit_token(after_exec):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    value = store(redis, archive)
    created = await value.create_run(command(), CONTEXT)
    original = redis.pipeline
    failed = False
    def pipeline(*args, **kwargs):
        pipe = original(*args, **kwargs)
        execute = pipe.execute
        async def fail_once(*a, **kw):
            nonlocal failed
            if not failed:
                failed = True
                if after_exec:
                    await execute(*a, **kw)
                raise OSError("lost EXEC response")
            return await execute(*a, **kw)
        pipe.execute = fail_once
        return pipe
    redis.pipeline = pipeline
    if after_exec:
        await transition(value, created, RunState.RUNNING, "running")
    else:
        with pytest.raises(OSError):
            await transition(value, created, RunState.RUNNING, "running")
    assert (await value.get_run(created.handle.run_id)).state == (RunState.RUNNING if after_exec else RunState.QUEUED)
    await value.close()


@pytest.mark.asyncio
async def test_deleted_start_key_is_reusable_before_mysql_delete_succeeds():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    value = store(redis, archive)
    created = await value.create_run(command(), CONTEXT)
    await transition(value, created, RunState.CANCELLED, "cancel")
    await value.delete_session(created.handle.session_id)
    following = await value.create_run(command(), CONTEXT)
    assert following.handle.session_id != created.handle.session_id
    await value.close()


@pytest.mark.asyncio
async def test_lost_delete_response_does_not_resurrect_deleted_memory():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, Archive())
    created = await value.create_run(command(), CONTEXT)
    await transition(value, created, RunState.CANCELLED, "cancel")
    original = redis.pipeline
    failed = False
    def pipeline(*args, **kwargs):
        pipe = original(*args, **kwargs)
        execute = pipe.execute
        async def lost(*a, **kw):
            nonlocal failed
            tombstone = any(command[0] == "HSET" and "delete_id" in command
                            for command, _ in pipe.command_stack)
            result = await execute(*a, **kw)
            if tombstone and not failed:
                failed = True
                raise TimeoutError("lost delete response")
            return result
        pipe.execute = lost
        return pipe
    redis.pipeline = pipeline
    await value.delete_session(created.handle.session_id)
    with pytest.raises(SageV2Error):
        await value.get_session(created.handle.session_id)
    await value.close()


@pytest.mark.asyncio
async def test_lost_delete_and_confirmation_response_force_resource_reload():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, Archive())
    created = await value.create_run(command(), CONTEXT)
    await transition(value, created, RunState.CANCELLED, "cancel")
    original_pipeline, original_hget = redis.pipeline, redis.hget
    failed = False
    def pipeline(*args, **kwargs):
        pipe = original_pipeline(*args, **kwargs)
        execute = pipe.execute
        async def lost(*a, **kw):
            nonlocal failed
            tombstone = any(command[0] == "HSET" and "delete_id" in command
                            for command, _ in pipe.command_stack)
            result = await execute(*a, **kw)
            if tombstone and not failed:
                failed = True
                raise TimeoutError("lost delete response")
            return result
        pipe.execute = lost
        return pipe
    async def hget(*args, **kwargs):
        if args[-1] == "delete_id":
            raise OSError("confirmation connection lost")
        return await original_hget(*args, **kwargs)
    redis.pipeline, redis.hget = pipeline, hget
    with pytest.raises(OSError):
        await value.delete_session(created.handle.session_id)
    redis.hget = original_hget
    with pytest.raises(SageV2Error):
        await value.get_run(created.handle.run_id)
    await value.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("memory,persistence", [
    ({"maxmemory_policy": "allkeys-lru"}, {"aof_enabled": 1}),
    ({"maxmemory_policy": "noeviction"}, {"aof_enabled": 0}),
])
async def test_cache_only_redis_configuration_is_rejected(memory, persistence):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, Archive())
    redis.info = AsyncMock(side_effect=lambda section: memory if section == "memory" else persistence)
    with pytest.raises(SageV2Error, match="noeviction and AOF"):
        await value.create_run(command(), CONTEXT)
    await value.close()


@pytest.mark.asyncio
async def test_stopped_redis_transaction_retries_watch_conflict():
    from redis.exceptions import WatchError
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, Archive())
    created = await value.create_run(command(), CONTEXT)
    original = redis.pipeline
    failed = False
    def pipeline(*args, **kwargs):
        pipe = original(*args, **kwargs)
        execute = pipe.execute
        async def conflict(*a, **kw):
            nonlocal failed
            if not failed:
                failed = True
                raise WatchError("lease renewal changed the watched key")
            return await execute(*a, **kw)
        pipe.execute = conflict
        return pipe
    redis.pipeline = pipeline
    await transition(value, created, RunState.RUNNING, "running")
    assert (await value.get_run(created.handle.run_id)).state == RunState.RUNNING
    await value.close()


@pytest.mark.asyncio
async def test_multiple_commits_compact_and_replay_full_event_history():
    server = fakeredis.FakeServer()
    archive = Archive()
    redis = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    value = store(redis, archive)
    value.snapshot_interval = 2
    created = await value.create_run(command(), CONTEXT)
    await transition(value, created, RunState.RUNNING, "running")
    await transition(value, created, RunState.CANCELLED, "cancel")
    before = await value.export_session_state(created.handle.session_id)
    await value.close()
    reopened = store(fakeredis.aioredis.FakeRedis(server=server, decode_responses=True), archive)
    after = await reopened.export_session_state(created.handle.session_id)
    assert before == after
    assert (await reopened.create_run(command(), CONTEXT)).duplicate
    await reopened.close()


@pytest.mark.asyncio
async def test_unfinished_run_is_recovered_from_redis_after_restart():
    server = fakeredis.FakeServer()
    archive = Archive()
    value = store(fakeredis.aioredis.FakeRedis(server=server, decode_responses=True), archive)
    created = await value.create_run(command(), CONTEXT)
    await transition(value, created, RunState.RUNNING, "running")
    await value.close()
    reopened = store(fakeredis.aioredis.FakeRedis(server=server, decode_responses=True), archive)
    runs = await reopened.list_dispatchable_runs()
    assert [row.run.run_id for row in runs] == [created.handle.run_id]
    assert archive.writes == 0
    await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["_fetch_session", "_archive_session"])
async def test_hot_session_replay_allows_redis_coordination_progress(operation, monkeypatch):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, Archive())
    created = await value.create_run(command(), CONTEXT)
    await transition(value, created, RunState.CANCELLED, "cancel")
    value.snapshot_interval = 1
    entered, release, timed_out = threading.Event(), threading.Event(), threading.Event()
    from sagents.v2.runtime.session.plugins._shared.aggregate import SessionJournalReplay

    original = SessionJournalReplay.apply_rows

    def slow_decode(replay, rows):
        entered.set()
        if not release.wait(timeout=2):
            timed_out.set()
        return original(replay, rows)

    async def renew_while_replaying():
        assert await asyncio.to_thread(entered.wait, 2)
        assert await redis.ping()
        renewed_before_replay_finished = not release.is_set() and not timed_out.is_set()
        release.set()
        return renewed_before_replay_finished

    if operation == "_fetch_session":
        monkeypatch.setattr(SessionJournalReplay, "apply_rows", slow_decode)
    else:
        decode_hot = value._decode_hot

        def slow_archive_decode(fields):
            entered.set()
            if not release.wait(timeout=2):
                timed_out.set()
            return decode_hot(fields)

        monkeypatch.setattr(value, "_decode_hot", slow_archive_decode)
    heartbeat = asyncio.create_task(renew_while_replaying())
    replay = asyncio.create_task(getattr(value, operation)(created.handle.session_id))
    try:
        renewed, _ = await asyncio.wait_for(asyncio.gather(heartbeat, replay), 5)
        assert renewed, "Session replay blocked the event loop and Redis coordination"
    finally:
        release.set()
        await asyncio.gather(heartbeat, replay, return_exceptions=True)
        await value.close()


@pytest.mark.asyncio
async def test_running_commits_append_deltas_without_rewriting_session_snapshot():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, Archive())
    value.snapshot_interval = 2
    created = await value.create_run(command(), CONTEXT)
    sid = created.handle.session_id
    key = value._session_key(sid)
    base = await redis.hget(key, "base")
    try:
        await transition(value, created, RunState.RUNNING, "running")
        await transition(value, created, RunState.CANCELLED, "cancel")

        fields = await redis.hgetall(key)
        assert fields["base"] == base, "Hot commits must not rewrite the complete Session snapshot"
        assert {"d:2", "d:3"}.issubset(fields)
        expected = await value.export_session_state(sid)
        assert await value._fetch_session(sid) == expected
    finally:
        await value.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("part_count", "delta_count", "max_round_trips"), [(64, 128, 4), (1024, 1024, 10)])
async def test_hot_snapshot_and_delta_reads_batch_round_trips_without_losing_fields(part_count, delta_count, max_round_trips):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, Archive())
    key = value._session_key("batched-read")
    parts = [f"part-{i};" for i in range(part_count)]
    fields = {"revision": str(delta_count + 1), "last_sequence": str(delta_count), "base_revision": "1",
              "base_snapshot": "batched", "base_parts": str(part_count)}
    deltas = {f"d:{i}": f"mutation-{i}" for i in range(2, delta_count + 2)}
    await redis.hset(key, mapping={**fields, **deltas})
    await redis.hset(value._key("snapshot:batched"), mapping=dict(enumerate(parts)))
    original_command, original_pipeline = redis.execute_command, redis.pipeline
    round_trips = 0

    async def command(*args, **kwargs):
        nonlocal round_trips
        round_trips += 1
        return await original_command(*args, **kwargs)

    def pipeline(*args, **kwargs):
        pipe = original_pipeline(*args, **kwargs)
        execute = pipe.execute

        async def counted_execute(*args, **kwargs):
            nonlocal round_trips
            round_trips += 1
            assert len(pipe.command_stack) <= 32
            return await execute(*args, **kwargs)

        pipe.execute = counted_execute
        return pipe

    redis.execute_command, redis.pipeline = command, pipeline
    try:
        assert await value._read_hot(key) == {**fields, **deltas, "base": "".join(parts)}
        assert round_trips <= max_round_trips
    finally:
        redis.execute_command, redis.pipeline = original_command, original_pipeline
        await value.close()


@pytest.mark.asyncio
async def test_background_snapshot_chunks_survive_resume_and_reader_compaction_race():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, Archive())
    value.snapshot_interval = 2
    value.snapshot_chunk_chars = 1024
    created = await value.create_run(command(), CONTEXT)
    await transition(value, created, RunState.RUNNING, "running")
    await transition(value, created, RunState.CANCELLED, "cancel")
    sid = created.handle.session_id
    expected = await value.export_session_state(sid)
    old_fields = await value._read_hot(value._session_key(sid))
    original = redis.pipeline
    compacted = False

    def compact_during_read(*args, **kwargs):
        pipe = original(*args, **kwargs)
        execute = pipe.execute

        async def compact_before_execute(*args, **kwargs):
            nonlocal compacted
            if not compacted and any(command[0] == "HMGET" and command[1] == value._session_key(sid)
                    and any(str(name).startswith("d:") for name in command[2:])
                    for command, _ in pipe.command_stack):
                compacted = True
                await value._compact_hot(sid, old_fields)
            return await execute(*args, **kwargs)

        pipe.execute = compact_before_execute
        return pipe

    redis.pipeline = compact_during_read
    try:
        assert await value._fetch_session(sid) == expected
        assert compacted
        await value.archive_pending()
        token = await redis.hget(value._session_key(sid), "base_snapshot")
        snapshot_key = value._key(f"snapshot:{token}")
        parts = await redis.hgetall(snapshot_key)
        assert len(parts) > 1
        assert all(len(getattr(part, 'encode')("utf-8")) <= 4096 for part in parts.values())
        assert await redis.ttl(snapshot_key) > 0
        await value.create_run(command("next").model_copy(update={"session_id": sid}), CONTEXT)
        assert await redis.ttl(snapshot_key) == -1
        assert len((await value._fetch_session(sid))["runs"]) == 2
    finally:
        redis.pipeline = original
        await value.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("history_runs", [1, 10])
async def test_archive_reads_only_pending_revisions_and_skips_large_compaction(monkeypatch, history_runs):
    from sagents.v2.runtime.session.plugins._shared import redis_archive

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    value = store(redis, archive)
    value.snapshot_interval = 1
    monkeypatch.setattr(redis_archive, "_MAX_COMPACTION_INPUT_BYTES", 1)
    try:
        sid = None
        for index in range(history_runs):
            prior = await value.create_run(
                command(f"history-{index}").model_copy(update={"session_id": sid}), CONTEXT
            )
            sid = prior.handle.session_id
            await transition(value, prior, RunState.CANCELLED, f"cancel-history-{index}")
        assert sid is not None
        created = await value.create_run(command().model_copy(update={"session_id": sid}), CONTEXT)
        await transition(value, created, RunState.RUNNING, "running")
        await redis.sadd(value._key("pending"), sid)
        await value._archive_session(sid)
        previous = await archive.revision(sid)
        assert previous is not None
        await transition(value, created, RunState.CANCELLED, "cancel")
        key = value._session_key(sid)
        current = int(await redis.hget(key, "revision"))
        assert current == previous + 1
        original_hmget = redis.hmget

        async def get_fields(name, fields):
            return await original_hmget(name, fields)

        read_fields = AsyncMock(wraps=get_fields)
        monkeypatch.setattr(redis, "hmget", read_fields)
        read_snapshot = AsyncMock(side_effect=AssertionError("already archived base was loaded"))
        monkeypatch.setattr(value, "_read_snapshot_base", read_snapshot)

        await value._archive_session(sid)

        assert await archive.revision(sid) == current
        assert await redis.hget(key, "archived_revision") == str(current)
        assert not await redis.sismember(value._key("pending"), sid)
        assert [field for call in read_fields.await_args_list if call.args[0] == key
                for field in call.args[1] if field.startswith("d:")] == [
            f"d:{revision}" for revision in range(previous + 1, current + 1)
        ]
        read_snapshot.assert_not_awaited()
    finally:
        await value.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("large", [False, True])
async def test_newly_seeded_archive_does_not_download_the_same_snapshot_again(monkeypatch, large):
    from sagents.v2.runtime.session.plugins._shared import aggregate

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    value = store(redis, archive)
    value.snapshot_chunk_chars = 128
    if large:
        monkeypatch.setattr(aggregate, "_LARGE_AGGREGATE_EVENT_COUNT", 1)
    try:
        created = await value.create_run(command(), CONTEXT)
        sid = created.handle.session_id
        await transition(value, created, RunState.CANCELLED, "cancel")
        await value._archive_session(sid)
        payload = await archive._fetch_session(sid)
        await redis.delete(value._session_key(sid))
        reread = AsyncMock(side_effect=AssertionError("downloaded the newly seeded snapshot"))
        monkeypatch.setattr(value, "_read_hot", reread)

        assert await value._seed_archived_session(sid, payload) is payload
        reread.assert_not_awaited()
        token = await redis.hget(value._session_key(sid), "base_snapshot")
        chunks = await redis.hgetall(value._key(f"snapshot:{token}"))
        assert "".join(chunks[str(index)] for index in range(len(chunks))) == aggregate._json(payload)
    finally:
        await value.close()


@pytest.mark.asyncio
async def test_exact_run_reads_sql_only_when_redis_has_no_newer_revision():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    writer = store(redis, archive)
    reader = store(redis, archive)
    try:
        created = await writer.create_run(command(), CONTEXT)
        sid, rid = created.handle.session_id, created.handle.run_id
        expected = await writer.get_run(rid)
        archived_read = AsyncMock(return_value=expected)
        archive._query_get_run = archived_read
        from sagents.v2.runtime.session.access import AuthorizedSessionAccess
        access = AuthorizedSessionAccess(reader)
        await redis.sadd(writer._key("pending"), sid)
        await writer._archive_session(sid)

        assert await access.get_run(rid, CONTEXT) == expected
        archived_read.assert_awaited_once_with(rid, context=CONTEXT)
        assert sid not in reader._loaded_session_ids

        await transition(writer, created, RunState.RUNNING, "start-after-archive")
        assert (await access.get_run(rid, CONTEXT)).state == RunState.RUNNING
        assert archived_read.await_count == 1
    finally:
        await reader.close()
        await writer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("redis_has_delta", [False, True])
async def test_cold_writer_defers_archived_terminal_events_without_rewriting_redis_snapshot(
    monkeypatch, redis_has_delta,
):
    from sagents.v2.runtime.session.plugins._shared import redis_persistence

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    first, cold = store(redis, archive), store(redis, archive)
    try:
        old = await first.create_run(command(), CONTEXT)
        sid, old_id = old.handle.session_id, old.handle.run_id
        await transition(first, old, RunState.CANCELLED, "old-finished")
        old_events = await first.read_events(old_id)
        await first._archive_session(sid)

        async def install_view(session_id):
            payload = deepcopy(archive.states[session_id])
            payload["run_events"].pop(old_id)
            payload["_deferred_run_events"] = [old_id]
            return payload

        archive._fetch_session_for_install = install_view
        if redis_has_delta:
            active = await first.create_run(command().model_copy(update={
                "session_id": sid, "idempotency_key": "advance-hot",
            }), CONTEXT)
        monkeypatch.setattr(redis_persistence, "_LARGE_AGGREGATE_EVENT_COUNT", 1)
        cold._read_snapshot_base = AsyncMock(side_effect=AssertionError("loaded archived Redis snapshot"))
        if redis_has_delta:
            chosen = active
        else:
            chosen = await cold.create_run(command().model_copy(update={
                "session_id": sid, "idempotency_key": "cold-create",
            }), CONTEXT)
        restarted = await cold.get_run(chosen.handle.run_id)
        assert restarted.state == RunState.QUEUED
        assert cold._deferred_run_events[sid] == {old_id}
        assert not cold._run_events[old_id]
        assert (await cold.get_run(old_id)).last_run_sequence == len(old_events)
        assert old_id not in cold._persisted_run_sequences
        await transition(cold, chosen, RunState.RUNNING, "cold-execution")
        cold._read_snapshot_base.assert_not_awaited()
        # A worker with the old read path still replays the whole original log.
        archive._fetch_session_for_install = None
        reader = store(redis, archive)
        try:
            assert await reader.read_events(old_id) == old_events
            assert (await reader.get_run(chosen.handle.run_id)).state == RunState.RUNNING
        finally:
            await reader.close()
    finally:
        await cold.close()
        await first.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("run_already_archived", [False, True])
async def test_read_interrupted_run_combines_archived_head_and_redis_deltas(run_already_archived):
    from sagents.v2.contracts.checkpoint import Checkpoint
    from sagents.v2.contracts.common import utc_now

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    writer, reader = store(redis, archive), store(redis, archive)
    try:
        initial = await writer.create_run(command(), CONTEXT)
        sid = initial.handle.session_id
        if not run_already_archived:
            await transition(writer, initial, RunState.CANCELLED, "finish-archive-base")
        await redis.sadd(writer._key("pending"), sid)
        await writer._archive_session(sid)
        if run_already_archived:
            selected = initial
        else:
            selected = await writer.create_run(command().model_copy(update={
                "session_id": sid, "idempotency_key": "start-after-archive",
            }), CONTEXT)
        rid = selected.handle.run_id
        base = archive.states[sid]
        base_run = next((row for row in base["runs"] if row["run_id"] == rid), None)
        archive._query_recovery_base = AsyncMock(return_value=(
            base["sessions"][0]["revision"], deepcopy(base_run), None,
        ))
        reader._fetch_session = AsyncMock(side_effect=AssertionError("materialized whole Session"))
        checkpoint = Checkpoint(
            checkpoint_id="recovery-from-redis-delta", checkpoint_codec_version="test",
            session_id=sid, run_id=rid,
            run_sequence=(await writer.get_run(rid)).last_run_sequence,
            session_revision=selected.handle.accepted_session_revision,
            state={"valid": True}, resolved_spec_hash="sha256:spec", created_at=utc_now(),
        )
        current = await writer.commit_run(
            run_id=rid, expected_revision=selected.handle.run_revision,
            expected_states={RunState.QUEUED}, new_state=RunState.RUNNING,
            drafts=(), context=CONTEXT, idempotency_key="latest-checkpoint",
            checkpoint=checkpoint,
        )
        recovered = await reader.read_interrupted_run_recovery_state(rid)
        assert recovered is not None
        assert recovered.run == current.run
        assert recovered.command == await writer.get_start_command(rid)
        assert recovered.checkpoint == checkpoint
        reader._fetch_session.assert_not_awaited()
        replacement = checkpoint.model_copy(update={"checkpoint_id": "replacement-from-redis-delta"})
        current = await writer.commit_run(
            run_id=rid, expected_revision=current.run.revision,
            expected_states={RunState.RUNNING}, new_state=RunState.RUNNING,
            drafts=(), context=CONTEXT, idempotency_key="replacement-checkpoint",
            checkpoint=replacement,
        )
        recovered = await reader.read_interrupted_run_recovery_state(rid)
        assert recovered is not None
        assert recovered.run == current.run
        assert recovered.checkpoint == replacement
        reader._fetch_session.assert_not_awaited()
        with pytest.raises(SageV2Error):
            await writer.get_checkpoint(checkpoint.checkpoint_id)
        await redis.hdel(writer._session_key(sid), f"d:{current.session.revision}")
        assert await reader.read_interrupted_run_recovery_state(rid) is None
    finally:
        await reader.close()
        await writer.close()


@pytest.mark.asyncio
async def test_context_reads_archived_prefix_without_loading_newer_redis_history():
    from sagents.v2.contracts.events import RuntimeEvent

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    writer, reader = store(redis, archive), store(redis, archive)
    try:
        created = await writer.create_run(command(), CONTEXT)
        sid, rid = created.handle.session_id, created.handle.run_id
        await redis.sadd(writer._key("pending"), sid)
        await writer._archive_session(sid)
        archived = archive.states[sid]["sessions"][0]
        boundary = archived["last_sequence"]
        archive._query_get_run = AsyncMock()
        archive._query_has_session_event_prefix = AsyncMock(
            side_effect=lambda session_id, revision, through: (
                session_id == sid and revision <= archived["revision"] and through <= boundary
            )
        )
        archive._query_context_canonical_run_ids = AsyncMock(return_value={rid})

        async def pages(session_id, through, size, *, after_sequence=0):
            assert (session_id, through, size, after_sequence) == (sid, boundary, 1, boundary - 1)
            yield (RuntimeEvent.model_validate(archive.states[sid]["run_events"][rid][-1]),)

        archive._query_context_event_pages = pages
        await transition(writer, created, RunState.RUNNING, "advance-redis")
        reader._fetch_session = AsyncMock(side_effect=AssertionError("materialized redis session"))
        assert await reader.read_context_canonical_run_ids(sid, through_sequence=boundary) == {rid}
        events = [
            event async for page in reader.iter_context_session_event_pages(
                sid, after_sequence=boundary - 1, through_sequence=boundary, page_size=1,
            ) for event in page
        ]
        assert [event.session_sequence for event in events] == [boundary]
        assert sid not in reader._loaded_session_ids
        assert await reader.read_context_canonical_run_ids(sid, through_sequence=boundary + 1) is None
        archive._query_context_canonical_run_ids.assert_awaited_once_with(sid, boundary)
        archive._query_has_session_event_prefix.assert_not_awaited()
        await redis.hdel(writer._session_key(sid), "archived_prefix")
        assert await reader.read_context_canonical_run_ids(sid, through_sequence=boundary) == {rid}
        archive._query_has_session_event_prefix.assert_awaited_once_with(sid, archived["revision"], boundary)
        reader._fetch_session.assert_not_awaited()
    finally:
        await reader.close()
        await writer.close()


@pytest.mark.asyncio
async def test_large_initial_session_is_uploaded_as_bounded_chunks():
    from sagents.v2.contracts.commands import InputItem
    from sagents.v2.contracts.items import TextBlock
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, Archive())
    text = "大输入" * 40000
    large = command().model_copy(update={"input": (InputItem(role="user", content=(TextBlock(text=text),)),)})
    try:
        created = await value.create_run(large, CONTEXT)
        key = value._session_key(created.handle.session_id)
        assert await redis.hget(key, "base") is None
        token = await redis.hget(key, "base_snapshot")
        parts = await redis.hgetall(value._key(f"snapshot:{token}"))
        assert all(len(getattr(part, 'encode')("utf-8")) <= value.snapshot_chunk_chars * 4 for part in parts.values())
        loaded = await value._fetch_session(created.handle.session_id)
        assert loaded["runs"][0]["start_command"]["input"][0]["content"][0]["text"] == text
    finally:
        await value.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("chunk_chars", "max_batches"), [(16 * 1024, 2), (128, 30)])
async def test_snapshot_upload_batches_small_chunks_with_bounded_pipeline_bytes(chunk_chars, max_batches):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, Archive())
    value.snapshot_chunk_chars = chunk_chars
    encoded = "大输入" * 40000
    original = redis.pipeline
    pipeline_sizes = []

    def pipeline(*args, **kwargs):
        pipe = original(*args, **kwargs)
        execute = pipe.execute

        async def counted_execute(*args, **kwargs):
            commands = [command for command, _ in pipe.command_stack if command[0] == "HSET"]
            assert len(commands) <= 32
            pipeline_sizes.append(sum(len(getattr(command[-1], 'encode')("utf-8")) for command in commands))
            return await execute(*args, **kwargs)

        pipe.execute = counted_execute
        return pipe

    redis.pipeline = pipeline
    try:
        token, count = await value._stage_snapshot(encoded)
        parts = await redis.hmget(value._key(f"snapshot:{token}"), [str(i) for i in range(count)])
        assert "".join(cast('Iterable[str]', parts)) == encoded
        assert await redis.ttl(value._key(f"snapshot:{token}")) > 0
        assert all(size <= value.archive_batch_bytes for size in pipeline_sizes)
        assert len(pipeline_sizes) <= max_batches
    finally:
        redis.pipeline = original
        await value.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True], ids=["single", "batch"])
async def test_cold_read_racing_with_completed_deletion_preserves_tombstone(bulk):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    value = store(redis, archive)
    created = await value.create_run(command(), CONTEXT)
    sid = created.handle.session_id
    await transition(value, created, RunState.CANCELLED, "cancel")
    await value.archive_pending()
    key = value._session_key(sid)
    await redis.delete(key)
    method = "_fetch_sessions" if bulk else "_fetch_session"
    original = getattr(archive, method)

    async def deleted_after_sql_read(session_id):
        old_payload = await original(session_id)
        # Completed deletion retains a durable tombstone without a revision.
        await redis.hset(key, mapping={"deleted": "1"})
        return old_payload

    setattr(archive, method, deleted_after_sql_read)
    try:
        if bulk:
            assert await value._fetch_sessions([sid]) == {}
        else:
            assert await value._fetch_session(sid) is None
        assert await redis.hgetall(key) == {"deleted": "1"}
    finally:
        setattr(archive, method, original)
        await value.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['sql', 'snapshot'])
async def test_slow_archive_does_not_block_live_commit_or_lose_new_revision(phase):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    value = store(redis, archive)
    value.coordination_wait_seconds = .1
    created = await value.create_run(command(), CONTEXT)
    await transition(value, created, RunState.RUNNING, 'running')
    sid = created.handle.session_id
    await redis.sadd(value._key('pending'), sid)
    entered, release = asyncio.Event(), asyncio.Event()
    target, method = (archive, 'archive_session') if phase == 'sql' else (value, '_stage_snapshot')
    original = getattr(target, method)
    if phase == 'snapshot':
        value.snapshot_interval = 1

    async def paused(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    setattr(target, method, paused)
    archiving = asyncio.create_task(value.archive_pending())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(transition(value, created, RunState.CANCELLED, 'cancel'), 1)
        release.set()
        await asyncio.wait_for(archiving, 2)
        assert await redis.sismember(value._key('pending'), sid)
        await value.archive_pending()
        assert archive.states[sid]['runs'][0]['state'] == 'cancelled'
        hot = await value._fetch_session(sid)
        assert hot['runs'][0]['state'] == 'cancelled'
        token = await redis.hget(value._session_key(sid), 'base_snapshot')
        if token:
            assert await redis.ttl(value._key(f'snapshot:{token}')) > 0
    finally:
        release.set()
        await archiving
        await value.close()


@pytest.mark.asyncio
async def test_delete_during_slow_archive_keeps_tombstone_and_pending_delete():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    value = store(redis, archive)
    value.coordination_wait_seconds = .1
    created = await value.create_run(command(), CONTEXT)
    await transition(value, created, RunState.CANCELLED, 'cancel')
    sid = created.handle.session_id
    entered, release = asyncio.Event(), asyncio.Event()
    original = archive.archive_session

    async def paused(*args):
        entered.set()
        await release.wait()
        await original(*args)

    archive.archive_session = paused
    archiving = asyncio.create_task(value.archive_pending())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(value.delete_session(sid), 1)
        release.set()
        await archiving
        assert await redis.hget(value._session_key(sid), 'deleted') == '1'
        assert await redis.sismember(value._key('pending'), sid)
        await value.archive_pending()
        assert sid not in archive.states
        assert await redis.hget(value._session_key(sid), 'deleted') == '1'
    finally:
        release.set()
        await archiving
        await value.close()


@pytest.mark.asyncio
async def test_activity_projection_survives_old_writer_and_deletion(monkeypatch):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    value = store(redis, Archive())
    created = await value.create_run(command(), CONTEXT)
    sid = created.handle.session_id
    key = value._session_key(sid)
    await transition(value, created, RunState.RUNNING, "running")
    with monkeypatch.context() as patch:
        patch.setattr(value, "_run_metadata_batch", AsyncMock(side_effect=AssertionError("ledger read")))
        assert await value.has_nonterminal_sessions([sid])
        assert await value.has_nonterminal_session_trees([sid])
        assert not await value.filter_suspended_session_ids([sid])
        # Older writers maintain the Run index but leave stale activity fields.
        await redis.hset(key, mapping={"activity_revision": "0", "has_nonterminal": "0", "has_suspended": "1"})
        assert await value.has_nonterminal_sessions([sid])
        assert not await value.filter_suspended_session_ids([sid])
        await redis.hset(key, "deleted", "1")
        assert not await value.has_nonterminal_sessions([sid])
    await value.close()


@pytest.mark.asyncio
async def test_background_session_recovers_and_keeps_undelivered_result_across_instances():
    server = fakeredis.FakeServer()
    archive = Archive()
    first = store(fakeredis.aioredis.FakeRedis(server=server, decode_responses=True), archive)
    second = store(fakeredis.aioredis.FakeRedis(server=server, decode_responses=True), archive)
    try:
        origin = await first.create_run(command("background-source"), CONTEXT)
        dispatch_start = command("background-worker").model_copy(update={
            "background_of_run_id": origin.handle.run_id,
            "invocation_mode": "background_delegation",
        })
        worker = await first.create_run(dispatch_start, CONTEXT)
        duplicate = await second.create_run(dispatch_start, CONTEXT)
        assert duplicate.handle.run_id == worker.handle.run_id
        assert duplicate.duplicate
        assert worker.handle.run_id in {
            intent.run.run_id for intent in await second.list_dispatchable_runs()
        }
        assert (await second.get_session(worker.handle.session_id)).parent_session_id == origin.handle.session_id
        await transition(second, worker, RunState.CANCELLED, "background-cancel")
        assert worker.handle.session_id in await first.list_background_delivery_sessions()
        await second.mark_background_delivery_settled(worker.handle.session_id)
        assert worker.handle.session_id not in await first.list_background_delivery_sessions()
    finally:
        await second.close()
        await first.close()


@pytest.mark.asyncio
async def test_memory_index_reuses_only_persisted_contiguous_terminal_events(tmp_path, monkeypatch):
    from sagents.v2.context import ContextProjection
    from sagents.v2.context.session_history import SessionHistoryLedgerBuilder
    from sagents.v2.session_memory import SessionMemoryService, SqliteBm25SessionMemoryProvider

    value = store(fakeredis.aioredis.FakeRedis(decode_responses=True), Archive())
    try:
        created = await value.create_run(command(), CONTEXT)
        rid, sid = created.handle.run_id, created.handle.session_id
        assert value.committed_memory_events(rid) is None
        await transition(value, created, RunState.CANCELLED, "cancel")
        cached = value.committed_memory_events(rid)
        assert cached and cached[0] == sid and cached[2] == 0
        assert cached[-1] == await value.read_events(rid)
        history = SessionHistoryLedgerBuilder(value)
        read = AsyncMock(side_effect=AssertionError("unnecessary history lookup"))
        monkeypatch.setattr(history, "memory_anchor", read)
        provider = SqliteBm25SessionMemoryProvider(tmp_path)
        service = SessionMemoryService(provider)
        await service.observe_projection(rid, ContextProjection(messages=(), source_message_count=0), session_id=sid)
        service.schedule_history_index(rid, history)
        await service._index_jobs[sid]
        read.assert_not_awaited()
        assert provider.progress(sid, cached[1], cached[3])[1] == cached[3]
        with monkeypatch.context() as patch:
            patch.setitem(value._persisted_session_revisions, sid, -1)
            assert value.committed_memory_events(rid) is None
        with monkeypatch.context() as patch:
            patch.setitem(value._run_events, rid, [])
            assert value.committed_memory_events(rid) is None
    finally:
        await value.close()


@pytest.mark.asyncio
async def test_interrupt_commits_both_runs_in_one_revision_across_reopen():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    archive = Archive()
    first = store(redis, archive)
    second = store(redis, archive)
    try:
        original = await first.create_run(command(), CONTEXT)
        active = await transition(first, original, RunState.RUNNING, "running")
        sid = original.handle.session_id
        incoming = command("incoming").model_copy(update={"session_id": sid, "interrupt_existing": True})
        replacement = await second.create_run(incoming, CONTEXT)
        assert (await first.get_run(active.run.run_id)).state == RunState.CANCELLED
        assert (await first.get_session(sid)).revision == active.session.revision + 1
        assert (await first.get_session(sid)).active_serial_run_id == replacement.handle.run_id
        with pytest.raises(SageV2Error):
            await first.commit_run(run_id=active.run.run_id, expected_revision=active.run.revision,
                                   expected_states={RunState.RUNNING}, new_state=RunState.COMPLETED,
                                   drafts=(), context=CONTEXT, idempotency_key="late")
        await transition(second, replacement, RunState.COMPLETED, "done")
        await second.archive_pending()
        assert {row["state"] for row in archive.states[sid]["runs"]} == {"cancelled", "completed"}
        tail = (await first.read_events(active.run.run_id))[-1]
        assert tail.type == "run.cancelled"
        assert tail.session_sequence + 1 == replacement.events[0].session_sequence
    finally:
        await second.close()
        await first.close()
