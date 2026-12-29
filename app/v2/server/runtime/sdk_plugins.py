"""Server capability plugins; the SDK owns all Agent execution and recovery."""
from __future__ import annotations
from typing import Literal

from sagents.v2.package.manifest.models import ModelRoute
from sagents.v2.package.manifest.runtime import CapabilityBinding, CapabilitySelection
from sagents.v2.runtime.extensions import (
    CapabilityOffer, ExtensionDependency, ExtensionDescriptor,
    ExtensionRegistration, ExtensionScope,
)


def service_registration(capability, value, *, ownership: Literal["owned", "borrowed"] = "borrowed", dependencies=(), config_schema=None):
    return ExtensionRegistration(
        descriptor=ExtensionDescriptor(
            plugin_id="com.sage.server." + capability.replace(".", "-"),
            name="Server " + capability, version="2.0.0",
            provides=(CapabilityOffer(capability=capability, api_version="2"),),
            supported_scopes=frozenset({ExtensionScope.PROCESS}),
            dependencies=tuple(ExtensionDependency(capability=name) for name in dependencies),
            config_schema=config_schema or {"type": "object", "additionalProperties": False},
        ), factory=lambda context, deps: value, ownership=ownership,
    )


def service_selection(capability, *, config=None):
    return CapabilitySelection(plugin="com.sage.server." + capability.replace(".", "-"), scope=ExtensionScope.PROCESS, config=config or {})


SCHEDULER_CONFIG_SCHEMA = {"type": "object", "properties": {
    name: {"type": "integer", "minimum": 1} for name in (
        "max_concurrent_runs", "max_concurrent_runs_per_tenant", "max_pending_items")}, "additionalProperties": False}



def run_registration(capability, factory, *, dependencies=()):
    return ExtensionRegistration(
        descriptor=ExtensionDescriptor(
            plugin_id="com.sage.server.run." + capability.replace(".", "-"),
            name="Server " + capability, version="2.0.0",
            provides=(CapabilityOffer(
                capability=capability, api_version="2",
                features=("skill.search", "skill.latest", "skill.restore-version") if capability == "skill.provider" else (),
            ),),
            dependencies=(ExtensionDependency(capability="execution.environment"), *dependencies),
            supported_scopes=frozenset({ExtensionScope.RUN}), default_scope=ExtensionScope.RUN,
            config_schema={"type": "object", "properties": {
                "owner": {"type": "string"}, "composition": {"type": "object"},
                "mcp_fingerprints": {"type": "object"}, "a2a_fingerprints": {"type": "object"},
            }, "additionalProperties": False},
        ), factory=factory, ownership="borrowed",
    )


async def run_inputs(host, context, deps):
    from app.v2.server.conversations.composition import load_composition
    run = deps.require("execution.environment")
    user = run.context.actor.principal_id
    if user != run.context.actor.tenant_id or context.config.get("owner", user) != user:
        raise PermissionError("Server Run resources belong to another owner")
    command = run.command
    store = deps.require("session.store")
    while command.parent_run_id or command.background_of_run_id:
        command = await store.get_start_command(command.parent_run_id or command.background_of_run_id)
    frozen = load_composition(command, user_id=user)
    if frozen is None:
        raw = context.config.get("composition")
        if raw is None:
            raise ValueError("Run has no accepted Server composition")
        command = command.model_copy(update={"agent_id": raw["agent"]["id"], "config": command.config.model_copy(update={
            "metadata": {**command.config.metadata, "server_v2.composition": raw},
            "enabled_skills": tuple(item["name"] for item in raw["skills"]),
        })})
        frozen = load_composition(command, user_id=user)
    assert frozen is not None
    return run, command, frozen, user


