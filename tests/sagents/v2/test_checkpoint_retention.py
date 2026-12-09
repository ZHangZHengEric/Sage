"""Checkpoint payloads are recovery state; canonical events retain history."""

import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from sagents.v2.contracts.checkpoint import (
    Checkpoint,
    Suspension,
    SuspensionReason,
    SuspensionStatus,
)
from sagents.v2.contracts.commands import InputItem, StartRun
from sagents.v2.contracts.common import utc_now
from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.contracts.events import CheckpointEventData
from sagents.v2.contracts.items import TextBlock
from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.contracts.run_state import RunState, SessionConcurrencyMode
from sagents.v2.runtime.session.aggregate import SessionAggregate
from sagents.v2.runtime.session.contracts import EventDraft
from sagents.v2.runtime.session.journal import SessionAggregateSnapshotV2
from sagents.v2.runtime.session.plugins._shared.aggregate import DurableAggregateCache
from sagents.v2.runtime.session.plugins.filesystem import FilesystemSessionStore
from sagents.v2.runtime.session.state import SessionStoreCoordinator


CONTEXT = RequestContext(
    actor=ActorRef(principal_id="owner", principal_type=PrincipalType.USER)
)


async def create(store, key="start", session_id=None):
    return (await store.create_run(StartRun(
        agent_id="agent", resolved_spec_hash="spec", idempotency_key=key,
        session_id=session_id,
        session_concurrency_mode=SessionConcurrencyMode.SNAPSHOT_ISOLATED,
        input=(InputItem(role="user", content=(TextBlock(text="question"),)),),
    ), CONTEXT)).handle


def checkpoint(run, number, *, history="knowledge evidence " * 8192):
    return Checkpoint(
        checkpoint_id=f"checkpoint-{run.run_id}-{number}",
        checkpoint_codec_version="test/1", session_id=run.session_id,
        run_id=run.run_id, run_sequence=run.last_run_sequence + 1,
        session_revision=run.accepted_session_revision,
        state={"storage_history_base": [{"role": "tool", "content": history}]},
        resolved_spec_hash="spec", created_at=utc_now(),
    )


def capture_completion_checkpoints(monkeypatch):
    """Inspect recovery payloads before the terminal commit releases them."""
    from sagents.v2.agent.engine import AgentLoopEngine

    complete = AgentLoopEngine._complete
    captured = {}

    async def capture(engine, run, state, step_id, context, **kwargs):
        if run.checkpoint_id is not None:
            captured[run.run_id] = await engine.runtime.session_store.get_checkpoint(run.checkpoint_id)
        return await complete(engine, run, state, step_id, context, **kwargs)

    monkeypatch.setattr(AgentLoopEngine, "_complete", capture)
    return captured


def commit_arguments(run, saved, *, state=RunState.RUNNING, suspension=None):
    return dict(
        run_id=run.run_id, expected_revision=run.revision,
        expected_states={run.state}, new_state=state,
        drafts=(EventDraft(type="checkpoint.committed", data=CheckpointEventData(
            checkpoint_id=saved.checkpoint_id,
            checkpoint_codec_version=saved.checkpoint_codec_version,
            run_sequence=saved.run_sequence, session_revision=saved.session_revision,
        )),), context=CONTEXT, idempotency_key=f"commit-{saved.checkpoint_id}",
        checkpoint=saved, suspension=suspension,
    )


async def save(store, run, saved, **kwargs):
    return (await store.commit_run(**commit_arguments(run, saved, **kwargs))).run


async def assert_missing(store, saved):
    with pytest.raises(SageV2Error) as missing:
        await store.get_checkpoint(saved.checkpoint_id)
    # The filesystem locator and coordinator use different identity prefixes.
    assert missing.value.info.code.endswith(".not_found")


