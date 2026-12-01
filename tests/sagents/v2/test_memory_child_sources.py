"""Child learning uses its own frozen policy and private durable scope."""
from sagents.v2.memory.plugins.semantic.admission import SemanticMemoryAdmission

import asyncio
import json

import pytest

from sagents.v2.contracts.commands import InputItem, StartRun
from sagents.v2.contracts.items import TextBlock
from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.memory.contracts import MemoryQuery
from sagents.v2.memory.identity import MEMORY_ENGINE_KEY
from sagents.v2.memory.plugins.identity import semantic_command_scope
from sagents.v2.memory.plugins.managed_sqlite import ManagedSQLiteMemoryProvider
from sagents.v2.memory.plugins.semantic.learning_worker import MemoryLearningWorker
from sagents.v2.memory.plugins.session_sources import SessionMemorySourceFeed
from sagents.v2.memory.sources import MemorySourcePage, published_run_source
from sagents.v2.runtime.kernel import HarnessRuntime
from sagents.v2.runtime.session.plugins.ephemeral import EphemeralSessionStore


CONTEXT = RequestContext(actor=ActorRef(
    principal_id="user", tenant_id="tenant", principal_type=PrincipalType.USER,
))


@pytest.fixture
def runtime():
    behaviors = {
        "parent": {"recall": True, "auto_write": True, "scope": "agent"},
        "writer": {"recall": False, "auto_write": True, "scope": "agent"},
        "reader": {"recall": True, "auto_write": False, "scope": "agent"},
        "disabled": {"recall": False, "auto_write": False, "scope": "agent"},
        "session-writer": {"recall": True, "auto_write": True, "scope": "session"},
    }
    return HarnessRuntime(EphemeralSessionStore(), run_admission=SemanticMemoryAdmission({
        "plugin": "sage.memory.engine.semantic", "manifest_hash": "child-tests",
        "entrypoint": "parent", "agents": behaviors,
    }))


@pytest.fixture
def memory_store(tmp_path):
    return ManagedSQLiteMemoryProvider(tmp_path)


async def root_run(runtime, *, key="root"):
    handle = await runtime.start_run(StartRun(
        agent_id="parent", input=(), resolved_spec_hash="spec", idempotency_key=key,
    ), CONTEXT)
    command = await runtime.session_store.get_start_command(handle.run_id)
    run = await runtime.get_run(handle.run_id)
    session = await runtime.session_store.get_session(run.session_id)
    return run, command, semantic_command_scope(command, session_id=run.session_id,session_token=session.created_at.isoformat(timespec="microseconds"))


async def child_run(runtime, root, *, agent="writer", key="child", private=True):
    # Even a caller copying the parent's policy cannot give a child new grants.
    inherited_marker = {"plugin": "fake", "auto_write": True, "recall": True, "agent_id": "parent"}
    handle = await runtime.start_run(StartRun(
        agent_id=agent, parent_run_id=root.run_id, resolved_spec_hash="spec", idempotency_key=key,
        input=(InputItem(role="user", content=(TextBlock(text="这个私有任务长期使用中文"),)),),
        config={"metadata": {
            "workspace_policy": "private_child" if private else "shared_parent",
            MEMORY_ENGINE_KEY: inherited_marker,
        }},
    ), CONTEXT)
    admitted = await runtime.get_run(handle.run_id)
    running = await runtime.start_execution(
        run_id=handle.run_id, expected_revision=admitted.revision,
        context=CONTEXT, idempotency_key=key + ":start",
    )
    completed = await runtime.complete_run(
        run_id=handle.run_id, expected_revision=running.revision,
        context=CONTEXT, idempotency_key=key + ":complete",
    )
    command = await runtime.session_store.get_start_command(handle.run_id)
    session = await runtime.session_store.get_session(completed.session_id)
    return completed, command, semantic_command_scope(command, session_id=completed.session_id,session_token=session.created_at.isoformat(timespec="microseconds"))