def server_registrations(host):
    from app.v2.server.memory.sources import server_memory_source_registration
    dependency = (ExtensionDependency(capability="session.store"),)

    async def model(context, deps):
        from app.v2.server.packages.builder import CatalogPackageModel
        run, command, frozen, user = await run_inputs(host, context, deps)
        routes = {key: ModelRoute.model_validate(value) for key, value in context.agent_configuration["model_routes"].items()}
        async def authorize():
            if host.im is None or not await host.im.authorize_run(command):
                raise PermissionError("IM authorization was revoked")
        return CatalogPackageModel(host.catalog_store, host.execution, user, routes,
            authorize=authorize if "server_v2.im" in command.config.metadata else None)

    async def skills(context, deps):
        from app.v2.server.skills.runtime import CatalogSkillProvider, package_files_for_agent
        from sagents.v2.skill.search import SkillSearchIndex
        run, _, frozen, user = await run_inputs(host, context, deps)

        async def latest_record(record):
            return await host.skill_catalog.get(record.skill_id, user_id=user, role="user")
        async def version_record(version):
            versions = await host.skills.get_versions([version])
            return next(iter(versions), None)

        index = host.skill_search_indexes.get(user)
        if index is None:
            index = host.skill_search_indexes[user] = SkillSearchIndex()
        bundle = frozen.package or frozen.agent.package_bundle
        agent_id = context.agent_id
        files = bundle.files if frozen.member_skills is None else package_files_for_agent(bundle, agent_id)
        command = run.command
        while files is None and (command.parent_run_id or command.background_of_run_id):
            command = await deps.require("session.store").get_start_command(command.parent_run_id or command.background_of_run_id)
            agent_id = command.agent_id
            files = package_files_for_agent(bundle, agent_id)
        records = frozen.skills
        scoped_names = frozenset()
        if frozen.member_skills is not None and agent_id != frozen.agent.id:
            from sagents.v2.agent.management.loading import bundle_agent_definitions

            records = frozen.member_skills.get(agent_id, ())
            definitions = bundle_agent_definitions(bundle)
            member = definitions.get(agent_id)
            if member is not None and member is not definitions[frozen.agent.id]:
                other_names = {
                    name for definition in definitions.values()
                    if definition is not member for name in definition.skills
                }
                scoped_names = frozenset(member.skills) & other_names
        return CatalogSkillProvider(
            records, host.paths.data_root, latest_record=latest_record,
            version_record=version_record, package_files=files, search_index=index,
            workspace_namespace=agent_id, scoped_names=scoped_names,
        )


    async def tools(context, deps):
        import hashlib
        from app.v2.server.conversations.composition import selected_a2a_agents, selected_mcp_servers
        from app.v2.server.runtime.integrations.external_tools import ScopedExternalTools
        from sagents.v2.tool import CompositeToolCatalog, CompositeToolExecutor
        from sagents.v2.tool.plugins.ephemeral import InMemoryToolCatalog, InMemoryToolExecutor
        run, command, frozen, user = await run_inputs(host, context, deps)
        catalog = await host.catalog_store.editor_catalog(user)
        servers = selected_mcp_servers(catalog, frozen.mcp_servers)
        peers = selected_a2a_agents(catalog, frozen.a2a_agents)
        for key, records in (("mcp_fingerprints", servers), ("a2a_fingerprints", peers)):
            actual = {record.name: hashlib.sha256(record.model_dump_json().encode()).hexdigest() for record in records}
            if actual != context.config.get(key, {}):
                raise ValueError(f"Run {key} configuration is incompatible with its accepted snapshot")
        providers = [value for value in (
            host.mcp_plugins.get(user, servers),
            host.a2a_plugins.get(user, peers, call_depth=frozen.call_depth),
        ) if value is not None]
        definition = context.agent_configuration["definition"]
        names = tuple(definition.get("tools", ()))
        async def command_reader(run_id):
            if run_id != run.run_id:
                raise PermissionError("external tools cannot read a different Run")
            return run.command
        scoped = tuple(ScopedExternalTools(value, {run.command.agent_id: type("Grant", (), {"tools": names})()},
                                          command_reader=command_reader) for value in providers)
        providers = list(scoped)
        from app.v2.server.im.contracts import NOTIFY_KEY
        if NOTIFY_KEY in command.config.metadata and not (run.command.parent_run_id or run.command.background_of_run_id or run.command.background_delivery_of) and run.command.invocation_mode != "plan":
            from app.v2.server.im.tools import IMNotificationTools
            from sagents.v2.tool import DecoratedToolProvider
            providers.append(DecoratedToolProvider(IMNotificationTools(host.im.notifications, command, run.run_id)))
        class Tools:
            catalog = CompositeToolCatalog(tuple(providers)) if providers else InMemoryToolCatalog(())
            executor = CompositeToolExecutor(tuple(providers)) if providers else InMemoryToolExecutor({}, {})
        return Tools()

    async def policy(context, deps):
        from app.v2.server.packages.tool_policy import server_tool_policy
        from app.v2.server.runtime.policy import (
            EXECUTION_METADATA_KEY, ExecutionPolicy, frozen_execution,
            intersect_policies, live_execution_policy,
        )
        run, command, frozen, user = await run_inputs(host, context, deps)
        if "server_v2.execution" not in command.config.metadata:
            return server_tool_policy(host.agent_management)
        key_id, admitted = frozen_execution(command, catalog_agent_id=frozen.agent.id)
        async def current():
            return await live_execution_policy(command, users=host.users, keys=host.credentials.keys,
                catalog=host.catalog_store, settings=host.settings, user_id=user, catalog_agent_id=frozen.agent.id,
                package_authorizer=host.agent_management.authorize_package, context=run.context,
                ingress_authorizer=host.im.authorize_run if host.im is not None else None)
        member_grants = command.config.metadata[EXECUTION_METADATA_KEY].get("agents", {})

        async def member_policy(run_id):
            if run_id != run.run_id:
                raise PermissionError("tool policy cannot read a different Run")
            selected = run.command
            store = deps.require("session.store")
            # Dynamically spawned Fibre experts inherit their parent's ceiling.
            while selected.agent_id not in member_grants and (selected.parent_run_id or selected.background_of_run_id):
                selected = await store.get_start_command(selected.parent_run_id or selected.background_of_run_id)
            grant = member_grants.get(selected.agent_id)
            if grant is None:
                return None
            member = await host.catalog_store.get_execution_policy(user, grant["agent_id"])
            return intersect_policies(ExecutionPolicy.model_validate(grant["policy"]), member) if member is not None else None

        return server_tool_policy(host.agent_management, execution_policy=admitted,
                                  current_policy=current, run_policy=member_policy if member_grants else None,
                                  notification_enabled="server_v2.im_notify" in command.config.metadata and not (run.command.parent_run_id or run.command.background_of_run_id or run.command.background_delivery_of),
                                  machine_invocation=key_id is not None or "server_v2.im" in command.config.metadata)

    async def self_configuration(context, deps):
        import json
        from app.v2.server.self_configuration.repository import DatabaseSelfConfigurationStore
        from sagents.v2.agent.self_configuration import SelfConfigurationService
        from sagents.v2.tool.plugins.sandbox_mcp import SandboxMcpSessionFactory
        from app.v2.server.runtime.policy import frozen_execution, live_execution_policy
        from app.v2.server.storage.workspaces import workspace_user
        run, command, frozen, user = await run_inputs(host, context, deps)
        if host.settings.sandbox_plugin == "sage.sandbox.cube-volume":
            # This service edits host-local capability files; remote workspace
            # self-configuration needs its own storage adapter.
            return None
        key_id, admitted = frozen_execution(command, catalog_agent_id=frozen.agent.id)
        if (run.command.parent_run_id or run.command.background_of_run_id or command.invocation_mode == "plan" or key_id is not None
                or "server_v2.im" in command.config.metadata or admitted.shell == "deny"):
            return None
        async def authorize(request, request_context):
            if (request_context.actor.principal_id != user or request_context.actor.tenant_id != user
                    or request_context.actor.delegated_by):
                raise PermissionError("Only the authenticated owner can configure this Agent")
            current = await live_execution_policy(command, users=host.users, keys=host.credentials.keys,
                catalog=host.catalog_store, settings=host.settings, user_id=user, catalog_agent_id=frozen.agent.id,
                package_authorizer=host.agent_management.authorize_package, context=request_context)
            if current is None or current.shell == "deny":
                raise PermissionError("The live execution grant does not permit capability changes")
        return SelfConfigurationService(
            store=DatabaseSelfConfigurationStore(host.database),
            owner=json.dumps(["server", user, frozen.agent.id]),
            workspace_root=host.paths.workspace_dir(workspace_user(command, user), frozen.agent.id),
            workspace_alias=run.workspace_root, authorize=authorize,
            mcp_session_factory=SandboxMcpSessionFactory(run.sandbox, run.grant_issuer),
        )

    management = service_registration("agent.management", None)
    management = ExtensionRegistration(descriptor=management.descriptor,
        factory=lambda context, deps: host.agent_management, ownership="borrowed")
    from app.v2.server.runtime.workspace_binding import ServerExecutionBindingConfig, ServerWorkspaceBindingProvider
    binding = ExtensionRegistration(
        descriptor=ExtensionDescriptor(plugin_id="com.sage.server.execution-binding", name="Server workspace binding", version="2.0.0",
            provides=(CapabilityOffer(capability="execution.binding", api_version="2"),),
            supported_scopes=frozenset({ExtensionScope.PROCESS}),
            config_schema=ServerExecutionBindingConfig.model_json_schema(),
            dependencies=(ExtensionDependency(capability="session.store"),)),
        factory=lambda context, deps: ServerWorkspaceBindingProvider(host, context.config, deps.require("session.store")),
        config_model=ServerExecutionBindingConfig,
    )
    from app.v2.server.runtime.cube_binding import ServerCubeBindingConfig, ServerCubeBindingProvider
    cube_binding = ExtensionRegistration(
        descriptor=binding.descriptor.model_copy(update={
            "plugin_id": "com.sage.server.execution-binding.cube-volume",
            "name": "Server Cube workspace binding",
            "config_schema": ServerCubeBindingConfig.model_json_schema(),
        }),
        factory=lambda context, deps: ServerCubeBindingProvider(host, context.config, deps.require("session.store")),
        config_model=ServerCubeBindingConfig,
    )
    return (
        server_memory_source_registration(host),
        management, binding, cube_binding,
        run_registration("model.provider", model, dependencies=dependency),
        run_registration("skill.provider", skills, dependencies=dependency),
        run_registration("tool.provider", tools, dependencies=dependency),
        run_registration("agent.tool-policy", policy, dependencies=dependency),
        run_registration("agent.self-configuration", self_configuration, dependencies=dependency),
    )