@pytest.mark.asyncio
async def test_replaced_checkpoints_do_not_multiply_large_history_in_snapshot():
    store = SessionStoreCoordinator()
    handle = await create(store)
    run = await store.get_run(handle.run_id)
    first = checkpoint(run, 0)
    run = await save(store, run, first)
    first_compact = DurableAggregateCache._compact_state(
        store._dump_session_state_locked(run.session_id)
    )
    first_size = len(json.dumps(first_compact).encode())
    checkpoint_size = len(json.dumps(first_compact["checkpoints"]).encode())
    for number in range(1, 16):
        latest = checkpoint(run, number)
        run = await save(store, run, latest)

    snapshot = store._dump_session_state_locked(run.session_id)
    # Measure the SQL compact_state: canonical events live in a separate table.
    compact = DurableAggregateCache._compact_state(snapshot)
    assert len(json.dumps(compact).encode()) < first_size * 1.2
    assert len(json.dumps(compact["checkpoints"]).encode()) <= checkpoint_size + 100
    assert [value["checkpoint_id"] for value in snapshot["checkpoints"]] == [latest.checkpoint_id]
    assert await store.get_latest_checkpoint(run.run_id) == latest
    await assert_missing(store, first)
    events = await store.read_events(run.run_id)
    assert len([event for event in events if event.type == "checkpoint.committed"]) == 16
    assert len(snapshot["command_results"]) == 16


@pytest.mark.asyncio
@pytest.mark.parametrize("status", list(SuspensionStatus))
async def test_suspension_reference_keeps_its_checkpoint_when_latest_advances(status):
    store = SessionStoreCoordinator()
    handle = await create(store)
    run = await store.get_run(handle.run_id)
    pinned = checkpoint(run, 0)
    suspension = Suspension(
        suspension_id="suspension", run_id=run.run_id,
        reason=SuspensionReason.MANUAL_PAUSE, status=status, blocking_scope="run",
        checkpoint_id=pinned.checkpoint_id, checkpoint_sequence=pinned.run_sequence,
        resume_policy="manual", requested_at=utc_now(),
    )
    run = await save(store, run, pinned, state=RunState.SUSPENDED, suspension=suspension)
    superseded = checkpoint(run, 1)
    run = await save(store, run, superseded)
    latest = checkpoint(run, 2)
    run = await save(store, run, latest)

    assert await store.get_checkpoint(pinned.checkpoint_id) == pinned
    assert await store.get_suspension(suspension.suspension_id) == suspension
    assert await store.get_latest_checkpoint(run.run_id) == latest
    await assert_missing(store, superseded)


@pytest.mark.asyncio
async def test_pruning_keeps_other_runs_and_other_sessions_checkpoints():
    store = SessionStoreCoordinator()
    first = await create(store, "first")
    second = await create(store, "second", first.session_id)
    other = await create(store, "other")
    saved = []
    for handle in (first, second, other):
        run = await store.get_run(handle.run_id)
        item = checkpoint(run, 0)
        await save(store, run, item)
        saved.append(item)
    run = await store.get_run(first.run_id)
    replacement = checkpoint(run, 1)
    await save(store, run, replacement)

    await assert_missing(store, saved[0])
    assert await store.get_checkpoint(saved[1].checkpoint_id) == saved[1]
    assert await store.get_checkpoint(saved[2].checkpoint_id) == saved[2]


@pytest.mark.asyncio
async def test_replaced_checkpoint_commit_remains_idempotent():
    store = SessionStoreCoordinator()
    handle = await create(store)
    run = await store.get_run(handle.run_id)
    first = checkpoint(run, 0)
    arguments = commit_arguments(run, first)
    receipt = await store.commit_run(**arguments)
    replacement = checkpoint(receipt.run, 1)
    current = await save(store, receipt.run, replacement)
    duplicate = await store.commit_run(**arguments)

    assert duplicate.duplicate is True
    assert duplicate.run == receipt.run
    assert duplicate.events == receipt.events
    assert await store.get_run(run.run_id) == current
    assert await store.get_latest_checkpoint(run.run_id) == replacement
    await assert_missing(store, first)