def feed_for(runtime, root, root_scope):
    return SessionMemorySourceFeed(
        runtime.session_store, context=CONTEXT, scopes=(root_scope,), session_ids=(root.session_id,),
    )


async def test_binding_default_private_child_keeps_memory_private(tmp_path):
    from sagents.v2.runtime.execution.plugins.local_binding import LocalWorkspaceExecutionBindingProvider
    binding = LocalWorkspaceExecutionBindingProvider(tmp_path / "workspace", process_enabled=False,
        child_workspace_policy="private_child")
    runtime = HarnessRuntime(EphemeralSessionStore(), execution_binding_provider=binding, run_admission=SemanticMemoryAdmission({"plugin": "sage.memory.engine.semantic", "manifest_hash": "private-default",
            "entrypoint": "parent", "agents": {"parent": {"recall": True, "auto_write": True, "scope": "agent"}}}))
    try:
        root, _, root_scope = await root_run(runtime)
        child = await runtime.start_run(StartRun(agent_id="parent", parent_run_id=root.run_id,
            input=(), resolved_spec_hash="spec", idempotency_key="private-default-child"), CONTEXT)
        command = await runtime.session_store.get_start_command(child.run_id)
        assert command.config.execution_snapshot.workspace_policy == "private_child"
        scope = semantic_command_scope(command)
        assert scope.workspace_id.startswith("private:")
        assert scope.workspace_id != root_scope.workspace_id
    finally:
        await binding.close()


def decision(payload):
    evidence_id = next(row["evidence_id"] for row in json.loads(payload)["evidence"] if row["role"] == "user")
    return json.dumps({"decisions": [{
        "action": "new", "kind": "preference", "content": "私有子任务使用中文", "evidence_ids": [evidence_id],
    }]}, ensure_ascii=False)


@pytest.mark.parametrize("agent,recall,auto_write", [
    ("writer", False, True), ("reader", True, False), ("disabled", False, False),
    ("session-writer", True, True),
])
async def test_each_child_freezes_its_own_switches_instead_of_parent_or_caller(runtime, agent, recall, auto_write):
    root, _, root_scope = await root_run(runtime)
    child, command, scope = await child_run(runtime, root, agent=agent)
    marker = command.config.metadata[MEMORY_ENGINE_KEY]
    assert marker["plugin"] == "sage.memory.engine.semantic"
    assert marker["agent_id"] == agent
    assert marker["recall"] is recall
    assert marker["auto_write"] is auto_write
    assert marker["manifest_hash"] == "child-tests"
    assert scope.agent_id == agent
    assert scope.workspace_id.startswith("private:")
    assert scope.workspace_id != root_scope.workspace_id
    assert scope.session_id.startswith("session:") if agent == "session-writer" else scope.session_id is None
    source = await published_run_source(runtime.session_store, child.run_id, CONTEXT)
    assert source.scope == scope
    assert source.root_scope == root_scope
    assert source.root_session_id == root.session_id


async def test_session_scoped_child_requires_the_canonical_session_id(runtime):
    root, _, _ = await root_run(runtime)
    child, command, scope = await child_run(runtime, root, agent="session-writer")
    assert command.session_id is None  # The original request did not allocate this ID.
    with pytest.raises(ValueError, match="canonical"):
        semantic_command_scope(command)
    session = await runtime.session_store.get_session(child.session_id)
    assert semantic_command_scope(command, session_id=child.session_id,session_token=session.created_at.isoformat(timespec="microseconds")) == scope


async def test_root_feed_recovers_only_authorized_write_enabled_descendant_sources(runtime):
    root, _, root_scope = await root_run(runtime)
    writer, _, writer_scope = await child_run(runtime, root, agent="writer", key="writer")
    reader, _, reader_scope = await child_run(runtime, root, agent="reader", key="reader")
    await child_run(runtime, root, agent="disabled", key="disabled")
    feed = feed_for(runtime, root, root_scope)
    page = await feed.page(root_scope)
    assert {source.run_id for source in page.sources} == {writer.run_id}
    source = page.sources[0]
    assert source.scope == writer_scope
    assert source.root_scope == root_scope
    assert source.root_session_id == root.session_id
    assert (await feed.read(writer_scope, source)).command.agent_id == "writer"
    with pytest.raises(PermissionError):
        await feed.read(root_scope, source)
    reader_source = await published_run_source(runtime.session_store, reader.run_id, CONTEXT)
    with pytest.raises(PermissionError):
        await feed.read(reader_scope, reader_source)


