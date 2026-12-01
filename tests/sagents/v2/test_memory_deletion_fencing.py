"""Deletion guards use real SQLite and retain authoritative state on failure."""
import pytest

from sagents.v2.memory.engine import MemoryConflict
from sagents.v2.memory.plugins.identity import session_memory_namespace
from sagents.v2.memory.plugins.semantic.engine import SemanticMemoryEngine
from tests.sagents.v2.test_managed_memory_sqlite import SCOPE, SOURCE, mutation
from tests.sagents.v2.test_managed_memory_sqlite import store as store


def test_unsupported_delete_contract_is_rejected_before_any_fencing():
    from types import SimpleNamespace
    from sagents.v2.memory.plugins.semantic.session_lifecycle import SemanticSessionAccess
    with pytest.raises(ValueError,match="atomic conditional"):
        SemanticSessionAccess(SimpleNamespace(delete_session=lambda session_id:None),deletion_guard=None)


async def test_session_delete_fences_old_claim_and_late_enqueue_without_losing_staged_data(store):
    await store.enqueue(SCOPE, SOURCE)
    old = await store.claim(SCOPE, "old", lease_seconds=60)
    await store.stage(SCOPE, SOURCE, mutation(), idempotency_key="pending")
    deletion_token = await store.cancel_session(SOURCE.session_id, session_token=SOURCE.session_token)
    assert await store.claim(SCOPE, "new", lease_seconds=60) is None
    await store.enqueue(SCOPE, SOURCE.model_copy(update={"run_id": "late"}))
    with pytest.raises(MemoryConflict):
        await store.apply_mutations(SCOPE, (), expected_scope_revision=0, idempotency_key="old", claim=old)
    with pytest.raises(MemoryConflict):
        await SemanticMemoryEngine(store).remember(SCOPE, "late", idempotency_key="late", source=SOURCE)
    await store.resume_session(SOURCE.session_id, session_token=SOURCE.session_token,deletion_token=deletion_token)
    with pytest.raises(MemoryConflict):
        await store.renew(old, lease_seconds=60)
    assert await store.claim(SCOPE, "new", lease_seconds=60) is not None
    await store.publish_staged(SCOPE, SOURCE)
    assert (await store.get("fact", scope=SCOPE)).content


async def test_deleted_session_token_does_not_block_new_incarnation(store):
    session_scope = SCOPE.model_copy(update={"session_id": session_memory_namespace(SOURCE.session_id,SOURCE.session_token)})
    engine = SemanticMemoryEngine(store)
    first = await engine.remember(session_scope, "old", idempotency_key="old", source=SOURCE)
    await engine.remember(SCOPE, "workspace", idempotency_key="shared", source=SOURCE)
    await store.cancel_session(SOURCE.session_id, session_token=SOURCE.session_token)
    await store.purge_session(SOURCE.session_id, session_token=SOURCE.session_token)
    assert await engine.get(session_scope, first.memory_ids[0]) is None
    assert len(await store.profile_records(SCOPE, limit=10)) == 1
    replacement = SOURCE.model_copy(update={"session_token": "new-session-v2", "run_id": "new"})
    new_scope = SCOPE.model_copy(update={"session_id":session_memory_namespace(replacement.session_id,replacement.session_token)})
    new = await engine.remember(new_scope, "new", idempotency_key="new", source=replacement)
    await store.purge_session(SOURCE.session_id, session_token=SOURCE.session_token)
    assert (await engine.get(new_scope, new.memory_ids[0])).content == "new"
    await store.enqueue(SCOPE, replacement)
    assert (await store.claim(SCOPE, "worker", lease_seconds=60)).source == replacement


async def test_temporary_delete_fence_does_not_destroy_staged_publication(store):
    await store.stage(SCOPE, SOURCE, mutation(), idempotency_key="pending")
    token = await store.cancel_session(SOURCE.session_id, session_token=SOURCE.session_token)
    with pytest.raises(MemoryConflict):
        await store.publish_staged(SCOPE, SOURCE)
    await store.resume_session(SOURCE.session_id, session_token=SOURCE.session_token, deletion_token=token)
    await store.publish_staged(SCOPE, SOURCE)
    assert (await store.get("fact", scope=SCOPE)).content == "用户偏好中文回答"


async def test_concurrent_stage_is_never_cleared_without_publication(store, monkeypatch):
    import asyncio
    await store.stage(SCOPE, SOURCE, mutation(), idempotency_key="one")
    entered, release = asyncio.Event(), asyncio.Event()
    original = store.apply_mutations
    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)
    monkeypatch.setattr(store, "apply_mutations", delayed)
    publishing = asyncio.create_task(store.publish_staged(SCOPE, SOURCE))
    await entered.wait()
    another = mutation("second")
    another = another.model_copy(update={"memory_id":"other", "record":another.record.model_copy(update={"memory_id":"other"})})
    await store.stage(SCOPE, SOURCE, another, idempotency_key="two")
    release.set()
    try:
        await publishing
    except MemoryConflict:
        pass
    await store.publish_staged(SCOPE, SOURCE)
    assert (await store.get("fact", scope=SCOPE)).content
    assert (await store.get("other", scope=SCOPE)).content == "second"