@pytest.mark.asyncio
async def test_next_checkpoint_prunes_accumulated_legacy_checkpoints_and_replays_deletes():
    class CapturingStore(SessionStoreCoordinator):
        async def _commit_storage_locked(self, session_id):
            self.delta = self._session_mutation_locked(session_id)

    store = CapturingStore()
    handle = await create(store)
    run = await store.get_run(handle.run_id)
    retained = checkpoint(run, 0)
    run = await save(store, run, retained)
    # Simulate the historical persisted aggregate that accumulated old points.
    obsolete = [checkpoint(run, number) for number in range(1, 5)]
    for item in obsolete:
        store._checkpoints[item.checkpoint_id] = item
    before = SessionAggregate(SessionAggregateSnapshotV2.model_validate(
        store._dump_session_state_locked(run.session_id)
    ))
    latest = checkpoint(run, 5)
    await save(store, run, latest)
    restored = before.apply(store.delta)

    assert [value.checkpoint_id for value in restored.snapshot.checkpoints] == [latest.checkpoint_id]
    assert await store.get_latest_checkpoint(run.run_id) == latest
    for item in [retained, *obsolete]:
        await assert_missing(store, item)


@pytest.mark.asyncio
async def test_checkpoint_replacement_rolls_back_with_failed_durable_write(tmp_path, monkeypatch):
    path = tmp_path / "sessions"
    store = FilesystemSessionStore(path)
    try:
        handle = await create(store)
        run = await store.get_run(handle.run_id)
        first = checkpoint(run, 0)
        run = await save(store, run, first)
        prior_events = await store.read_events(run.run_id)
        replacement = checkpoint(run, 1)

        def fail_write(*args, **kwargs):
            raise OSError("checkpoint write failed")

        with monkeypatch.context() as patch:
            patch.setattr(store, "_write_session_state", fail_write)
            with pytest.raises(OSError, match="checkpoint write failed"):
                await save(store, run, replacement)
        assert await store.get_run(run.run_id) == run
        assert await store.get_latest_checkpoint(run.run_id) == first
        assert await store.read_events(run.run_id) == prior_events
        await assert_missing(store, replacement)
    finally:
        await store.close()

    reopened = FilesystemSessionStore(path)
    try:
        assert await reopened.get_run(run.run_id) == run
        assert await reopened.get_latest_checkpoint(run.run_id) == first
        await assert_missing(reopened, replacement)
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_checkpoint_deletion_and_idempotency_survive_filesystem_restart(tmp_path):
    path = tmp_path / "sessions"
    store = FilesystemSessionStore(path)
    try:
        handle = await create(store)
        run = await store.get_run(handle.run_id)
        first = checkpoint(run, 0)
        arguments = commit_arguments(run, first)
        first_receipt = await store.commit_run(**arguments)
        latest = checkpoint(first_receipt.run, 1)
        final_run = await save(store, first_receipt.run, latest)
        events = await store.read_events(run.run_id)
    finally:
        await store.close()

    reopened = FilesystemSessionStore(path)
    try:
        assert await reopened.get_run(run.run_id) == final_run
        assert await reopened.get_latest_checkpoint(run.run_id) == latest
        await assert_missing(reopened, first)
        assert await reopened.read_events(run.run_id) == events
        duplicate = await reopened.commit_run(**arguments)
        assert duplicate.duplicate is True
        assert duplicate.run == first_receipt.run
        assert duplicate.events == first_receipt.events
    finally:
        await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["mysql", "postgres"])
