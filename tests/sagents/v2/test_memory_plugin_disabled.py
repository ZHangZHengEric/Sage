import pytest
from sagents.v2.package.presets import BuiltinPackageFactory
from sagents.v2.memory.plugins.semantic.engine import SemanticMemoryEngine
from sagents.v2.memory.plugins.managed_sqlite import ManagedSQLiteMemoryProvider
from sagents.v2.memory.plugins.semantic.learning_worker import MemoryLearningWorker
from sagents.v2.memory.plugins.semantic.service import SemanticMemoryService
from sagents.v2.memory.plugins.semantic.session_lifecycle import SemanticSessionAccess
from tests.sagents.v2.sdk_fixture import build_registered_package
from tests.sagents.v2.model_fixture import TEST_MODELS
from sagents.v2.testing.plugins.scripted_model import ScriptedModelProvider


async def test_app_rejects_engine_without_managed_provider(tmp_path):
    from sagents.v2.composition.defaults import default_runtime
    from sagents.v2.package.manifest.runtime import CapabilitySelection
    from tests.sagents.v2.sdk_fixture import build_registered_app

    runtime = default_runtime(tmp_path)
    runtime = runtime.model_copy(update={"capabilities": {
        **runtime.capabilities,
        "memory.engine": CapabilitySelection(plugin="sage.memory.engine.semantic"),
    }})
    with pytest.raises(ValueError, match="managed-mutations"):
        await build_registered_app(tmp_path, runtime=runtime)


@pytest.mark.parametrize("enabled", [False, True])
async def test_app_session_deletion_uses_selected_memory_guard(tmp_path, enabled):
    from sagents.v2.composition.defaults import default_runtime
    from sagents.v2.package.manifest.runtime import CapabilitySelection
    from sagents.v2.runtime.session.access import AuthorizedSessionAccess
    from tests.sagents.v2.sdk_fixture import build_registered_app
    from tests.sagents.v2.test_memory_source_feed import complete, CONTEXT
    from sagents.v2.memory.engine import MemorySource
    from sagents.v2.memory.identity import command_memory_scope
    from sagents.v2.memory.plugins.identity import session_memory_namespace
    from sagents.v2.memory.plugins.semantic.engine import SemanticMemoryEngine

    runtime = default_runtime(tmp_path)
    selections = dict(runtime.capabilities)
    if enabled:
        selections.update({
            "memory.provider": CapabilitySelection(plugin="sage.memory.managed-sqlite"),
            "memory.engine": CapabilitySelection(plugin="sage.memory.engine.semantic"),
        })
    app = await build_registered_app(tmp_path, runtime=runtime.model_copy(update={
        "capabilities": selections, "start_workers": False,
    }))
    try:
        access = app.service("session.access")
        assert type(access) is (SemanticSessionAccess if enabled else AuthorizedSessionAccess)
        run = await complete(app.service("runtime.kernel"), "app-delete")
        if enabled:
            store = app.service("memory.provider")
            engine = SemanticMemoryEngine(store)
            session = await app.service("session.store").get_session(run.session_id)
            command = await app.service("session.store").get_start_command(run.run_id)
            token = session.created_at.isoformat(timespec="microseconds")
            scope = command_memory_scope(command).model_copy(update={
                "session_id": session_memory_namespace(session.session_id, token),
            })
            source = MemorySource(session_id=session.session_id, run_id=run.run_id,
                publication_id="test", session_token=token)
            receipt = await engine.remember(scope, "delete this evidence", source=source, idempotency_key="app-memory")
            assert await engine.get(scope, receipt.memory_ids[0])
        await access.delete_session(run.session_id, CONTEXT)
        if enabled:
            assert await engine.get(scope, receipt.memory_ids[0]) is None
    finally:
        await app.close()


