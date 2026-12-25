"""Multi-instance contracts at the Redis/MySQL external-client boundary.

These cases protect the unified Redis/MySQL plugin: fresh reads, shared admission, durable event
delivery, and authoritative deletion when two coordinators share storage.
"""

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from sagents.v2.sagent import RecoveryAgent

import asyncio
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import fakeredis
import fakeredis.aioredis
import pytest
import pytest_asyncio

from sagents.v2.contracts.commands import InputItem, StartRun
from sagents.v2.contracts.checkpoint import Checkpoint
from sagents.v2.contracts.common import utc_now
from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.contracts.events import ItemEventData, RunEventData
from sagents.v2.contracts.items import TextBlock
from sagents.v2.contracts.principals import (
    ActorRef,
    PrincipalType,
    RequestContext,
    TraceContext,
)
from sagents.v2.contracts.run_state import EventCursor, RunState, SessionConcurrencyMode
from sagents.v2.runtime.distributed.redis_coordination import (
    RedisMutationFence,
    active_worker_fence,
)
from sagents.v2.runtime.session.contracts import EventDraft
from sagents.v2.runtime.session.plugins.mysql.redis import RedisMysqlSessionStore


CONTEXT = RequestContext(
    actor=ActorRef(principal_id="user", principal_type=PrincipalType.USER, tenant_id="tenant"),
    trace=TraceContext(correlation_id="distributed-store-test"),
)


def command(key="start", *, session_id=None, text="hello"):
    return StartRun(
        agent_id="agent",
        input=(InputItem(role="user", content=(TextBlock(text=text),)),),
        resolved_spec_hash="sha256:spec",
        idempotency_key=key,
        session_id=session_id,
    )


class Archive:
    """MySQL boundary with the same monotonic archive semantics as production."""

    def __init__(self):
        self.states = {}
        self._session_guards = {}
        self.attachments = {}

    @asynccontextmanager
    async def session_guard(self, session_id):
        lock = self._session_guards.setdefault(session_id, asyncio.Lock())
        async with lock:
            yield

    async def _fetch_session(self, session_id):
        return deepcopy(self.states.get(session_id))

    async def _fetch_sessions(self, session_ids):
        return {sid: deepcopy(self.states[sid]) for sid in session_ids if sid in self.states}

    async def read_session_views(self, session_ids, **options):
        from sagents.v2.runtime.session.read_views import views_from_payload

        result = {}
        for sid in session_ids:
            if sid in self.states:
                result.update(views_from_payload(self.states[sid], **options))
        return result

    async def _run_metadata_batch(self, session_ids):
        from sagents.v2.runtime.session.run_metadata import metadata_from_payload

        result, owners = [], {}
        for sid in session_ids:
            if sid in self.states:
                rows, heads = metadata_from_payload(self.states[sid])
                result.extend(rows)
                owners.update(heads)
        return tuple(result), owners

    async def authorized_run_metadata_page(self, session_ids, context, **options):
        from sagents.v2.runtime.session.run_metadata import RunMetadataQueries

        return await RunMetadataQueries.authorized_run_metadata_page(self, session_ids, context, **options)

    @staticmethod
    def _authorize_session_owner(owner, context):
        from sagents.v2.runtime.session.state import SessionStoreCoordinator

        return SessionStoreCoordinator._authorize_session_owner(owner, context)

    async def revision(self, session_id):
        state = self.states.get(session_id)
        return None if state is None else state["sessions"][0]["revision"]

    async def revisions(self, session_ids):
        return {sid: self.states[sid]["sessions"][0]["revision"]
                for sid in session_ids if sid in self.states}

    async def archive_session(self, payload, attachments):
        sid = payload["sessions"][0]["session_id"]
        previous = self.states.get(sid)
        if previous is None or previous["sessions"][0]["revision"] < payload["sessions"][0]["revision"]:
            self.states[sid] = deepcopy(payload)
            await self.archive_attachments(sid, attachments)

    async def archive_batch(self, sid, mutations):
        from sagents.v2.runtime.session.plugins.mysql.state import _MysqlSessionState
        import json

        rows = [(revision, encoded) for revision, encoded in mutations
                if revision > self.states[sid]["sessions"][0]["revision"]]
        if rows:
            sequence = json.loads(rows[-1][1])["upserts"]["sessions"][0]["last_sequence"]
            self.states[sid] = _MysqlSessionState._replay_mutations(
                self.states[sid], rows, rows[-1][0], sequence)

    async def archive_attachments(self, sid, attachments):
        self.attachments.update({(sid, identity): value for identity, value in attachments.items()})

    async def archived_attachment_ids(self, sid, candidates):
        return {identity for identity in candidates if (sid, identity) in self.attachments}

    async def _read_attachment_bytes(self, sid, identity):
        return self.attachments[(sid, identity)]

    async def _read_start_lookup(self, command, context):
        return None

    async def _locate_session(self, kind, identity):
        return next((sid for sid, state in self.states.items()
                     if any(row.get(kind) == identity for row in state["runs"])), None)

    async def _list_descendant_ids(self, session_id):
        return []

    async def list_direct_child_session_ids(self, session_id):
        return [sid for sid, payload in self.states.items()
                if payload["sessions"][0].get("parent_session_id") == session_id]

    async def list_workspace_descendant_ids(self, session_ids):
        return [child for sid in session_ids for child in await self._list_descendant_ids(sid)]

    async def delete_archived_sessions(self, session_ids):
        for sid in session_ids:
            self.states.pop(sid, None)

    async def close(self):
        pass


@pytest_asyncio.fixture(params=[("mysql", "fake"), ("postgres", "fake"), ("mysql", "live"), ("postgres", "live")])
async def stores(request):
    import os
    from uuid import uuid4
    backend, transport = request.param
    if transport != "fake":
        redis_url = os.environ.get("SAGE_V2_TEST_REDIS_URL") if transport == "live" else "redis://unused/0"
        dsn = os.environ.get("SAGE_V2_TEST_" + backend.upper() + "_DSN")
        if not redis_url or not dsn:
            pytest.skip("set Redis and SQL DSNs for live distributed contracts")
        from redis.asyncio import Redis
        prefix = "distributed_" + uuid4().hex[:12]
        key_prefix = "sage:test:{" + prefix + "}"
    else:
        redis_url = "redis://unused/0"
        dsn = "postgresql://unused/test" if backend == "postgres" else "mysql://unused/test"
        prefix = key_prefix = None
    server = fakeredis.FakeServer()
    archive = Archive()
    values = []
    for _ in range(2):
        if transport == "live":
            redis = Redis.from_url(redis_url, decode_responses=True)
        else:
            redis = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
            redis.info = AsyncMock(return_value={"maxmemory_policy": "noeviction", "aof_enabled": 1})
        if backend == "postgres":
            from sagents.v2.runtime.session.plugins.postgres.redis import RedisPostgresSessionStore
            factory = RedisPostgresSessionStore
        else:
            factory = RedisMysqlSessionStore
        value = factory(dsn, redis_url=redis_url, archive_interval_seconds=3600,
                        table_prefix=prefix, key_prefix=key_prefix)
        value._redis = redis
        if transport == "fake":
            value._archive = archive
        async def idle():
            await asyncio.Event().wait()
        value._archive_loop = idle
        values.append(value)
    try:
        yield tuple(values)
    finally:
        for value in values:
            await value.close()
        if transport == "live":
            monitor = Redis.from_url(redis_url, decode_responses=True)
            keys = [key async for key in monitor.scan_iter(match=key_prefix + ":*")]
            if keys:
                await monitor.delete(*keys)
            await monitor.aclose()
        if transport != "fake":
            cleanup = type(values[0]._archive)(dsn, table_prefix=prefix)
            try:
                async with cleanup._writer_connection() as connection:
                    async with connection.cursor() as cursor:
                        for name in ("attachments", "derived_state", "start_idempotency", "locations", "run_events", "session_mutations", "sessions"):
                            await cursor.execute(f"DROP TABLE IF EXISTS {cleanup._table(name)}")
                    await connection.commit()
            finally:
                await cleanup.close()


async def transition(store, run_id, state, key):
    run = await store.get_run(run_id)
    return await store.commit_run(
        run_id=run_id,
        expected_revision=run.revision,
        expected_states={run.state},
        new_state=state,
        drafts=(EventDraft(
            type={RunState.RUNNING: "run.started", RunState.CANCELLED: "run.cancelled"}[state],
            data=RunEventData(state=state.value),
        ),),
        context=CONTEXT,
        idempotency_key=key,
    )


@pytest.mark.asyncio
async def test_short_session_evicted_only_after_ack_and_last_reader(stores, monkeypatch):
    writer, _ = stores
    monkeypatch.setenv("SAGE_V2_REDIS_ARCHIVE_BASE_REFERENCES", "1")
    if isinstance(writer._archive, Archive):
        monkeypatch.setattr(writer._archive, "_fetch_execution_session_for_install",
                            writer._archive._fetch_session, raising=False)
        monkeypatch.setattr(writer._archive, "_read_run_command_receipts", AsyncMock(), raising=False)
    start = command("background:" + "a" * 181)
    old = (await writer.create_run(start, CONTEXT)).handle
    sid, rid = old.session_id, old.run_id
    await transition(writer, rid, RunState.CANCELLED, "small-release-end")
    before = await writer.read_events(rid)
    with patch.object(writer, "_write_archive_snapshot", side_effect=OSError("archive unavailable")):
        with pytest.raises(OSError, match="archive unavailable"):
            await writer._archive_session(sid)
    assert writer._run_events[rid] and rid in writer._runs
    async with writer._session_cache.operation():
        writer._session_cache.pin(sid)
        await writer._archive_session(sid)
        assert rid in writer._runs
    assert sid not in writer._sessions and rid not in writer._runs
    assert rid not in writer._run_events and rid not in writer._start_idempotency.values()
    assert (rid, "small-release-end") not in writer._command_results
    assert await writer.read_events(rid) == before
    assert (await writer.create_run(start, CONTEXT)).duplicate


@pytest.mark.asyncio
async def test_slow_context_window_does_not_block_a_commit_or_return_stale_data(stores, monkeypatch):
    writer, reader = stores
    monkeypatch.setattr(writer, "archive_batch_rows", 1)
    old = (await writer.create_run(command("context-fence"), CONTEXT)).handle
    sid, rid = old.session_id, old.run_id
    await writer.archive_pending()
    started, resume = asyncio.Event(), asyncio.Event()

    async def slow(*args, **kwargs):
        started.set()
        await resume.wait()
        return (), frozenset({rid})

    monkeypatch.setattr(reader._archive, "_query_recent_context_window", slow, raising=False)
    reading = asyncio.create_task(reader.read_recent_context_window(
        sid, through_sequence=1, max_turns=1, max_bytes=16384,
    ))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(transition(writer, rid, RunState.CANCELLED, "context-end"), 2)
    finally:
        resume.set()
    assert await reading is None
    assert (await reader.get_run(rid)).state == RunState.CANCELLED


@pytest.mark.asyncio
async def test_redis_sql_baseline_replay_drops_loader_accounting(stores, monkeypatch):
    writer, _ = stores
    monkeypatch.setenv("SAGE_V2_REDIS_ARCHIVE_BASE_REFERENCES", "1")
    if isinstance(writer._archive, Archive):
        monkeypatch.setattr(writer._archive, "_fetch_execution_session_for_install",
                            writer._archive._fetch_session, raising=False)
    monkeypatch.setattr(writer, "archive_batch_rows", 1)
    handle = (await writer.create_run(command("baseline-replay"), CONTEXT)).handle
    sid = handle.session_id
    await writer.archive_pending()
    assert await writer._redis.hget(writer._session_key(sid), "base_archive")
    payload = await writer._archive._fetch_session(sid)
    monkeypatch.setattr(writer._archive, "_fetch_session", AsyncMock(return_value={**payload, "_mutation_count": 2917}))
    _, state = await writer._replay_hot(writer._session_key(sid))
    assert "_mutation_count" not in state
    assert state["runs"][0]["run_id"] == handle.run_id


