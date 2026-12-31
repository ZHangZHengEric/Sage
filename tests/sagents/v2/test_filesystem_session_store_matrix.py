from __future__ import annotations

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from sagents.v2.runtime.session.contracts import SessionStore
    from typing import Any, Coroutine

from sagents.v2.model.provider import ModelProvider

from sagents.v2.runtime.execution.sandbox import ResourceLimits

import asyncio
import json
import shutil
import threading

import pytest

from sagents.v2.agent.engine import AgentLoopEngine
from sagents.v2.model.contracts import (
    ModelEventKind,
    ModelResponse,
    ModelStreamEvent,
    ModelToolCall,
)
from sagents.v2.testing.plugins.scripted_model import (
    ScriptedModelProvider,
    ScriptedModelStep,
)
from sagents.v2.tool.contracts import (
    SideEffectLevel,
    ToolDefinition,
    ToolExecutionResult,
)
from sagents.v2.tool.plugins.ephemeral import (
    InMemoryToolCatalog,
    InMemoryToolExecutor,
)
from sagents.v2.tool.plugins.selection_llm import LLMToolSelectionPolicy
from sagents.v2.contracts.commands import (
    InputItem,
    ReplyInteraction,
    SteerRun,
    StartRun,
)
from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.contracts.events import ItemEventData, RunEventData
from sagents.v2.contracts.run_state import EventCursor
from sagents.v2.runtime.session.contracts import EventDraft
from sagents.v2.contracts.common import utc_now
from sagents.v2.contracts.items import TextBlock
from sagents.v2.contracts.principals import (
    ActorRef,
    PrincipalType,
    RequestContext,
)
from sagents.v2.contracts.run_state import RunState, SessionConcurrencyMode
from sagents.v2.contracts.session_commit import (
    ProposeSessionCommit,
    PublishSessionCommit,
    SessionCommitProposalStatus,
)
from sagents.v2.runtime.kernel import HarnessRuntime
from sagents.v2.runtime.execution import (
    ExecutionResourceRecord,
    ExecutionResourceState,
)
from sagents.v2.runtime.execution.sandbox import (
    FileOperation,
    FileSystemPolicy,
    ResolvedSandboxSpec,
    SandboxRef,
)
from sagents.v2.flow import FlowNodeResult, FlowRuntime
from sagents.v2.package.manifest.flows import FlowDefinition, FlowEdge, FlowNode
from sagents.v2.runtime.session.plugins.ephemeral import EphemeralSessionStore
from sagents.v2.runtime.session.plugins.filesystem import (
    FilesystemSessionStore,
    _FilesystemSessionState,
)


CONTEXT = RequestContext(
    actor=ActorRef(
        principal_id="user_1",
        principal_type=PrincipalType.USER,
        tenant_id="tenant_1",
    )
)


def command(key="start", *, session_id=None, mode=SessionConcurrencyMode.SERIAL):
    return StartRun(
        session_id=session_id,
        agent_id="agent_1",
        input=(InputItem(role="user", content=(TextBlock(text="hello"),)),),
        session_concurrency_mode=mode,
        resolved_spec_hash="sha256:agent",
        idempotency_key=key,
    )


@pytest.mark.asyncio
async def test_empty_database_capabilities_and_restart_round_trip(tmp_path):
    path = tmp_path / "runtime.db"
    first = FilesystemSessionStore(path)
    assert first.capabilities["durable_across_process_restart"] is True
    created = await first.create_run(command(), CONTEXT)
    await first.close()

    second = FilesystemSessionStore(path)
    run = await second.get_run(created.handle.run_id)
    session = await second.get_session(created.handle.session_id)
    events = await second.read_events(created.handle.run_id)
    duplicate = await second.create_run(command(), CONTEXT)

    assert run.state == RunState.QUEUED
    assert session.revision == 1
    assert [event.type for event in events] == [
        "run.accepted",
        "run.queued",
        "message.completed",
    ]
    assert duplicate.duplicate is True
    assert duplicate.handle.run_id == created.handle.run_id
    await second.close()


@pytest.mark.asyncio
async def test_concurrent_acknowledged_writes_survive_restart(tmp_path):
    path = tmp_path / "runtime.db"
    repository = FilesystemSessionStore(path)
    results = await asyncio.gather(
        *(
            repository.create_run(
                command(
                    f"start_{index}",
                    mode=SessionConcurrencyMode.SNAPSHOT_ISOLATED,
                ),
                CONTEXT,
            )
            for index in range(20)
        )
    )
    run_ids = {result.handle.run_id for result in results}
    await repository.close()

    restored = FilesystemSessionStore(path)
    restored_runs = await asyncio.gather(
        *(restored.get_run(run_id) for run_id in run_ids)
    )
    assert len(restored_runs) == 20
    assert all(run.state == RunState.QUEUED for run in restored_runs)
    await restored.close()


@pytest.mark.asyncio
async def test_per_session_commit_does_not_serialize_all_loaded_sessions(tmp_path):
    store = FilesystemSessionStore(tmp_path / "runtime.db")
    first = await store.create_run(command("first-session"), CONTEXT)
    second = await store.create_run(command("second-session"), CONTEXT)
    assert first.handle.session_id != second.handle.session_id

    def reject_global_export():
        raise AssertionError("per-Session commit used the global state export")

    store._dump_state_locked = reject_global_export
    await store.commit_run(
        run_id=first.handle.run_id,
        expected_revision=first.handle.run_revision,
        expected_states={RunState.QUEUED},
        new_state=RunState.RUNNING,
        drafts=(),
        context=CONTEXT,
        idempotency_key="first-session:start",
    )
    await store.close()

    reopened = FilesystemSessionStore(tmp_path / "runtime.db")
    assert (await reopened.get_run(first.handle.run_id)).state == RunState.RUNNING
    assert (await reopened.get_run(second.handle.run_id)).state == RunState.QUEUED
    await reopened.close()


@pytest.mark.asyncio
async def test_failed_write_does_not_advance_the_durable_delta_baseline(tmp_path):
    path = tmp_path / "failed-write-baseline"
    store = FilesystemSessionStore(path)
    first = await store.create_run(command("first"), CONTEXT)
    original_write = store._write_session_state
    failed_once = False

    def fail_before_write(*args, **kwargs):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise OSError("injected storage failure")
        return original_write(*args, **kwargs)

    store._write_session_state = fail_before_write
    with pytest.raises(OSError, match="injected storage failure"):
        await store.create_run(
            command(
                "uncertain",
                session_id=first.handle.session_id,
                mode=SessionConcurrencyMode.SNAPSHOT_ISOLATED,
            ),
            CONTEXT,
        )

    # A failed write must not remain visible in the in-memory aggregate. The
    # next command starts from the last confirmed durable revision.
    await store.create_run(
        command(
            "recovery",
            session_id=first.handle.session_id,
            mode=SessionConcurrencyMode.SNAPSHOT_ISOLATED,
        ),
        CONTEXT,
    )
    await store.close()

    reopened = FilesystemSessionStore(path)
    runs = await reopened.list_session_runs(first.handle.session_id)
    assert len(runs) == 2
    await reopened.close()


@pytest.mark.asyncio
async def test_same_idempotency_key_retries_failed_write_instead_of_false_duplicate(
    tmp_path,
):
    path = tmp_path / "failed-write-idempotency"
    store = FilesystemSessionStore(path)
    first = await store.create_run(command("first"), CONTEXT)
    retry_command = command(
        "retry-the-write",
        session_id=first.handle.session_id,
        mode=SessionConcurrencyMode.SNAPSHOT_ISOLATED,
    )
    original_write = store._write_session_state
    failed_once = False

    def fail_before_write(*args, **kwargs):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise OSError("injected storage failure")
        return original_write(*args, **kwargs)

    store._write_session_state = fail_before_write
    with pytest.raises(OSError, match="injected storage failure"):
        await store.create_run(retry_command, CONTEXT)

    retried = await store.create_run(retry_command, CONTEXT)
    assert retried.duplicate is False
    await store.close()

    reopened = FilesystemSessionStore(path)
    duplicate = await reopened.create_run(retry_command, CONTEXT)
    assert duplicate.duplicate is True
    runs = await reopened.list_session_runs(first.handle.session_id)
    assert len(runs) == 2
    await reopened.close()


@pytest.mark.asyncio
async def test_create_transaction_recovers_missing_start_idempotency_lookup(tmp_path):
    path = tmp_path / "create-lookup-recovery"
    store = FilesystemSessionStore(path)
    original_lookup_write = store._write_start_idempotency

    def fail_lookup(*args, **kwargs):
        raise OSError("injected lookup failure")

    store._write_start_idempotency = fail_lookup
    with pytest.raises(OSError, match="injected lookup failure"):
        await store.create_run(command("create-once"), CONTEXT)
    store._write_start_idempotency = original_lookup_write
    await store.close()

    assert tuple((path / ".session-store/transactions").glob("*.json"))
    reopened = FilesystemSessionStore(path)
    duplicate = await reopened.create_run(command("create-once"), CONTEXT)
    assert duplicate.duplicate is True
    assert not tuple((path / ".session-store/transactions").glob("*.json"))
    await reopened.close()