async def test_sdk_without_new_selections_creates_no_new_memory_resources(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("disabled memory plugin created a resource")
    monkeypatch.setattr(ManagedSQLiteMemoryProvider, "__init__", forbidden)
    monkeypatch.setattr(SemanticMemoryEngine, "__init__", forbidden)
    monkeypatch.setattr(MemoryLearningWorker, "start", forbidden)
    monkeypatch.setattr(SemanticMemoryService, "__init__", forbidden)
    monkeypatch.setattr(SemanticSessionAccess, "__init__", forbidden)
    monkeypatch.setattr("sagents.v2.memory.plugins.semantic.admission.SemanticMemoryAdmission.__init__", forbidden)
    package = BuiltinPackageFactory.create("assistant", package_id="memory.disabled")
    original = package.model_dump_json()
    from sagents.v2.contracts.commands import InputItem, StartRun
    from sagents.v2.contracts.items import TextBlock
    from sagents.v2.model.contracts import ModelEventKind, ModelResponse, ModelStreamEvent
    from sagents.v2.testing.plugins.scripted_model import ScriptedModelStep
    from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
    context = RequestContext(actor=ActorRef(principal_id="user", tenant_id="tenant", principal_type=PrincipalType.USER))
    model = ScriptedModelProvider((ScriptedModelStep(events=(ModelStreamEvent(
        kind=ModelEventKind.COMPLETED,
        response=ModelResponse(response_id="default", text="ok", finish_reason="stop")),)),))
    application = await build_registered_package(tmp_path, package=package, models=TEST_MODELS, model=model)
    try:
        assert package.model_dump_json() == original
        assert "memory.engine" not in application.services
        assert "memory.source-feed" not in application.services
        loaded = application.loaded_agents[0]
        stream = await application.entrypoint().run_stream(StartRun(
            agent_id=loaded.id, resolved_spec_hash=loaded.composition_hash,
            input=(InputItem(role="user", content=(TextBlock(text="hello"),)),),
            idempotency_key="default-run"), context, agent=loaded)
        run = await stream.wait()
        assert run.state.value == "completed"
        assert len(model.requests) == 1
        admitted = await application.service("session.access").get_start_command(run.run_id, context)
        assert "sagents.memory_engine" not in admitted.config.metadata
        assert not {"remember_memory", "revise_memory", "forget_memory", "get_memory"}.intersection(
            tool.name for tool in model.requests[0].tools)
    finally:
        await application.close()


async def test_sdk_selects_managed_engine_only_when_explicit(tmp_path):
    from sagents.v2.contracts.commands import InputItem, StartRun
    from sagents.v2.contracts.items import TextBlock
    from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
    from sagents.v2.model.contracts import ModelEventKind, ModelResponse, ModelStreamEvent
    from sagents.v2.testing.plugins.scripted_model import ScriptedModelStep
    from sagents.v2.package.manifest.runtime import CapabilitySelection
    from sagents.v2.composition.defaults import default_runtime
    runtime = default_runtime(tmp_path / "runtime")
    root = tmp_path / "runtime" / "memory"
    package = BuiltinPackageFactory.create("assistant", package_id="memory.enabled")
    capabilities = {**runtime.capabilities,
        "agent.continuation-policy": CapabilitySelection(plugin="sage.agent.continuation.deterministic"),
        "memory.recall-query": CapabilitySelection(plugin="sage.memory.recall-query.direct"),
        "memory.provider":CapabilitySelection(plugin="sage.memory.managed-sqlite"),
        "memory.engine":CapabilitySelection(plugin="sage.memory.engine.semantic")}
    package = package.model_copy(update={"runtime":runtime.model_copy(update={"capabilities":capabilities})})
    model = ScriptedModelProvider((ScriptedModelStep(events=(ModelStreamEvent(
        kind=ModelEventKind.COMPLETED,
        response=ModelResponse(response_id="selected", text="ok", finish_reason="stop")),)),))
    application = await build_registered_package(tmp_path / "runtime", package=package, models=TEST_MODELS, model=model)
    try:
        loaded = application.loaded_agents[0]
        engine = loaded._application.service("memory.engine")
        assert isinstance(engine, SemanticMemoryEngine)
        assert engine.store.root == root.resolve()
        assert engine.store.path == root / "semantic-memory.sqlite3"
        context = RequestContext(actor=ActorRef(principal_id="user", tenant_id="tenant", principal_type=PrincipalType.USER))
        stream = await application.entrypoint().run_stream(StartRun(
            agent_id=loaded.id, resolved_spec_hash=loaded.composition_hash,
            input=(InputItem(role="user", content=(TextBlock(text="hello"),)),),
            idempotency_key="selected-first-conversation"), context, agent=loaded)
        run = await stream.wait()
        events = await application.service("session.access").read_events(run.run_id, context)
        assert run.state.value == "completed", "\n".join(event.model_dump_json() for event in events if event.type == "run.failed")
        assert engine.store.path.is_file()
        other_package = package.model_copy(update={"metadata": package.metadata.model_copy(update={"id": "memory.other"})})
        other = await application.load_agent(other_package)
        assert other._application.service("memory.engine") is not engine
    finally:
        await application.close()