@pytest.mark.asyncio
async def test_history_listing_drops_reloaded_terminal_metadata_after_reader(stores, monkeypatch):
    from sagents.v2.runtime.session.plugins._shared import redis_persistence

    writer, _ = stores
    monkeypatch.setenv("SAGE_V2_REDIS_ARCHIVE_BASE_REFERENCES", "1")
    monkeypatch.setattr(redis_persistence, "_DEFER_TERMINAL_EVENT_COUNT", 1)
    if isinstance(writer._archive, Archive):
        for name in ("_fetch_execution_session_for_install", "_fetch_session_for_install"):
            monkeypatch.setattr(writer._archive, name, writer._archive._fetch_session, raising=False)
        monkeypatch.setattr(writer._archive, "_read_run_command_receipts", AsyncMock(), raising=False)
    old = (await writer.create_run(command("history-release"), CONTEXT)).handle
    sid, rid = old.session_id, old.run_id
    await transition(writer, rid, RunState.CANCELLED, "history-release-end")
    await writer.archive_pending()
    assert rid not in writer._runs
    for _ in range(2):
        rows = await writer.list_session_runs(sid)
        assert [row.run_id for row in rows] == [rid]
        assert sid in writer._archived_serial_prefix
        assert rid not in writer._runs and rid not in writer._run_events
        assert (rid, "history-release-end") not in writer._command_results


@pytest.mark.asyncio
async def test_archive_ack_releases_finished_ledgers_without_discarding_active_run(stores, monkeypatch):
    writer, _ = stores
    monkeypatch.setenv("SAGE_V2_REDIS_ARCHIVE_BASE_REFERENCES", "1")
    if isinstance(writer._archive, Archive):
        monkeypatch.setattr(writer._archive, "_fetch_execution_session_for_install",
                            writer._archive._fetch_session, raising=False)
        monkeypatch.setattr(writer._archive, "_read_run_command_receipts", AsyncMock(), raising=False)
    old = (await writer.create_run(command("release-archived-old"), CONTEXT)).handle
    sid, rid = old.session_id, old.run_id
    finished = await transition(writer, rid, RunState.CANCELLED, "release-archived-end")
    before = await writer.read_events(rid)
    active = (await writer.create_run(command("release-archived-active", session_id=sid), CONTEXT)).handle
    assert writer._run_events[rid] and (rid, "release-archived-end") in writer._command_results
    writer._session_cache.retain(sid)
    try:
        await writer.archive_pending()
        assert writer._run_events[rid]
    finally:
        writer._session_cache.release(sid)
    await writer._session_cache.prune()
    assert await writer._redis.hget(writer._session_key(sid), "base_archive")
    assert writer._deferred_run_events[sid] == {rid}
    assert not writer._run_events[rid]
    assert (rid, "release-archived-end") not in writer._command_results
    assert writer._run_events[active.run_id]
    assert (await writer.get_run(rid)).last_run_sequence == finished.run.last_run_sequence
    view = (await writer.read_session_views((sid,), include_events=True, run_ids={rid}))[sid]
    assert view.runs[0].events == before
    canonical = tuple(event for event in before if event.session_sequence is not None)
    if isinstance(writer._archive, Archive):
        monkeypatch.setattr(writer._archive, "_query_fork_prefix", AsyncMock(return_value=canonical), raising=False)
    with monkeypatch.context() as fork_reads:
        fallback = AsyncMock(side_effect=AssertionError("materialized the entire parent Session for an old fork"))
        fork_reads.setattr(writer, "_fetch_session", fallback)
        fork = (await writer.create_run(command("release-archived-fork", session_id=sid).model_copy(update={
            "base_session_revision": finished.session.revision,
            "session_concurrency_mode": SessionConcurrencyMode.FORK,
        }), CONTEXT)).handle
        fallback.assert_not_awaited()
    assert fork.base_session_sequence == finished.session.last_sequence
    assert await writer.read_fork_base_events(fork.run_id) == canonical


@pytest.mark.asyncio
async def test_cold_archived_run_context_is_read_by_id_without_loading_its_session(stores, monkeypatch):
    writer, reader = stores
    original = (await writer.create_run(command("archive-context"), CONTEXT)).handle
    sid, rid = original.session_id, original.run_id
    await transition(writer, rid, RunState.CANCELLED, "archive-context-end")
    await writer.archive_pending()
    if isinstance(reader._archive, Archive):
        monkeypatch.setattr(reader._archive, "_query_run_context_in_session",
                            AsyncMock(return_value=CONTEXT), raising=False)
    monkeypatch.setattr(reader, "_fetch_session_for_install", AsyncMock(
        side_effect=AssertionError("installed the whole Session for one Run context"),
    ))
    assert await reader.get_run_context(rid) == CONTEXT
    assert sid not in reader._loaded_session_ids


@pytest.mark.asyncio
async def test_run_commit_rolls_back_only_touched_rows_and_retries_without_copying_history(stores, monkeypatch):
    writer, reader = stores
    previous = (await writer.create_run(command("scoped-history"), CONTEXT)).handle
    sid = previous.session_id
    await transition(writer, previous.run_id, RunState.CANCELLED, "scoped-history-finish")
    old_events = await writer.read_events(previous.run_id)
    current = (await writer.create_run(command("scoped-current", session_id=sid), CONTEXT)).handle
    rid = current.run_id
    before = await writer.get_session(sid)

    def checkpoint(identity):
        return Checkpoint(
            checkpoint_id=identity, checkpoint_codec_version="test/1", session_id=sid, run_id=rid,
            run_sequence=0, session_revision=before.revision, state={"value": identity},
            resolved_spec_hash="sha256:spec", created_at=utc_now(),
        )

    initial = await writer.commit_run(
        run_id=rid, expected_revision=current.run_revision, expected_states={RunState.QUEUED},
        new_state=RunState.RUNNING, drafts=(), context=CONTEXT, idempotency_key="scoped-first",
        checkpoint=checkpoint("scoped-checkpoint-first"),
    )
    monkeypatch.setattr(writer, "_capture_session_undo_locked", AsyncMock(
        side_effect=AssertionError("copied complete Session for a Run commit"),
    ))
    retry = writer._retry_transaction
    request = dict(
        run_id=rid, expected_revision=initial.run.revision, expected_states={RunState.RUNNING},
        new_state=RunState.RUNNING,
        drafts=(EventDraft(type="run.started", data=RunEventData(state="running")),),
        context=CONTEXT, idempotency_key="scoped-update", checkpoint=checkpoint("scoped-checkpoint-second"),
    )
    with monkeypatch.context() as failed_commit:
        failed_commit.setattr(writer, "_retry_transaction", AsyncMock(side_effect=OSError("write failed")))
        with pytest.raises(OSError, match="write failed"):
            await writer.commit_run(**request)
    assert writer._retry_transaction == retry
    assert writer._run_snapshot(writer._runs[rid]) == initial.run
    assert writer._session_snapshot(writer._sessions[sid]) == initial.session
    assert writer._runs[rid].checkpoint_id == "scoped-checkpoint-first"
    assert "scoped-checkpoint-first" in writer._checkpoints
    assert "scoped-checkpoint-second" not in writer._checkpoints
    assert (rid, "scoped-update") not in writer._command_results
    assert len(writer._run_events[rid]) == initial.run.last_run_sequence

    committed = await writer.commit_run(**request)
    duplicate = await reader.commit_run(**request)
    assert duplicate.duplicate and duplicate.events == committed.events
    assert "scoped-checkpoint-first" not in writer._checkpoints
    assert await reader.read_events(previous.run_id) == old_events
    assert (await reader.get_checkpoint("scoped-checkpoint-second")).state == {"value": "scoped-checkpoint-second"}
    writer._capture_session_undo_locked.assert_not_called()


@pytest.mark.asyncio
async def test_serial_admission_rollback_keeps_history_and_idempotency(stores, monkeypatch):
    writer, reader = stores
    original = (await writer.create_run(command("scoped-admission-original"), CONTEXT)).handle
    sid = original.session_id
    await transition(writer, original.run_id, RunState.CANCELLED, "scoped-admission-end")
    old_events = await writer.read_events(original.run_id)
    before = await writer.get_session(sid)
    request = command("scoped-admission-next", session_id=sid)
    undo = AsyncMock(side_effect=AssertionError("copied the full Session for serial admission"))
    monkeypatch.setattr(writer, "_capture_session_undo_locked", undo)
    with monkeypatch.context() as failed_commit:
        failed_commit.setattr(writer, "_retry_transaction", AsyncMock(side_effect=OSError("write failed")))
        with pytest.raises(OSError, match="write failed"):
            await writer.create_run(request, CONTEXT)
    assert writer._session_snapshot(writer._sessions[sid]) == before
    assert tuple(writer._runs) == (original.run_id,)
    assert len(writer._session_events[sid]) == before.last_sequence
    assert all(scope[-1] != request.idempotency_key for scope in writer._start_idempotency)
    created = await writer.create_run(request, CONTEXT)
    duplicate = await reader.create_run(request, CONTEXT)
    assert duplicate.duplicate and duplicate.handle == created.handle
    assert await reader.read_events(original.run_id) == old_events
    undo.assert_not_called()


@pytest.mark.asyncio
async def test_archive_worker_honors_cancellation_translated_by_driver(stores, monkeypatch):
    from sagents.v2.runtime.session.plugins._shared.redis_archive import RedisArchiveProtocol

    store, _ = stores
    await store._ensure_ready()
    await store._redis.sadd(store._key("pending"), "cancelled-archive")
    started = asyncio.Event()

    async def archive_session(_):
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError as exc:
            raise RuntimeError("database driver cancelled its query") from exc

    monkeypatch.setattr(store, "_archive_session", archive_session)
    worker = asyncio.create_task(RedisArchiveProtocol._archive_loop(store))
    await asyncio.wait_for(started.wait(), timeout=1)
    worker.cancel()
    try:
        done, _ = await asyncio.wait({worker}, timeout=1)
        assert worker in done and worker.cancelled()
    finally:
        await store._redis.srem(store._key("pending"), "cancelled-archive")
        if not worker.done():
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_revision_boundaries_are_loaded_only_for_explicit_forks(stores, monkeypatch):
    from sagents.v2.contracts.run_state import SessionConcurrencyMode

    writer, _ = stores
    if not callable(getattr(writer._archive, "_query_revision_sequence", None)):
        async def archived_boundary(sid, revision):
            payload = await writer._archive._fetch_session(sid)
            if payload is None:
                return None
            return payload["sessions"][0]["revision_sequences"].get(str(revision))

        monkeypatch.setattr(writer._archive, "_query_revision_sequence", archived_boundary, raising=False)
    original_lookup = writer._archive._query_revision_sequence
    lookup = AsyncMock(wraps=original_lookup)
    monkeypatch.setattr(writer._archive, "_query_revision_sequence", lookup)
    parent = await writer.create_run(command("boundary-parent"), CONTEXT)
    sid, rid = parent.handle.session_id, parent.handle.run_id
    created = await writer.get_session(sid)
    running = await transition(writer, rid, RunState.RUNNING, "boundary-running")
    await transition(writer, rid, RunState.CANCELLED, "boundary-done")
    assert set(writer._sessions[sid].revision_sequences) == {0, (await writer.get_session(sid)).revision}
    lookup.assert_not_awaited()

    async def fork(key, revision):
        return await writer.create_run(command(key, session_id=sid).model_copy(update={
            "session_concurrency_mode": SessionConcurrencyMode.FORK,
            "base_session_revision": revision,
        }), CONTEXT)

    hot = await fork("boundary-hot-fork", running.session.revision)
    assert hot.handle.base_session_sequence == running.session.last_sequence
    lookup.assert_not_awaited()
    await writer.archive_pending()
    cold = await fork("boundary-archived-fork", created.revision)
    assert cold.handle.base_session_sequence == created.last_sequence
    lookup.assert_awaited_once_with(sid, created.revision)
    backup = await writer.export_session_backup(sid, context=CONTEXT)
    positions = backup["state"]["sessions"][0]["revision_sequences"]
    assert positions[str(created.revision)] == created.last_sequence
    assert positions[str(running.session.revision)] == running.session.last_sequence