@pytest.mark.parametrize("snapshot_interval", [1, 256])
async def test_sql_replacement_deletes_checkpoint_lookup_in_the_same_commit(backend, snapshot_interval):
    from sagents.v2.runtime.session.plugins.mysql import MysqlSessionStore
    from sagents.v2.runtime.session.plugins.postgres import PostgresSessionStore

    store_type = MysqlSessionStore if backend == "mysql" else PostgresSessionStore
    scheme = "mysql" if backend == "mysql" else "postgresql"
    store = store_type(f"{scheme}://unused/test")
    state = store._coordinator
    state.snapshot_interval = snapshot_interval
    cursor = AsyncMock()
    cursor.rowcount = 1
    connection = AsyncMock()
    connection.cursor = MagicMock()
    connection.cursor.return_value.__aenter__.return_value = cursor

    @asynccontextmanager
    async def writer():
        yield connection

    state._ensure_ready = AsyncMock()
    state._read_start_lookup = AsyncMock(return_value=None)
    state._writer_connection = writer
    try:
        handle = await create(store)
        run = await store.get_run(handle.run_id)
        first = checkpoint(run, 0)
        run = await save(store, run, first)
        cursor.reset_mock()
        connection.commit.reset_mock()
        latest = checkpoint(run, 1)
        await save(store, run, latest)

        deleted = [row for call in cursor.executemany.await_args_list
                   if "DELETE FROM" in call.args[0] and "locations" in call.args[0]
                   for row in call.args[1]]
        assert ("checkpoint_id", first.checkpoint_id) in deleted
        assert ("checkpoint_id", latest.checkpoint_id) not in deleted
        connection.commit.assert_awaited_once()
        assert await store.get_latest_checkpoint(run.run_id) == latest
        writes = cursor.execute.await_args_list
        if snapshot_interval == 256:
            mutation = json.loads(next(call.args[1][2] for call in writes
                                      if "INSERT INTO" in call.args[0] and "session_mutations" in call.args[0]))
            assert mutation["deletes"]["checkpoints"] == [[first.checkpoint_id]]
        else:
            compact = json.loads(next(call.args[1][4] for call in writes
                                     if "UPDATE" in call.args[0] and "compact_state" in call.args[0]))
            assert [row["checkpoint_id"] for row in compact["checkpoints"]] == [latest.checkpoint_id]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_checkpoint_history_is_written_once_and_restored_after_reopen(tmp_path):
    from sagents.v2.agent.checkpoint_history import CheckpointHistory
    from sagents.v2.agent.state import AgentLoopCheckpointState
    from sagents.v2.model.contracts import ModelMessage

    path = tmp_path / "sessions"
    store = FilesystemSessionStore(path)
    handle = await create(store, "checkpoint-history")
    run = await store.get_run(handle.run_id)
    legacy = CheckpointHistory(store, write_references=False)
    writer = CheckpointHistory(store, write_references=True)
    state = AgentLoopCheckpointState(
        turn_id="turn", step_number=1,
        storage_history_base=(ModelMessage(role="user", content=(TextBlock(text="旧消息" * 12000),)),),
    )
    inline = await legacy.encode(run.session_id, state, CONTEXT, ledger_digest="test")
    assert "storage_history_base" in inline
    first = await writer.encode(run.session_id, state, CONTEXT, ledger_digest="test")
    second = await writer.encode(
        run.session_id, state.model_copy(update={"step_number": 2}), CONTEXT, ledger_digest="test",
    )
    assert first["storage_history_base_ref"] == second["storage_history_base_ref"]
    assert len(json.dumps(second)) < len(json.dumps(inline)) // 10
    assert len(store._sessions[run.session_id].attachments) == 1
    await store.close()

    reopened = FilesystemSessionStore(path)
    try:
        reader = CheckpointHistory(reopened, write_references=False)
        for payload in (inline, second):
            saved = checkpoint(run, 0).model_copy(update={"state": payload})
            restored = await reader.decode(saved, CONTEXT)
            assert restored.storage_history_base == state.storage_history_base
            assert restored.ledger_digest == "test"
    finally:
        await reopened.close()
