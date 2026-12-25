"""Product tool metadata and registered sandbox services for file management."""

from __future__ import annotations

from sagents.v2.runtime.execution.sandbox import (
    NetworkPolicy, NetworkMode, SandboxGrantIssuer,
)
from sagents.v2.tool.plugins.official import (
    official_tool_categories,
    official_tool_definitions,
)
from sagents.v2.tool.contracts import ToolDefinition
from sagents.v2.tool.decorators import decorated_tool_definition
from sagents.v2.tool.plugins.skill.operations import SkillSearchTool

DEFAULT_OFFICIAL_TOOLS = (
    "file_read",
    "file_write",
    "file_update",
    "apply_patch",
    "list_dir",
    "glob",
    "grep",
    "execute_shell_command",
    "await_shell",
    "kill_shell",
    "todo_write",
    "todo_read",
)


async def install_sandbox(execution, application, settings=None) -> None:
    """Create the process provider through the application's plugin lifecycle."""

    if execution.sandbox_grant_issuer is not None:
        return
    execution.sandbox_provider = application.service("server.file-sandbox")
    execution.sandbox_grant_issuer = application.service("server.file-grants")


def file_sandbox_registrations(settings):
    from app.v2.server.runtime.sdk_plugins import service_registration
    from sagents.v2.runtime.extensions import ExtensionDependency, ExtensionRegistration
    from sagents.v2.runtime.execution.sandbox import LocalWorkspaceSandboxProvider
    issuer = SandboxGrantIssuer()
    grants = service_registration("server.file-grants", issuer)
    template = service_registration("server.file-sandbox", None, ownership="owned")
    async def create(context, deps):
        if settings.sandbox_plugin == "sage.sandbox.cube-volume":
            from sagents.v2.runtime.execution.sandbox.plugins.cube import CubeVolumeSandboxProvider
            return CubeVolumeSandboxProvider(deps.require("server.file-grants").verification_key,
                api_url=settings.cube_api_url, template_id=settings.cube_template_id,
                proxy_node_ip=settings.cube_proxy_node_ip, api_key=settings.cube_api_key,
                volume_driver=settings.cube_volume_driver)
        provider = LocalWorkspaceSandboxProvider(
            deps.require("server.file-grants").verification_key,
            linux_execution_uid=settings.linux_execution_uid,
            linux_execution_gid=settings.linux_execution_gid,
        )
        await provider.validate_runtime(forbidden_roots=(settings.data_root,))
        return provider
    return grants, ExtensionRegistration(
        descriptor=template.descriptor.model_copy(update={
            "dependencies": (ExtensionDependency(capability="server.file-grants"),),
        }), factory=create,
    )


def default_agent_tools() -> list[str]:
    """Initial Package configuration; execution never expands an empty list."""
    return list(DEFAULT_OFFICIAL_TOOLS)


def default_direct_tools(names) -> list[str]:
    return list(dict.fromkeys(name for name in names if name != "tool_expand_tools"))


def official_tool_catalog() -> list[dict[str, object]]:
    defaults = set(DEFAULT_OFFICIAL_TOOLS)
    categories = official_tool_categories()
    tools = [
        tool_catalog_item(item, category=categories.get(item.name, ""), default=item.name in defaults)
        for item in official_tool_definitions()
    ]
    search = decorated_tool_definition(SkillSearchTool.execute)
    if search is not None:
        tools.append(tool_catalog_item(search, category="system"))
    return tools


def tool_catalog_item(
    definition: ToolDefinition, *, category: str = "", source: str = "official", default: bool = False
) -> dict[str, object]:
    """Project discovery metadata; browsing a definition never invokes its tool."""
    return {
        "name": definition.name,
        "description": definition.description,
        "input_schema": definition.input_schema,
        "side_effect_level": definition.side_effect_level.value,
        "requires_approval": definition.requires_approval,
        "approval_key": definition.approval_key,
        "category": category,
        "source": source,
        "default": default,
        "defer_loading": getattr(definition, "defer_loading", False),
    }


def agent_network_policy(sandbox, settings, *, live=None):
    levels = ("none", "public_only", "unrestricted")
    grants = [sandbox.network, settings.sandbox_network_mode]
    if live is not None:
        grants.append(live.network)
    runtime = getattr(settings, "plugin_overrides", {}).get("execution.binding", {}).get("config", {})
    ceiling = runtime.get("policy", {}).get("network")
    if ceiling is not None:
        grants.append(ceiling.get("mode", "none"))
    mode = NetworkMode(min(grants, key=levels.index))
    if mode == NetworkMode.PUBLIC_ONLY and ceiling and ceiling.get("mode") == "public_only":
        return NetworkPolicy.model_validate(ceiling)
    return NetworkPolicy(mode=mode, deny_private_networks=mode != NetworkMode.UNRESTRICTED)