@pytest.mark.asyncio
async def test_archived_install_keeps_terminal_events_deferred_when_redis_lags(
    stores, monkeypatch,
):
    from sagents.v2.runtime.session.plugins._shared import redis_persistence

    writer, worker = stores
    old = await writer.create_run(command("lagged-old"), CONTEXT)
    sid, old_id = old.handle.session_id, old.handle.run_id
    await transition(writer, old_id, RunState.CANCELLED, "lagged-old-end")
    await writer.archive_pending()
    saved = await writer._archive._fetch_session(sid)
    saved["run_events"].pop(old_id)
    saved["_deferred_run_events"] = [old_id]
    monkeypatch.setattr(worker._archive, "_fetch_session_for_install",
                        AsyncMock(side_effect=lambda _: deepcopy(saved)), raising=False)
    monkeypatch.setattr(worker._archive, "_fetch_execution_session_for_install",
                        AsyncMock(side_effect=lambda _: deepcopy(saved)), raising=False)
    monkeypatch.setattr(redis_persistence, "_DEFER_TERMINAL_EVENT_COUNT", 1)
    monkeypatch.setattr(redis_persistence, "_MAX_ARCHIVED_LOAD_DELTA_BYTES", 1024)
    active = await writer.create_run(command("lagged-active", session_id=sid), CONTEXT)
    run_id = active.handle.run_id
    run = (await transition(writer, run_id, RunState.RUNNING, "lagged-active-start")).run
    for index in range(130):
        run = (await writer.commit_run(
            run_id=run_id, expected_revision=run.revision,
            expected_states={RunState.RUNNING}, new_state=RunState.RUNNING,
            drafts=(), context=CONTEXT, idempotency_key=f"lagged-{index}",
        )).run
    monkeypatch.setattr(worker, "_read_snapshot_base",
                        AsyncMock(side_effect=AssertionError("loaded full Redis history")))
    assert await worker.get_run(run_id) == run
    assert worker._deferred_run_events[sid] == {old_id}
    assert not worker._run_events[old_id]
    worker._read_snapshot_base.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("archive_advanced", [False, True])
async def test_legacy_inline_snapshot_replays_history_rewrite_for_one_run(stores, monkeypatch, archive_advanced):
    from sagents.v2.runtime.session.plugins._shared import redis_persistence, sql

    writer, worker = stores
    first = (await writer.create_run(command("rewrite-first"), CONTEXT)).handle
    sid = first.session_id
    await transition(writer, first.run_id, RunState.CANCELLED, "rewrite-first-end")
    second = (await writer.create_run(command("rewrite-second", session_id=sid), CONTEXT)).handle
    await transition(writer, second.run_id, RunState.CANCELLED, "rewrite-second-end")
    await writer.archive_pending()
    saved = await writer._archive._fetch_session(sid)
    base_revision = saved["sessions"][0]["revision"]
    monkeypatch.setattr(redis_persistence, "_DEFER_TERMINAL_EVENT_COUNT", 1)
    monkeypatch.setattr(sql, "_DEFER_TERMINAL_EVENT_COUNT", 1)
    if isinstance(worker._archive, Archive):
        projection = deepcopy(saved)
        projection["run_events"] = {}
        projection["command_results"] = []
        projection["_deferred_run_events"] = [first.run_id, second.run_id]
        projection["_deferred_command_receipts"] = True
        worker._archive._fetch_session_for_install = AsyncMock(side_effect=lambda _: deepcopy(projection))
        worker._archive._read_run_history_at_revision = AsyncMock(return_value={
            first.run_id: (saved["run_events"][first.run_id], [
                row for row in saved["command_results"] if row["run_id"] == first.run_id
            ]),
        })

    # Use the legacy inline wire format with an acknowledged SQL archive.
    key = writer._session_key(sid)
    fields = await writer._read_hot_header(key)
    base = await writer._read_snapshot_base(key, fields)
    await writer._redis.hset(key, "base", base)
    await writer._redis.hdel(key, "base_snapshot", "base_parts")

    active = (await writer.create_run(command("rewrite-active", session_id=sid), CONTEXT)).handle
    revision = int(await writer._redis.hget(key, "revision"))
    field = f"d:{revision}"
    delta = json.loads(await writer._redis.hget(key, field))
    rewritten = deepcopy(saved["run_events"][first.run_id])
    rewritten[-1]["occurred_at"] = saved["run_events"][first.run_id][0]["occurred_at"]
    delta.setdefault("replacements", {})["run_events"] = {first.run_id: rewritten}
    delta.setdefault("deletes", {})["command_results"] = [[first.run_id, "rewrite-first-end"]]
    await writer._redis.hset(key, field, json.dumps(delta))
    await writer._redis.hdel(key, "base_revision")

    read_history = worker._archive._read_run_history_at_revision

    async def read_generation(*args, **kwargs):
        if archive_advanced and probe.await_count == 1:
            return None
        return await read_history(*args, **kwargs)

    probe = AsyncMock(side_effect=read_generation)
    monkeypatch.setattr(worker._archive, "_read_run_history_at_revision", probe)
    monkeypatch.setattr(worker, "_read_snapshot_base",
                        AsyncMock(side_effect=AssertionError("loaded the legacy full snapshot")))
    assert (await worker.get_run(active.run_id)).state == RunState.QUEUED
    assert worker._deferred_run_events[sid] == {second.run_id}
    assert [row.model_dump(mode="json") for row in worker._run_events[first.run_id]] == rewritten
    assert (first.run_id, "rewrite-first-end") not in worker._command_results
    assert not worker._run_events[second.run_id]
    assert probe.await_count == (2 if archive_advanced else 1)
    for args, kwargs in probe.await_args_list:
        assert args == (sid, base_revision, {first.run_id: len(rewritten)})
        assert kwargs == {"include_receipts": True}
    worker._read_snapshot_base.assert_not_awaited()
    monkeypatch.setattr(writer, "_read_snapshot_base",
                        AsyncMock(side_effect=AssertionError("downloaded an already archived baseline")))
    await writer._redis.sadd(writer._key("pending"), sid)
    await writer.archive_pending()
    assert int(await writer._archive.revision(sid)) == revision
    writer._read_snapshot_base.assert_not_awaited()


@pytest.mark.asyncio
async def test_hot_session_head_is_authorized_without_installing_history(stores, monkeypatch):
    from sagents.v2.runtime.session.access import AuthorizedSessionAccess

    writer, worker = stores
    created = await writer.create_run(command("indexed-head"), CONTEXT)
    sid = created.handle.session_id
    expected = await writer.get_session(sid)
    monkeypatch.setattr(worker, "_fetch_session_for_install",
                        AsyncMock(side_effect=AssertionError("installed full history")))
    assert await AuthorizedSessionAccess(worker).get_session(sid, CONTEXT) == expected
    other = CONTEXT.model_copy(update={"actor": CONTEXT.actor.model_copy(
        update={"principal_id": "other-user"}
    )})
    with pytest.raises(SageV2Error):
        await AuthorizedSessionAccess(worker).get_session(sid, other)
    assert sid not in worker._loaded_session_ids
    worker._fetch_session_for_install.assert_not_awaited()
    # A legacy writer can advance the head without updating the projection.
    key = writer._session_key(sid)
    commit_id = await writer._redis.hget(key, "commit_id")
    await writer._redis.hset(key, "commit_id", "legacy-generation")
    try:
        assert await worker.get_authorized_session_head(sid, CONTEXT) is None
    finally:
        await writer._redis.hset(key, "commit_id", commit_id)