async def test_private_child_learning_and_source_redelivery_never_promote_to_root(runtime, memory_store):
    root, _, root_scope = await root_run(runtime)
    child, _, private_scope = await child_run(runtime, root)
    feed = feed_for(runtime, root, root_scope)
    calls = []

    async def model(source, system, payload, schema):
        calls.append(source)
        assert source.run_id == child.run_id
        assert source.scope == private_scope
        return decision(payload)

    worker = MemoryLearningWorker(memory_store, feed, model)
    await worker.recover_page(root_scope)
    assert await memory_store.claim(root_scope, "root-worker", lease_seconds=60) is None
    assert private_scope in await memory_store.pending_scopes((root_scope,))
    assert await worker.process_one(private_scope)
    assert len(await memory_store.profile_records(private_scope, limit=10)) == 1
    assert await memory_store.recall(MemoryQuery(scope=private_scope, text="中文"))
    assert not await memory_store.profile_records(root_scope, limit=10)
    assert not await memory_store.recall(MemoryQuery(scope=root_scope, text="中文"))
    await worker.recover_page(root_scope)
    assert not await worker.process_one(private_scope)
    assert len(calls) == 1


async def test_restarted_worker_finds_durable_private_tasks_without_feed_redelivery(runtime, memory_store):
    root, _, root_scope = await root_run(runtime)
    child, _, private_scope = await child_run(runtime, root)
    authorized_feed = feed_for(runtime, root, root_scope)
    source = await published_run_source(runtime.session_store, child.run_id, CONTEXT)
    await memory_store.enqueue(private_scope, source)
    reopened = ManagedSQLiteMemoryProvider(memory_store.root)
    assert private_scope in await reopened.pending_scopes((root_scope,))
    finished_sweep = asyncio.Event()

    class NoRedeliveryFeed:
        sweeps = 0

        async def targets(self):
            return (root_scope,)

        async def page(self, scope, **kwargs):
            self.sweeps += 1
            if self.sweeps > 1:
                finished_sweep.set()
            return MemorySourcePage((), None)

        async def read(self, scope, source):
            return await authorized_feed.read(scope, source)

        async def authorize(self, scope, source):
            return await authorized_feed.authorize(scope, source)

    calls = []

    async def model(source, system, payload, schema):
        calls.append(source)
        return decision(payload)

    restarted = MemoryLearningWorker(reopened, NoRedeliveryFeed(), model, poll_seconds=60)
    restarted.start()
    try:
        await asyncio.wait_for(finished_sweep.wait(), timeout=3)
        assert len(calls) == 1
        assert len(await reopened.profile_records(private_scope, limit=10)) == 1
        assert not await reopened.profile_records(root_scope, limit=10)
        assert not await reopened.pending_scopes((root_scope,))
    finally:
        await restarted.close()


async def test_same_owner_other_root_tree_is_not_an_authorized_child_source(runtime):
    selected, _, root_scope = await root_run(runtime, key="selected-root")
    other, _, other_root_scope = await root_run(runtime, key="other-root")
    child, _, private_scope = await child_run(runtime, other)
    assert other_root_scope == root_scope  # Workspace memory spans Sessions, tree authorization does not.
    feed = feed_for(runtime, selected, root_scope)
    assert not (await feed.page(root_scope)).sources
    source = await published_run_source(runtime.session_store, child.run_id, CONTEXT)
    with pytest.raises(PermissionError):
        await feed.read(private_scope, source)


