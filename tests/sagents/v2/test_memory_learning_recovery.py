import json
import sqlite3

from sagents.v2.contracts.commands import InputItem, StartRun
from sagents.v2.contracts.items import TextBlock
from sagents.v2.memory.plugins.semantic.learning_worker import MemoryLearningWorker
from sagents.v2.memory.sources import MemoryEvidence, MemorySourcePage
from tests.sagents.v2.test_managed_memory_sqlite import SCOPE, SOURCE
from tests.sagents.v2.test_managed_memory_sqlite import store as store


class Feed:
    revoked = False

    async def targets(self):
        return (SCOPE,)

    async def page(self, scope, **kwargs):
        return MemorySourcePage((SOURCE,), None)

    async def read(self, scope, source):
        if self.revoked:
            raise PermissionError("revoked")
        return MemoryEvidence(StartRun(agent_id="agent", session_id="session", resolved_spec_hash="spec", idempotency_key="one",
            input=(InputItem(role="user", content=(TextBlock(text="长期使用中文回答"),)),)), ())

    async def authorize(self, scope, source):
        return (await self.read(scope, source)).command


async def test_committed_source_gap_duplicate_delivery_and_restart(store):
    calls = []
    async def model(*args):
        calls.append(args)
        return json.dumps({"decisions": [{"action": "new", "kind": "preference", "content": "长期使用中文回答", "evidence_ids": ["input:0"]}]})
    worker = MemoryLearningWorker(store, Feed(), model)
    await worker.recover_page(SCOPE)  # Publication occurred but enqueue was lost.
    assert await worker.process_one(SCOPE)
    reopened = type(store)(store.root)
    restarted = MemoryLearningWorker(reopened, Feed(), model)
    await restarted.recover_page(SCOPE)  # Delivery repeated after commit/ack crash.
    assert not await restarted.process_one(SCOPE)
    assert len(calls) == 1
    assert len(await store.profile_records(SCOPE, limit=10)) == 1


async def test_model_failure_does_not_advance_success_and_revocation_cancels(store):
    async def fail(*args):
        raise ValueError("invalid output")
    feed = Feed()
    worker = MemoryLearningWorker(store, feed, fail)
    await worker.recover_page(SCOPE)
    await worker.process_one(SCOPE)
    assert not await store.profile_records(SCOPE, limit=10)
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT state FROM managed_tasks").fetchone() == ("retry_wait",)
        db.execute("UPDATE managed_tasks SET available_at=0")
    feed.revoked = True
    await worker.process_one(SCOPE)
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT state FROM managed_tasks").fetchone() == ("cancelled",)


async def test_canonical_authorization_revocation_cancels_without_model_call(store, monkeypatch):
    from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
    from sagents.v2.memory.plugins.session_sources import SessionMemorySourceFeed
    from sagents.v2.memory.sources import published_run_source
    from tests.sagents.v2.test_memory_authority_review import runtime_for, completed_run, CONTEXT
    runtime = runtime_for(store,scope="agent")
    run = await completed_run(runtime,key="revoked")
    source = await published_run_source(runtime.session_store,run.run_id,CONTEXT)
    feed = SessionMemorySourceFeed(runtime.session_store,context=CONTEXT,scopes=(source.root_scope,),session_ids=(run.session_id,))
    async def forbidden(*args):
        raise AssertionError("revoked source reached the model")
    worker = MemoryLearningWorker(store,feed,forbidden)
    await worker.recover_page(source.root_scope)
    async def revoked(*args):
        raise SageV2Error(RuntimeErrorInfo(code="session.actor_forbidden",category=ErrorCategory.AUTHORIZATION,message="revoked"))
    monkeypatch.setattr(runtime.session_store,"authorize_session_actor",revoked)
    assert await worker.process_one(source.scope)
    assert await store.claim(source.scope,"next",lease_seconds=60) is None
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT state FROM managed_tasks WHERE source_key=?",(source.key,)).fetchone() == ("cancelled",)


async def test_invalid_evidence_and_empty_extraction(store):
    async def invalid(*args):
        return '{"decisions":[{"action":"new","content":"猜测","evidence_ids":["foreign"]}]}'
    worker = MemoryLearningWorker(store, Feed(), invalid)
    await worker.recover_page(SCOPE)
    await worker.process_one(SCOPE)
    assert not await store.profile_records(SCOPE, limit=10)
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE managed_tasks SET available_at=0")
    async def empty(*args):
        return '{"decisions":[]}'
    worker.model_runner = empty
    await worker.process_one(SCOPE)
    assert not await worker.process_one(SCOPE)
    assert await store.scope_version(SCOPE) == (0, 0)