@pytest.mark.asyncio
async def test_sql_backed_redis_baseline_rebuilds_only_head_and_prunes_acknowledged_deltas(stores, monkeypatch):
    writer, worker = stores
    original = (await writer.create_run(command("sql-base-original"), CONTEXT)).handle
    sid, rid = original.session_id, original.run_id
    await transition(writer, rid, RunState.CANCELLED, "sql-base-old-end")
    await writer.archive_pending()
    expected = await writer.read_events(rid)
    key = writer._session_key(sid)
    if isinstance(worker._archive, Archive):
        monkeypatch.setattr(worker._archive, "_fetch_session_for_install",
                            worker._archive._fetch_session, raising=False)
        monkeypatch.setattr(worker._archive, "_fetch_execution_session_for_install",
                            worker._archive._fetch_session, raising=False)
    monkeypatch.setenv("SAGE_V2_REDIS_ARCHIVE_BASE_REFERENCES", "1")
    old_token = await writer._redis.hget(key, "base_snapshot")
    await writer._redis.sadd(writer._key("pending"), sid)
    await writer.archive_pending()
    assert await writer._redis.hget(key, "base_archive")
    assert not await writer._redis.hexists(key, "base")
    if old_token is not None:
        assert not await writer._redis.exists(writer._key(f"snapshot:{old_token}"))
    await writer._redis.delete(key)
    monkeypatch.setattr(worker, "_stage_snapshot_chunks",
                        AsyncMock(side_effect=AssertionError("copied SQL history into Redis")))
    monkeypatch.setattr(worker, "_read_snapshot_base",
                        AsyncMock(side_effect=AssertionError("downloaded an inline Redis snapshot")))

    head = await worker.get_session(sid)
    fields = await worker._redis.hgetall(key)
    assert fields["base_archive"] == fields["commit_id"]
    assert int(fields["base_revision"]) == head.revision
    assert not any(field in fields for field in ("base", "base_snapshot", "base_parts"))
    active = (await worker.create_run(command("sql-base-active", session_id=sid), CONTEXT)).handle
    await transition(worker, active.run_id, RunState.CANCELLED, "sql-base-active-end")
    hot_revision = (await worker.get_session(sid)).revision
    assert await worker._redis.hexists(key, f"d:{hot_revision}")
    assert (await worker.read_session_views((sid,), run_ids={rid}, include_events=True))[sid].runs[0].events == expected
    await worker.archive_pending()
    assert not await worker._redis.hexists(key, f"d:{hot_revision}")
    assert int(await worker._redis.hget(key, "base_revision")) == hot_revision
    # Disabling publication of the new format still leaves existing references readable.
    monkeypatch.delenv("SAGE_V2_REDIS_ARCHIVE_BASE_REFERENCES")
    wire = worker._decode_hot(await worker._read_hot(key))
    assert wire["sessions"][0]["revision"] == hot_revision
    assert wire["run_events"][rid] == [event.model_dump(mode="json") for event in expected]
    worker._stage_snapshot_chunks.assert_not_awaited()
    worker._read_snapshot_base.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_cold_worker_combines_archived_history_and_redis_delta(stores, monkeypatch):
    from contextlib import aclosing

    from sagents.v2.runtime.session.access import AuthorizedSessionAccess
    from sagents.v2.runtime.session.plugins._shared import aggregate, redis_persistence, sql

    writer, worker = stores
    if not callable(getattr(writer._archive, "_fetch_session_for_install", None)):
        pytest.skip("covered by fake-coordinator focused tests")
    old = await writer.create_run(command("old-history"), CONTEXT)
    sid, old_id = old.handle.session_id, old.handle.run_id
    await transition(writer, old_id, RunState.CANCELLED, "finish-old")
    await writer.archive_pending()
    expected = await writer.read_events(old_id)
    active = await writer.create_run(command("new-hot-run", session_id=sid), CONTEXT)
    rid = active.handle.run_id
    running = await transition(writer, rid, RunState.RUNNING, "start-hot")
    monkeypatch.setattr(aggregate, "_LARGE_AGGREGATE_EVENT_COUNT", 1)
    monkeypatch.setattr(redis_persistence, "_LARGE_AGGREGATE_EVENT_COUNT", 1)
    monkeypatch.setattr(sql, "_LARGE_AGGREGATE_EVENT_COUNT", 1)

    recovery = await worker.read_interrupted_run_recovery_state(rid)
    assert recovery is not None and recovery.run == running.run
    assert recovery.command == await writer.get_start_command(rid)
    worker._read_snapshot_base = AsyncMock(side_effect=AssertionError("read the complete Redis snapshot"))
    access = AuthorizedSessionAccess(worker)
    all_events = await writer.read_session_events(sid)
    for options, rows in (
        ({"after_sequence": 0, "limit": 1}, all_events[:1]),
        ({"before_sequence": len(all_events) + 1, "limit": 3}, all_events[-3:]),
        ({"after_sequence": 0, "limit": len(all_events)}, all_events),
    ):
        page = await access.read_session_event_page(sid, CONTEXT, **options)
        assert page.events == rows
        assert page.total == len(all_events)

    async def acquire_writer_guard():
        async with writer._guard("session:" + sid):
            pass

    async with aclosing(worker.iter_context_session_event_pages(
        sid, through_sequence=expected[-1].session_sequence, page_size=1,
    )) as pages:
        assert await anext(pages)
        await asyncio.wait_for(acquire_writer_guard(), timeout=2)
        assert [page async for page in pages]
    assert await worker.get_run(rid) == running.run
    assert worker._deferred_run_events[sid] == {old_id}
    assert not worker._run_events[old_id]
    await transition(worker, rid, RunState.CANCELLED, "finish-hot")
    assert await worker.read_events(old_id) == expected
    worker._read_snapshot_base.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_expired_archive_seeds_legacy_snapshot_without_installing_history(stores, monkeypatch):
    from sagents.v2.runtime.session.plugins._shared import aggregate, redis_persistence, sql

    writer, worker = stores
    if not callable(getattr(writer._archive, "_fetch_session_for_install", None)):
        pytest.skip("requires a SQL archive")
    original = await writer.create_run(command("only-archived"), CONTEXT)
    sid, rid = original.handle.session_id, original.handle.run_id
    terminal = await transition(writer, rid, RunState.CANCELLED, "finish-old")
    await writer.archive_pending()
    expected = await writer.read_events(rid)
    key = writer._session_key(sid)
    token = await writer._redis.hget(key, "base_snapshot")
    await writer._redis.delete(key)
    if token is not None:
        await writer._redis.delete(writer._key(f"snapshot:{token}"))
    monkeypatch.setattr(aggregate, "_LARGE_AGGREGATE_EVENT_COUNT", 1)
    monkeypatch.setattr(redis_persistence, "_LARGE_AGGREGATE_EVENT_COUNT", 1)
    monkeypatch.setattr(sql, "_LARGE_AGGREGATE_EVENT_COUNT", 1)

    archive = worker._archive
    fetch = archive._fetch_session

    async def no_full_load(session_id, **options):
        assert options.get("defer_terminal_events") is True
        return await fetch(session_id, **options)

    monkeypatch.setattr(archive, "_fetch_session", no_full_load)
    assert (await worker.get_session(sid)).session_id == sid
    assert worker._deferred_run_events[sid] == {rid}
    assert not worker._run_events[rid]
    assert sid in worker._deferred_command_receipts
    assert (rid, "finish-old") not in worker._command_results
    wire = worker._decode_hot(await worker._read_hot(key))
    assert wire["run_events"][rid] == [event.model_dump(mode="json") for event in expected]
    assert any(row["idempotency_key"] == "finish-old" for row in wire["command_results"])
    duplicate = await worker.commit_run(
        run_id=rid, expected_revision=original.handle.run_revision,
        expected_states={RunState.QUEUED}, new_state=RunState.CANCELLED,
        drafts=(EventDraft(type="run.cancelled", data=RunEventData(state="cancelled")),),
        context=CONTEXT, idempotency_key="finish-old",
    )
    assert duplicate.duplicate
    assert (duplicate.run, duplicate.session, duplicate.events) == (terminal.run, terminal.session, terminal.events)


@pytest.mark.asyncio
async def test_archived_window_index_and_metadata_compaction_preserve_history(stores, monkeypatch):
    from sagents.v2.contracts.events import StepEventData
    from sagents.v2.runtime.session.plugins._shared import archive_history_index

    writer, reader = stores
    archive = writer._archive
    if not callable(getattr(archive, "_read_archive_history_index", None)):
        pytest.skip("requires a SQL archive")
    first = await writer.create_run(command("indexed-archive"), CONTEXT)
    sid, rid = first.handle.session_id, first.handle.run_id
    started = await transition(writer, rid, RunState.RUNNING, "start")
    for number in range(17):
        run = await writer.get_run(rid)
        await writer.commit_run(
            run_id=rid, expected_revision=run.revision, expected_states={RunState.RUNNING},
            new_state=RunState.RUNNING, drafts=(EventDraft(
                type="step.started", data=StepEventData(state="started", attempt=1),
            ),) * (512 if number == 0 else 0), context=CONTEXT, idempotency_key=f"advance-{number}",
        )
    await writer.archive_pending()
    async with archive._writer_connection() as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(
                f"DELETE FROM {archive._table('derived_state')} WHERE session_id = %s "
                f"AND namespace = %s AND {archive.key_column} = %s",
                (sid, archive_history_index.NAMESPACE, archive_history_index.KEY),
            )
        await connection.commit()
    await transition(writer, rid, RunState.CANCELLED, "finish")
    full = await writer.export_session_state(sid)
    await writer.archive_pending()
    archive = reader._archive
    assert await archive.export_session_state(sid) == full
    state = await archive._fetch_session(sid)
    assert state["_mutation_count"] < 16
    monkeypatch.setattr(archive, "_group_context_events", AsyncMock(side_effect=AssertionError("scanned history")))
    head = await writer.get_session(sid)
    selected = await reader.read_recent_context_window(
        sid, through_sequence=head.last_sequence, max_turns=1, max_bytes=16384,
    )
    assert selected is not None and selected[1] == {rid}
    assert selected[0] and all(event.run_id == rid for event in selected[0])
    assert await reader.read_events(rid) == await writer.read_events(rid)
    await reader.get_session(sid)
    assert sid in reader._deferred_command_receipts
    assert (rid, "start") not in reader._command_results
    duplicate = await reader.commit_run(
        run_id=rid, expected_revision=first.handle.run_revision, expected_states={RunState.QUEUED},
        new_state=RunState.RUNNING,
        drafts=(EventDraft(type="run.started", data=RunEventData(state="running")),),
        context=CONTEXT, idempotency_key="start",
    )
    assert duplicate.duplicate and duplicate.events == started.events


@pytest.mark.asyncio
@pytest.mark.parametrize("partially_archived", [False, True])
async def test_default_history_budget_reads_archived_prefix_and_pending_redis_turn(
    stores, monkeypatch, partially_archived,
):
    from sagents.v2.context import DefaultContextAssembler
    from sagents.v2.context.contracts import ContextBudget

    writer, reader = stores
    if not callable(getattr(reader._archive, "_query_recent_context_window", None)):
        pytest.skip("requires a SQL archive")
    old = await writer.create_run(command("old", text="early history " * 4000), CONTEXT)
    sid = old.handle.session_id
    await transition(writer, old.handle.run_id, RunState.CANCELLED, "finish-old")
    await writer.archive_pending()
    recent = await writer.create_run(command("recent", session_id=sid, text="recent history"), CONTEXT)
    if partially_archived:
        await writer.archive_pending()
    await transition(writer, recent.handle.run_id, RunState.CANCELLED, "finish-recent")
    current = command("current", session_id=sid, text="current request")
    run_id = (await writer.create_run(current, CONTEXT)).handle.run_id

    assembler = DefaultContextAssembler(history_reader=reader, budget=ContextBudget(max_input_tokens=2048))
    monkeypatch.setattr(assembler.history, "_project_base", AsyncMock(side_effect=AssertionError("read old history")))
    ledger = await assembler.initial_ledger(current, run_id=run_id)
    assert assembler.storage_history_base(run_id) is not None
    assert [message.content[0].text for message in ledger] == ["recent history", "current request"]


@pytest.mark.asyncio
async def test_two_instances_start_and_write_the_same_namespace(stores):
    first, second = stores
    assert first.key_prefix == second.key_prefix
    await asyncio.wait_for(asyncio.gather(first.start(None, {}), second.start(None, {})), 2)
    created = await asyncio.gather(
        first.create_run(command("first"), CONTEXT),
        second.create_run(command("second"), CONTEXT),
    )
    assert created[0].handle.run_id != created[1].handle.run_id
    assert (await second.get_run(created[0].handle.run_id)).state == RunState.QUEUED
    assert (await first.get_run(created[1].handle.run_id)).state == RunState.QUEUED


@pytest.mark.asyncio
async def test_cached_run_and_session_refresh_after_another_instance_commits(stores):
    first, second = stores
    created = await first.create_run(command(), CONTEXT)
    sid, rid = created.handle.session_id, created.handle.run_id
    initial = await first.get_session(sid)
    assert (await second.get_run(rid)).state == RunState.QUEUED
    await transition(second, rid, RunState.RUNNING, "running")
    assert (await first.get_run(rid)).state == RunState.RUNNING
    assert (await first.get_session(sid)).revision > initial.revision
    await transition(first, rid, RunState.CANCELLED, "cancel")
    assert (await second.get_run(rid)).state == RunState.CANCELLED


@pytest.mark.asyncio
async def test_concurrent_start_deduplicates_before_generating_a_new_session(stores):
    first, second = stores
    created = await asyncio.gather(
        first.create_run(command(), CONTEXT), second.create_run(command(), CONTEXT))
    assert created[0].handle.run_id == created[1].handle.run_id
    assert created[0].handle.session_id == created[1].handle.session_id
    assert sorted(value.duplicate for value in created) == [False, True]
    runs = await second.list_session_runs(created[0].handle.session_id)
    assert [run.run_id for run in runs] == [created[0].handle.run_id]
    with pytest.raises(SageV2Error) as conflict:
        await second.create_run(command(text="different request"), CONTEXT)
    assert conflict.value.info.code == "idempotency.conflict"
    assert [run.run_id for run in await first.list_session_runs(created[0].handle.session_id)] == [created[0].handle.run_id]


@pytest.mark.asyncio
async def test_subscription_replays_durable_events_from_another_instance(stores):
    first, second = stores
    created = await first.create_run(command(), CONTEXT)
    rid = created.handle.run_id
    before = await second.get_run(rid)
    result = await transition(first, rid, RunState.RUNNING, "running")
    stream = second.subscribe_events(EventCursor(run_id=rid, run_sequence=before.last_run_sequence))
    try:
        event = await asyncio.wait_for(anext(stream), 2)
    finally:
        await stream.aclose()
    assert event == result.events[0]
    assert event.run_sequence > before.last_run_sequence
    assert event in await second.read_events(rid)


