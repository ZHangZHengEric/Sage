"""Independent deletion and incarnation boundaries with real Session/SQLite stores."""
from sagents.v2.memory.plugins.semantic.admission import SemanticMemoryAdmission

import pytest

from sagents.v2.contracts.commands import StartRun
from sagents.v2.contracts.errors import ConflictError, ErrorCategory, RuntimeErrorInfo
from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.contracts.session_commit import ProposeSessionCommit, PublishSessionCommit, RejectSessionCommit
from sagents.v2.memory.contracts import MemoryQuery, MemoryScope
from sagents.v2.memory.identity import command_memory_scope
from sagents.v2.memory.engine import MemoryConflict, MemorySource
from sagents.v2.memory.plugins.managed_sqlite import ManagedSQLiteMemoryProvider
from sagents.v2.memory.plugins.semantic.engine import SemanticMemoryEngine
from sagents.v2.memory.plugins.semantic.session_lifecycle import SemanticSessionDeletionGuard
from sagents.v2.memory.plugins.semantic.service import SemanticMemoryService
from sagents.v2.memory.sources import memory_publication_boundary, published_run_source
from sagents.v2.runtime.kernel import HarnessRuntime
from sagents.v2.memory.plugins.semantic.session_lifecycle import SemanticSessionAccess
from sagents.v2.runtime.session.plugins.ephemeral import EphemeralSessionStore


SCOPE = MemoryScope(tenant_id="tenant", principal_id="user", agent_id="agent", workspace_id="workspace")
SOURCE = MemorySource(
    session_id="session", session_token="incarnation-one", run_id="run", publication_id="run:run",
    scope=SCOPE, root_scope=SCOPE, root_session_id="session", root_session_token="incarnation-one",
)
CONTEXT = RequestContext(actor=ActorRef(
    principal_id="user", tenant_id="tenant", principal_type=PrincipalType.USER,
))


@pytest.fixture
def store(tmp_path):
    return ManagedSQLiteMemoryProvider(tmp_path)


def runtime_for(store, *, scope="session"):
    return HarnessRuntime(EphemeralSessionStore(), run_admission=SemanticMemoryAdmission({
        "plugin": "sage.memory.engine.semantic", "manifest_hash": "authority-tests", "entrypoint": "agent",
        "agents": {"agent": {"recall": True, "auto_write": True, "scope": scope}},
    }, authority=store))


async def completed_run(runtime, *, key, session_id=None, parent_run_id=None, snapshot=False, background=False):
    handle = await runtime.start_run(StartRun(
        agent_id="agent", session_id=session_id,
        **({"background_of_run_id":parent_run_id} if background else {"parent_run_id":parent_run_id}),
        input=(), resolved_spec_hash="spec", idempotency_key=key,
        session_concurrency_mode="snapshot_isolated" if snapshot else "serial",
        config={"metadata": {"workspace_policy": "private_child"}} if parent_run_id else {},
    ), CONTEXT)
    run = await runtime.get_run(handle.run_id)
    run = await runtime.start_execution(
        run_id=run.run_id, expected_revision=run.revision, context=CONTEXT, idempotency_key=key + ":start",
    )
    return await runtime.complete_run(
        run_id=run.run_id, expected_revision=run.revision, context=CONTEXT, idempotency_key=key + ":complete",
    )


async def test_workspace_clear_fences_an_old_source_even_before_first_enqueue(store):
    generation = await store.authority_generation(SCOPE)
    old = SOURCE.model_copy(update={"authority_generation": generation})
    await store.forget_workspace(SCOPE.tenant_id, SCOPE.principal_id, SCOPE.workspace_id)
    assert await store.authority_generation(SCOPE) > generation
    await store.enqueue(SCOPE, old)
    assert await store.claim(SCOPE, "old-worker", lease_seconds=60) is None
    with pytest.raises(MemoryConflict):
        await SemanticMemoryEngine(store).remember(SCOPE, "late old source", idempotency_key="old", source=old)
    fresh = old.model_copy(update={
        "authority_generation": await store.authority_generation(SCOPE), "run_id": "fresh-run",
    })
    await store.enqueue(SCOPE, fresh)
    assert (await store.claim(SCOPE, "fresh-worker", lease_seconds=60)).source == fresh


