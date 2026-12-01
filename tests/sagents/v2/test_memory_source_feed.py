import pytest
from sagents.v2.memory.plugins.semantic.admission import SemanticMemoryAdmission
from sagents.v2.agent import AgentLoopEngine
from sagents.v2.context import DefaultContextAssembler
from sagents.v2.contracts.commands import InputItem, StartRun
from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.contracts.items import TextBlock
from sagents.v2.contracts.session_commit import ProposeSessionCommit, PublishSessionCommit
from sagents.v2.memory.identity import command_memory_scope
from sagents.v2.memory.plugins.session_sources import SessionMemorySourceFeed
from sagents.v2.memory.sources import published_run_source
from sagents.v2.sagent import SAgent
from sagents.v2.testing.plugins.scripted_model import ScriptedModelProvider, ScriptedModelStep
from sagents.v2.model.contracts import ModelEventKind, ModelResponse, ModelStreamEvent
from sagents.v2.tool.plugins.ephemeral import InMemoryToolCatalog, InMemoryToolExecutor
from tests.sagents.v2.test_semantic_memory_tools import CONTEXT


async def complete(runtime, key, *, session_id=None, snapshot=False, context=CONTEXT):
    model = ScriptedModelProvider((ScriptedModelStep(events=(ModelStreamEvent(kind=ModelEventKind.COMPLETED,
        response=ModelResponse(response_id=key, text="done", finish_reason="stop")),)),))
    loop = AgentLoopEngine(runtime=runtime, model=model, tool_catalog=InMemoryToolCatalog(()),
                          tool_executor=InMemoryToolExecutor({}, {}), context_assembler=DefaultContextAssembler())
    agent = SAgent._from_composition(runtime=runtime, driver_factory=lambda run_id:loop,
        memory_scope={"engine":"sage.memory.engine.semantic","auto_write":True,"scope":"agent"})
    stream = await agent.run_stream(StartRun(session_id=session_id, agent_id="agent", input=(InputItem(role="user",content=(TextBlock(text="长期中文偏好"),)),),
        resolved_spec_hash="spec", idempotency_key=key, session_concurrency_mode="snapshot_isolated" if snapshot else "serial"), context)
    async for event in stream.events:
        pass
    return await stream.wait()


async def test_authorized_sweeps_include_late_published_snapshot_and_reject_deleted_source():
    from sagents.v2.runtime.kernel import HarnessRuntime
    from sagents.v2.runtime.session import EphemeralSessionStore
    runtime = HarnessRuntime(EphemeralSessionStore(), run_admission=SemanticMemoryAdmission({"plugin":"sage.memory.engine.semantic", "manifest_hash":"test", "entrypoint":"agent",
        "agents":{"agent":{"auto_write":True,"recall":False,"scope":"agent"}}}))
    first = await complete(runtime, "first")
    snapshot = await complete(runtime, "snapshot", session_id=first.session_id, snapshot=True)
    scope = command_memory_scope(await runtime.session_store.get_start_command(first.run_id))
    feed = SessionMemorySourceFeed(runtime.session_store, context=CONTEXT, scopes=(scope,), session_ids=(first.session_id,))
    before = await feed.page(scope)
    assert {s.run_id for s in before.sources} == {first.run_id}
    assert await published_run_source(runtime.session_store, snapshot.run_id, CONTEXT) is None
    proposal = await runtime.propose_session_commit(ProposeSessionCommit(run_id=snapshot.run_id, expected_run_revision=snapshot.revision, idempotency_key="propose"), CONTEXT)
    head = await runtime.session_store.get_session(first.session_id)
    await runtime.publish_session_commit(PublishSessionCommit(proposal_id=proposal.proposal_id, expected_proposal_revision=proposal.revision,
        expected_session_revision=head.revision, merge_strategy="append_after_current", idempotency_key="publish"), CONTEXT)
    after = await feed.page(scope)
    assert {s.run_id for s in after.sources} == {first.run_id, snapshot.run_id}
    with pytest.raises(PermissionError):
        await feed.page(scope.model_copy(update={"principal_id":"foreign"}))
    assert (await feed.read(scope, after.sources[-1])).events


async def test_deleted_selected_session_does_not_stop_other_sources():
    from sagents.v2.runtime.kernel import HarnessRuntime
    from sagents.v2.runtime.session import EphemeralSessionStore
    runtime = HarnessRuntime(EphemeralSessionStore(), run_admission=SemanticMemoryAdmission({"plugin":"sage.memory.engine.semantic", "manifest_hash":"test", "entrypoint":"agent",
        "agents":{"agent":{"auto_write":True,"recall":False,"scope":"agent"}}}))
    deleted = await complete(runtime, "deleted")
    live = await complete(runtime, "live")
    scope = command_memory_scope(await runtime.session_store.get_start_command(live.run_id))
    feed = SessionMemorySourceFeed(runtime.session_store, context=CONTEXT, scopes=(scope,),
        session_ids=(deleted.session_id, live.session_id))
    await runtime.session_store.delete_session(deleted.session_id)
    page = await feed.page(scope)
    assert {source.run_id for source in page.sources} == {live.run_id}
    stranger = CONTEXT.model_copy(update={"actor":CONTEXT.actor.model_copy(update={"principal_id":"stranger"})})
    unauthorized = SessionMemorySourceFeed(runtime.session_store, context=stranger, scopes=(scope,), session_ids=(live.session_id,))
    with pytest.raises(SageV2Error) as denied:
        await unauthorized.page(scope)
    assert denied.value.info.category.value == "authorization"
    await runtime.session_store.delete_session(live.session_id)
    assert (await feed.page(scope)).sources == ()