@pytest.mark.asyncio
async def test_waiting_subscription_delivers_another_instances_next_commit(stores):
    first, second = stores
    created = await first.create_run(command(), CONTEXT)
    rid = created.handle.run_id
    before = await second.get_run(rid)
    observed_empty_read = asyncio.Event()
    original = second.read_events

    async def observed_read(*args, **kwargs):
        events = await original(*args, **kwargs)
        if not events:
            observed_empty_read.set()
        return events

    second.read_events = observed_read
    stream = second.subscribe_events(EventCursor(run_id=rid, run_sequence=before.last_run_sequence))
    pending = asyncio.create_task(anext(stream))
    try:
        await asyncio.wait_for(observed_empty_read.wait(), 2)
        result = await transition(first, rid, RunState.RUNNING, "running-live")
        event = await asyncio.wait_for(pending, 2)
        assert event == result.events[0]
        assert event in await original(rid)
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await stream.aclose()
        second.read_events = original


async def publish_preview(store, run_id, text):
    run = await store.get_run(run_id)
    return await store.publish_stream_preview(
        run_id=run_id, expected_revision=run.revision,
        drafts=(EventDraft(type="message.delta", item_id="assistant-message",
                           data=ItemEventData(operation="delta", delta=text)),),
        context=CONTEXT,
    )


@pytest.mark.asyncio
async def test_preview_sequences_are_shared_between_writers_without_advancing_canonical_cursor(stores):
    first, second = stores
    created = await first.create_run(command(), CONTEXT)
    rid = created.handle.run_id
    await transition(first, rid, RunState.RUNNING, "running")
    before = await second.get_run(rid)
    await publish_preview(first, rid, "first")
    assert [event.data.delta for event in await second.read_stream_previews(rid)] == ["first"]
    await publish_preview(second, rid, "second")
    for store in stores:
        previews = await store.read_stream_previews(rid)
        assert [event.data.delta for event in previews] == ["first", "second"]
        assert [event.preview_sequence for event in previews] == [1, 2]
        assert len({event.preview_epoch for event in previews}) == 1
        assert all(event.run_sequence == before.last_run_sequence for event in previews)
        assert (await store.get_run(rid)).last_run_sequence == before.last_run_sequence
    assert [event.preview_sequence for event in await first.read_stream_previews(
        rid, after_preview_sequence=1)] == [2]


@pytest.mark.asyncio
async def test_waiting_subscription_delivers_cross_instance_preview_after_its_preview_cursor(stores):
    first, second = stores
    created = await first.create_run(command(), CONTEXT)
    rid = created.handle.run_id
    await transition(first, rid, RunState.RUNNING, "running")
    await publish_preview(first, rid, "seen")
    before = await second.get_run(rid)
    seen, = await second.read_stream_previews(rid)
    observed_empty_read = asyncio.Event()
    original = second._read_preview_page

    async def observed_read(*args, **kwargs):
        page = await original(*args, **kwargs)
        if not page[1]:
            observed_empty_read.set()
        return page

    second._read_preview_page = observed_read
    stream = second.subscribe_events(EventCursor(
        run_id=rid, run_sequence=before.last_run_sequence,
        preview_sequence=seen.preview_sequence, preview_epoch=seen.preview_epoch))
    pending = asyncio.create_task(anext(stream))
    try:
        await asyncio.wait_for(observed_empty_read.wait(), 2)
        await publish_preview(first, rid, "new")
        event = await asyncio.wait_for(pending, 2)
        assert event.type == "message.delta"
        assert event.data.delta == "new"
        assert event.preview_sequence == seen.preview_sequence + 1
        assert event.preview_epoch == seen.preview_epoch
        assert event.run_sequence == before.last_run_sequence
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await stream.aclose()
        second._read_preview_page = original


@pytest.mark.asyncio
async def test_old_preview_epoch_without_retained_preview_emits_an_explicit_gap(stores):
    first, second = stores
    created = await first.create_run(command(), CONTEXT)
    rid = created.handle.run_id
    before = await second.get_run(rid)
    stream = second.subscribe_events(EventCursor(
        run_id=rid, run_sequence=before.last_run_sequence,
        preview_sequence=10, preview_epoch="previous-process-epoch"))
    try:
        gap = await asyncio.wait_for(anext(stream), 2)
    finally:
        await stream.aclose()
    assert gap.type == "stream.gap"
    assert gap.data.state == "preview_epoch_changed"
    assert gap.data.from_sequence == 10
    assert gap.preview_epoch != "previous-process-epoch"
    assert gap.run_sequence == before.last_run_sequence


@pytest.mark.asyncio
@pytest.mark.parametrize("lose_fence", ["replace", "delete"])
async def test_worker_fence_loss_between_validation_and_exec_rejects_the_commit(stores, lose_fence):
    first, second = stores
    created = await first.create_run(command(), CONTEXT)
    rid, sid = created.handle.run_id, created.handle.session_id
    before = await first.get_run(rid)
    before_events = await first.read_events(rid)
    before_redis = await first._redis.hgetall(first._session_key(sid))
    fence = RedisMutationFence(first.redis_url, first._key("test-worker-fence"), "old-worker")
    await first._redis.set(fence.key, fence.token)
    original_pipeline = first._redis.pipeline
    injected = False

    def racing_pipeline(*args, **kwargs):
        pipe = original_pipeline(*args, **kwargs)
        original_execute = pipe.execute

        async def execute(*args, **kwargs):
            nonlocal injected
            writes_session = any(
                str(command[0]).upper() == "HSET" and command[1] == first._session_key(sid)
                for command, _ in pipe.command_stack
            )
            if writes_session and not injected:
                injected = True
                if lose_fence == "replace":
                    await second._redis.set(fence.key, "new-worker")
                else:
                    await second._redis.delete(fence.key)
            return await original_execute(*args, **kwargs)

        pipe.execute = execute
        return pipe

    first._redis.pipeline = racing_pipeline
    token = active_worker_fence.set(fence)
    try:
        with pytest.raises(SageV2Error) as rejected:
            await transition(first, rid, RunState.RUNNING, "stale-write")
        assert rejected.value.info.code == "scheduler.fence_rejected"
        assert injected, "the worker fence must be lost after WATCH and before EXEC"
    finally:
        active_worker_fence.reset(token)
        first._redis.pipeline = original_pipeline
    assert await second.get_run(rid) == before
    assert await second.read_events(rid) == before_events
    assert await second._redis.hgetall(second._session_key(sid)) == before_redis


@pytest.mark.asyncio
async def test_expired_scheduler_owner_cannot_dispatch_a_session_mutation(stores):
    from sagents.v2.contracts.common import utc_now
    from sagents.v2.runtime.execution.scheduler.contracts import WorkItem
    from sagents.v2.runtime.execution.scheduler.plugins.redis_distributed import RedisDistributedScheduler

    first, second = stores
    created = await first.create_run(command(), CONTEXT)
    rid = created.handle.run_id
    before = await first.get_run(rid)
    schedulers = []
    for store in (first, second):
        scheduler = RedisDistributedScheduler(redis_url=store.redis_url, key_prefix=store.key_prefix + ":scheduler-fence-test")
        scheduler._redis = store._redis
        schedulers.append(scheduler)
    try:
        await schedulers[0].submit(WorkItem(
            work_id="fenced-work", run_id=rid, tenant_id="tenant",
            available_at=utc_now(), idempotency_key="fenced-work"))
        old = await schedulers[0].claim(
            "old-worker", lease_duration=timedelta(seconds=0.08), wait_timeout=0)
        assert old is not None
        replacement = await asyncio.wait_for(schedulers[1].claim(
            "new-worker", lease_duration=timedelta(seconds=30), wait_timeout=1), 2)
        assert replacement is not None and replacement.fencing_token > old.fencing_token
        dispatched = False

        async def mutate():
            nonlocal dispatched
            dispatched = True
            return await transition(first, rid, RunState.RUNNING, "expired-owner-write")

        with pytest.raises(SageV2Error) as rejected:
            await schedulers[0].execute_fenced(old, mutate)
        assert rejected.value.info.code == "scheduler.fence_rejected"
        assert not dispatched
        assert await second.get_run(rid) == before
    finally:
        for scheduler in schedulers:
            await scheduler.close()


@pytest.mark.asyncio
async def test_deletion_on_another_instance_evicts_cached_state_and_cannot_be_rewritten(stores):
    first, second = stores
    created = await first.create_run(command(), CONTEXT)
    sid, rid = created.handle.session_id, created.handle.run_id
    await transition(first, rid, RunState.CANCELLED, "cancel")
    await first.archive_pending()
    await second.get_run(rid)
    await second.get_session(sid)
    await first.delete_session(sid)
    for read, identity, code in (
        (second.get_session, sid, "session.not_found"),
        (second.get_run, rid, "run.not_found"),
    ):
        with pytest.raises(SageV2Error) as missing:
            await read(identity)
        assert missing.value.info.code == code
    with pytest.raises(SageV2Error) as missing:
        await second.create_run(command("following", session_id=sid), CONTEXT)
    assert missing.value.info.code == "session.not_found"
    with pytest.raises(SageV2Error):
        await first.get_session(sid)


@pytest.mark.asyncio
async def test_cached_read_views_and_metadata_refresh_after_remote_commit_and_delete(stores):
    first, second = stores
    created = await first.create_run(command(), CONTEXT)
    sid, rid = created.handle.session_id, created.handle.run_id
    await second.get_run(rid)
    assert (await second.read_session_views([sid]))[sid].runs[0].run.state == RunState.QUEUED
    assert (await second.authorized_run_metadata_page([sid], CONTEXT))[0].state == RunState.QUEUED
    await transition(first, rid, RunState.RUNNING, "running")
    views = await second.read_session_views([sid], include_events=True)
    assert views[sid].runs[0].run.state == RunState.RUNNING
    assert views[sid].runs[0].events[-1].type == "run.started"
    assert (await second.authorized_run_metadata_page([sid], CONTEXT))[0].state == RunState.RUNNING
    await transition(first, rid, RunState.CANCELLED, "cancel")
    await first.archive_pending()
    assert (await second.read_session_views([sid]))[sid].runs[0].run.state == RunState.CANCELLED
    await first.delete_session(sid)
    assert await second.read_session_views([sid], include_events=True) == {}
    assert await second.authorized_run_metadata_page([sid], CONTEXT) == ()


@pytest.mark.asyncio
async def test_authorized_metadata_index_pages_without_loading_hot_ledger(stores):
    first, second = stores
    initial = (await first.create_run(command("metadata-first", text="large" * 30000), CONTEXT)).handle
    sid = initial.session_id
    await transition(first, initial.run_id, RunState.CANCELLED, "metadata-cancel")
    following = (await first.create_run(command("metadata-second", session_id=sid), CONTEXT)).handle
    key = first._session_key(sid)
    await first._redis.hdel(key, "run_metadata_revision")
    assert (await second.authorized_run_metadata_page([sid], CONTEXT, limit=1))[0].run_id == initial.run_id
    assert await first._redis.hget(key, "run_metadata_revision") == await first._redis.hget(key, "revision")
    outsider = CONTEXT.model_copy(update={"actor": CONTEXT.actor.model_copy(update={"principal_id": "other"})})
    with patch.object(second, "_run_metadata_batch", side_effect=AssertionError("ledger read")):
        page, = await second.authorized_run_metadata_page([sid], CONTEXT, limit=1)
        cursor = (sid, page.created_at.isoformat(), page.run_id)
        next_page, = await second.authorized_run_metadata_page([sid], CONTEXT, after=cursor, limit=1)
        assert next_page.run_id == following.run_id
        assert await second.authorized_run_metadata_page([sid], outsider) == ()
        assert (await second.authorized_run_metadata_page([sid], CONTEXT, states=(RunState.QUEUED,))) == (next_page,)
    await transition(first, following.run_id, RunState.CANCELLED, "metadata-finish")
    await first.archive_pending()
    await first._redis.delete(key)
    with patch.object(second, "_run_metadata_batch", side_effect=AssertionError("unbounded SQL metadata batch")):
        archived, = await second.authorized_run_metadata_page([sid], CONTEXT, after=cursor, limit=1)
        assert archived.run_id == following.run_id and archived.state == RunState.CANCELLED