def run_selections(*, owner, composition=None, mcp=(), a2a=()):
    import hashlib
    from app.v2.server.config.plugins import SERVER_DEFAULTS
    config = {"owner": owner,
              "mcp_fingerprints": {record.name: hashlib.sha256(record.model_dump_json().encode()).hexdigest() for record in mcp},
              "a2a_fingerprints": {record.name: hashlib.sha256(record.model_dump_json().encode()).hexdigest() for record in a2a}}
    if composition is not None:
        config["composition"] = composition
    choices: dict[str, CapabilityBinding] = {name: CapabilitySelection(plugin="com.sage.server.run." + name.replace(".", "-"), scope=ExtensionScope.RUN, config=config)
               for name in ("model.provider", "skill.provider", "agent.tool-policy", "agent.self-configuration")}
    choices["agent.management"] = service_selection("agent.management")
    choices["tool.provider"] = (CapabilitySelection(plugin=SERVER_DEFAULTS["tool.provider"]),
        CapabilitySelection(plugin="com.sage.server.run.tool-provider", scope=ExtensionScope.RUN, config=config, grant_tools=True))
    return choices


# Product defaults expressed as standard execution.binding policy parameters.
# An explicit process field in plugin_overrides replaces its product default.
SERVER_PROCESS_DEFAULTS = {
    "enabled": True, "allow_shell": True,
    "allowed_executables": ["bash", "sh", "python", "python3", "rg", "git", "node", "sage-frontend-test"],
    "allowed_env_names": ["PATH", "PYTHONPATH", "NODE_PATH", "PLAYWRIGHT_BROWSERS_PATH",
        "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD", "FONTCONFIG_FILE", "npm_config_offline", "npm_config_update_notifier"],
    "max_wall_time_seconds": 300, "max_output_bytes": 4 * 1024**2,
}