async def test_stale_batch_does_not_clear_a_newer_pending_operation(store):
    await store.stage(SCOPE,SOURCE,mutation(),idempotency_key="old")
    await SemanticMemoryEngine(store).remember(SCOPE,"intervening",source=SOURCE,idempotency_key="live")
    newer = mutation("new version")
    newer = newer.model_copy(update={"memory_id":"newer", "record":newer.record.model_copy(update={"memory_id":"newer"})})
    await store.stage(SCOPE,SOURCE,newer,idempotency_key="new")
    with pytest.raises(MemoryConflict):
        await store.publish_staged(SCOPE,SOURCE)
    await store.publish_staged(SCOPE,SOURCE)
    assert await store.get("fact",scope=SCOPE) is None
    assert (await store.get("newer",scope=SCOPE)).content == "new version"


async def test_workspace_clear_rejects_sources_before_enqueue_and_pending_only_scopes(store):
    private = SCOPE.model_copy(update={"workspace_id": "private:child"})
    child = SOURCE.model_copy(update={"scope": private, "root_scope": SCOPE})
    engine = SemanticMemoryEngine(store)
    await engine.remember(private, "pending", idempotency_key="pending", source=child, pending=True)
    await store.forget_workspace(SCOPE.tenant_id, SCOPE.principal_id, SCOPE.workspace_id)
    assert await store.authority_generation(SCOPE) == 1
    await store.enqueue(private, child)
    assert await store.claim(private, "worker", lease_seconds=60) is None
    with pytest.raises(MemoryConflict):
        await engine.remember(SCOPE, "late", idempotency_key="late", source=SOURCE)
    fresh = SOURCE.model_copy(update={"authority_generation": 1, "run_id": "fresh"})
    await engine.remember(SCOPE, "fresh", idempotency_key="fresh", source=fresh)
    assert len(await store.profile_records(SCOPE, limit=10)) == 1


async def test_workspace_clear_isolated_from_other_user_and_workspace(store):
    other = SCOPE.model_copy(update={"principal_id": "other"})
    another = SCOPE.model_copy(update={"workspace_id": "another"})
    engine = SemanticMemoryEngine(store)
    await engine.remember(other, "other", idempotency_key="other", source=SOURCE)
    await engine.remember(another, "another", idempotency_key="another", source=SOURCE)
    await store.forget_workspace(SCOPE.tenant_id, SCOPE.principal_id, SCOPE.workspace_id)
    assert len(await store.profile_records(other, limit=10)) == 1
    assert len(await store.profile_records(another, limit=10)) == 1


async def test_canonical_delete_failure_rolls_back_fence_and_preserves_pending_body(store):
    from sagents.v2.contracts.errors import SageV2Error
    from sagents.v2.memory.plugins.semantic.session_lifecycle import SemanticSessionDeletionGuard
    from sagents.v2.memory.plugins.semantic.session_lifecycle import SemanticSessionAccess
    from tests.sagents.v2.test_session_access_matrix import OWNER, setup_access
    sessions, _, handle = await setup_access()
    session = await sessions.get_session(handle.session_id)
    source = SOURCE.model_copy(update={"session_id": handle.session_id,"run_id":handle.run_id,
                                       "session_token":session.created_at.isoformat(timespec="microseconds")})
    await store.stage(SCOPE, source, mutation(), idempotency_key="pending")
    access = SemanticSessionAccess(sessions,deletion_guard=SemanticSessionDeletionGuard(store))
    with pytest.raises(SageV2Error):
        await access.delete_session(handle.session_id, OWNER)  # Queued tree cannot be deleted.
    assert await sessions.get_session(handle.session_id)
    await store.publish_staged(SCOPE, source)
    assert (await store.get("fact", scope=SCOPE)).content


async def test_cancelled_delete_request_waits_for_canonical_delete_and_guard_commit(store):
    import asyncio
    from sagents.v2.contracts.run_state import RunState
    from sagents.v2.memory.plugins.semantic.session_lifecycle import SemanticSessionDeletionGuard
    from sagents.v2.memory.plugins.semantic.session_lifecycle import SemanticSessionAccess
    from tests.sagents.v2.test_session_access_matrix import OWNER, setup_access
    sessions, _, handle = await setup_access()
    run = await sessions.get_run(handle.run_id)
    await sessions.commit_run(run_id=run.run_id,expected_revision=run.revision,
        expected_states={RunState.QUEUED},new_state=RunState.CANCELLED,drafts=(),context=OWNER,idempotency_key="cancel")
    session = await sessions.get_session(handle.session_id)
    source = SOURCE.model_copy(update={"session_id":handle.session_id,"session_token":session.created_at.isoformat(timespec="microseconds")})
    scope = SCOPE.model_copy(update={"session_id":session_memory_namespace(handle.session_id,source.session_token)})
    receipt = await SemanticMemoryEngine(store).remember(scope,"session body",source=source,idempotency_key="body")
    entered, release = asyncio.Event(), asyncio.Event()

    class DelayedStore:
        def __getattr__(self, name):
            return getattr(sessions,name)

        async def delete_session(self, session_id, **kwargs):
            entered.set()
            await release.wait()
            await sessions.delete_session(session_id, **kwargs)

    access = SemanticSessionAccess(DelayedStore(),deletion_guard=SemanticSessionDeletionGuard(store))
    request = asyncio.create_task(access.delete_session(handle.session_id,OWNER))
    await asyncio.wait_for(entered.wait(),3)
    request.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(request,3)
    assert await store.get(receipt.memory_ids[0],scope=scope) is None
    await store.enqueue(scope,source)
    assert await store.claim(scope,"worker",lease_seconds=60) is None