@pytest.mark.asyncio
async def test_reopen_does_not_materialize_a_global_session_collection(tmp_path):
    path = tmp_path / "session-store"
    first = FilesystemSessionStore(path)
    one = await first.create_run(command("one"), CONTEXT)
    two = await first.create_run(command("two"), CONTEXT)
    await first.close()

    reopened = FilesystemSessionStore(path)
    assert reopened._loaded_session_ids == set()

    await reopened.get_session(one.handle.session_id)
    assert reopened._loaded_session_ids == {one.handle.session_id}
    assert two.handle.session_id not in reopened._sessions
    assert not hasattr(reopened, "list_sessions")
    await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_loaded_marker", ["parent", "child"])
async def test_delete_session_repairs_stale_loaded_markers(
    tmp_path, missing_loaded_marker
):
    path = tmp_path / f"stale-loaded-marker-{missing_loaded_marker}"
    store = FilesystemSessionStore(path)
    parent = await store.create_run(command("parent"), CONTEXT)
    child = await store.create_run(
        command(
            "fork-child",
            session_id=parent.handle.session_id,
            mode=SessionConcurrencyMode.FORK,
        ),
        CONTEXT,
    )

    for created, key in ((parent, "cancel-parent"), (child, "cancel-child")):
        await store.commit_run(
            run_id=created.handle.run_id,
            expected_revision=created.handle.run_revision,
            expected_states={RunState.QUEUED},
            new_state=RunState.CANCELLED,
            drafts=(),
            context=CONTEXT,
            idempotency_key=key,
        )

    stale_session_id = {
        "parent": parent.handle.session_id,
        "child": child.handle.session_id,
    }[missing_loaded_marker]
    store._loaded_session_ids.remove(stale_session_id)

    await store.delete_session(parent.handle.session_id)

    assert parent.handle.session_id not in store._sessions
    assert child.handle.session_id not in store._sessions
    await store.close()


@pytest.mark.asyncio
async def test_fork_sessions_are_nested_and_parent_delete_cascades(tmp_path):
    path = tmp_path / "session-store"
    store = FilesystemSessionStore(path)
    parent = await store.create_run(command("parent"), CONTEXT)
    await store.commit_run(
        run_id=parent.handle.run_id,
        expected_revision=parent.handle.run_revision,
        expected_states={RunState.QUEUED},
        new_state=RunState.CANCELLED,
        drafts=(),
        context=CONTEXT,
        idempotency_key="cancel-parent",
    )
    child = await store.create_run(
        command(
            "fork-child",
            session_id=parent.handle.session_id,
            mode=SessionConcurrencyMode.FORK,
        ),
        CONTEXT,
    )
    grandchild = await store.create_run(
        command(
            "fork-grandchild",
            session_id=child.handle.session_id,
            mode=SessionConcurrencyMode.FORK,
        ),
        CONTEXT,
    )

    for created, key in (
        (child, "cancel-child"),
        (grandchild, "cancel-grandchild"),
    ):
        await store.commit_run(
            run_id=created.handle.run_id,
            expected_revision=created.handle.run_revision,
            expected_states={RunState.QUEUED},
            new_state=RunState.CANCELLED,
            drafts=(),
            context=CONTEXT,
            idempotency_key=key,
        )

    parent_dir = path / "sessions" / parent.handle.session_id
    child_dir = parent_dir / "sub_sessions" / child.handle.session_id
    grandchild_dir = child_dir / "sub_sessions" / grandchild.handle.session_id
    child_manifest = json.loads(
        (child_dir / "session.json").read_text(encoding="utf-8")
    )
    assert child_dir.parent == parent_dir / "sub_sessions"
    assert grandchild_dir.parent == child_dir / "sub_sessions"
    assert not (path / "sessions" / child.handle.session_id).exists()
    assert not (path / "sessions" / grandchild.handle.session_id).exists()
    assert child_manifest["session"]["parent_session_id"] == parent.handle.session_id
    assert (
        child_dir / "runs" / child.handle.run_id / "fork-base-events.jsonl"
    ).is_file()

    await store.close()

    # Normalize the short-lived early-v2 sibling layout without consulting v1.
    sibling_child_dir = path / "sessions" / child.handle.session_id
    shutil.move(child_dir, sibling_child_dir)
    shutil.rmtree(path / ".session-store" / "locations")
    (path / ".session-store" / "locations").mkdir()

    store = FilesystemSessionStore(path)
    assert child_dir.is_dir()
    assert grandchild_dir.is_dir()
    assert not sibling_child_dir.exists()
    descendants = await store.list_descendant_sessions(parent.handle.session_id)
    assert [value.session_id for value in descendants] == [
        child.handle.session_id,
        grandchild.handle.session_id,
    ]
    assert (await store.get_session(child.handle.session_id)).parent_session_id == (
        parent.handle.session_id
    )
    assert await store.read_fork_base_events(child.handle.run_id)

    await store.delete_session(parent.handle.session_id)
    assert not parent_dir.exists()
    assert not child_dir.exists()
    assert not grandchild_dir.exists()
    await store.close()

    reopened = FilesystemSessionStore(path)
    for deleted_session_id in (
        parent.handle.session_id,
        child.handle.session_id,
        grandchild.handle.session_id,
    ):
        with pytest.raises(SageV2Error) as missing:
            await reopened.get_session(deleted_session_id)
        assert missing.value.info.code == "session.not_found"
    await reopened.close()


@pytest.mark.asyncio
async def test_runtime_session_tree_stream_keeps_parent_and_child_cursors(tmp_path):
    store = FilesystemSessionStore(tmp_path / "session-tree-stream")
    runtime = HarnessRuntime(cast('SessionStore', store))
    parent = await runtime.start_run(command("tree-parent"), CONTEXT)
    child = await runtime.start_run(
        command(
            "tree-child",
            session_id=parent.session_id,
            mode=SessionConcurrencyMode.FORK,
        ),
        CONTEXT,
    )

    stream = runtime.subscribe_session_tree(parent.session_id)
    discovered: set[str] = set()
    event_runs: set[str] = set()
    while discovered != {parent.session_id, child.session_id} or event_runs != {
        parent.run_id,
        child.run_id,
    }:
        observation = await asyncio.wait_for(anext(stream), timeout=1)
        if observation.kind == "session.discovered":
            discovered.add(observation.session.session_id)
        elif observation.event is not None:
            event_runs.add(observation.event.run_id)

    assert discovered == {parent.session_id, child.session_id}
    assert event_runs == {parent.run_id, child.run_id}
    await getattr(stream, 'aclose')()
    await store.close()


@pytest.mark.asyncio
async def test_descendants_only_tree_stream_waits_for_late_child(tmp_path):
    store = FilesystemSessionStore(tmp_path / "late-child-session-tree-stream")
    runtime = HarnessRuntime(cast('SessionStore', store))
    parent = await runtime.start_run(command("late-tree-parent"), CONTEXT)

    stream = runtime.subscribe_session_tree(
        parent.session_id,
        include_root=False,
    )
    first_observation = asyncio.create_task(cast('Coroutine[Any, Any, Any]', anext(stream)))
    await asyncio.sleep(0.05)
    assert not first_observation.done()

    child = await runtime.start_run(
        command(
            "late-tree-child",
            session_id=parent.session_id,
            mode=SessionConcurrencyMode.FORK,
        ),
        CONTEXT,
    )

    discovered = await asyncio.wait_for(first_observation, timeout=1)
    assert discovered.kind == "session.discovered"
    assert discovered.session.session_id == child.session_id
    assert discovered.session.parent_session_id == parent.session_id

    while True:
        child_event = await asyncio.wait_for(anext(stream), timeout=1)
        if (
            child_event.event is not None
            and child_event.event.type == "message.completed"
        ):
            break
    assert child_event.kind == "session.event"
    assert child_event.event is not None
    assert child_event.event.session_id == child.session_id
    await getattr(stream, 'aclose')()
    await store.close()


@pytest.mark.asyncio
async def test_export_import_rejects_corrupt_run_sequence_without_mutation():
    source = EphemeralSessionStore()
    created = await source.create_run(command(), CONTEXT)
    payload = await source.export_state()
    payload["runs"][0]["last_run_sequence"] = 99

    target = EphemeralSessionStore()
    with pytest.raises(SageV2Error) as corrupt:
        await target.load_state(payload)
    assert corrupt.value.info.code == "session_store.corrupt_sequence"
    with pytest.raises(SageV2Error) as missing:
        await target.get_run(created.handle.run_id)
    assert missing.value.info.code == "run.not_found"


def test_snapshot_checksum_corruption_is_detected_on_open(tmp_path):
    path = tmp_path / "session-store"

    async def create():
        repository = FilesystemSessionStore(path)
        created = await repository.create_run(command(), CONTEXT)
        await repository.close()
        return created

    created = asyncio.run(create())
    snapshot = next((path / "sessions").glob("*/state.json"))
    envelope = json.loads(snapshot.read_text(encoding="utf-8"))
    envelope["checksum"] = "sha256:tampered"
    snapshot.write_text(json.dumps(envelope, separators=(",", ":")), encoding="utf-8")

    reopened = FilesystemSessionStore(path)
    with pytest.raises(SageV2Error) as mismatch:
        asyncio.run(reopened.get_session(created.handle.session_id))
    assert mismatch.value.info.code == "session_store.hash_mismatch"
    asyncio.run(reopened.close())