def execution_selection(host, *, owner, agent_id, command, sandbox, settings=None):
    from app.v2.server.runtime.official import agent_network_policy
    from sagents.v2.runtime.execution.configuration import LocalExecutionPolicy
    from sagents.v2.runtime.execution.sandbox import FileOperation
    settings = settings or host.settings
    network = agent_network_policy(sandbox, settings)
    # A native process can access files without using the file tool grants.
    process_override = {"enabled": False} if sandbox.restricted else {}
    if settings.sandbox_plugin == "sage.sandbox.cube-volume":
        if network.mode.value == "public_only":
            from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
            raise SageV2Error(RuntimeErrorInfo(
                code="sandbox.network_isolation_unavailable", category=ErrorCategory.VALIDATION,
                message="Cube Volume cannot enforce public_only", safe_to_resume=False,
            ))
        from sagents.v2.runtime.execution.plugins.cube_binding import CubeExecutionPolicy
        policy = CubeExecutionPolicy.model_validate({
            "network": network.model_dump(mode="json"),
            "process": {**SERVER_PROCESS_DEFAULTS, **process_override},
        })
        if command is not None and command.invocation_mode == "plan":
            policy = policy.narrow({"filesystem": {"allowed_operations": ["read", "list"]},
                                    "process": {"read_only": True}})
        return CapabilitySelection(plugin="com.sage.server.execution-binding.cube-volume", config={
            "owner": owner, "agent_id": agent_id, "policy": policy.model_dump(mode="json")})
    raw = dict(settings.plugin_overrides.get("execution.binding", {}).get("config", {}))
    configured_policy = raw.pop("policy", {})
    policy = LocalExecutionPolicy.model_validate({
        **configured_policy,
        "process": {**SERVER_PROCESS_DEFAULTS, **configured_policy.get("process", {}), **process_override},
        "network": network.model_dump(mode="json"),
    })
    if command is not None and command.invocation_mode == "plan":
        policy = policy.narrow({"filesystem": {"allowed_operations": [FileOperation.READ, FileOperation.LIST]},
                                "process": {"read_only": True}})
    return CapabilitySelection(plugin="com.sage.server.execution-binding", config={
        "owner": owner, "agent_id": agent_id,
        "workspace": str(host.paths.workspace_dir(owner, agent_id)),
        "private_workspace_root": str(host.paths.workspace_dir(owner, agent_id).parent / ".sage-private-workspaces"),
        "policy": policy.model_dump(mode="json"),
        "linux_execution_uid": settings.linux_execution_uid,
        "linux_execution_gid": settings.linux_execution_gid,
        **raw,
        # Product contract: Linux tenants always see /workspace. Desktop uses
        # the same SDK binding without this explicit mount alias.
        "workspace_alias": "/workspace",
    })