@pytest.mark.asyncio
async def test_topology_index_migrates_legacy_edges_and_cleans_up_tombstones(stores):
    first, second = stores
    parent = (await first.create_run(command("tree-root"), CONTEXT)).handle
    child = (await first.create_run(command("tree-child").model_copy(update={"parent_run_id": parent.run_id}), CONTEXT)).handle
    grandchild = (await first.create_run(command("tree-grandchild").model_copy(update={"parent_run_id": child.run_id}), CONTEXT)).handle
    redis = first._redis
    await redis.zrem(first._key("child-edges:v2"), parent.session_id + "\0" + child.session_id)
    assert await second.list_direct_child_session_ids(parent.session_id) == [child.session_id]
    assert await redis.hget(first._key("parents"), child.session_id) == parent.session_id
    # A legacy writer reparents the child without changing either count.
    await redis.hset(first._key("parents"), child.session_id, "other-parent")
    assert await second.list_direct_child_session_ids(parent.session_id) == []
    assert await second.list_direct_child_session_ids("other-parent") == [child.session_id]
    await redis.hset(first._key("parents"), child.session_id, parent.session_id)
    assert set(await second.list_workspace_descendant_ids([parent.session_id])) == {
        child.session_id, grandchild.session_id}
    for run in (parent, child, grandchild):
        await transition(first, run.run_id, RunState.CANCELLED, f"cancel-{run.run_id}")
    await first.delete_session(parent.session_id)
    await first.archive_pending()
    assert await second.list_workspace_descendant_ids([parent.session_id]) == []
    assert await redis.zcard(first._key("child-edges:v2")) == 0


@pytest.mark.asyncio
async def test_incremental_archive_retries_without_refetching_committed_attachments(stores):
    first, second = stores
    run = (await first.create_run(command("archive-incremental"), CONTEXT)).handle
    sid = run.session_id

    async def content(value):
        yield value

    async def put(identity, value):
        await first.put_attachment(sid, artifact_id=identity, media_type="application/octet-stream",
                                   content=content(value), context=CONTEXT)
        await first._redis.sadd(first._key("pending"), sid)

    await put("baseline", b"old" * 262144)
    await first._archive_session(sid)
    await put("increment", b"new" * 262144)
    with patch.object(first, "_read_archive_attachment", wraps=first._read_archive_attachment) as reads:
        with patch.object(first._archive, "archive_batch", side_effect=OSError("interrupted revision append")):
            with pytest.raises(OSError, match="interrupted revision"):
                await first._archive_session(sid)
        await first._archive_session(sid)
        assert [call.args[1] for call in reads.call_args_list] == ["increment"]
    assert await second._archive._read_attachment_bytes(sid, "increment") == b"new" * 262144
    assert await first._archive.revision(sid) == int(await first._redis.hget(first._session_key(sid), "revision"))


@pytest.mark.asyncio
async def test_parent_delete_rechecks_child_created_after_its_descendant_snapshot(stores):
    first, second = stores
    parent = await first.create_run(command(), CONTEXT)
    sid, rid = parent.handle.session_id, parent.handle.run_id
    await transition(first, rid, RunState.CANCELLED, "cancel")
    snapshot_read, resume_delete = asyncio.Event(), asyncio.Event()
    original = first._archive.list_workspace_descendant_ids

    async def paused_snapshot(session_ids):
        result = await original(session_ids)
        snapshot_read.set()
        await resume_delete.wait()
        return result

    first._archive.list_workspace_descendant_ids = paused_snapshot
    deleting = asyncio.create_task(first.delete_session(sid))
    creating = None
    try:
        await asyncio.wait_for(snapshot_read.wait(), 2)
        creating = asyncio.create_task(second.create_run(
            command("child").model_copy(update={"parent_run_id": rid}), CONTEXT))
        # A correct provider may hold a topology guard before this snapshot.
        # Preserve the real wait: the competing admission can then remain
        # blocked until deletion resumes, rather than forcing one lock design.
        try:
            await asyncio.wait_for(asyncio.shield(creating), 0.05)
        except TimeoutError:
            pass
        resume_delete.set()
        deletion, child = await asyncio.wait_for(asyncio.gather(
            deleting, creating, return_exceptions=True), 2)
        if isinstance(child, SageV2Error):
            assert deletion is None
            assert child.info.code in {"session.not_found", "run.not_found", "run_id.not_found"}
            with pytest.raises(SageV2Error):
                await second.get_session(sid)
        else:
            assert not isinstance(child, BaseException)
            assert isinstance(deletion, SageV2Error), "parent deletion and new child admission cannot both succeed"
            assert deletion.info.code == "session.active_run"
            assert (await first.get_session(sid)).session_id == sid
            assert (await second.get_run(child.handle.run_id)).state == RunState.QUEUED
    finally:
        resume_delete.set()
        deleting.cancel()
        if creating is not None:
            creating.cancel()
            await asyncio.gather(creating, return_exceptions=True)
        await asyncio.gather(deleting, return_exceptions=True)
        first._archive._list_descendant_ids = original


@pytest.mark.asyncio
async def test_submitter_future_finishes_when_another_dispatcher_executes_the_run(stores):
    from sagents.v2.runtime import HarnessRuntime
    from sagents.v2.runtime.execution.dispatcher import LocalWorkerDispatcher
    from sagents.v2.runtime.execution.scheduler.plugins.redis_distributed import RedisDistributedScheduler

    first, second = stores
    created = await first.create_run(command(), CONTEXT)
    remotely_committed = asyncio.Event()
    executions = []

    class CompletingAgent:
        def __init__(self, store, node):
            self.runtime = HarnessRuntime(store)
            self.node = node

        def ensure_execution(self, run_id, context, *, resume):
            async def execute():
                executions.append(self.node)
                assert self.node == "worker-b", "only the remote worker may execute this Run"
                current = await self.runtime.get_run(run_id)
                running = await self.runtime.start_execution(
                    run_id=run_id, expected_revision=current.revision, context=context,
                    idempotency_key="remote-start")
                completed = await self.runtime.complete_run(
                    run_id=run_id, expected_revision=running.revision, context=context,
                    idempotency_key="remote-complete")
                remotely_committed.set()
                return completed

            return asyncio.create_task(execute())

    schedulers = []
    for store in stores:
        scheduler = RedisDistributedScheduler(
            redis_url=store.redis_url, key_prefix=store.key_prefix + ":remote-dispatch-test")
        scheduler._redis = store._redis
        schedulers.append(scheduler)
    original_claim = schedulers[0].claim

    async def claim_after_remote_completion(*args, **kwargs):
        # Control only timing: both providers retain real Redis admission,
        # claims, leases and cancellation. A cannot steal the submitted work
        # before B commits it, then resumes real empty claims and settlement.
        await remotely_committed.wait()
        return await original_claim(*args, **kwargs)

    schedulers[0].claim = claim_after_remote_completion
    dispatchers = [LocalWorkerDispatcher(
        scheduler, max_concurrent_runs=1, lease_seconds=30, distributed_claims=True)
        for scheduler in schedulers]
    agents = [CompletingAgent(first, "submitter-a"), CompletingAgent(second, "worker-b")]
    dispatchers[1].attach_recovery_agent(cast('RecoveryAgent', agents[1]))
    try:
        result = await dispatchers[0].submit(cast('RecoveryAgent', agents[0]), created.handle, CONTEXT)
        await dispatchers[1].start(recover=False)
        await asyncio.wait_for(remotely_committed.wait(), 2)
        assert (await first.get_run(created.handle.run_id)).state == RunState.COMPLETED
        completed = await asyncio.wait_for(asyncio.shield(result), 2)
        assert completed.run_id == created.handle.run_id
        assert completed.state == RunState.COMPLETED
        assert executions == ["worker-b"]
    finally:
        for dispatcher in dispatchers:
            await dispatcher.close()
        for scheduler in schedulers:
            await scheduler.close()


@pytest.mark.asyncio
async def test_deleted_start_key_is_reusable_even_when_submitter_has_the_old_session_cached(stores):
    first, second = stores
    original = await first.create_run(command(), CONTEXT)
    await transition(second, original.handle.run_id, RunState.CANCELLED, "cancel-original")
    await second.delete_session(original.handle.session_id)
    replacement = await first.create_run(command(), CONTEXT)
    duplicate = await second.create_run(command(), CONTEXT)
    assert not replacement.duplicate
    assert duplicate.duplicate
    assert replacement.handle.run_id != original.handle.run_id
    assert replacement.handle.session_id != original.handle.session_id
    assert duplicate.handle.run_id == replacement.handle.run_id
    assert duplicate.handle.session_id == replacement.handle.session_id
    for store in stores:
        assert (await store.get_run(replacement.handle.run_id)).state == RunState.QUEUED
        with pytest.raises(SageV2Error):
            await store.get_run(original.handle.run_id)


@pytest.mark.asyncio
async def test_concurrent_previews_for_different_runs_keep_each_runs_original_epoch(stores):
    first, _ = stores
    runs = [await first.create_run(command(key), CONTEXT) for key in ("first-run", "second-run")]
    expected = {}
    revisions = {}
    session_ids = set()
    for created in runs:
        rid = created.handle.run_id
        await transition(first, rid, RunState.RUNNING, "running-" + rid)
        await publish_preview(first, rid, "initial")
        preview, = await first.read_stream_previews(rid)
        expected[rid] = preview.preview_epoch
        revisions[rid] = (await first.get_run(rid)).revision
        session_ids.add(created.handle.session_id)
    assert len(set(expected.values())) == 2
    original_access = first._prepare_session_access
    reads = {sid: 0 for sid in session_ids}
    both_publications_ready = asyncio.Event()
    waiting = set()

    async def interleaved_access(session_id):
        await original_access(session_id)
        if session_id not in reads:
            return
        reads[session_id] += 1
        if reads[session_id] == 1:
            # The publisher selects its epoch before entering the coordinator.
            # Hold both calls there so shared mutable epoch state would race.
            waiting.add(session_id)
            if waiting == session_ids:
                both_publications_ready.set()
            await asyncio.wait_for(both_publications_ready.wait(), 2)

    first._prepare_session_access = interleaved_access
    try:
        await asyncio.wait_for(asyncio.gather(*(
            first.publish_stream_preview(
                run_id=rid, expected_revision=revisions[rid],
                drafts=(EventDraft(type="message.delta", item_id="assistant-message",
                                   data=ItemEventData(operation="delta", delta="concurrent")),),
                context=CONTEXT,
            ) for rid in expected
        )), 3)
        assert waiting == session_ids
        assert all(count == 1 for count in reads.values())
    finally:
        first._prepare_session_access = original_access
    for rid, epoch in expected.items():
        previews = await first.read_stream_previews(rid)
        assert [event.preview_sequence for event in previews] == [1, 2]
        assert [event.data.delta for event in previews] == ["initial", "concurrent"]
        assert {event.preview_epoch for event in previews} == {epoch}