@pytest.mark.parametrize("mode,session_id", [("serial", None), ("serial", "explicit"), ("fork", "fork-base")])
async def test_admission_replay_keeps_frozen_authority_after_clear_and_restart(store, mode, session_id):
    runtime = runtime_for(store, scope="agent")
    if mode == "fork":
        await completed_run(runtime, key="base", session_id=session_id)
    request = StartRun(agent_id="agent", session_id=session_id, input=(), resolved_spec_hash="spec",
        session_concurrency_mode=mode, idempotency_key="replay")
    first = await runtime.start_run(request, CONTEXT)
    admitted = await runtime.session_store.get_start_command(first.run_id)
    scope = command_memory_scope(admitted)
    await store.forget_workspace(scope.tenant_id, scope.principal_id, scope.workspace_id)
    restarted = HarnessRuntime(runtime.session_store, run_admission=SemanticMemoryAdmission(runtime.run_admission.configuration, authority=type(store)(store.root)))
    assert (await restarted.start_run(request, CONTEXT)).run_id == first.run_id
    with pytest.raises(ConflictError) as conflict:
        await restarted.start_run(request.model_copy(update={"agent_id":"changed"}), CONTEXT)
    assert conflict.value.info.code == "idempotency.conflict"


async def test_post_delete_cleanup_recovers_after_reopening_memory_store(store, monkeypatch):
    runtime = runtime_for(store)
    run = await completed_run(runtime, key="cleanup", session_id="cleanup")
    source = await published_run_source(runtime.session_store, run.run_id, CONTEXT)
    engine = SemanticMemoryEngine(store)
    receipt = await engine.remember(source.scope, "remove after crash", idempotency_key="memory", source=source)
    guard = SemanticSessionDeletionGuard(store)
    async def fail(session):
        raise OSError("cleanup unavailable")
    monkeypatch.setattr(guard, "commit", fail)
    access = SemanticSessionAccess(runtime.session_store, deletion_guard=guard)
    with pytest.raises(OSError, match="cleanup unavailable"):
        await access.delete_session(run.session_id, CONTEXT)
    reopened = type(store)(store.root)
    recovered = SemanticSessionAccess(runtime.session_store, deletion_guard=SemanticSessionDeletionGuard(reopened))
    import asyncio
    from sagents.v2.memory.plugins.semantic.learning_worker import MemoryLearningWorker
    async def forbidden_model(*args):
        raise AssertionError("cleanup-only worker called a learning model")
    worker = MemoryLearningWorker(reopened, None, forbidden_model, poll_seconds=0.01,
        recover_deletions=recovered.recover_deletions)
    worker.start()
    try:
        async with asyncio.timeout(3):
            while await reopened.get(receipt.memory_ids[0], scope=source.scope) is not None:
                await asyncio.sleep(0.01)
    finally:
        await worker.close()
    assert await reopened.pending_deletions("direct") == []
    assert await reopened.get(receipt.memory_ids[0], scope=source.scope) is None
    await reopened.enqueue(source.scope, source)
    assert await reopened.claim(source.scope, "worker", lease_seconds=60) is None


async def test_deletion_recovery_is_namespaced_and_paginates_past_one_hundred_records(store):
    runtime = runtime_for(store)
    run = await completed_run(runtime, key="template")
    session = await runtime.session_store.get_session(run.session_id)
    guard = SemanticSessionDeletionGuard(store, namespace="history-a")
    for index in range(101):
        await guard.prepare(session.model_copy(update={"session_id":f"removed-{index}"}))
    other = SemanticSessionDeletionGuard(store, namespace="history-b")
    await other.recover(runtime.session_store)
    assert len(await store.pending_deletions("history-a", limit=200)) == 101
    await guard.recover(runtime.session_store)
    assert len(await store.pending_deletions("history-a", limit=200)) == 1
    await guard.recover(runtime.session_store)
    assert await store.pending_deletions("history-a") == []