def select_run_capabilities(base, package_runtime, product):
    """Preserve authorized package implementations while adding product tools."""
    from sagents.v2.package.manifest.runtime import merge_capability_selections
    choices = merge_capability_selections(base, package_runtime.capabilities)
    for capability, selection in product.items():
        if capability in {"model.provider", "skill.provider"} and package_runtime.selections(capability):
            continue
        if capability == "tool.provider":
            inherited = base.get(capability, selection[0])
            builtin = inherited[0] if isinstance(inherited, tuple) else inherited
            if choices.get("memory.engine"):
                builtin = builtin.model_copy(update={"plugin": "sage.memory.tools.semantic"})
            declared = package_runtime.selections(capability)
            if declared:
                merged = choices[capability]
                declared = merged if isinstance(merged, tuple) else (merged,)
                if choices.get("memory.engine"):
                    declared = tuple(
                        item.model_copy(update={"plugin": builtin.plugin, "name": builtin.name})
                        if item.plugin in {"sage.tool.official", "sage.tool.workspace-memory"} else item
                        for item in declared
                    )
                external = selection[-1]
                choices[capability] = (*declared, external) if all(item.plugin != external.plugin for item in declared) else declared
            else:
                choices[capability] = (builtin, *selection[1:])
            continue
        choices[capability] = selection
    return choices