@pytest.mark.parametrize("phase", ["before", "after"])
async def test_process_exit_recovers_durable_deletion_without_guessing_live_rollback(store, tmp_path, phase):
    import json
    import subprocess
    import sys
    from sagents.v2.memory.contracts import MemoryScope
    from sagents.v2.memory.plugins.semantic.session_lifecycle import SemanticSessionAccess, SemanticSessionDeletionGuard
    from sagents.v2.runtime.session.plugins.filesystem import FilesystemSessionStore
    script = '''
import asyncio,json,os,sys
from pathlib import Path
from sagents.v2.contracts.commands import StartRun
from sagents.v2.contracts.principals import ActorRef,PrincipalType,RequestContext
from sagents.v2.memory.contracts import MemoryScope
from sagents.v2.memory.engine import MemorySource
from sagents.v2.memory.plugins.identity import session_memory_namespace
from sagents.v2.memory.plugins.managed_sqlite import ManagedSQLiteMemoryProvider
from sagents.v2.memory.plugins.semantic.engine import SemanticMemoryEngine
from sagents.v2.memory.plugins.semantic.session_lifecycle import SemanticSessionDeletionGuard
from sagents.v2.runtime.kernel import HarnessRuntime
from sagents.v2.runtime.session.plugins.filesystem import FilesystemSessionStore
async def main():
    root=Path(sys.argv[1]);store=ManagedSQLiteMemoryProvider(sys.argv[2])
    sessions=FilesystemSessionStore(root/'sessions');runtime=HarnessRuntime(sessions)
    context=RequestContext(actor=ActorRef(principal_id='user',tenant_id='tenant',principal_type=PrincipalType.USER))
    handle=await runtime.start_run(StartRun(agent_id='agent',session_id='crash',input=(),resolved_spec_hash='spec',idempotency_key='crash'),context)
    run=await runtime.get_run(handle.run_id)
    run=await runtime.start_execution(run_id=run.run_id,expected_revision=run.revision,context=context,idempotency_key='start')
    await runtime.complete_run(run_id=run.run_id,expected_revision=run.revision,context=context,idempotency_key='done')
    session=await sessions.get_session(handle.session_id);token=session.created_at.isoformat(timespec='microseconds')
    scope=MemoryScope(tenant_id='tenant',principal_id='user',agent_id='agent',workspace_id='work',session_id=session_memory_namespace('crash',token))
    source=MemorySource(session_id='crash',session_token=token,run_id=handle.run_id,publication_id='published')
    receipt=await SemanticMemoryEngine(store).remember(scope,'durable body',idempotency_key='memory',source=source)
    await SemanticSessionDeletionGuard(store).prepare(session)
    if sys.argv[3]=='after':
        await sessions.delete_session('crash')
    (root/'probe.json').write_text(json.dumps({'scope':scope.model_dump(mode='json'),'memory_id':receipt.memory_ids[0],'context':context.model_dump(mode='json')}))
    os._exit(77)
asyncio.run(main())
'''
    process = subprocess.run([sys.executable, "-c", script, str(tmp_path), str(store.root), phase], capture_output=True, text=True, timeout=20)
    assert process.returncode == 77, process.stderr
    probe = json.loads((tmp_path / "probe.json").read_text())
    from sagents.v2.contracts.principals import RequestContext
    reopened = type(store)(store.root)
    sessions = FilesystemSessionStore(tmp_path / "sessions")
    access = SemanticSessionAccess(sessions, deletion_guard=SemanticSessionDeletionGuard(reopened))
    scope = MemoryScope.model_validate(probe["scope"])
    try:
        await access.recover_deletions()
        if phase == "before":
            assert await reopened.get(probe["memory_id"], scope=scope) is not None
            assert await reopened.pending_deletions("direct")
            await access.delete_session("crash", RequestContext.model_validate(probe["context"]))
        assert await reopened.get(probe["memory_id"], scope=scope) is None
        assert await reopened.pending_deletions("direct") == []
    finally:
        await sessions.close()