async def test_rollback_failure_preserves_original_error_and_recovers_other_fences(store, monkeypatch):
    runtime = runtime_for(store)
    root = await completed_run(runtime, key="root")
    child = await completed_run(runtime, key="child", parent_run_id=root.run_id)
    guard = SemanticSessionDeletionGuard(store)
    original = guard.rollback
    failed = False
    async def rollback(session, token):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("rollback unavailable")
        await original(session, token)
    async def delete(session_id, **kwargs):
        raise ConflictError(RuntimeErrorInfo(code="session.delete_rejected",category=ErrorCategory.CONFLICT,message="canonical failed"))
    monkeypatch.setattr(guard, "rollback", rollback)
    monkeypatch.setattr(runtime.session_store, "delete_session", delete)
    access = SemanticSessionAccess(runtime.session_store, deletion_guard=guard)
    with pytest.raises(ConflictError, match="canonical failed") as failed_delete:
        await access.delete_session(root.session_id, CONTEXT)
    assert any("rollback unavailable" in note for note in failed_delete.value.__notes__)
    reopened = type(store)(store.root)
    recovered = SemanticSessionAccess(runtime.session_store, deletion_guard=SemanticSessionDeletionGuard(reopened))
    await recovered.recover_deletions()
    for run in (root, child):
        source = await published_run_source(runtime.session_store, run.run_id, CONTEXT)
        assert (await SemanticMemoryEngine(reopened).remember(source.scope, "still available",
            idempotency_key=run.run_id, source=source)).status == "committed"


async def test_each_failed_deletion_rolls_back_only_its_own_preparation(store):
    first = await store.cancel_session(SOURCE.session_id, session_token=SOURCE.session_token)
    second = await store.cancel_session(SOURCE.session_id, session_token=SOURCE.session_token)
    assert first != second
    await store.resume_session(SOURCE.session_id, session_token=SOURCE.session_token, deletion_token=first)
    await store.enqueue(SCOPE, SOURCE)
    assert await store.claim(SCOPE, "worker", lease_seconds=60) is None
    with pytest.raises(MemoryConflict):
        await SemanticMemoryEngine(store).remember(SCOPE, "still deleting", idempotency_key="blocked", source=SOURCE)
    await store.resume_session(SOURCE.session_id, session_token=SOURCE.session_token, deletion_token=second)
    await store.enqueue(SCOPE, SOURCE)
    assert await store.claim(SCOPE, "worker", lease_seconds=60) is not None


async def test_completed_deletion_barrier_survives_another_attempt_rollback(store):
    first = await store.cancel_session(SOURCE.session_id, session_token=SOURCE.session_token)
    second = await store.cancel_session(SOURCE.session_id, session_token=SOURCE.session_token)
    await store.purge_session(SOURCE.session_id, session_token=SOURCE.session_token)
    await store.resume_session(SOURCE.session_id, session_token=SOURCE.session_token, deletion_token=first)
    await store.resume_session(SOURCE.session_id, session_token=SOURCE.session_token, deletion_token=second)
    late = SOURCE.model_copy(update={"run_id": "late-run"})
    await store.enqueue(SCOPE, late)
    assert await store.claim(SCOPE, "worker", lease_seconds=60) is None
    with pytest.raises(MemoryConflict):
        await SemanticMemoryEngine(store).remember(SCOPE, "deleted source", idempotency_key="late", source=late)


async def test_root_deletion_preparation_fences_private_descendant_sources(store):
    private = SCOPE.model_copy(update={"agent_id": "child", "workspace_id": "private:child"})
    child = SOURCE.model_copy(update={
        "scope": private, "session_id": "child-session", "session_token": "child-one", "run_id": "child-run",
    })
    await store.enqueue(private, child)
    stale = await store.claim(private, "old-worker", lease_seconds=60)
    attempt = await store.cancel_session(SOURCE.session_id, session_token=SOURCE.session_token)
    with pytest.raises(MemoryConflict):
        await store.apply_mutations(private, (), expected_scope_revision=0, idempotency_key="old-worker", claim=stale)
    assert await store.claim(private, "new-worker", lease_seconds=60) is None
    await store.resume_session(SOURCE.session_id, session_token=SOURCE.session_token, deletion_token=attempt)
    current = await store.claim(private, "new-worker", lease_seconds=60)
    assert current is not None and current.token > stale.token


async def test_failed_canonical_deletion_retains_memory_and_restores_writes(store, monkeypatch):
    runtime = runtime_for(store)
    run = await completed_run(runtime, key="original", session_id="failed-deletion")
    source = await published_run_source(runtime.session_store, run.run_id, CONTEXT)
    engine = SemanticMemoryEngine(store)
    receipt = await engine.remember(source.scope, "keep on failure", idempotency_key="remember", source=source)

    async def fail_delete(session_id, **kwargs):
        raise ConflictError(RuntimeErrorInfo(code="session.delete_rejected",category=ErrorCategory.CONFLICT,message="canonical transaction failed"))

    monkeypatch.setattr(runtime.session_store, "delete_session", fail_delete)
    access = SemanticSessionAccess(runtime.session_store, deletion_guard=SemanticSessionDeletionGuard(store))
    with pytest.raises(ConflictError, match="canonical"):
        await access.delete_session(run.session_id, CONTEXT)
    assert (await engine.get(source.scope, receipt.memory_ids[0])).content == "keep on failure"
    assert await runtime.session_store.get_session(run.session_id)
    restored = await engine.remember(source.scope, "new write", idempotency_key="restored", source=source)
    assert restored.status == "committed"