def test_snapshot_checksum_is_compatible_with_new_optional_fields(tmp_path):
    path = tmp_path / "session-store"

    async def create():
        repository = FilesystemSessionStore(path)
        created = await repository.create_run(command(), CONTEXT)
        await repository.close()
        return created

    created = asyncio.run(create())
    snapshot = next((path / "sessions").glob("*/state.json"))
    envelope = json.loads(snapshot.read_text(encoding="utf-8"))
    assert envelope["state"]["runs"]
    assert all("request_context" in run for run in envelope["state"]["runs"])
    for run in envelope["state"]["runs"]:
        run.pop("request_context", None)
    unsigned = {key: value for key, value in envelope.items() if key != "checksum"}

    checksum_store = FilesystemSessionStore(path)
    envelope["checksum"] = checksum_store._checksum(unsigned)
    asyncio.run(checksum_store.close())
    snapshot.write_text(
        json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )

    reopened = FilesystemSessionStore(path)
    restored = asyncio.run(reopened.get_run(created.handle.run_id))
    assert restored.state == RunState.QUEUED
    asyncio.run(reopened.close())


def test_snapshot_checksum_uses_stable_file_operation_order(tmp_path):
    path = tmp_path / "session-store"

    async def create():
        store = FilesystemSessionStore(path)
        created = await store.create_run(command(), CONTEXT)
        spec = ResolvedSandboxSpec(
            resources=ResourceLimits(require_hard_limits=False),
            spec_hash="sha256:sandbox-spec",
            architecture="native",
            filesystem=FileSystemPolicy(
                allowed_operations=frozenset(FileOperation),
            ),
            policy_hash="sha256:sandbox-policy",
        )
        resource = ExecutionResourceRecord(
            run_id=created.handle.run_id,
            generation=1,
            sandbox_ref=SandboxRef(
                sandbox_id="sandbox_1",
                provider_id="sandbox.test",
                provider_version="1",
                tenant_id="tenant_1",
                owner_run_id=created.handle.run_id,
                spec_hash=spec.spec_hash,
                policy_hash=spec.policy_hash,
            ),
            sandbox_spec=spec,
            run_resolved_spec_hash="sha256:agent",
            state=ExecutionResourceState.ACTIVE,
            updated_at=utc_now(),
        )
        store._storage_recovery_required.add(created.handle.session_id)
        await store.commit_execution_resource(
            record=resource,
            expected_run_revision=0,
            expected_resource_revision=None,
            event_type="sandbox.ready",
            context=CONTEXT,
            idempotency_key="sandbox-ready",
        )
        await store.close()
        return created

    created = asyncio.run(create())
    snapshot = next((path / "sessions").glob("*/state.json"))
    envelope = json.loads(snapshot.read_text(encoding="utf-8"))
    unsigned = {key: value for key, value in envelope.items() if key != "checksum"}
    expected_operations = sorted(operation.value for operation in FileOperation)

    assert envelope["checksum"] == FilesystemSessionStore._checksum(unsigned)
    assert (
        envelope["state"]["execution_resources"][0]["sandbox_spec"]["filesystem"][
            "allowed_operations"
        ]
        == expected_operations
    )

    reopened = FilesystemSessionStore(path)
    asyncio.run(reopened.get_session(created.handle.session_id))
    restored = asyncio.run(reopened.get_execution_resource(created.handle.run_id))
    assert restored is not None
    assert restored.sandbox_spec.filesystem.allowed_operations == frozenset(
        FileOperation
    )
    asyncio.run(reopened.close())


def test_snapshot_repairs_known_legacy_file_operation_order_checksum(tmp_path):
    path = tmp_path / "session-store"

    async def create():
        store = FilesystemSessionStore(path)
        created = await store.create_run(command(), CONTEXT)
        spec = ResolvedSandboxSpec(
            resources=ResourceLimits(require_hard_limits=False),
            spec_hash="sha256:sandbox-spec",
            architecture="native",
            filesystem=FileSystemPolicy(
                allowed_operations=frozenset(FileOperation),
            ),
            policy_hash="sha256:sandbox-policy",
        )
        store._storage_recovery_required.add(created.handle.session_id)
        await store.commit_execution_resource(
            record=ExecutionResourceRecord(
                run_id=created.handle.run_id,
                generation=1,
                sandbox_ref=SandboxRef(
                    sandbox_id="sandbox_1",
                    provider_id="sandbox.test",
                    provider_version="1",
                    tenant_id="tenant_1",
                    owner_run_id=created.handle.run_id,
                    spec_hash=spec.spec_hash,
                    policy_hash=spec.policy_hash,
                ),
                sandbox_spec=spec,
                run_resolved_spec_hash="sha256:agent",
                state=ExecutionResourceState.ACTIVE,
                updated_at=utc_now(),
            ),
            expected_run_revision=0,
            expected_resource_revision=None,
            event_type="sandbox.ready",
            context=CONTEXT,
            idempotency_key="sandbox-ready",
        )
        await store.close()
        return created

    created = asyncio.run(create())
    snapshot = next((path / "sessions").glob("*/state.json"))
    envelope = json.loads(snapshot.read_text(encoding="utf-8"))
    legacy_unsigned = {
        key: value for key, value in envelope.items() if key != "checksum"
    }
    legacy_order = list(
        reversed(sorted(operation.value for operation in FileOperation))
    )
    legacy_unsigned["state"]["execution_resources"][0]["sandbox_spec"]["filesystem"][
        "allowed_operations"
    ] = legacy_order
    legacy_unsigned["state"]["execution_resource_command_results"][0]["record"][
        "sandbox_spec"
    ]["filesystem"]["allowed_operations"] = legacy_order
    envelope["checksum"] = FilesystemSessionStore._checksum(legacy_unsigned)
    snapshot.write_text(
        json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )

    reopened = FilesystemSessionStore(path)
    restored = asyncio.run(reopened.get_session(created.handle.session_id))
    asyncio.run(reopened.close())

    assert restored.session_id == created.handle.session_id
    repaired = json.loads(snapshot.read_text(encoding="utf-8"))
    repaired_unsigned = {
        key: value for key, value in repaired.items() if key != "checksum"
    }
    assert repaired["checksum"] == FilesystemSessionStore._checksum(repaired_unsigned)


def test_interrupted_temporary_snapshot_is_ignored(tmp_path):
    path = tmp_path / "session-store"

    async def create():
        store = FilesystemSessionStore(path)
        created = await store.create_run(command(), CONTEXT)
        await store.close()
        return created

    created = asyncio.run(create())
    snapshot = next((path / "sessions").glob("*/state.json"))
    snapshot.with_name(".state.json.interrupted").write_bytes(
        b'{"format":"interrupted"'
    )

    restored = FilesystemSessionStore(path)
    run = asyncio.run(restored.get_run(created.handle.run_id))
    asyncio.run(restored.close())
    assert run.state == RunState.QUEUED


@pytest.mark.asyncio
async def test_session_journal_appends_deltas_without_full_state_amplification(
    tmp_path,
):
    path = tmp_path / "session-store"
    store = FilesystemSessionStore(path)
    created = await store.create_run(command("bounded"), CONTEXT)
    for index in range(30):
        await store.create_run(
            command(
                f"bounded-{index}",
                session_id=created.handle.session_id,
                mode=SessionConcurrencyMode.SNAPSHOT_ISOLATED,
            ),
            CONTEXT,
        )
    exported = store._dump_session_state_locked(created.handle.session_id)
    await store.close()

    session_dir = path / "sessions" / created.handle.session_id
    snapshot = session_dir / "state.json"
    journal = session_dir / "journal.jsonl"
    assert snapshot.is_file()
    assert journal.is_file()
    assert len(list(session_dir.glob("state*.json"))) == 1
    current_state_size = len(
        json.dumps(exported, ensure_ascii=False, separators=(",", ":")).encode()
    )
    assert snapshot.stat().st_size + journal.stat().st_size < current_state_size * 3

    restored = FilesystemSessionStore(path)
    assert len(await restored.list_session_runs(created.handle.session_id)) == 31
    await restored.close()


@pytest.mark.asyncio
async def test_follow_up_commit_does_not_reserialize_the_full_session(tmp_path):
    store = FilesystemSessionStore(tmp_path / "session-store")
    created = await store.create_run(command("mutation-base"), CONTEXT)
    dumped = 0
    original = store._dump_session_state_locked

    def wrapped(session_id):
        nonlocal dumped
        dumped += 1
        return original(session_id)

    store._dump_session_state_locked = wrapped
    await store.create_run(
        command(
            "mutation-next",
            session_id=created.handle.session_id,
            mode=SessionConcurrencyMode.SNAPSHOT_ISOLATED,
        ),
        CONTEXT,
    )
    assert dumped == 0
    assert len(await store.list_session_runs(created.handle.session_id)) == 2
    await store.close()


def test_truncated_v3_journal_tail_is_ignored_but_middle_checksum_is_not(tmp_path):
    path = tmp_path / "session-store"

    async def create():
        store = FilesystemSessionStore(path)
        first = await store.create_run(command("journal-base"), CONTEXT)
        await store.create_run(
            command(
                "journal-next",
                session_id=first.handle.session_id,
                mode=SessionConcurrencyMode.SNAPSHOT_ISOLATED,
            ),
            CONTEXT,
        )
        await store.close()
        return first

    first = asyncio.run(create())
    journal = path / "sessions" / first.handle.session_id / "journal.jsonl"
    original = journal.read_bytes()
    journal.write_bytes(original + b'{"format":"incomplete"')
    restored = FilesystemSessionStore(path)
    assert len(asyncio.run(restored.list_session_runs(first.handle.session_id))) == 2
    asyncio.run(restored.close())

    journal.write_bytes(
        original.replace(b'"checksum":"sha256:', b'"checksum":"sha256:0', 1)
    )
    corrupted = FilesystemSessionStore(path)
    with pytest.raises(SageV2Error) as mismatch:
        asyncio.run(corrupted.get_session(first.handle.session_id))
    assert mismatch.value.info.code == "session_store.hash_mismatch"
    asyncio.run(corrupted.close())