async def test_pending_private_task_is_cancelled_when_its_authorized_tree_was_deleted(runtime, memory_store):
    root, _, root_scope = await root_run(runtime)
    child, _, private_scope = await child_run(runtime, root)
    source = await published_run_source(runtime.session_store, child.run_id, CONTEXT)
    await memory_store.enqueue(private_scope, source)
    running = await runtime.start_execution(
        run_id=root.run_id, expected_revision=root.revision, context=CONTEXT, idempotency_key="root:start",
    )
    await runtime.complete_run(
        run_id=root.run_id, expected_revision=running.revision, context=CONTEXT, idempotency_key="root:complete",
    )
    await runtime.session_store.delete_session(root.session_id)

    async def forbidden_model(*args):
        raise AssertionError("deleted child source reached the model")

    worker = MemoryLearningWorker(memory_store, feed_for(runtime, root, root_scope), forbidden_model)
    assert await worker.process_one(private_scope)
    assert not await memory_store.pending_scopes((root_scope,))
    assert not await memory_store.profile_records(private_scope, limit=10)


@pytest.mark.parametrize("publish", [True,False])
async def test_child_memory_waits_for_snapshot_ancestor_review(runtime,memory_store,publish):
    from types import SimpleNamespace
    from sagents.v2.contracts.session_commit import ProposeSessionCommit, PublishSessionCommit, RejectSessionCommit
    from sagents.v2.memory.plugins.semantic.engine import SemanticMemoryEngine
    from sagents.v2.memory.plugins.semantic.tools import semantic_tool_provider
    from sagents.v2.memory.plugins.semantic.service import SemanticMemoryService
    from tests.sagents.v2.test_semantic_memory_tools import call
    handle = await runtime.start_run(StartRun(agent_id="parent",input=(),resolved_spec_hash="spec",
        idempotency_key="snapshot-parent",session_concurrency_mode="snapshot_isolated"),CONTEXT)
    root = await runtime.get_run(handle.run_id)
    child,_,private_scope = await child_run(runtime,root)
    service = SemanticMemoryService(memory_store,engine=SemanticMemoryEngine(memory_store),session_store=runtime.session_store)
    tools = semantic_tool_provider(SimpleNamespace(memory_service=service))
    receipt = await call(tools,"remember_memory",{"content":"private memory"},child,"remember")
    assert receipt.content[0].value["status"] == "pending_publication"
    assert await published_run_source(runtime.session_store,child.run_id,CONTEXT) is None
    assert not await memory_store.profile_records(private_scope,limit=10)
    running = await runtime.start_execution(run_id=root.run_id,expected_revision=root.revision,context=CONTEXT,idempotency_key="start")
    done = await runtime.complete_run(run_id=root.run_id,expected_revision=running.revision,context=CONTEXT,idempotency_key="done")
    proposal = await runtime.propose_session_commit(ProposeSessionCommit(run_id=root.run_id,
        expected_run_revision=done.revision,idempotency_key="propose"),CONTEXT)
    if publish:
        head = await runtime.session_store.get_session(root.session_id)
        await runtime.publish_session_commit(PublishSessionCommit(proposal_id=proposal.proposal_id,
            expected_proposal_revision=proposal.revision,expected_session_revision=head.revision,idempotency_key="publish"),CONTEXT)
        source = await published_run_source(runtime.session_store,child.run_id,CONTEXT)
        await memory_store.publish_staged(private_scope,source)
        assert (await memory_store.profile_records(private_scope,limit=10))[0].content == "private memory"
    else:
        head = await runtime.session_store.get_session(root.session_id)
        await runtime.reject_session_commit(RejectSessionCommit(proposal_id=proposal.proposal_id,
            expected_proposal_revision=proposal.revision,expected_session_revision=head.revision,idempotency_key="reject"),CONTEXT)
        with pytest.raises(PermissionError):
            await published_run_source(runtime.session_store,child.run_id,CONTEXT)
        assert not await memory_store.profile_records(private_scope,limit=10)