@pytest.mark.asyncio
async def test_preview_caught_up_reads_only_watermark_and_validates_new_suffix(stores, monkeypatch):
    from sagents.v2.contracts.events import RuntimeEvent

    first, second = stores
    rid = (await first.create_run(command(), CONTEXT)).handle.run_id
    await transition(first, rid, RunState.RUNNING, "running")
    run = await first.get_run(rid)
    await first.publish_stream_preview(
        run_id=rid, expected_revision=run.revision, context=CONTEXT,
        drafts=tuple(EventDraft(type="message.delta", item_id="assistant-message",
                                data=ItemEventData(operation="delta", delta=str(index)))
                     for index in range(2048)),
    )
    calls = []
    validate = RuntimeEvent.model_validate_json

    def observed(raw):
        calls.append(raw)
        return validate(raw)

    monkeypatch.setattr(RuntimeEvent, "model_validate_json", observed)
    for _ in range(10):
        assert await second.read_stream_previews(rid, after_preview_sequence=2048) == ()
    assert calls == []
    await publish_preview(first, rid, "new")
    event, = await second.read_stream_previews(rid, after_preview_sequence=2048)
    assert event.preview_sequence == 2049
    assert len(calls) == 1
    assert await first._redis.zcard(first._key("preview-events:" + rid)) == 2048


@pytest.mark.asyncio
async def test_preview_migrates_legacy_buffer_then_reports_overflow_and_hides_completed(stores):
    import json

    from sagents.v2.contracts.common import utc_now
    from sagents.v2.contracts.items import ItemSnapshot, ItemStatus, MessageItemData

    first, second = stores
    first.max_preview_events = second.max_preview_events = 3
    rid = (await first.create_run(command(), CONTEXT)).handle.run_id
    await transition(first, rid, RunState.RUNNING, "running")
    await publish_preview(first, rid, "old")
    old, = await second.read_stream_previews(rid)
    key = first._key("previews:" + rid)
    index = first._key("preview-events:" + rid)
    # Model an in-flight buffer left by the previous binary.
    await first._redis.hdel(key, "indexed_sequence")
    await first._redis.hset(key, "events", json.dumps([old.model_dump(mode="json")]))
    await first._redis.delete(index)
    assert (await second.read_stream_previews(rid)) == (old,)
    await publish_preview(first, rid, "migrated")
    assert [e.preview_sequence for e in await second.read_stream_previews(rid)] == [1, 2]
    for text in ("three", "four", "five", "six"):
        await publish_preview(first, rid, text)
    stream = second.subscribe_events(EventCursor(run_id=rid, run_sequence=old.run_sequence,
        preview_sequence=old.preview_sequence, preview_epoch=old.preview_epoch))
    try:
        gap = await asyncio.wait_for(anext(stream), 2)
        assert gap.type == "stream.gap" and gap.data.state == "preview_buffer_overflow"
        next_event = await asyncio.wait_for(anext(stream), 2)
        assert next_event.preview_sequence == 4 and next_event.preview_epoch == old.preview_epoch
    finally:
        await stream.aclose()

    run = await first.get_run(rid)
    now = utc_now()
    item = ItemSnapshot(item_id="assistant-message", run_id=rid, status=ItemStatus.COMPLETED,
        data=MessageItemData(role="assistant", content=(TextBlock(text="canonical"),)),
        created_at=now, updated_at=now)
    await first.commit_run(run_id=rid, expected_revision=run.revision, expected_states={RunState.RUNNING},
        new_state=RunState.RUNNING, context=CONTEXT, idempotency_key="complete-item",
        drafts=(EventDraft(type="message.completed", item_id=item.item_id,
            data=ItemEventData(operation="completed", item=item)),))
    assert await second.read_stream_previews(rid) == ()
    durable = await second.read_events(rid, after_sequence=old.run_sequence)
    assert [event.type for event in durable] == ["message.completed"]


@pytest.mark.asyncio
async def test_recovery_intent_survives_missing_resident_membership_without_loading_history(stores, monkeypatch):
    first, second = stores
    created = await first.create_run(command(), CONTEXT)
    rid, sid = created.handle.run_id, created.handle.session_id
    assert await first._redis.srem(first._key("resident"), sid)
    with monkeypatch.context() as patch:
        patch.setattr(second, "get_session", AsyncMock(side_effect=AssertionError("hydrated history")))
        intent, = await second.list_dispatchable_runs()
    assert intent.run.run_id == rid
    assert intent.run.state == RunState.QUEUED
    assert intent.context == CONTEXT

    # The legacy path still resolves canonical state when the derived fields
    # are absent. An old producer need only maintain its resident membership.
    await first._redis.sadd(first._key("resident"), sid)
    await first._redis.hdel(first._session_key(sid), "dispatch_revision", "dispatch_intents")
    legacy, = await second.list_dispatchable_runs()
    assert legacy == intent
    await transition(first, rid, RunState.CANCELLED, "cancel")
    assert await second.list_dispatchable_runs() == ()


@pytest.mark.asyncio
async def test_two_recovery_workers_requeue_original_runs_without_stealing_live_lease(stores):
    from collections import Counter

    from sagents.v2.runtime import HarnessRuntime
    from sagents.v2.runtime.execution.dispatcher import LocalWorkerDispatcher
    from sagents.v2.runtime.execution.scheduler import LeaseReleaseReason
    from sagents.v2.runtime.execution.scheduler.plugins.redis_distributed import RedisDistributedScheduler
    from sagents.v2.runtime.session.fencing import LeaseFencedSessionStore

    first, second = stores
    handles = [(await first.create_run(command(f"lost-handoff-{index}"), CONTEXT)).handle
               for index in range(8)]
    broken = (await first.create_run(command("unreadable-sibling"), CONTEXT)).handle
    broken_key = first._session_key(broken.session_id)
    broken_base = await first._redis.hget(broken_key, "base")
    original_intents = await first._redis.hget(broken_key, "dispatch_intents")

    executions = Counter()

    class CompletingAgent:
        def __init__(self, store):
            self.runtime = HarnessRuntime(store)

        def ensure_execution(self, run_id, context, *, resume):
            async def execute():
                assert not resume
                executions[run_id] += 1
                current = await self.runtime.get_run(run_id)
                running = await self.runtime.start_execution(
                    run_id=run_id, expected_revision=current.revision, context=context,
                    idempotency_key="recovered-start")
                await asyncio.sleep(.01)
                return await self.runtime.complete_run(
                    run_id=run_id, expected_revision=running.revision, context=context,
                    idempotency_key="recovered-complete")

            return asyncio.create_task(execute())

    schedulers, dispatchers = [], []
    for store in stores:
        scheduler = RedisDistributedScheduler(
            redis_url=store.redis_url, key_prefix=store.key_prefix + ":orphan-recovery",
            max_concurrent_runs=3, max_concurrent_runs_per_tenant=3)
        scheduler._redis = store._redis
        scheduler_store = LeaseFencedSessionStore(store, scheduler)
        dispatcher = LocalWorkerDispatcher(scheduler, max_concurrent_runs=1, lease_seconds=30,
            max_concurrent_runs_per_tenant=3, distributed_claims=True,
            lease_scope_factory=scheduler_store.lease_scope, recovery_interval_seconds=.05)
        dispatcher.attach_recovery_agent(cast("RecoveryAgent", CompletingAgent(store)))
        schedulers.append(scheduler)
        dispatchers.append(dispatcher)

    async def wait_completed(run_ids):
        async with asyncio.timeout(15):
            while True:
                snapshots = await asyncio.gather(*(second.get_run(run_id) for run_id in run_ids))
                if all(snapshot.state == RunState.COMPLETED for snapshot in snapshots):
                    return
                await asyncio.sleep(.03)

    try:
        await schedulers[0].submit(dispatchers[0]._work_item(handles[0], CONTEXT, resume=False))
        live = await schedulers[0].claim("original-worker", lease_duration=timedelta(seconds=45), wait_timeout=0)
        assert live is not None
        await first._redis.hset(broken_key, mapping={"dispatch_intents": "{", "base": "{"})
        first._recovery_required.add(broken.session_id)
        await asyncio.gather(*(dispatcher.start(recover=False) for dispatcher in dispatchers))
        await wait_completed([run.run_id for run in handles[1:]])
        assert executions[handles[0].run_id] == 0
        assert (await second.get_run(handles[0].run_id)).state == RunState.QUEUED
        await schedulers[0].assert_fence(live)
        await schedulers[0].release(live, LeaseReleaseReason.CANCELLED)
        await wait_completed([handles[0].run_id])
        assert executions == Counter({run.run_id: 1 for run in handles})
        await asyncio.gather(*(dispatcher.refresh_recovery() for dispatcher in dispatchers))
        assert await schedulers[0].pending_count() == 0
        assert broken.run_id not in executions
    finally:
        await asyncio.gather(*(dispatcher.close() for dispatcher in dispatchers))
        await first._redis.hset(broken_key, mapping={"dispatch_intents": original_intents, "base": broken_base})
        first._recovery_required.discard(broken.session_id)


@pytest.mark.asyncio
async def test_recovery_isolates_bad_session_and_rebuilds_only_derived_index(stores):
    first, second = stores
    good = (await first.create_run(command("good"), CONTEXT)).handle
    repairable = (await first.create_run(command("repairable"), CONTEXT)).handle
    unreadable = (await first.create_run(command("unreadable"), CONTEXT)).handle
    wrong_type = (await first.create_run(command("wrong-type"), CONTEXT)).handle
    repairable_key = first._session_key(repairable.session_id)
    unreadable_key = first._session_key(unreadable.session_id)
    wrong_type_key = first._session_key(wrong_type.session_id)
    original_base = await first._redis.hget(unreadable_key, "base")
    original_hash = await first._redis.hgetall(wrong_type_key)
    await first._redis.hset(repairable_key, "dispatch_intents", "{")
    await first._redis.hset(unreadable_key, mapping={"dispatch_intents": "{", "base": "{"})
    await first._redis.set(wrong_type_key, "not a hash")
    try:
        intents = await second.list_dispatchable_runs()
        assert {intent.run.run_id for intent in intents} == {good.run_id, repairable.run_id}
        assert all(intent.context == CONTEXT for intent in intents)
    finally:
        await first._redis.hset(unreadable_key, "base", original_base)
        await first._redis.delete(wrong_type_key)
        await first._redis.hset(wrong_type_key, mapping=original_hash)


def test_oversized_inline_image_skips_redis_event_index_encoding(monkeypatch):
    from sagents.v2.runtime.session.plugins._shared import redis_persistence

    oversized = {
        "run_sequence": 1,
        "data": {"kind": "item", "item": {"data": {"content": [
            {"kind": "image", "uri": "data:image/png;base64," + "A" * 20_000},
        ]}}},
    }
    small = {"run_sequence": 2, "data": {"kind": "step"}}
    mutation = {
        "upserts": {"runs": ({"run_id": "run", "last_run_sequence": 2},)},
        "patches": {},
        "appends": {"run_events": {"run": (oversized, small)}},
        "replacements": {},
    }
    encode = redis_persistence._json

    def encode_small(event):
        assert event is small
        return encode(event)

    monkeypatch.setattr(redis_persistence, "_json", encode_small)
    tails = redis_persistence.RedisSessionPersistence._event_tail_changes(object(), mutation)
    assert tails == {"run": (2, {encode(small): 2}, False)}