@pytest.mark.asyncio
async def test_readable_session_views_are_repaired_from_authoritative_state(tmp_path):
    path = tmp_path / "session-store"
    first = FilesystemSessionStore(path)
    created = await first.create_run(command("repair-views"), CONTEXT)
    await first.close()

    session_dir = path / "sessions" / created.handle.session_id
    (session_dir / "session.json").unlink()
    shutil.rmtree(session_dir / "runs")

    reopened = FilesystemSessionStore(path)
    await reopened.get_session(created.handle.session_id)
    await reopened.close()

    assert (session_dir / "session.json").is_file()
    assert (session_dir / "runs" / created.handle.run_id / "events.jsonl").is_file()


@pytest.mark.asyncio
async def test_loading_a_session_skips_views_that_are_already_current(
    tmp_path, monkeypatch
):
    path = tmp_path / "session-store"
    first = FilesystemSessionStore(path)
    created = await first.create_run(command("current-views"), CONTEXT)
    await first.close()

    materialized = []
    original = _FilesystemSessionState._materialize_session_views

    def counted(self, session_id, state):
        materialized.append(session_id)
        return original(self, session_id, state)

    monkeypatch.setattr(
        _FilesystemSessionState, "_materialize_session_views", counted
    )
    reopened = FilesystemSessionStore(path)
    await reopened.get_session(created.handle.session_id)
    await reopened.close()
    assert materialized == []


WRITE_TOOL = ToolDefinition(
    name="write_value",
    description="write",
    input_schema={
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "required": ["value"],
    },
    side_effect_level=SideEffectLevel.WRITE,
)


def completed(text="", calls=()):
    return ModelStreamEvent(
        kind=ModelEventKind.COMPLETED,
        response=ModelResponse(
            response_id="response_1",
            text=text,
            tool_calls=calls,
            finish_reason="tool_calls" if calls else "stop",
        ),
    )


@pytest.mark.asyncio
async def test_snapshot_publication_and_idempotency_survive_filesystem_restart(
    tmp_path,
):
    path = tmp_path / "runtime.db"
    repository = FilesystemSessionStore(path)
    runtime = HarnessRuntime(cast('SessionStore', repository))
    handle = await runtime.start_run(
        command("snapshot", mode=SessionConcurrencyMode.SNAPSHOT_ISOLATED), CONTEXT
    )
    completed_run = await AgentLoopEngine(
        runtime=runtime,
        model=cast(ModelProvider, ScriptedModelProvider(
            (ScriptedModelStep(events=(completed("candidate"),)),)
        )),
        tool_catalog=InMemoryToolCatalog(()),
        tool_executor=InMemoryToolExecutor({}, {}),
    ).execute(handle.run_id, CONTEXT)
    propose_command = ProposeSessionCommit(
        run_id=handle.run_id,
        expected_run_revision=completed_run.revision,
        idempotency_key="propose",
    )
    proposal = await runtime.propose_session_commit(propose_command, CONTEXT)
    assert await runtime.propose_session_commit(propose_command, CONTEXT) == proposal
    session = await repository.get_session(handle.session_id)
    publish_command = PublishSessionCommit(
        proposal_id=proposal.proposal_id,
        expected_proposal_revision=proposal.revision,
        expected_session_revision=session.revision,
        idempotency_key="publish",
    )
    published = await runtime.publish_session_commit(publish_command, CONTEXT)
    assert published.status == SessionCommitProposalStatus.PUBLISHED
    await repository.close()

    reopened = FilesystemSessionStore(path)
    restored = await reopened.get_session_commit_proposal(proposal.proposal_id)
    duplicate = await reopened.publish_session_commit(publish_command, CONTEXT)
    assert restored == published
    assert duplicate == published
    assert reopened.capabilities["supports_snapshot_publication"] is True
    await reopened.close()


async def handler(call, context):
    return ToolExecutionResult(
        tool_call_id=call.tool_call_id,
        operation_id=call.operation_id,
        content=(TextBlock(text="written"),),
    )


def loop_for(runtime, model, executor, *, tool_selection_policy=None):
    return AgentLoopEngine(
        runtime=runtime,
        model=model,
        tool_catalog=InMemoryToolCatalog((WRITE_TOOL,)),
        tool_executor=executor,
        tool_selection_policy=tool_selection_policy,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["recent", "llm"])
@pytest.mark.parametrize("decision", ["approve_once", "deny"])
async def test_suspended_approval_resumes_after_store_process_reopen(
    tmp_path, selection, decision
):
    path = tmp_path / "runtime.db"
    repository = FilesystemSessionStore(path)
    runtime = HarnessRuntime(cast('SessionStore', repository))
    handle = await runtime.start_run(command(), CONTEXT)
    first_model = ScriptedModelProvider(
        (
            ScriptedModelStep(
                events=(
                    completed(
                        calls=(
                            ModelToolCall(
                                tool_call_id="call_1",
                                name="write_value",
                                arguments={"value": "1"},
                            ),
                        )
                    ),
                )
            ),
        )
    )
    first_executor = InMemoryToolExecutor(
        {"write_value": WRITE_TOOL}, {"write_value": handler}
    )
    suspended = await loop_for(
        runtime,
        first_model,
        first_executor,
        tool_selection_policy=LLMToolSelectionPolicy() if selection == "llm" else None,
    ).execute(handle.run_id, CONTEXT)
    assert suspended.state == RunState.SUSPENDED
    assert first_executor.calls == []
    await repository.close()

    restored_repository = FilesystemSessionStore(path)
    restored_runtime = HarnessRuntime(cast('SessionStore', restored_repository))
    restored_run = await restored_runtime.get_run(handle.run_id)
    suspension = await restored_repository.get_suspension(restored_run.suspension_id)
    interaction = await restored_repository.get_interaction(suspension.interaction_id)
    checkpoint = await restored_repository.get_checkpoint(suspension.checkpoint_id)
    assert checkpoint.checkpoint_codec_version == "agent-loop/4"
    assert "messages" not in checkpoint.state
    assert checkpoint.state["ledger_digest"].startswith("sha256:")
    receipt = await restored_runtime.reply_interaction(
        ReplyInteraction(
            run_id=handle.run_id,
            suspension_id=suspension.suspension_id,
            interaction_id=interaction.interaction_id,
            expected_revision=restored_run.revision,
            expected_suspension_revision=suspension.expected_revision,
            expected_interaction_revision=interaction.expected_revision,
            decision=decision,
            idempotency_key="approve",
        ),
        CONTEXT,
    )
    assert receipt.decision.value == "accepted"
    second_model = ScriptedModelProvider(
        (ScriptedModelStep(events=(completed("done"),)),)
    )
    second_executor = InMemoryToolExecutor(
        {"write_value": WRITE_TOOL}, {"write_value": handler}
    )
    completed_run = await loop_for(
        restored_runtime,
        second_model,
        second_executor,
        tool_selection_policy=LLMToolSelectionPolicy() if selection == "llm" else None,
    ).resume(handle.run_id, CONTEXT)

    assert completed_run.state == RunState.COMPLETED
    assert len(second_executor.calls) == (1 if decision == "approve_once" else 0)
    events = await restored_repository.read_events(handle.run_id)
    assert [event.run_sequence for event in events] == list(range(1, len(events) + 1))
    assert [event.type for event in events].count("tool.call.succeeded") == (
        1 if decision == "approve_once" else 0
    )
    await restored_repository.close()

@pytest.mark.asyncio
async def test_steer_inbox_and_claim_cursor_survive_filesystem_restarts(tmp_path):
    from sagents.v2.contracts.events import TurnEventData

    path = tmp_path / "runtime.db"
    repository = FilesystemSessionStore(path)
    runtime = HarnessRuntime(cast('SessionStore', repository))
    handle = await runtime.start_run(command(), CONTEXT)
    running = await runtime.start_execution(
        run_id=handle.run_id,
        expected_revision=handle.run_revision,
        context=CONTEXT,
        idempotency_key="start_execution",
    )
    running = (await repository.commit_run(
        run_id=handle.run_id, expected_revision=running.revision,
        expected_states={RunState.RUNNING}, new_state=RunState.RUNNING,
        drafts=(EventDraft(type="turn.started", turn_id="turn_1",
                           data=TurnEventData(state="started")),),
        context=CONTEXT, idempotency_key="turn",
    )).run
    receipt = await runtime.steer_run(
        SteerRun(
            run_id=handle.run_id,
            expected_revision=running.revision,
            expected_turn_id="turn_1",
            input=(InputItem(role="user", content=(TextBlock(text="new input"),)),),
            idempotency_key="steer_1",
        ),
        CONTEXT,
    )
    assert receipt.decision.value == "accepted"
    await repository.close()

    restored = FilesystemSessionStore(path)
    current = await restored.get_run(handle.run_id)
    claimed = await restored.claim_steers(
        run_id=handle.run_id,
        expected_revision=current.revision,
        turn_id="turn_1",
        context=CONTEXT,
    )
    assert [entry.input[0].content[0].text for entry in claimed.entries] == [
        "new input"
    ]
    await restored.close()

    reopened = FilesystemSessionStore(path)
    current = await reopened.get_run(handle.run_id)
    claimed_again = await reopened.claim_steers(
        run_id=handle.run_id,
        expected_revision=current.revision,
        turn_id="turn_1",
        context=CONTEXT,
    )
    assert claimed_again.entries == ()
    await reopened.close()