async def test_new_incarnation_cannot_read_old_session_memory_when_post_delete_purge_fails(store, monkeypatch):
    runtime = runtime_for(store)
    old_run = await completed_run(runtime, key="old", session_id="reused-session")
    old_source = await published_run_source(runtime.session_store, old_run.run_id, CONTEXT)
    engine = SemanticMemoryEngine(store)
    old = await engine.remember(old_source.scope, "OLD INCARNATION PRIVATE DATA", idempotency_key="old-memory", source=old_source)
    guard = SemanticSessionDeletionGuard(store)

    async def fail_purge(session):
        raise OSError("post-delete purge failed")

    monkeypatch.setattr(guard, "commit", fail_purge)
    access = SemanticSessionAccess(runtime.session_store, deletion_guard=guard)
    with pytest.raises(OSError, match="purge"):
        await access.delete_session(old_run.session_id, CONTEXT)

    fresh = await runtime.start_run(StartRun(
        agent_id="agent", session_id=old_run.session_id, input=(), resolved_spec_hash="spec", idempotency_key="new",
    ), CONTEXT)
    service = SemanticMemoryService(store, engine=engine, session_store=runtime.session_store, scope_mode="session")
    fresh_scope = await service.scope_for_run(fresh.run_id, CONTEXT)
    assert fresh_scope != old_source.scope
    assert await engine.get(fresh_scope, old.memory_ids[0]) is None
    assert not await engine.recall(MemoryQuery(scope=fresh_scope, text="OLD INCARNATION"))
    assert not (await engine.profile(fresh_scope))["content"]


@pytest.mark.parametrize("background", [False, True])
async def test_child_memory_remains_private_until_snapshot_ancestor_is_published(store, background):
    runtime = runtime_for(store, scope="agent")
    base = await completed_run(runtime, key="base")
    parent = await completed_run(runtime, key="snapshot-parent", session_id=base.session_id, snapshot=True)
    child = await completed_run(runtime, key="child", parent_run_id=parent.run_id, background=background)
    boundary = await memory_publication_boundary(runtime.session_store, child.run_id, CONTEXT)
    assert boundary.pending
    assert await published_run_source(runtime.session_store, child.run_id, CONTEXT) is None
    proposal = await runtime.propose_session_commit(ProposeSessionCommit(
        run_id=parent.run_id, expected_run_revision=parent.revision, idempotency_key="propose",
    ), CONTEXT)
    head = await runtime.session_store.get_session(parent.session_id)
    await runtime.publish_session_commit(PublishSessionCommit(
        proposal_id=proposal.proposal_id, expected_proposal_revision=proposal.revision,
        expected_session_revision=head.revision, merge_strategy="append_after_current", idempotency_key="publish",
    ), CONTEXT)
    source = await published_run_source(runtime.session_store, child.run_id, CONTEXT)
    assert source is not None and source.run_id == child.run_id
    assert source.scope.workspace_id.startswith("private:")
    assert source.root_session_id == parent.session_id


@pytest.mark.parametrize("background", [False, True])
async def test_rejected_snapshot_ancestor_never_grants_child_memory_publication(store, background):
    runtime = runtime_for(store, scope="agent")
    base = await completed_run(runtime, key="base")
    parent = await completed_run(runtime, key="snapshot-parent", session_id=base.session_id, snapshot=True)
    child = await completed_run(runtime, key="child", parent_run_id=parent.run_id, background=background)
    proposal = await runtime.propose_session_commit(ProposeSessionCommit(
        run_id=parent.run_id, expected_run_revision=parent.revision, idempotency_key="propose",
    ), CONTEXT)
    head = await runtime.session_store.get_session(parent.session_id)
    await runtime.reject_session_commit(RejectSessionCommit(
        proposal_id=proposal.proposal_id, expected_proposal_revision=proposal.revision,
        expected_session_revision=head.revision, idempotency_key="reject",
    ), CONTEXT)
    with pytest.raises(PermissionError, match="rejected"):
        await published_run_source(runtime.session_store, child.run_id, CONTEXT)


