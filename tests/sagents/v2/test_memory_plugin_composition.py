import pytest
from sagents.v2.memory.plugins.semantic.admission import SemanticMemoryAdmission
from sagents.v2.package.manifest.agents import AgentDefinition
from sagents.v2.package.manifest.runtime import RuntimeConfig
from sagents.v2.memory.composition import validate_memory_composition
from sagents.v2.memory.plugins.semantic.engine import SemanticMemoryEngine
from sagents.v2.memory.plugins.noop import NoopMemoryProvider
from sagents.v2.runtime.extensions.official import builtin_extension_registry


def test_default_registration_is_inert_and_legacy_contract_stays_valid():
    registry = builtin_extension_registry()
    runtime = RuntimeConfig()
    original = runtime.model_dump_json()
    assert validate_memory_composition(runtime, {"main":AgentDefinition(name="main", instructions={"inline":"test"})}) is None
    assert runtime.model_dump_json() == original
    from sagents.v2.runtime.extensions.capability_contracts import missing_provider_members
    assert not missing_provider_members("memory.provider", NoopMemoryProvider())
    assert registry.get("sage.memory.engine.semantic")
    assert not runtime.selections("memory.engine")


def test_engine_rejects_legacy_store_and_duplicate_content_owners():
    with pytest.raises(ValueError, match="managed-mutations"):
        SemanticMemoryEngine(NoopMemoryProvider())
    choices = {"memory.engine":{"plugin":"sage.memory.engine.semantic"},
        "context.segment-provider":[{"plugin":"sage.context.memory-profile","name":"first"},
                                    {"plugin":"sage.context.memory-profile","name":"second"}]}
    with pytest.raises(ValueError, match="duplicate memory context"):
        validate_memory_composition(RuntimeConfig(capabilities=choices), {"main":AgentDefinition(name="main", instructions={"inline":"test"})})
    with pytest.raises(ValueError, match="source-feed"):
        validate_memory_composition(RuntimeConfig(capabilities={"memory.engine":{"plugin":"sage.memory.engine.semantic"}}),
            {"main":AgentDefinition(name="main",instructions={"inline":"test"}, tools=("search_memory",),memory={"auto_write":True})})


async def test_admission_rejects_legacy_memory_documents_in_new_mode():
    from sagents.v2.contracts.commands import StartRun
    from sagents.v2.runtime.kernel import HarnessRuntime
    from sagents.v2.runtime.session import EphemeralSessionStore
    from tests.sagents.v2.test_semantic_memory_tools import CONTEXT
    runtime = HarnessRuntime(EphemeralSessionStore(), run_admission=SemanticMemoryAdmission({"plugin":"sage.memory.engine.semantic","manifest_hash":"test","entrypoint":"agent",
        "agents":{"agent":{"auto_write":False,"recall":False,"scope":"agent"}}}))
    with pytest.raises(ValueError,match="USER/MEMORY"):
        await runtime.start_run(StartRun(agent_id="agent",input=(),resolved_spec_hash="spec",idempotency_key="one",
            config={"metadata":{"identity_documents":{"USER":"旧记忆"}}}),CONTEXT)


def test_structured_search_requires_one_semantic_tool_bundle():
    agents = {"main": AgentDefinition(name="main", instructions={"inline":"test"},
        tools=("search_memory",), memory={"recall":True,"auto_write":False})}
    choices = {"memory.engine":{"plugin":"sage.memory.engine.semantic"},
        "tool.provider":{"plugin":"sage.tool.official"}}
    with pytest.raises(ValueError, match="search requires the semantic tool bundle"):
        validate_memory_composition(RuntimeConfig(capabilities=choices), agents)
    choices["tool.provider"] = [{"plugin":"sage.tool.official"}, {"plugin":"sage.memory.tools.semantic"}]
    with pytest.raises(ValueError, match="instead of sage.tool.official"):
        validate_memory_composition(RuntimeConfig(capabilities=choices), agents)


def test_semantic_bundle_keeps_standard_offer_and_lifecycle_features():
    from sagents.v2.package.manifest.runtime import CapabilitySelection
    registry = builtin_extension_registry()
    registry.validate_selection("tool.provider", CapabilitySelection(plugin="sage.memory.tools.semantic", name="official"))
    offer, = registry.get("sage.memory.tools.semantic").descriptor.provides
    assert {"tool.cancel", "tool.release-run"} <= set(offer.features)


async def test_disabled_claw_omits_identity_before_memory_admission():
    from sagents.v2.contracts.commands import StartRun
    from sagents.v2.package.manifest.agents import AgentSandboxConfig
    from sagents.v2.runtime.kernel import HarnessRuntime
    from sagents.v2.runtime.session import EphemeralSessionStore
    from tests.sagents.v2.test_semantic_memory_tools import CONTEXT

    runtime = HarnessRuntime(
        EphemeralSessionStore(),
        workspace_policies=lambda _: (AgentSandboxConfig(claw_mode=False),),
        run_admission=SemanticMemoryAdmission({
            "plugin": "sage.memory.engine.semantic", "manifest_hash": "test", "entrypoint": "agent",
            "agents": {"agent": {"auto_write": True, "recall": True, "scope": "agent"}},
        }),
    )
    command = StartRun(
        agent_id="agent", input=(), resolved_spec_hash="spec", idempotency_key="visitor",
        config={"metadata": {
            "identity_documents": {"USER": "legacy memory", "SOUL": "old persona"},
            "system_context": "shared persona",
        }},
    )
    handle = await runtime.start_run(command, CONTEXT)
    saved = await runtime.session_store.get_start_command(handle.run_id)
    assert "identity_documents" not in saved.config.metadata
    assert saved.config.metadata["system_context"] == "shared persona"
    assert "identity_documents" in command.config.metadata