@pytest.mark.asyncio
async def test_nested_flow_interaction_stack_survives_filesystem_restart(tmp_path):
    path = tmp_path / "runtime.db"
    flows = {
        "main": FlowDefinition(
            version="1",
            start="delegate",
            nodes=(FlowNode(id="delegate", type="subflow", flow="child"),),
            edges=(FlowEdge(**cast('dict[str, Any]', {"from": "delegate", "to": "end"})),),
        ),
        "child": FlowDefinition(
            version="1",
            start="approval",
            nodes=(
                FlowNode(
                    id="approval",
                    type="interaction",
                    interaction="approval",
                    blocking_scope="run",
                ),
                FlowNode(id="work", type="agent", agent="worker"),
            ),
            edges=(
                FlowEdge(**cast('dict[str, Any]', {"from": "approval", "to": "work", "when": "approved"})),
                FlowEdge(**cast('dict[str, Any]', {"from": "approval", "to": "end", "when": "denied"})),
                FlowEdge(**cast('dict[str, Any]', {"from": "work", "to": "end"})),
            ),
        ),
    }

    class Worker:
        def __init__(self):
            self.calls = 0

        async def run(self, context):
            self.calls += 1
            return FlowNodeResult(output={"restored": True})

    first_repository = FilesystemSessionStore(path)
    first_runtime = HarnessRuntime(cast('SessionStore', first_repository))
    handle = await first_runtime.start_run(command(), CONTEXT)
    suspended = await FlowRuntime(
        runtime=first_runtime,
        flows=flows,
        agent_nodes={"worker": Worker()},
    ).execute(handle.run_id, "main", CONTEXT)
    assert suspended.state == RunState.SUSPENDED
    checkpoint = await first_repository.get_latest_checkpoint(handle.run_id)
    assert checkpoint.state["subflow_stack"][0]["flow_id"] == "child"
    await first_repository.close()

    restored_repository = FilesystemSessionStore(path)
    restored_runtime = HarnessRuntime(cast('SessionStore', restored_repository))
    restored_run = await restored_runtime.get_run(handle.run_id)
    suspension = await restored_repository.get_suspension(restored_run.suspension_id)
    interaction = await restored_repository.get_interaction(suspension.interaction_id)
    await restored_runtime.reply_interaction(
        ReplyInteraction(
            run_id=handle.run_id,
            suspension_id=suspension.suspension_id,
            interaction_id=interaction.interaction_id,
            expected_revision=restored_run.revision,
            expected_suspension_revision=suspension.expected_revision,
            expected_interaction_revision=interaction.expected_revision,
            decision="approve",
            idempotency_key="approve_nested_flow",
        ),
        CONTEXT,
    )
    worker = Worker()
    completed_run = await FlowRuntime(
        runtime=restored_runtime,
        flows=flows,
        agent_nodes={"worker": worker},
    ).resume(handle.run_id, CONTEXT)

    assert completed_run.state == RunState.COMPLETED
    assert worker.calls == 1
    events = await restored_repository.read_events(handle.run_id)
    assert [event.run_sequence for event in events] == list(range(1, len(events) + 1))
    await restored_repository.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "failed", "recoverable"])
async def test_cancelled_write_settles_before_unlocking_session(tmp_path, outcome):
    store = FilesystemSessionStore(tmp_path / "cancelled-write")
    first = await store.create_run(command(), CONTEXT)
    retry_command = command(
        "cancelled-write",
        session_id=first.handle.session_id,
        mode=SessionConcurrencyMode.SNAPSHOT_ISOLATED,
    )
    entered = threading.Event()
    release = threading.Event()
    original = store._persist_session_mutation
    delay_once = True

    def delayed(*args):
        nonlocal delay_once
        if not delay_once:
            return original(*args)
        delay_once = False
        entered.set()
        assert release.wait(10)
        if outcome == "failed":
            raise OSError("injected disk failure")
        result = original(*args)
        if outcome == "recoverable":
            raise OSError("injected failure after durable commit")
        return result

    store._persist_session_mutation = delayed
    pending = asyncio.create_task(store.create_run(retry_command, CONTEXT))
    reader = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        pending.cancel()
        await asyncio.sleep(0)
        pending.cancel()
        # A second cancellation must not detach the writer either.
        reader = asyncio.create_task(store.get_session(first.handle.session_id))
        await asyncio.sleep(0)
        assert not pending.done()
        assert not reader.done()
        # The cancellation drain holds only the affected Session lock.
        await asyncio.wait_for(store.create_run(command("unrelated"), CONTEXT), 5)
        release.set()
        if outcome == "failed":
            with pytest.raises(OSError, match="injected disk failure"):
                await pending
        else:
            with pytest.raises(asyncio.CancelledError):
                await pending
        await reader
        retried = await store.create_run(retry_command, CONTEXT)
        assert retried.duplicate is (outcome != "failed")
        await store.create_run(
            command(
                "later",
                session_id=first.handle.session_id,
                mode=SessionConcurrencyMode.SNAPSHOT_ISOLATED,
            ),
            CONTEXT,
        )
        expected = await store.list_session_runs(first.handle.session_id)
    finally:
        release.set()
        await asyncio.gather(
            pending, *([reader] if reader else []), return_exceptions=True
        )
        await store.close()
    reopened = FilesystemSessionStore(tmp_path / "cancelled-write")
    try:
        assert await reopened.list_session_runs(first.handle.session_id) == expected
        assert len(expected) == 3
    finally:
        await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_write", [False, True])
async def test_subscription_replay_waits_for_commit_and_does_not_duplicate(
    tmp_path, fail_write
):
    store = FilesystemSessionStore(tmp_path / "subscription")
    created = await store.create_run(command(), CONTEXT)
    run_id = created.handle.run_id
    baseline = (await store.read_events(run_id))[-1].run_sequence
    entered = threading.Event()
    release = threading.Event()
    original = store._persist_session_mutation
    delay_once = True

    def delayed(*args):
        nonlocal delay_once
        if not delay_once:
            return original(*args)
        delay_once = False
        entered.set()
        assert release.wait(10)
        if fail_write:
            raise OSError("injected disk failure")
        return original(*args)

    async def commit(revision, reason):
        return await store.commit_run(
            run_id=run_id,
            expected_revision=revision,
            expected_states={RunState.QUEUED, RunState.RUNNING},
            new_state=RunState.RUNNING,
            drafts=(
                EventDraft(
                    type="run.started",
                    data=RunEventData(state="running", reason=reason),
                ),
            ),
            context=CONTEXT,
            idempotency_key=reason,
        )

    store._persist_session_mutation = delayed
    pending = asyncio.create_task(commit(0, "first"))
    stream = store.subscribe_events(EventCursor(run_id=run_id, run_sequence=baseline))
    next_event = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        next_event = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        assert not next_event.done(), "subscription exposed an uncommitted event"
        release.set()
        if fail_write:
            with pytest.raises(OSError, match="injected disk failure"):
                await pending
            await commit(0, "second")
        else:
            await pending
        event = await asyncio.wait_for(next_event, 5)
        assert event.run_sequence == baseline + 1
        assert event.data.reason == ("second" if fail_write else "first")
        next_event = asyncio.create_task(anext(stream))
        await commit(1, "third")
        event = await asyncio.wait_for(next_event, 5)
        assert event.run_sequence == baseline + 2
        assert event.data.reason == "third"
    finally:
        release.set()
        if next_event is not None:
            next_event.cancel()
        await asyncio.gather(
            pending, *([next_event] if next_event else []), return_exceptions=True
        )
        await stream.aclose()
        await store.close()


async def _cancel(store, created, key):
    await store.commit_run(
        run_id=created.handle.run_id,
        expected_revision=created.handle.run_revision,
        expected_states={RunState.QUEUED},
        new_state=RunState.CANCELLED,
        drafts=(),
        context=CONTEXT,
        idempotency_key=key,
    )


def _count_full_reads(monkeypatch):
    reads = []
    original = _FilesystemSessionState._read_session_aggregate_with_format

    def counted(self, snapshot):
        reads.append(snapshot)
        return original(self, snapshot)

    monkeypatch.setattr(
        _FilesystemSessionState, "_read_session_aggregate_with_format", counted
    )
    return reads


