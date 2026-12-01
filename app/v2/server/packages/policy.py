"""Server grants for user-owned Agent packages."""

from __future__ import annotations

from sagents.v2.tool.plugins.agent_management import AgentManagementToolPlugin

from app.v2.server.runtime.official import official_tool_catalog
from app.v2.server.catalog.records import enabled_a2a_agents, enabled_mcp_servers
from app.v2.server.catalog.plugins import AGENT_CONFIGURABLE, validate_agent_plugins
from app.v2.server.catalog.packages import is_external_tool

PACKAGE_COMPOSITION_CAPABILITIES = {"flow.node", "tool.provider"}


class ServerPackagePolicy:
    def __init__(self, *, users, catalog, skills, package_authorizer, extensions):
        self.users = users
        self.catalog = catalog
        self.skills = skills
        self.package_authorizer = package_authorizer
        self.extensions = extensions

    async def authorize(self, action, bundle, context, management):
        user_id = context.actor.principal_id
        if (
            context.actor.tenant_id != user_id
            or await self.users.get_by_id(user_id) is None
        ):
            raise PermissionError("package owner is not an authenticated user")
        # Read/control survive a revoked model or extension; execution must not.
        if action in {"read", "read_run", "cancel", "reply"}:
            return
        for child in bundle.dependencies.values():
            await self.authorize(action, child, context, management)
        manifest = bundle.manifest
        if manifest.runtime.deployment_profile != "controlled_host":
            raise PermissionError("Server supports a single controlled host")
        forbidden = sorted(set(manifest.runtime.capabilities) - AGENT_CONFIGURABLE - PACKAGE_COMPOSITION_CAPABILITIES)
        if forbidden:
            raise PermissionError(f"{', '.join(forbidden)} 由 Server 管理，不允许在 Agent Package 中修改")
        if manifest.runtime.required_guarantees:
            raise PermissionError("runtime.required_guarantees 由 Server 管理，不允许修改")
        if manifest.environments:
            raise PermissionError(
                "credentials and environment overrides are host owned"
            )
        if manifest.interfaces:
            raise PermissionError("protocol interfaces are provided by Server")
        validate_agent_plugins({key: value for key, value in manifest.runtime.capabilities.items()
                                if key in AGENT_CONFIGURABLE and key not in PACKAGE_COMPOSITION_CAPABILITIES},
                               registry=getattr(self.catalog, "extensions", None))
        declared = {item.id for item in manifest.plugins}
        if any(
            selection.plugin not in declared
            for capability in manifest.runtime.capabilities
            for selection in manifest.runtime.selections(capability)
            if capability in PACKAGE_COMPOSITION_CAPABILITIES
        ):
            raise PermissionError(
                "Selected plugins must be explicitly declared and authorized"
            )
        if (manifest.policies.budgets.max_steps or 100) > 10000:
            raise PermissionError("max_steps exceeds host ceiling 10000")
        catalog = await self.catalog.get(user_id)
        models = {item.id for item in catalog.models} | {"default"}
        for definition in manifest.agents.values():
            if not set(definition.models.values()) <= models:
                raise PermissionError("Agent model IDs must belong to the caller App catalog")
        known = {item["name"] for item in official_tool_catalog()}
        known.update(
            item.name for item in AgentManagementToolPlugin(management).definitions
        )
        known.update(("load_skill", "search_skills"))
        known.update(
            name for server in enabled_mcp_servers(catalog) for name in server.tools
        )
        known.update(
            name for peer in enabled_a2a_agents(catalog) for name in peer.skills
        )
        visible = await self.skills.list_visible(user_id=user_id, role="user")
        skills = {item.name for item in visible}
        for agent in manifest.agents.values():
            custom_tools = (
                manifest.runtime.selections("tool.provider")
                and self.package_authorizer is not None
            )
            # External definitions are discovered at runtime. Missing/disabled
            # providers remove their tools; the Server adapter grants only names
            # actually supplied by this owner's enabled MCP/A2A connections.
            unknown_tools = {name for name in agent.tools if name not in known and not is_external_tool(name)}
            if (unknown_tools and not custom_tools) or set(
                agent.skills
            ) - skills:
                raise PermissionError("package requests unavailable tools or skills")
            if (agent.budgets.max_steps or 100) > 10000:
                raise PermissionError("max_steps exceeds host ceiling 10000")
        if manifest.plugins or action == "load_source_plugin":
            if self.package_authorizer is None:
                raise PermissionError(
                    "custom plugins require host registration and authorization"
                )
            allowed = {item.descriptor.plugin_id for item in self.extensions}
            for declaration in manifest.plugins:
                if (
                    declaration.id not in allowed
                    and f"extensions/{declaration.id}.py" not in bundle.files
                ):
                    raise PermissionError("plugin is not registered by host")
        if self.package_authorizer is not None:
            await self.package_authorizer(action, bundle, context)