@pytest.mark.parametrize("lost_lookup", [False, True])
async def test_ambiguous_canonical_commit_keeps_recoverable_cleanup(store, monkeypatch, lost_lookup):
    runtime = runtime_for(store)
    run = await completed_run(runtime, key="ambiguous")
    source = await published_run_source(runtime.session_store, run.run_id, CONTEXT)
    receipt = await SemanticMemoryEngine(store).remember(source.scope, "erase", source=source, idempotency_key="body")
    sessions = runtime.session_store
    original_delete, original_get = sessions.delete_session, sessions.get_session
    committed = False
    async def delete(session_id, **kwargs):
        nonlocal committed
        await original_delete(session_id, **kwargs)
        committed = True
        raise OSError("commit acknowledgement lost")
    async def get(session_id):
        if committed and lost_lookup:
            raise OSError("canonical lookup unavailable")
        return await original_get(session_id)
    monkeypatch.setattr(sessions,"delete_session",delete)
    monkeypatch.setattr(sessions,"get_session",get)
    access = SemanticSessionAccess(sessions, deletion_guard=SemanticSessionDeletionGuard(store))
    with pytest.raises(OSError,match="acknowledgement"):
        await access.delete_session(run.session_id,CONTEXT)
    if lost_lookup:
        assert await store.pending_deletions("direct")
    monkeypatch.setattr(sessions,"get_session",original_get)
    await access.recover_deletions()
    assert await store.get(receipt.memory_ids[0],scope=source.scope) is None
    assert await store.pending_deletions("direct") == []


async def test_atomic_delete_rejects_replaced_incarnation_and_new_descendants(store):
    from sagents.v2.contracts.errors import SageV2Error
    runtime = runtime_for(store)
    root = await completed_run(runtime,key="old",session_id="reused")
    old = await runtime.session_store.get_session(root.session_id)
    await runtime.session_store.delete_session(root.session_id)
    fresh = await completed_run(runtime,key="fresh",session_id="reused")
    with pytest.raises(ConflictError,match="incarnation"):
        await runtime.session_store.delete_session(root.session_id,context=CONTEXT,expected_sessions=(old,))
    before = await runtime.session_store.get_session(fresh.session_id)
    child = await completed_run(runtime,key="new-child",parent_run_id=fresh.run_id)
    with pytest.raises(ConflictError,match="prepared tree"):
        await runtime.session_store.delete_session(fresh.session_id,context=CONTEXT,expected_sessions=(before,))
    assert await runtime.session_store.get_session(child.session_id)
    stranger = CONTEXT.model_copy(update={"actor":CONTEXT.actor.model_copy(update={"principal_id":"stranger"})})
    with pytest.raises(SageV2Error) as denied:
        await runtime.session_store.delete_session(fresh.session_id,context=stranger)
    assert denied.value.info.category == ErrorCategory.AUTHORIZATION


async def test_background_source_uses_origin_generation_and_is_recoverable(store):
    from sagents.v2.memory.plugins.session_sources import SessionMemorySourceFeed
    runtime = runtime_for(store,scope="agent")
    first = await completed_run(runtime,key="old-root")
    first_scope = command_memory_scope(await runtime.session_store.get_start_command(first.run_id))
    await store.forget_workspace(first_scope.tenant_id,first_scope.principal_id,first_scope.workspace_id)
    root = await completed_run(runtime,key="current-root")
    child = await completed_run(runtime,key="background",parent_run_id=root.run_id,background=True)
    source = await published_run_source(runtime.session_store,child.run_id,CONTEXT)
    assert source.authority_generation == 1 and source.root_scope == first_scope
    feed = SessionMemorySourceFeed(runtime.session_store,context=CONTEXT,scopes=(first_scope,),session_ids=(root.session_id,))
    assert child.run_id in {s.run_id for s in (await feed.page(first_scope)).sources}
    await store.enqueue(source.scope,source)
    claim = await store.claim(source.scope,"worker",lease_seconds=60)
    assert claim is not None
    await store.forget_workspace(first_scope.tenant_id,first_scope.principal_id,first_scope.workspace_id)
    with pytest.raises(MemoryConflict):
        await store.apply_mutations(source.scope,(),expected_scope_revision=0,idempotency_key="old",claim=claim)