@pytest.mark.asyncio
async def test_reopen_and_recovery_do_not_read_finished_sessions(
    tmp_path, monkeypatch
):
    path = tmp_path / "startup-index"
    store = FilesystemSessionStore(path)
    finished = []
    for index in range(5):
        created = await store.create_run(command(f"finished-{index}"), CONTEXT)
        await _cancel(store, created, f"cancel-{index}")
        finished.append(created)
    active = await store.create_run(command("active"), CONTEXT)
    await store.close()

    reads = _count_full_reads(monkeypatch)
    reopened = FilesystemSessionStore(path)
    assert reads == []

    dispatchable = await reopened.list_dispatchable_runs()
    assert [value.run.run_id for value in dispatchable] == [active.handle.run_id]
    assert reopened._loaded_session_ids == {active.handle.session_id}
    assert len(reads) == 1
    assert await reopened.has_nonterminal_runs() is True

    with pytest.raises(SageV2Error) as missing:
        await reopened.get_run("run_missing")
    assert missing.value.info.code == "run_id.not_found"
    assert len(reads) == 1

    run = await reopened.get_run(finished[0].handle.run_id)
    assert run.state == RunState.CANCELLED
    assert len(reads) == 2
    await reopened.close()


@pytest.mark.asyncio
async def test_stale_session_index_falls_back_to_authoritative_state(tmp_path):
    path = tmp_path / "stale-index"
    store = FilesystemSessionStore(path)
    created = await store.create_run(command("stale"), CONTEXT)
    await store.close()
    summary = (
        path / ".session-store" / "session-index" / f"{created.handle.session_id}.json"
    )
    queued_summary = summary.read_bytes()

    store = FilesystemSessionStore(path)
    await _cancel(store, created, "cancel-stale")
    await store.close()
    # An older writer or a crash can leave a summary describing earlier files.
    summary.write_bytes(queued_summary)

    reopened = FilesystemSessionStore(path)
    assert await reopened.list_dispatchable_runs() == ()
    assert await reopened.has_nonterminal_runs() is False
    assert json.loads(summary.read_bytes())["summary"]["nonterminal_runs"] == []
    await reopened.close()


@pytest.mark.asyncio
async def test_unclean_shutdown_keeps_new_runs_recoverable(tmp_path):
    path = tmp_path / "crash-index"
    store = FilesystemSessionStore(path)
    first = await store.create_run(command("before-crash"), CONTEXT)
    second = await store.create_run(
        command(
            "after-crash",
            session_id=first.handle.session_id,
            mode=SessionConcurrencyMode.SNAPSHOT_ISOLATED,
        ),
        CONTEXT,
    )
    await _cancel(store, first, "cancel-before-crash")
    # Simulate a killed host: the writer lock disappears without close().
    store._release_writer_lock()

    reopened = FilesystemSessionStore(path)
    dispatchable = await reopened.list_dispatchable_runs()
    assert [value.run.run_id for value in dispatchable] == [second.handle.run_id]
    await reopened.close()


@pytest.mark.asyncio
async def test_deleted_session_leaves_no_index_summary(tmp_path):
    path = tmp_path / "deleted-index"
    store = FilesystemSessionStore(path)
    created = await store.create_run(command("delete-me"), CONTEXT)
    await _cancel(store, created, "cancel-delete-me")
    await store.delete_session(created.handle.session_id)
    await store.close()

    assert not tuple((path / ".session-store" / "session-index").glob("*.json"))
    reopened = FilesystemSessionStore(path)
    assert await reopened.has_nonterminal_runs() is False
    with pytest.raises(SageV2Error):
        await reopened.get_run(created.handle.run_id)
    await reopened.close()