@pytest.mark.asyncio
async def test_durable_event_tail_handles_revision_only_updates_and_reconnect(stores, monkeypatch):
    first, second = stores
    handle = (await first.create_run(command(), CONTEXT)).handle
    rid, sid = handle.run_id, handle.session_id
    await transition(first, rid, RunState.RUNNING, "running")
    before = await first.get_run(rid)
    canonical = second.read_events

    async def no_aggregate(*args, **kwargs):
        pytest.fail("recent durable event page loaded an aggregate")

    async def no_previews(*args, **kwargs):
        pytest.fail("durable subscription read live previews")

    with monkeypatch.context() as patch:
        patch.setattr(second, "read_events", no_aggregate)
        for revision in range(8):
            current = await first.get_run(rid)
            await first.commit_run(run_id=rid, expected_revision=current.revision,
                expected_states={RunState.RUNNING}, new_state=RunState.RUNNING, drafts=(),
                context=CONTEXT, idempotency_key=f"revision-only-{revision}")
            assert await second.read_indexed_run_events(
                rid, sid, after_sequence=before.last_run_sequence, limit=5) == ()

    await publish_preview(first, rid, "preview")
    current = await first.get_run(rid)
    added = await first.commit_run(run_id=rid, expected_revision=current.revision,
        expected_states={RunState.RUNNING}, new_state=RunState.RUNNING, context=CONTEXT,
        idempotency_key="event-burst", drafts=tuple(
            EventDraft(type="message.delta", item_id="durable-message",
                       data=ItemEventData(operation="delta", delta="x"*18000 if i == 100 else str(i)))
            for i in range(320)))
    # Both a cold gap and an individually oversized event use canonical replay.
    assert await second.read_indexed_run_events(
        rid, sid, after_sequence=before.last_run_sequence, limit=3) == added.events[:3]
    large = added.events[100]
    assert await second.read_indexed_run_events(rid, sid, after_sequence=large.run_sequence-1, limit=1) == (large,)
    assert await canonical(rid, after_sequence=before.last_run_sequence) == added.events

    # Disconnection after delivering 31 events must resume from the exact next event.
    with monkeypatch.context() as patch:
        patch.setattr(second, "read_events", no_aggregate)
        patch.setattr(second, "_read_preview_page", no_previews)
        async def reconnect():
            cursor = added.events[-64].run_sequence - 1
            stream = second.subscribe_durable_events(EventCursor(run_id=rid, run_sequence=cursor), sid)
            first_page = tuple([await asyncio.wait_for(anext(stream), 5) for _ in range(31)])
            await stream.aclose()
            stream = second.subscribe_durable_events(
                EventCursor(run_id=rid, run_sequence=first_page[-1].run_sequence), sid)
            remaining = tuple([await asyncio.wait_for(anext(stream), 5) for _ in range(33)])
            await stream.aclose()
            assert (*first_page, *remaining) == added.events[-64:]

        await asyncio.gather(*(reconnect() for _ in range(16)))
        joined = asyncio.Event()
        proceed = asyncio.Event()
        read_page = second.read_indexed_run_events
        async def held_read(*args, **kwargs):
            joined.set()
            await proceed.wait()
            return await read_page(*args, **kwargs)
        shared = AsyncMock(side_effect=held_read)
        patch.setattr(second, "read_indexed_run_events", shared)
        streams = [second.subscribe_durable_events(
            EventCursor(run_id=rid, run_sequence=added.events[-1].run_sequence), sid) for _ in range(16)]
        waiting = [asyncio.create_task(anext(stream)) for stream in streams]
        try:
            await asyncio.wait_for(joined.wait(), 5)
            waiting[0].cancel()
            await asyncio.gather(waiting[0], return_exceptions=True)
            assert shared.await_count == 1
            proceed.set()
            current = await first.get_run(rid)
            live = await first.commit_run(run_id=rid, expected_revision=current.revision,
                expected_states={RunState.RUNNING}, new_state=RunState.RUNNING, context=CONTEXT,
                idempotency_key="live-event", drafts=(EventDraft(type="message.delta", item_id="durable-message",
                    data=ItemEventData(operation="delta", delta="after-reconnect")),))
            assert await asyncio.wait_for(asyncio.gather(*waiting[1:]), 5) == [live.events[0]] * (len(streams) - 1)
        finally:
            for task in waiting:
                task.cancel()
            await asyncio.gather(*waiting, return_exceptions=True)
            await asyncio.gather(*(stream.aclose() for stream in streams))

    # If an old writer advances past the index marker, never mistake a stale
    # indexed head for a caught-up cursor.
    session_key = first._session_key(sid)
    await first._redis.hset(session_key, "event_index_revision", "0")
    assert await second.read_indexed_run_events(
        rid, sid, after_sequence=added.events[-2].run_sequence, limit=1) == added.events[-1:]


async def test_indexed_terminal_deletion_preserves_authorization_without_hydration(stores):
    first, reader = stores
    created = await first.create_run(command("terminal-index"), CONTEXT)
    sid, rid = created.handle.session_id, created.handle.run_id
    run = await first.get_run(rid)
    await first.commit_run(run_id=rid, expected_revision=run.revision, expected_states={run.state},
                           new_state=RunState.CANCELLED, drafts=(), context=CONTEXT, idempotency_key="cancel")
    await first.archive_pending()
    if hasattr(first._archive, "archived_cleanup_head"):
        # A cold Redis miss after SQL ack must use the current archived head.
        await first._redis.delete(first._session_key(sid))
    with patch.object(reader, "_ensure_session_loaded", side_effect=AssertionError("loaded history")):
        other = CONTEXT.model_copy(update={"actor": CONTEXT.actor.model_copy(update={"principal_id": "other"})})
        with pytest.raises(SageV2Error) as denied:
            await reader.authorize_session_actor(sid, other)
        assert denied.value.info.code == "session.actor_not_authorized"
        await reader.authorize_session_actor(sid, CONTEXT)
        await reader.delete_session(sid)
        with patch.object(reader._redis, "sscan", side_effect=AssertionError("scanned unrelated sessions")):
            await reader.finish_session_deletions({sid})
    assert await reader._archive.revision(sid) is None


async def test_finish_retries_tree_deleted_during_last_scan_page(stores):
    writer, reader = stores
    root = (await writer.create_run(command("scan-root"), CONTEXT)).handle
    handles = [root]
    for i in range(16):
        child = await writer.create_run(command(f"scan-child-{i}").model_copy(
            update={"parent_run_id": root.run_id}), CONTEXT)
        handles.append(child.handle)
    for handle in reversed(handles):
        run = await writer.get_run(handle.run_id)
        await writer.commit_run(run_id=run.run_id, expected_revision=run.revision,
                                expected_states={run.state}, new_state=RunState.CANCELLED,
                                drafts=(), context=CONTEXT, idempotency_key="stop-" + run.run_id)
    await writer.archive_pending()
    pending = writer._key("pending")
    unrelated = [f"unrelated-{i}" for i in range(1000)]
    await writer._redis.sadd(pending, *unrelated)
    scan = reader._redis.sscan
    deleted = False

    async def race(*args, **kwargs):
        nonlocal deleted
        page = await scan(*args, **kwargs)
        if not page[0] and not deleted:
            deleted = True
            await writer.delete_session(root.session_id)
        return page

    with patch.object(reader._redis, "sscan", side_effect=race):
        await reader.finish_session_deletions({root.session_id})
    assert deleted
    for handle in handles:
        assert await reader._archive.revision(handle.session_id) is None
        assert not await reader._redis.sismember(pending, handle.session_id)
    assert await reader._redis.scard(pending) == len(unrelated)
    await writer._redis.srem(pending, *unrelated)


async def test_file_command_queries_do_not_hold_mutation_guard_and_discard_stale_sql(stores, monkeypatch):
    writer, reader = stores
    writer.archive_batch_rows = 1
    first = command("first", session_id="project")
    run = (await writer.create_run(first, CONTEXT)).handle
    await writer._archive_session(run.session_id)
    query_entered = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()

    async def exact(*args):
        query_entered[0].set()
        await release.wait()
        return True, None  # A stale miss must also be discarded.

    async def latest(*args):
        query_entered[1].set()
        await release.wait()
        return first

    monkeypatch.setattr(reader._archive, "_query_find_start_run", exact, raising=False)
    monkeypatch.setattr(reader._archive, "latest_authorized_session_command", latest, raising=False)
    lookups = asyncio.gather(reader.find_start_run("project", "first", CONTEXT),
                             reader.latest_authorized_session_command("project", CONTEXT))
    try:
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in query_entered)), 5)
        writer.coordination_wait_seconds = 0.2
        await transition(writer, run.run_id, RunState.RUNNING, "execute")
        await publish_preview(writer, run.run_id, "working")
        await transition(writer, run.run_id, RunState.CANCELLED, "finish")
        second = command("second", session_id="project")
        await writer.create_run(second, CONTEXT)
    finally:
        release.set()
        found, newest = await lookups
    assert found[1] == first
    assert newest == second


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stores, event_count", [(("mysql", "sql_only"), 10), (("mysql", "live"), 2279)], indirect=["stores"],
)
async def test_mysql_snapshot_after_implicit_attachment_select_and_guard_reads(stores, event_count):
    writer, reader = stores
    created = await writer.create_run(command("history"), CONTEXT)
    sid, rid = created.handle.session_id, created.handle.run_id
    running = await transition(writer, rid, RunState.RUNNING, "start")
    await writer.commit_run(
        run_id=rid, expected_revision=running.run.revision,
        expected_states={RunState.RUNNING}, new_state=RunState.RUNNING,
        context=CONTEXT, idempotency_key="long",
        drafts=tuple(EventDraft(type="message.delta", item_id="stream",
                                data=ItemEventData(operation="delta", delta=str(i)))
                     for i in range(event_count)),
    )
    terminal = await transition(writer, rid, RunState.CANCELLED, "finish")
    through = terminal.session.last_sequence
    await writer.archive_pending()
    archive = reader._archive
    assert await archive.revision(sid) == terminal.session.revision
    async with archive._reader_connection() as connection:
        physical = connection.thread_id()
    # Redis misses delegate to the SQL attachments table, even for empty results.
    assert await reader._read_attachment_batch(sid, ["absent"]) == {}
    assert await reader.read_context_canonical_run_ids(sid, through_sequence=through) == {rid}
    async with archive._reader_connection() as connection:
        assert connection.thread_id() == physical
    async with archive.session_guard(sid):
        assert await archive.revision(sid) == terminal.session.revision
        assert await archive._query_context_canonical_run_ids(sid, through) == {rid}
        assert await archive._query_context_canonical_run_ids(sid, through) == {rid}

    async def replay():
        return [event async for page in reader.iter_context_session_event_pages(
            sid, through_sequence=through, page_size=128,
        ) for event in page]

    pages = await asyncio.gather(*(replay() for _ in range(4)))
    assert pages[0][-1].session_sequence == through
    assert all(events == pages[0] for events in pages)
    assert sid not in reader._loaded_session_ids
    await writer._redis.delete(writer._session_key(sid))
    assert (await reader.get_session(sid)).last_sequence == through
    assert await reader.read_events(rid) == await writer.read_events(rid)


@pytest.mark.asyncio
@pytest.mark.parametrize("stores", [("mysql", "sql_only"), ("mysql", "live")], indirect=True)
async def test_mysql_nested_snapshot_preserves_outer_write_and_read_view(stores):
    first, second = stores
    archive = first._archive
    sid = (await first.create_run(command("nested"), CONTEXT)).handle.session_id
    await first._redis.sadd(first._key("pending"), sid)
    await first._archive_session(sid)

    async def put(connection, key):
        async with connection.cursor() as cursor:
            await cursor.execute(
                archive._archive_attachment_sql(), archive._archive_attachment_params(sid, key, b"value")
            )

    async with archive.session_guard(sid):
        async with archive._writer_connection() as outer:
            await put(outer, "private")
            await archive._query_context_canonical_run_ids(sid, 1)
            assert await archive._read_attachment_bytes(sid, "private") == b"value"
            assert not await second._archive.archived_attachment_ids(sid, ["private"])
            await outer.rollback()
        async with archive._reader_connection():
            assert not await archive.archived_attachment_ids(sid, ["published"])
            async with second._archive._writer_connection() as other:
                await put(other, "published")
                await other.commit()
            await archive._query_context_canonical_run_ids(sid, 1)
            assert not await archive.archived_attachment_ids(sid, ["published"])
        assert await archive.archived_attachment_ids(sid, ["private", "published"]) == {"published"}
