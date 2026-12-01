"""Official memory storage, engines, tools and recall-query registrations."""

from __future__ import annotations

from sagents.v2.memory.plugins.filesystem_bm25 import FilesystemBm25MemoryProvider
from sagents.v2.memory.plugins.managed_sqlite import ManagedSQLiteMemoryProvider
from sagents.v2.memory.plugins.noop import NoopMemoryProvider
from sagents.v2.memory.plugins.recall_direct import DirectMemoryRecallQueryGenerator
from sagents.v2.memory.plugins.recall_llm import LLMMemoryRecallQueryGenerator
from sagents.v2.memory.plugins.semantic.engine import SemanticMemoryEngine
from sagents.v2.memory.plugins.semantic.profile_context import (
    MemoryProfileContextProvider,
)
from sagents.v2.memory.plugins.semantic.tools import SemanticMemoryToolPlugin
from sagents.v2.memory.plugins.session_sources import SessionMemorySourceFeed
from sagents.v2.memory.plugins.workspace_memory import WorkspaceMemoryToolPlugin
from sagents.v2.model.provider import DEFAULT_AUXILIARY_MODEL_TIMEOUT_SECONDS
from sagents.v2.runtime.extensions.contracts import (
    CapabilityOffer,
    ExtensionDependency,
    ExtensionDescriptor,
    ExtensionRegistration,
    ExtensionScope,
)
from sagents.v2.runtime.extensions.registration import (
    empty_config_schema,
    implementation_identity,
    register_plugin,
)
from sagents.v2.runtime.extensions.registry import ExtensionRegistry
from sagents.v2.tool.provider import ToolProvider