def _stream_drafts(item_id):
    return (
        EventDraft(
            type="message.started",
            item_id=item_id,
            data=ItemEventData(operation="started"),
        ),
        EventDraft(
            type="message.delta",
            item_id=item_id,
            data=ItemEventData(operation="delta", delta="partial"),
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("durable_stream_deltas", [False, True])
async def test_model_stream_deltas_stay_out_of_the_durable_ledger_by_default(
    tmp_path, durable_stream_deltas
):
    store = FilesystemSessionStore(
        tmp_path / "stream-deltas", durable_stream_deltas=durable_stream_deltas
    )
    created = await store.create_run(command("stream"), CONTEXT)
    running = await store.commit_run(
        run_id=created.handle.run_id,
        expected_revision=created.handle.run_revision,
        expected_states={RunState.QUEUED},
        new_state=RunState.RUNNING,
        drafts=(),
        context=CONTEXT,
        idempotency_key="stream:start",
    )
    await store.commit_model_stream_batch(
        run=running.run,
        drafts=_stream_drafts("item_stream"),
        context=CONTEXT,
        idempotency_key="stream:batch",
    )

    durable = [event.type for event in await store.read_events(created.handle.run_id)]
    previews = await store.read_stream_previews(created.handle.run_id)
    assert "item.completed" not in durable
    assert "message.started" in durable
    if durable_stream_deltas:
        assert "message.delta" in durable
        assert previews == ()
    else:
        assert "message.delta" not in durable
        assert [event.type for event in previews] == ["message.delta"]
    await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("new_state", "item_status"),
    [(RunState.CANCELLED, "cancelled"), (RunState.FAILED, "failed")],
)
async def test_interrupted_stream_keeps_partial_text_in_history(
    tmp_path, new_state, item_status
):
    path = tmp_path / "interrupted-stream"
    store = FilesystemSessionStore(path)
    created = await store.create_run(command("interrupted"), CONTEXT)
    running = await store.commit_run(
        run_id=created.handle.run_id,
        expected_revision=created.handle.run_revision,
        expected_states={RunState.QUEUED},
        new_state=RunState.RUNNING,
        drafts=(),
        context=CONTEXT,
        idempotency_key="interrupted:start",
    )
    run = await store.commit_model_stream_batch(
        run=running.run,
        drafts=_stream_drafts("item_partial")
        + (
            EventDraft(
                type="reasoning.started",
                item_id="reasoning_partial",
                data=ItemEventData(operation="started"),
            ),
            EventDraft(
                type="reasoning.delta",
                item_id="reasoning_partial",
                data=ItemEventData(operation="delta", delta="private thought"),
            ),
        )
        + (
            EventDraft(
                type="message.delta",
                item_id="item_partial",
                data=ItemEventData(operation="delta", delta=" answer"),
            ),
        ),
        context=CONTEXT,
        idempotency_key="interrupted:batch",
    )
    stop = await store.commit_run(
        run_id=created.handle.run_id,
        expected_revision=run.revision,
        expected_states={RunState.RUNNING},
        new_state=new_state,
        drafts=(
            EventDraft(
                type=f"run.{item_status}",
                data=RunEventData(state=new_state.value),
            ),
        ),
        context=CONTEXT,
        idempotency_key="interrupted:stop",
    )
    assert await store.read_stream_previews(created.handle.run_id) == ()
    await store.close()

    reopened = FilesystemSessionStore(path)
    events = await reopened.read_events(created.handle.run_id)
    partial = [
        event
        for event in events
        if event.type == "message.completed" and event.item_id == "item_partial"
    ]
    assert len(partial) == 1
    item = partial[0].data.item
    assert item.status.value == item_status
    assert item.data.role == "assistant"
    assert item.data.content[0].text == "partial answer"
    assert events[-1].type == f"run.{item_status}"
    reasoning = [event for event in events if event.type == "reasoning.completed"]
    assert len(reasoning) == 1
    assert reasoning[0].data.item.status.value == item_status
    assert reasoning[0].data.item.data.kind == "reasoning"
    from app.v2.cli.sessions import transcript_entries

    assert [
        entry.text
        for entry in transcript_entries(None, events)
        if entry.kind == "assistant"
    ] == ["partial answer"]
    duplicate = await reopened.commit_run(
        run_id=created.handle.run_id,
        expected_revision=run.revision,
        expected_states={RunState.RUNNING},
        new_state=new_state,
        drafts=(
            EventDraft(
                type=f"run.{item_status}", data=RunEventData(state=new_state.value)
            ),
        ),
        context=CONTEXT,
        idempotency_key="interrupted:stop",
    )
    assert duplicate.duplicate is True
    assert duplicate.events == stop.events
    assert await reopened.read_events(created.handle.run_id) == events
    await reopened.close()


@pytest.mark.asyncio
async def test_authorized_filesystem_history_pages_and_activity_use_disk_only(tmp_path, monkeypatch):
    from sagents.v2.contracts.events import ToolEventData
    from sagents.v2.runtime.session.access import AuthorizedSessionAccess
    from sagents.v2.runtime.session.plugins.filesystem.history import HISTORY_FILENAME

    store = FilesystemSessionStore(tmp_path)
    runtime = HarnessRuntime(cast('SessionStore', store))
    parent = await runtime.start_run(command("page-parent"), CONTEXT)
    child = await runtime.start_run(
        command("page-child", session_id=parent.session_id, mode=SessionConcurrencyMode.FORK),
        CONTEXT,
    )
    running = await runtime.start_execution(
        run_id=parent.run_id, expected_revision=parent.run_revision, context=CONTEXT,
        idempotency_key="history-running",
    )
    await store.commit_run(
        run_id=parent.run_id, expected_revision=running.revision,
        expected_states={RunState.RUNNING}, new_state=RunState.RUNNING,
        drafts=(
            EventDraft(type="tool.call.proposed", data=ToolEventData(
                tool_call_id="edit", tool_name="file_write", state="proposed",
                arguments={"file_path": "cuts/../timeline.yaml"},
            )),
            EventDraft(type="tool.call.succeeded", data=ToolEventData(
                tool_call_id="edit", tool_name="file_write", state="completed",
            )),
        ),
        context=CONTEXT, idempotency_key="history-edit",
    )
    expected = await store.read_events(parent.run_id)
    directory = await store.session_directory(parent.session_id)
    await store.close()

    (directory / HISTORY_FILENAME).unlink()
    store = FilesystemSessionStore(tmp_path)
    try:
        def reject_execution_load(*args, **kwargs):
            pytest.fail("history installed a Session in the execution cache")

        monkeypatch.setattr(store, "_load_one_session", reject_execution_load)
        access = AuthorizedSessionAccess(cast('SessionStore', store))
        outsider = RequestContext(actor=CONTEXT.actor.model_copy(update={"tenant_id": "other"}))
        with pytest.raises(SageV2Error, match="actor does not own"):
            await access.read_session_event_page(parent.session_id, outsider)
        assert not (directory / HISTORY_FILENAME).exists()

        tail = await access.read_session_event_page(parent.session_id, CONTEXT, limit=2)

        def reject_snapshot_load(*args, **kwargs):
            pytest.fail("an indexed history read reopened the canonical snapshot")

        monkeypatch.setattr(store, "_read_snapshot_payload", reject_snapshot_load)
        older = await access.read_session_event_page(
            parent.session_id, CONTEXT, before_sequence=tail.events[0].session_sequence, limit=20,
        )
        assert (*older.events, *tail.events) == expected
        assert tail.total == older.total == len(expected)
        assert (await access.read_session_event_page(
            parent.session_id, CONTEXT, after_sequence=2, limit=1,
        )).events == expected[2:3]
        assert await access.read_session_events(parent.session_id, CONTEXT) == expected

        metadata = await access.read_session_history_metadata(parent.session_id, CONTEXT)
        assert metadata.latest_run is not None and metadata.latest_run.state == RunState.RUNNING
        assert metadata.child_session_ids == (child.session_id,)
        activity = await access.read_session_tool_activity(
            [parent.session_id, child.session_id], CONTEXT,
            tool_name="file_write", path="./timeline.yaml", state="succeeded",
        )
        assert [(record.tool_call_id, record.paths) for record in activity] == [
            ("edit", ("timeline.yaml",)),
        ]
        assert not await access.read_session_tool_activity([parent.session_id], outsider)
        assert not store._loaded_session_ids
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_filesystem_cache_idle_prunes_terminal_sessions_during_running_work_and_approval(tmp_path):
    from sagents.v2.runtime.session.access import AuthorizedSessionAccess

    store = FilesystemSessionStore(tmp_path, cache_idle_seconds=0.03, max_cached_sessions=3)
    runtime = HarnessRuntime(cast('SessionStore', store))
    access = AuthorizedSessionAccess(cast('SessionStore', store))
    active = await runtime.start_run(command("working"), CONTEXT)
    running = await runtime.start_execution(
        run_id=active.run_id, expected_revision=active.run_revision, context=CONTEXT,
        idempotency_key="start-working",
    )
    pending = await runtime.start_run(command("waiting-approval"), CONTEXT)
    model = ScriptedModelProvider((ScriptedModelStep(events=(completed(calls=(
        ModelToolCall(tool_call_id="call", name="write_value", arguments={"value": "1"}),
    )),)),))
    executor = InMemoryToolExecutor({"write_value": WRITE_TOOL}, {"write_value": handler})
    suspended = await loop_for(runtime, model, executor).execute(pending.run_id, CONTEXT)
    assert suspended.state == RunState.SUSPENDED
    assert not executor.calls

    archived = await runtime.start_run(command("archived"), CONTEXT)
    active_archive = await runtime.start_execution(
        run_id=archived.run_id, expected_revision=archived.run_revision, context=CONTEXT,
        idempotency_key="start-archived",
    )
    stream = store.subscribe_events(EventCursor(run_id=archived.run_id))
    tree = runtime.subscribe_session_tree(archived.session_id)
    try:
        first = await anext(stream)
        assert first.run_id == archived.run_id
        assert (await anext(tree)).kind == "session.discovered"
        await runtime.complete_run(
            run_id=archived.run_id, expected_revision=active_archive.revision, context=CONTEXT,
            idempotency_key="finish-archived",
        )
        for _ in range(10):
            await access.read_session_event_page(archived.session_id, CONTEXT, limit=2)
        await asyncio.sleep(0.12)
        assert archived.session_id in store._loaded_session_ids
    finally:
        await stream.aclose()
        assert archived.session_id in store._loaded_session_ids
        await tree.aclose()

    try:
        async with asyncio.timeout(2):
            while archived.session_id in store._loaded_session_ids:
                await asyncio.sleep(0.02)
        assert archived.session_id not in store._persisted_states
        assert {active.session_id, pending.session_id} <= store._loaded_session_ids
        assert (await store.get_run(archived.run_id)).state == RunState.COMPLETED
        assert (await store.get_run(pending.run_id)).suspension_id == suspended.suspension_id
        assert (await store.get_run(active.run_id)).revision == running.revision
        finished = await runtime.complete_run(
            run_id=active.run_id, expected_revision=running.revision, context=CONTEXT,
            idempotency_key="finish-working",
        )
        assert finished.state == RunState.COMPLETED

        assert suspended.suspension_id is not None
        suspension = await store.get_suspension(suspended.suspension_id)
        assert suspension.interaction_id is not None
        interaction = await store.get_interaction(suspension.interaction_id)
        receipt = await runtime.reply_interaction(ReplyInteraction(
            run_id=pending.run_id, suspension_id=suspension.suspension_id,
            interaction_id=interaction.interaction_id, expected_revision=suspended.revision,
            expected_suspension_revision=suspension.expected_revision,
            expected_interaction_revision=interaction.expected_revision,
            decision="approve_once", idempotency_key="approve-after-cache-prune",
        ), CONTEXT)
        assert receipt.decision.value == "accepted"
        finish_model = ScriptedModelProvider((ScriptedModelStep(events=(completed("done"),)),))
        resumed = await loop_for(runtime, finish_model, executor).resume(pending.run_id, CONTEXT)
        assert resumed.state == RunState.COMPLETED
        assert len(executor.calls) == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_owner_adoption_skips_only_fingerprint_matching_confirmed_snapshots(tmp_path, monkeypatch):
    from sagents.v2.runtime.session import migration

    store = FilesystemSessionStore(tmp_path)
    first = await store.create_run(command("owned"), CONTEXT)
    snapshot = await store.session_directory(first.handle.session_id) / "state.json"
    await store.close()
    read = migration._read_json
    reads = []

    def track(path):
        reads.append(path)
        return read(path)

    monkeypatch.setattr(migration, "_read_json", track)
    assert migration.adopt_unowned_sessions(tmp_path, principal_id="new-owner").adopted_sessions == 0
    assert not reads
    payload = read(snapshot)
    payload["state"]["sessions"][0]["owner"] = None
    payload["checksum"] = FilesystemSessionStore._checksum(
        {key: value for key, value in payload.items() if key != "checksum"}
    )
    migration._atomic_json_replace(snapshot, payload)
    assert migration.adopt_unowned_sessions(tmp_path, principal_id="new-owner").adopted_sessions == 1
    assert snapshot in reads
    reads.clear()
    assert migration.adopt_unowned_sessions(tmp_path, principal_id="other").adopted_sessions == 0
    assert not reads


@pytest.mark.asyncio
async def test_filesystem_opt_in_manual_pause_eviction_reloads_and_resumes(tmp_path):
    from sagents.v2.agent.state import AgentLoopCheckpointState
    from sagents.v2.contracts.commands import PauseRun, ResumeRun

    store = FilesystemSessionStore(
        tmp_path, cache_idle_seconds=0.03, evict_manually_paused_sessions=True,
    )
    try:
        runtime = HarnessRuntime(cast('SessionStore', store))
        model = ScriptedModelProvider((ScriptedModelStep(events=(completed("done"),)),))
        executor = InMemoryToolExecutor({"write_value": WRITE_TOOL}, {"write_value": handler})
        engine = loop_for(runtime, model, executor)
        handle = await runtime.start_run(command("pausable"), CONTEXT)
        running = await runtime.start_execution(
            run_id=handle.run_id, expected_revision=handle.run_revision, context=CONTEXT,
            idempotency_key="start-pausable",
        )
        await runtime.pause_run(PauseRun(
            run_id=handle.run_id, expected_revision=running.revision, idempotency_key="pause",
        ), CONTEXT)
        state = AgentLoopCheckpointState(
            turn_id="turn_1", step_number=1,
            messages=await engine.context_assembler.initial_ledger(
                await store.get_start_command(handle.run_id), run_id=handle.run_id,
            ),
        )
        paused = await engine.commit_safe_point_suspension(await store.get_run(handle.run_id), state, CONTEXT)
        assert paused.suspension_id
        suspension = await store.get_suspension(paused.suspension_id)
        async with asyncio.timeout(2):
            while handle.session_id in store._loaded_session_ids:
                await asyncio.sleep(0.02)
        assert await store.has_nonterminal_runs()
        assert (await store.get_run(handle.run_id)).state == RunState.SUSPENDED
        receipt = await runtime.resume_run(ResumeRun(
            run_id=handle.run_id, suspension_id=suspension.suspension_id,
            expected_revision=paused.revision,
            expected_suspension_revision=suspension.expected_revision,
            idempotency_key="resume",
        ), CONTEXT)
        assert receipt.decision.value == "accepted"
        assert (await engine.resume(handle.run_id, CONTEXT)).state == RunState.COMPLETED
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_filesystem_accepts_next_commit_after_interrupted_journal_append(tmp_path):
    store = FilesystemSessionStore(tmp_path)
    first = await store.create_run(command("tail-base"), CONTEXT)
    session_id = first.handle.session_id
    await store.create_run(command(
        "tail-committed", session_id=session_id, mode=SessionConcurrencyMode.SNAPSHOT_ISOLATED,
    ), CONTEXT)
    journal = await store.session_directory(session_id) / "journal.jsonl"
    committed_events = await store.read_session_events(session_id)
    await store.close()

    # Simulate a process that stopped before publishing a complete record.
    with journal.open("ab") as output:
        output.write(b'{"format":"partial-record"')

    reopened = FilesystemSessionStore(tmp_path)
    next_command = command(
        "tail-follow-up", session_id=session_id, mode=SessionConcurrencyMode.SNAPSHOT_ISOLATED,
    )
    try:
        assert await reopened.read_session_events(session_id) == committed_events
        following = await reopened.create_run(next_command, CONTEXT)
    finally:
        await reopened.close()

    durable = FilesystemSessionStore(tmp_path)
    try:
        runs = await durable.list_session_runs(session_id)
        assert len(runs) == 3
        assert (await durable.get_run(following.handle.run_id)).run_id == following.handle.run_id
        duplicate = await durable.create_run(next_command, CONTEXT)
        assert duplicate.duplicate and duplicate.handle.run_id == following.handle.run_id
        events = await durable.read_session_events(session_id)
        assert events[:len(committed_events)] == committed_events
        assert [event.session_sequence for event in events] == list(range(1, len(events) + 1))
    finally:
        await durable.close()


@pytest.mark.asyncio
async def test_tree_discovery_keeps_live_child_before_index_publication(tmp_path):
    store = FilesystemSessionStore(tmp_path)
    try:
        runtime = HarnessRuntime(cast('SessionStore', store))
        parent = await runtime.start_run(command("discovery-parent"), CONTEXT)
        child = await runtime.start_run(
            command("discovery-child", session_id=parent.session_id, mode=SessionConcurrencyMode.FORK),
            CONTEXT,
        )
        live = store._sessions[child.session_id]
        store._index_paths.pop(child.session_id)
        children = await store.list_descendant_sessions(parent.session_id)
        assert [session.session_id for session in children] == [child.session_id]
        assert store._sessions[child.session_id] is live
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_delete_rechecks_child_admitted_between_tree_discovery_and_locks(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    store = FilesystemSessionStore(tmp_path)
    root = (await store.create_run(command("delete-race"), CONTEXT)).handle
    await store.commit_run(run_id=root.run_id, expected_revision=root.run_revision,
                           expected_states={RunState.QUEUED}, new_state=RunState.CANCELLED,
                           drafts=(), idempotency_key="stop-root", context=CONTEXT)
    discovered, resume = asyncio.Event(), asyncio.Event()
    operation = store._session_operation

    @asynccontextmanager
    async def pause_delete(*session_ids, **options):
        if session_ids == (root.session_id,) and not discovered.is_set():
            discovered.set()
            await resume.wait()
        async with operation(*session_ids, **options):
            yield

    try:
        with monkeypatch.context() as patch:
            patch.setattr(store, "_session_operation", pause_delete)
            deleting = asyncio.create_task(store.delete_session(root.session_id))
            await asyncio.wait_for(discovered.wait(), 5)
            try:
                child = (await store.create_run(command("late-child").model_copy(
                    update={"parent_run_id": root.run_id}), CONTEXT)).handle
            finally:
                resume.set()
            with pytest.raises(SageV2Error) as active:
                await deleting
            assert active.value.info.metadata["active_session_ids"] == [child.session_id]
        await store.commit_run(run_id=child.run_id, expected_revision=child.run_revision,
                               expected_states={RunState.QUEUED}, new_state=RunState.CANCELLED,
                               drafts=(), idempotency_key="stop-child", context=CONTEXT)
        await store.delete_session(root.session_id)
    finally:
        await store.close()
    reopened = FilesystemSessionStore(tmp_path)
    try:
        for handle in (root, child):
            with pytest.raises(SageV2Error) as missing:
                await reopened.get_session(handle.session_id)
            assert missing.value.info.code == "session.not_found"
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_reopen_finishes_tree_delete_intent_and_keeps_unrelated_start_receipt(tmp_path):
    store = FilesystemSessionStore(tmp_path)
    other = command("other")
    try:
        root = (await store.create_run(command("root"), CONTEXT)).handle
        child = (await store.create_run(command("child").model_copy(
            update={"parent_run_id": root.run_id}), CONTEXT)).handle
        unrelated = (await store.create_run(other, CONTEXT)).handle
        for handle in (root, child):
            await store.commit_run(run_id=handle.run_id, expected_revision=handle.run_revision,
                                   expected_states={RunState.QUEUED}, new_state=RunState.CANCELLED,
                                   drafts=(), idempotency_key="stop-" + handle.run_id, context=CONTEXT)
        store._write_transaction("delete", root.session_id, session_ids={root.session_id, child.session_id})
    finally:
        await store.close()
    reopened = FilesystemSessionStore(tmp_path)
    try:
        owners = {json.loads(path.read_bytes())["session_id"] for path in reopened.idempotency_root.glob("*.json")}
        assert owners == {unrelated.session_id}
        assert (await reopened.create_run(other, CONTEXT)).duplicate
        for handle in (root, child):
            with pytest.raises(SageV2Error) as missing:
                await reopened.get_session(handle.session_id)
            assert missing.value.info.code == "session.not_found"
    finally:
        await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_session", ["{}", "invalid JSON"])
async def test_polling_rebuilds_invalid_cold_child_head(tmp_path, bad_session):
    import sqlite3
    from contextlib import closing

    from sagents.v2.runtime.session.plugins.filesystem.history import HISTORY_FILENAME

    store = FilesystemSessionStore(tmp_path)
    try:
        parent = (await store.create_run(command("parent"), CONTEXT)).handle
        child = await store.create_run(
            command("child", session_id=parent.session_id, mode=SessionConcurrencyMode.FORK),
            CONTEXT,
        )
        await _cancel(store, child, "cancel-child")
        expected = await store.get_session(child.handle.session_id)
        path = await store.session_directory(expected.session_id) / HISTORY_FILENAME
    finally:
        await store.close()

    # Only the derived head is damaged. Its source fingerprint still matches.
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("UPDATE head SET session=? WHERE id=1", (bad_session,)).rowcount == 1

    reopened = FilesystemSessionStore(tmp_path)
    try:
        assert await reopened.list_descendant_sessions(parent.session_id) == (expected,)
        assert expected.session_id not in reopened._sessions
        with closing(sqlite3.connect(path)) as db:
            (restored,) = db.execute("SELECT session FROM head WHERE id=1").fetchone()
            assert json.loads(restored) == expected.model_dump(mode="json")
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_polling_cold_descendants_does_not_rehydrate_ledgers(tmp_path):
    store = FilesystemSessionStore(tmp_path)
    try:
        parent = (await store.create_run(command("parent"), CONTEXT)).handle
        children = []
        for key in ("first", "second"):
            child = (await store.create_run(
                command(key, session_id=parent.session_id, mode=SessionConcurrencyMode.FORK),
                CONTEXT,
            )).handle
            await store.commit_run(
                run_id=child.run_id, expected_revision=child.run_revision,
                expected_states={RunState.QUEUED}, new_state=RunState.CANCELLED,
                drafts=(), context=CONTEXT, idempotency_key=f"cancel-{key}",
            )
            children.append(await store.get_session(child.session_id))
    finally:
        await store.close()

    unrelated = store.sessions_root / "unrelated"
    unrelated.mkdir()
    (unrelated / "state.json").write_text("invalid")
    reopened = FilesystemSessionStore(tmp_path, max_cached_bytes=1)
    try:
        assert reopened._unreadable_snapshots
        async with reopened.retain_session_tree() as pin:
            for head in children:
                pin(head.session_id)
            for _ in range(5):
                assert await reopened.list_descendant_sessions(parent.session_id) == tuple(children)
                assert all(head.session_id not in reopened._sessions for head in children)
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_interrupt_rolls_back_both_runs_on_failed_persistence_and_reopens(tmp_path, monkeypatch):
    store = FilesystemSessionStore(tmp_path)
    original = await store.create_run(command("original"), CONTEXT)
    sid = original.handle.session_id
    incoming = command("next").model_copy(update={"session_id": sid, "interrupt_existing": True})

    async def reject_write(session_id):
        assert session_id == sid
        raise OSError("storage failure")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_commit_storage_locked", reject_write)
        with pytest.raises(OSError, match="storage failure"):
            await store.create_run(incoming, CONTEXT)
    assert (await store.get_session(sid)).active_serial_run_id == original.handle.run_id
    assert (await store.get_run(original.handle.run_id)).state == RunState.QUEUED
    assert await store.read_events(original.handle.run_id) == original.events
    assert await store.find_start_run(sid, "next", CONTEXT) is None
    accepted = await store.create_run(incoming, CONTEXT)
    await store.close()

    reopened = FilesystemSessionStore(tmp_path)
    try:
        assert (await reopened.get_session(sid)).active_serial_run_id == accepted.handle.run_id
        assert (await reopened.read_events(original.handle.run_id))[-1].data.reason == "interrupted_by_user_message"
        assert (await reopened.create_run(incoming, CONTEXT)).duplicate
    finally:
        await reopened.close()