def register_memory_plugins(registry: ExtensionRegistry) -> None:
    registry.register(ExtensionRegistration(
        descriptor=WorkspaceMemoryToolPlugin.descriptor,
        factory=lambda context, dependencies: WorkspaceMemoryToolPlugin(
            dependencies.require("execution.tool-runtime"), **context.config,
        ),
        start=lambda plugin, context, dependencies: {
            "tool.provider:workspace-memory": ToolProvider(plugin.catalog, plugin.executor),
        },
    ))
    registry.register(ExtensionRegistration(descriptor=ExtensionDescriptor(
        plugin_id=ManagedSQLiteMemoryProvider.plugin_id, name=ManagedSQLiteMemoryProvider.name,
        description=ManagedSQLiteMemoryProvider.description, version="2.2.0",
        provides=(CapabilityOffer(capability="memory.provider", api_version="2", features=("memory.managed-mutations", "memory.filtering", "memory.delete")),),
        supported_scopes=frozenset({ExtensionScope.PROCESS}), default_scope=ExtensionScope.PROCESS,
        config_schema={"type": "object", "properties": {"root": {"type": "string", "minLength": 1}}, "additionalProperties": False},
        capabilities={"durable": True, "supports_managed_mutations": True}, built_in=True),
        factory=lambda context, deps: ManagedSQLiteMemoryProvider(context.config["root"])))
    register_plugin(registry, SemanticMemoryEngine, "memory.engine",
        lambda context, deps: SemanticMemoryEngine(deps.require_unique("memory.provider"), **context.config),
        scopes={ExtensionScope.PROCESS}, dependencies=(ExtensionDependency(capability="memory.provider"),),
        config_schema={"type": "object", "properties": {
            "profile_max_chars": {"type": "integer", "minimum": 1, "maximum": 16000},
            "max_content_chars": {"type": "integer", "minimum": 1, "maximum": 64000},
        }, "additionalProperties": False})
    register_plugin(registry, SessionMemorySourceFeed, "memory.source-feed", _session_feed,
        scopes={ExtensionScope.PROCESS}, dependencies=(ExtensionDependency(capability="session.store"),),
        config_schema={"type": "object", "properties": {
            "context": {"type": "object"}, "scopes": {"type": "array", "minItems": 1, "maxItems": 100},
            "session_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 200},
            "max_events": {"type": "integer", "minimum": 1, "maximum": 10000},
        }, "required": ["context", "scopes", "session_ids"], "additionalProperties": False})
    register_plugin(registry, MemoryProfileContextProvider, "context.segment-provider",
        lambda context, deps: MemoryProfileContextProvider(deps.require_unique("execution.environment"), **context.config),
        scopes={ExtensionScope.RUN}, provider_name="memory-profile", dependencies=(ExtensionDependency(capability="execution.environment"),),
        config_schema={"type": "object", "properties": {"max_chars": {"type": "integer", "minimum": 1, "maximum": 16000}}, "additionalProperties": False})
    registry.register(ExtensionRegistration(
        descriptor=ExtensionDescriptor(
            **implementation_identity(SemanticMemoryToolPlugin), version="2.2.0",
            provides=(CapabilityOffer(capability="tool.provider", api_version="2", name="official",
                features=("tool.cancel", "tool.release-run")),),
            supported_scopes=frozenset({ExtensionScope.RUN}), default_scope=ExtensionScope.RUN,
            dependencies=(ExtensionDependency(capability="execution.environment"),
                          ExtensionDependency(capability="execution.tool-runtime")),
            config_schema=empty_config_schema(), built_in=True),
        factory=lambda context, deps: SemanticMemoryToolPlugin(
            deps.require_unique("execution.environment"), deps.require_unique("execution.tool-runtime"))))

    registry.register(
        ExtensionRegistration(
            descriptor=ExtensionDescriptor(
                **implementation_identity(DirectMemoryRecallQueryGenerator),
                version="2.0.0",
                provides=(
                    CapabilityOffer(capability="memory.recall-query", api_version="2"),
                ),
                supported_scopes=frozenset(
                    {ExtensionScope.PROCESS, ExtensionScope.AGENT, ExtensionScope.RUN}
                ),
                config_schema=empty_config_schema(),
                capabilities={"uses_model": False},
                built_in=True,
            ),
            factory=lambda context, dependencies: DirectMemoryRecallQueryGenerator(),
        )
    )

    registry.register(
        ExtensionRegistration(
            descriptor=ExtensionDescriptor(
                **implementation_identity(LLMMemoryRecallQueryGenerator),
                dependencies=(ExtensionDependency(capability="model.provider"),),
                version="2.0.0",
                provides=(
                    CapabilityOffer(capability="memory.recall-query", api_version="2"),
                ),
                supported_scopes=frozenset({ExtensionScope.AGENT, ExtensionScope.RUN}),
                config_schema={
                    "type": "object",
                    "properties": {
                        "language": {"type": "string"},
                        "timeout_seconds": {
                            "type": "number",
                            "exclusiveMinimum": 0,
                            "default": DEFAULT_AUXILIARY_MODEL_TIMEOUT_SECONDS,
                        },
                    },
                    "additionalProperties": False,
                },
                capabilities={"uses_model": True},
                built_in=True,
            ),
            factory=lambda context, dependencies: LLMMemoryRecallQueryGenerator(
                dependencies.require_unique("model.provider"),
                language=str(context.config.get("language") or "en"),
                timeout_seconds=float(
                    context.config.get(
                        "timeout_seconds", DEFAULT_AUXILIARY_MODEL_TIMEOUT_SECONDS
                    )
                ),
            ),
        )
    )

    registry.register(
        ExtensionRegistration(
            descriptor=ExtensionDescriptor(
                **implementation_identity(NoopMemoryProvider),
                version="2.0.0",
                provides=(
                    CapabilityOffer(capability="memory.provider", api_version="2"),
                ),
                supported_scopes=frozenset(
                    {
                        ExtensionScope.PROCESS,
                        ExtensionScope.TENANT,
                        ExtensionScope.AGENT,
                    }
                ),
                config_schema=empty_config_schema(),
                capabilities={"durable": False, "supports_filtering": False, "supports_delete": False},
                built_in=True,
            ),
            factory=lambda context, dependencies: NoopMemoryProvider(),
        )
    )

    registry.register(
        ExtensionRegistration(
            descriptor=ExtensionDescriptor(
                **implementation_identity(FilesystemBm25MemoryProvider),
                version="2.1.0",
                provides=(
                    CapabilityOffer(capability="memory.provider", api_version="2"),
                ),
                supported_scopes=frozenset(
                    {
                        ExtensionScope.PROCESS,
                        ExtensionScope.TENANT,
                        ExtensionScope.AGENT,
                    }
                ),
                config_schema={
                    "type": "object",
                    "properties": {"root": {"type": "string", "minLength": 1}},
                    "required": ["root"],
                    "additionalProperties": False,
                },
                capabilities={
                    "durable": True,
                    "supports_filtering": True,
                    "supports_delete": True,
                    "retrieval": "bm25",
                    "storage": "sqlite-fts5",
                    "incremental_index": True,
                },
                built_in=True,
            ),
            factory=lambda context, dependencies: FilesystemBm25MemoryProvider(
                context.config["root"]
            ),
        )
    )


def _session_feed(context, deps):
    from sagents.v2.contracts.principals import RequestContext
    from sagents.v2.memory.contracts import MemoryScope
    config = context.config
    return SessionMemorySourceFeed(deps.require_unique("session.store"),
        context=RequestContext.model_validate(config["context"]),
        scopes=tuple(MemoryScope.model_validate(s) for s in config["scopes"]),
        session_ids=tuple(config["session_ids"]), max_events=config.get("max_events", 2000))
