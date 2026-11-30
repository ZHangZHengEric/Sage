from __future__ import annotations

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from app.v2.desktop.backend.service import DesktopV2Service

import asyncio
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, ValidationError


from app.v2.desktop.backend.catalog import (
    DesktopAgentRecord,
    DesktopMcpRecord,
    DesktopModelProviderRecord,
    default_agent_config,
)
from app.v2.desktop.backend.runtime_config import _agent_memory_behavior
from app.v2.desktop.backend.shell_policy import (
    normalize_shell_command,
    shell_policy_summary,
)
from sagents.v2.tool.localization import localize_tool_definition
from app.v2.desktop.backend.package import (
    DESKTOP_COMPONENTS as _DESKTOP_COMPONENTS,
    desktop_component_config_schema,
    stable_component_id as _stable_component_id,
)
from sagents.v2.tool.plugins.official import (
    official_tool_categories,
    official_tool_definitions,
)
from sagents.v2.contracts.common import new_id, utc_now

from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.package.manifest.agents import DEFAULT_VISIBLE_SKILLS_LIMIT, validate_default_visible_skills
from sagents.v2.package.manifest.models import (
    ModelLimits,
    ModelRequestDefaults,
    ModelRoute,
)
from sagents.v2.model import (
    model_protocol_descriptor,
    model_protocol_implementation,
)
from sagents.v2.model.protocols import create_registered_model_provider
from sagents.v2.skill import (
    SkillLoadTool,
)
from sagents.v2.tool.plugins.skill.operations import SkillSearchTool
from sagents.v2.tool import decorated_tool_definition
from sagents.v2.tool import (
    McpServerConfig,
    McpToolPlugin,
    ToolDefinition,
)
from app.v2.desktop.backend.model_probe import probe_model_provider_capabilities
from app.v2.desktop.backend.schemas import (
    AgentCreate,
    AgentSettingsPatch,
    ComponentSelectionRequest,
    DesktopRunRequest as DesktopRunRequest,
    MCPConnectionRequest,
    ModelProviderCreate,
    ModelProviderPatch,
)
from app.v2.desktop.backend.run_context import (
    AgentRosterContextProvider as AgentRosterContextProvider,
)
from app.v2.desktop.backend.runtime_config import (
    _CONTINUATION_COMPONENT_CHOICES,
    _REASONING_DISABLE_EXTRAS,
    _SKILL_NAME,
    _continuation_component_config,
    _resolved_sandbox_config,
    _tool_selection_component_config,
)
from app.v2.desktop.backend.usage_analytics import (
    _usage_percentile as _usage_percentile,
)

_REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
_OUTPUT_TOKEN_FALLBACKS = (
    65_536,
    32_768,
    16_384,
    8_192,
    4_096,
    2_048,
    1_024,
    512,
    256,
    128,
)
def _mcp_source(tool_name: str) -> str:
    del tool_name
    return "MCP Server"


_TOOL_CATEGORY_SOURCES = {
    "code_quality": "代码质量",
    "code_search": "代码检索",
    "files": "文件",
    "image": "图像",
    "interaction": "交互",
    "memory": "记忆",
    "multi_agent": "多智能体",
    "planning": "任务规划",
    "shell": "终端",
    "system": "系统",
    "web": "网页",
}


def _tool_category_source(category: str | None) -> str:
    if not category:
        return "基础工具"
    return _TOOL_CATEGORY_SOURCES.get(category, f"分类: {category}")


def _normalized_assignment_names(values: list[str] | None, *, label: str) -> list[str]:
    """Return deterministic Tool/Skill assignments without blank identities."""

    normalized = [str(value).strip() for value in values or ()]
    if any(not value for value in normalized):
        raise ValueError(f"{label} names cannot be empty")
    return sorted(set(normalized))


_AGENT_PRESET_INSTRUCTIONS = {
    "simple": (
        "Help the user with questions and individual tasks. Clarify important unknowns, verify the outcome, and explain it concisely.",
        "处理用户的问题和独立任务。澄清关键的不确定事项，核实结果，并简要说明结论。",
    ),
    "fibre": (
        "Handle the user's request and delegate independent parts when helpful. Review the returned evidence before presenting a single answer.",
        "负责处理用户请求，按需把独立的子任务交给其他智能体。检查返回的证据，再向用户交付统一的结论。",
    ),
    "fibre_background": (
        "Stay available for conversation and decisions. Give workers clear goals, constraints, and deliverables. Follow up with the user when a result is ready or a decision is needed.",
        "负责与用户沟通和确认决策。给执行智能体明确的目标、约束和交付要求，在有结果或需要决策时回到原会话跟进。",
    ),
    "team": (
        "Coordinate the configured team. Assign each part to a suitable member, resolve conflicting findings, and present the verified result to the user.",
        "协调配置好的团队。按成员的能力分配工作，核对不一致的发现，并向用户交付经过验证的结果。",
    ),
}


class DesktopCatalogServiceMixin:
    """Agent, Skill, Tool, model, MCP, and component administration."""

    async def list_agents(self, user_id: str) -> list[dict[str, Any]]:
        self = cast("DesktopV2Service", self)
        await self._initialize_user(user_id)
        values = await self.catalog.list_agents(user_id)
        statuses = await asyncio.to_thread(self.rsi_store.active_run_statuses, user_id)
        return [
            {
                "id": value.agent_id,
                "name": value.name,
                "is_default": value.is_default,
                "tool_count": len(value.config.get("availableTools") or []),
                "skill_count": len(value.config.get("availableSkills") or []),
                **({"rsi_status": statuses[value.agent_id]} if value.agent_id in statuses else {}),
            }
            for value in values
        ]

    async def create_agent(self, request: AgentCreate, user_id: str) -> dict[str, Any]:
        """Create a usable Agent with no inherited configuration or runtime state."""
        self = cast("DesktopV2Service", self)

        await self._initialize_user(user_id)
        name = request.name.strip()
        if not name:
            raise ValueError("agent name cannot be empty")
        providers = await self.catalog.list_model_providers(user_id)
        provider = next((value for value in providers if value.is_default), None)
        provider = provider or (providers[0] if providers else None)
        config = default_agent_config(
            model_provider_id=provider.id if provider is not None else "model_main"
        )
        config["name"] = name
        async with self._agent_update_lock:
            if request.source_agent_id is not None:
                source = await self._agent(request.source_agent_id, user_id)
                config = {**source.config, "name": name}
            elif request.preset is not None:
                preset = request.preset
                settings = await self.get_settings()
                english, chinese = _AGENT_PRESET_INSTRUCTIONS[preset]
                config.update(
                    agentMode="fibre" if preset == "fibre_background" else preset,
                    backgroundDelegation=preset == "fibre_background",
                    systemPrefix=chinese if settings.language == "zh" else english,
                )
                if preset in {"fibre", "fibre_background"}:
                    config["subAgentSelectionMode"] = "manual"
                if preset == "team":
                    members = await self.catalog.list_agents(user_id)
                    preferred = next(
                        (member for member in members if member.agent_id == settings.default_agent_id),
                        None,
                    )
                    default_member = preferred or next(
                        (member for member in members if member.is_default),
                        members[0] if members else None,
                    )
                    config.update(
                        subAgentSelectionMode="manual",
                        availableSubAgentIds=[default_member.agent_id] if default_member is not None else [],
                    )
            created = DesktopAgentRecord(
                agent_id=new_id("agent"),
                user_id=user_id,
                name=name,
                config=config,
            )
            if request.settings is not None:
                created = await self._apply_agent_settings(created, request.settings, user_id)
            await self._record_agent_version(created)
            await self.catalog.save_agent(created)
        return await self.get_agent_settings(created.agent_id, user_id)

    async def list_skills(self, agent_id: str, user_id: str) -> list[dict[str, Any]]:
        self = cast("DesktopV2Service", self)
        agent = await self._agent(agent_id, user_id)
        allowed = set(agent.config.get("availableSkills") or [])
        if not allowed:
            return []
        values = self._skill_provider().descriptors()
        return [
            self._skill_summary(name, values[name])
            for name in sorted(allowed)
            if name in values and _SKILL_NAME.fullmatch(name)
        ]

    async def list_skill_catalog(self, user_id: str) -> list[dict[str, Any]]:
        self = cast("DesktopV2Service", self)
        del user_id
        values = self._skill_provider().descriptors()
        return [
            self._skill_summary(name, values[name])
            for name in sorted(values)
            if _SKILL_NAME.fullmatch(name)
        ]

    async def get_skill_content(self, skill_name: str, user_id: str) -> str:
        self = cast("DesktopV2Service", self)
        del user_id
        if not _SKILL_NAME.fullmatch(skill_name):
            raise ValueError("invalid skill name")
        try:
            root = self._skill_provider()._skill_root(skill_name)
        except SageV2Error as exc:
            raise ValueError(f"Skill not found: {skill_name}") from exc

        skill_file = (root / "SKILL.md").resolve()
        if root not in skill_file.parents or not skill_file.is_file():
            raise ValueError("Skill folder does not contain SKILL.md")
        try:
            return await asyncio.to_thread(skill_file.read_text, encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("SKILL.md must be UTF-8 encoded") from exc

    async def import_skill_folder(
        self,
        folder_path: str,
        user_id: str,
    ) -> dict[str, Any]:
        self = cast("DesktopV2Service", self)
        normalized = Path(folder_path).expanduser().resolve()
        if not normalized.is_dir():
            raise ValueError("Skill folder does not exist")
        if not (normalized / "SKILL.md").is_file():
            raise ValueError("Skill folder must contain SKILL.md")
        skill_name = self._skill_name(normalized / "SKILL.md")
        if not skill_name:
            raise ValueError("SKILL.md must define a valid name")
        target = (self.skill_root / skill_name).resolve()
        if target.parent != self.skill_root.resolve():
            raise ValueError("invalid Skill name")
        if target.exists():
            raise ValueError(f"Skill already exists: {skill_name}")
        await asyncio.to_thread(shutil.copytree, normalized, target)
        return {"success_count": 1, "imported_names": [skill_name]}

    async def delete_skill(self, skill_name: str, user_id: str) -> dict[str, Any]:
        self = cast("DesktopV2Service", self)
        target = self._imported_skill_root(skill_name)
        if target is None:
            raise ValueError(f"Imported Skill not found: {skill_name}")

        async with self._agent_update_lock:
            affected = [agent for agent in await self.catalog.list_agents(user_id)
                        if skill_name in (agent.config.get("availableSkills") or [])]
            for agent in affected:
                await self._record_agent_version(agent)
            await asyncio.to_thread(shutil.rmtree, target)
            for agent in affected:
                config = {**agent.config, "availableSkills": [name for name in agent.config.get("availableSkills") or [] if name != skill_name]}
                if "defaultVisibleSkills" in config:
                    config["defaultVisibleSkills"] = [
                        name for name in config["defaultVisibleSkills"] if name != skill_name
                    ]
                updated = agent.model_copy(update={"config": config, "updated_at": utc_now()})
                await self._record_agent_version(updated)
                await self.catalog.save_agent(updated)
        return {"deleted_name": skill_name}

    async def list_tools(
        self, user_id: str, language: str | None = None
    ) -> list[dict[str, Any]]:
        self = cast("DesktopV2Service", self)
        categories = {
            **official_tool_categories(),
            "load_skill": "system",
            "search_skills": "system",
            "register_desktop_plugin": "system",
            "list_desktop_plugins": "system",
            "download_desktop_plugin": "system",
        }
        definitions = []
        for value in self._native_tool_definitions():
            localized = localize_tool_definition(value, language)
            definitions.append(
                {
                    **localized.model_dump(mode="json"),
                    "type": "basic",
                    "category": categories.get(value.name),
                    "source": _tool_category_source(categories.get(value.name)),
                }
            )
        await self._initialize_user(user_id)
        try:
            discovered = await (await self._mcp_plugin(user_id)).list_tools(
                run_id="desktop-tool-catalog"
            )
        except SageV2Error:
            discovered = ()
        definitions.extend(
            {
                **value.model_dump(mode="json"),
                "type": "mcp",
                "source": _mcp_source(value.name),
            }
            for value in discovered
        )
        return definitions

    def _native_tool_definitions(self) -> tuple[ToolDefinition, ...]:
        from .desktop_plugins import DesktopPluginTools

        definitions = official_tool_definitions()
        plugin_tools = (
            decorated_tool_definition(method) for method in (
                DesktopPluginTools.register_desktop_plugin,
                DesktopPluginTools.list_desktop_plugins,
                DesktopPluginTools.download_desktop_plugin,
            )
        )
        definitions = (*definitions, *(tool for tool in plugin_tools if tool is not None))
        skill_tools = (
            decorated_tool_definition(owner.execute) for owner in (SkillLoadTool, SkillSearchTool)
        )
        return (*definitions, *(tool for tool in skill_tools if tool is not None))

    async def _mcp_plugin(self, user_id: str) -> McpToolPlugin:
        self = cast("DesktopV2Service", self)
        await self._initialize_user(user_id)
        values = await self.catalog.list_mcp(user_id)
        servers = tuple(
            self._mcp_config(value, required=False)
            for value in values
            if not value.disabled
        )
        fingerprint = McpToolPlugin.servers_fingerprint(servers)
        cache = getattr(self, "_mcp_plugin_cache", None)
        if cache is None:
            self._mcp_plugin_cache = {}
            cache = self._mcp_plugin_cache
        key = (user_id, fingerprint)
        cached = cache.get(key)
        if cached is not None:
            return cached
        plugin = McpToolPlugin(servers)
        for existing in list(cache):
            if existing[0] == user_id:
                cache.pop(existing, None)
        cache[key] = plugin
        return plugin

    def _invalidate_mcp_plugins(self, user_id: str) -> None:
        cache = getattr(self, "_mcp_plugin_cache", None)
        if not cache:
            return
        for existing in list(cache):
            if existing[0] == user_id:
                cache.pop(existing, None)

    def _mcp_config(
        self, value: DesktopMcpRecord, *, required: bool = True
    ) -> McpServerConfig:
        self = cast("DesktopV2Service", self)
        streamable_url = value.streamable_http_url
        api_key = value.api_key
        if value.kind == "anytool":
            port = self.sidecar_port or 8080
            streamable_url = f"http://127.0.0.1:{port}/api/mcp/anytool/{value.name}"
            # The built-in AnyTool endpoint is served by the authenticated
            # Desktop sidecar. Its short-lived launch capability belongs to the
            # running process and must never be read from or persisted to the
            # user-editable MCP catalog.
            api_key = self.sidecar_auth_token
        return McpServerConfig.model_validate(dict(
            name=value.name,
            protocol=value.protocol,
            url=(
                streamable_url if value.protocol == "streamable_http" else value.sse_url
            ),
            api_key=api_key,
            command=value.command,
            args=value.args,
            env=value.env,
            timeout_seconds=value.timeout_seconds,
            call_timeout_seconds=value.call_timeout_seconds,
            required=required,
        ))

    async def list_model_providers(self, user_id: str) -> list[dict[str, Any]]:
        self = cast("DesktopV2Service", self)
        await self._initialize_user(user_id)
        values = await self.catalog.list_model_providers(user_id)
        return [
            {
                "id": value.id,
                "name": value.name,
                "protocol": value.protocol,
                "model": value.model,
                "base_url": value.base_url,
                "api_key_configured": bool(value.api_key),
                "supports_multimodal": value.supports_multimodal,
                "supports_structured_output": bool(value.supports_structured_output),
                "supports_tool_calling": bool(value.supports_tool_calling),
                "is_default": value.is_default,
                "max_tokens": value.max_tokens,
                "temperature": value.temperature,
                "top_p": value.top_p,
                "max_model_len": value.max_model_len,
                "compatibility_profile": (
                    value.compatibility_profile.model_dump(mode="json")
                    if value.compatibility_profile is not None
                    else None
                ),
            }
            for value in values
        ]

    async def reveal_model_provider_api_key(
        self, provider_id: str, user_id: str
    ) -> dict[str, str]:
        self = cast("DesktopV2Service", self)
        provider = await self.catalog.get_model_provider(provider_id, user_id)
        if provider is None:
            raise ValueError("model provider is not configured for this Desktop user")
        if not provider.api_key:
            raise ValueError("model provider has no API key")
        return {"api_key": provider.api_key}

    async def delete_model_provider(
        self, provider_id: str, user_id: str
    ) -> list[dict[str, Any]]:
        self = cast("DesktopV2Service", self)
        provider = await self.catalog.get_model_provider(provider_id, user_id)
        if provider is None:
            raise ValueError("Provider not found")
        if provider.is_default:
            values = await self.catalog.list_model_providers(provider.user_id)
            replacement = next(
                (value for value in values if value.id != provider_id), None
            )
            if replacement is None:
                raise ValueError("Cannot delete the only model provider")
            replacement.is_default = True
            await self.catalog.save_model_provider(
                replacement.model_copy(update={"is_default": True})
            )
        await self.catalog.delete_model_provider(provider_id, user_id)
        return await self.list_model_providers(user_id)

    async def create_model_provider(
        self, request: ModelProviderCreate, user_id: str
    ) -> dict[str, Any]:
        self = cast("DesktopV2Service", self)
        await self._initialize_user(user_id)
        keys = [value.strip() for value in request.api_keys if value.strip()]
        if len(keys) > 1:
            raise ValueError("Desktop model providers accept one API key")
        existing = await self.catalog.list_model_providers(user_id)
        make_default = request.is_default or not existing
        if make_default:
            for value in existing:
                if value.is_default:
                    await self.catalog.save_model_provider(
                        value.model_copy(update={"is_default": False})
                    )
        candidate = DesktopModelProviderRecord(
            id=new_id("model"),
            user_id=user_id,
            name=request.name.strip(),
            protocol=request.protocol,
            model=request.model.strip(),
            base_url=request.base_url.strip(),
            api_key=keys[0] if keys else "",
            supports_multimodal=request.supports_multimodal,
            supports_structured_output=request.supports_structured_output,
            supports_tool_calling=request.supports_tool_calling,
            is_default=make_default,
            max_tokens=request.max_tokens,
            temperature=request.temperature,
            top_p=request.top_p,
            max_model_len=request.max_model_len,
            compatibility_profile=request.compatibility_profile,
        )
        self._validate_model_route(candidate)
        self._validate_model_compatibility_profile(candidate)
        await self.catalog.save_model_provider(candidate)
        values = await self.list_model_providers(user_id)
        return next(value for value in values if value["id"] == candidate.id)

    async def verify_model_provider_capabilities(
        self,
        request: ModelProviderCreate | ModelProviderPatch,
        user_id: str,
        *,
        provider_id: str | None = None,
    ) -> dict[str, Any]:
        """Probe a draft route without persisting it to the Desktop catalog."""
        self = cast("DesktopV2Service", self)

        if provider_id is None:
            if not isinstance(request, ModelProviderCreate):
                raise ValueError("New model capability checks require a complete route")
            keys = [value.strip() for value in request.api_keys if value.strip()]
            if len(keys) > 1:
                raise ValueError("Desktop model providers accept one API key")
            candidate = DesktopModelProviderRecord(
                id=new_id("model_probe"),
                user_id=user_id,
                name=request.name.strip(),
                protocol=request.protocol,
                model=request.model.strip(),
                base_url=request.base_url.strip(),
                api_key=keys[0] if keys else "",
                supports_multimodal=request.supports_multimodal,
                supports_structured_output=request.supports_structured_output,
                supports_tool_calling=request.supports_tool_calling,
                is_default=False,
                max_tokens=request.max_tokens,
                temperature=request.temperature,
                top_p=request.top_p,
                max_model_len=request.max_model_len,
            )
        else:
            provider = await self.catalog.get_model_provider(provider_id, user_id)
            if provider is None:
                raise ValueError("Provider not found")
            if not isinstance(request, ModelProviderPatch):
                raise ValueError("Existing model capability checks require a patch")
            updates = request.model_dump(exclude_unset=True, exclude={"api_keys"})
            if "compatibility_profile" in request.model_fields_set:
                updates["compatibility_profile"] = request.compatibility_profile
            if request.api_keys is not None:
                keys = [value.strip() for value in request.api_keys if value.strip()]
                if len(keys) > 1:
                    raise ValueError("Desktop model providers accept one API key")
                updates["api_key"] = keys[0] if keys else ""
            candidate = provider.model_copy(update=updates)

        self._validate_model_route(candidate)
        if not candidate.api_key:
            raise ValueError("An API key is required for capability validation")
        return await self._probe_model_provider_capabilities(candidate)

    async def patch_model_provider(
        self, provider_id: str, patch: ModelProviderPatch, user_id: str
    ) -> dict[str, Any]:
        self = cast("DesktopV2Service", self)
        provider = await self.catalog.get_model_provider(provider_id, user_id)
        if provider is None:
            raise ValueError("Provider not found")
        updates = patch.model_dump(exclude_unset=True, exclude={"api_keys"})
        if "compatibility_profile" in patch.model_fields_set:
            updates["compatibility_profile"] = patch.compatibility_profile
        route_fields = {
            "protocol",
            "model",
            "base_url",
            "api_key",
            "max_tokens",
            "max_model_len",
            "temperature",
            "top_p",
            "supports_multimodal",
            "supports_structured_output",
            "supports_tool_calling",
        }
        if (
            route_fields.intersection(updates)
            and "compatibility_profile" not in updates
        ):
            updates["compatibility_profile"] = None
        if patch.api_keys is not None:
            keys = [value.strip() for value in patch.api_keys if value.strip()]
            if len(keys) > 1:
                raise ValueError("Desktop model providers accept one API key")
            updates["api_key"] = keys[0] if keys else ""
            if "compatibility_profile" not in updates:
                updates["compatibility_profile"] = None
        updates["updated_at"] = utc_now()
        candidate = provider.model_copy(update=updates)
        self._validate_model_route(candidate)
        self._validate_model_compatibility_profile(candidate)
        if candidate.is_default and not provider.is_default:
            for value in await self.catalog.list_model_providers(user_id):
                if value.id != provider_id and value.is_default:
                    await self.catalog.save_model_provider(
                        value.model_copy(update={"is_default": False})
                    )
        await self.catalog.save_model_provider(candidate)
        values = await self.list_model_providers(user_id)
        return next(value for value in values if value["id"] == provider_id)

    @staticmethod
    def _validate_model_route(provider: DesktopModelProviderRecord) -> None:
        """Validate a saved route without making a network request."""

        if provider.max_tokens > provider.max_model_len:
            raise ValueError("max_tokens cannot exceed max_model_len")
        route = ModelRoute(
            provider=provider.protocol,
            base_url=provider.base_url,
            credential="desktop_model",
            model=provider.model,
            request=ModelRequestDefaults(
                max_output_tokens=provider.max_tokens,
                temperature=provider.temperature,
                top_p=provider.top_p,
            ),
            limits=ModelLimits(
                context_window=provider.max_model_len,
                max_output_tokens=provider.max_tokens,
            ),
        )
        model_protocol_descriptor(route.provider)

    @staticmethod
    def _model_compatibility_fingerprint(
        provider: DesktopModelProviderRecord,
    ) -> str:
        descriptor = model_protocol_descriptor(provider.protocol)
        implementation = model_protocol_implementation(descriptor.protocol)
        payload = {
            "protocol": provider.protocol,
            "plugin_id": implementation.plugin_id,
            "plugin_version": implementation.plugin_version,
            "base_url": provider.base_url.rstrip("/"),
            "model": provider.model,
            "max_tokens": provider.max_tokens,
            "max_model_len": provider.max_model_len,
            "temperature": provider.temperature,
            "top_p": provider.top_p,
            "credential_sha256": hashlib.sha256(
                provider.api_key.encode("utf-8")
            ).hexdigest(),
        }
        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return f"sha256:{hashlib.sha256(encoded).hexdigest()}"

    @classmethod
    def _validate_model_compatibility_profile(
        cls,
        provider: DesktopModelProviderRecord,
    ) -> None:
        profile = provider.compatibility_profile
        if profile is None:
            return
        expected = cls._model_compatibility_fingerprint(provider)
        if profile.route_fingerprint != expected:
            raise ValueError(
                "model compatibility verification does not match the saved route"
            )
        plugin_profile = profile.plugin_profile
        if plugin_profile is not None:
            descriptor = model_protocol_descriptor(provider.protocol)
            implementation = model_protocol_implementation(descriptor.protocol)
            if plugin_profile.route_fingerprint != expected:
                raise ValueError(
                    "plugin capability profile does not match the saved route"
                )
            if plugin_profile.protocol != provider.protocol:
                raise ValueError("plugin capability profile protocol does not match")
            if plugin_profile.plugin_id != implementation.plugin_id:
                raise ValueError("plugin capability profile owner does not match")
            if plugin_profile.plugin_version != implementation.plugin_version:
                raise ValueError("plugin capability profile version does not match")
        if (
            provider.protocol == "openai-chat-completions"
            and profile.max_output_tokens_field is None
        ):
            raise ValueError(
                "OpenAI Chat Completions compatibility requires an output token field"
            )
        if (
            provider.protocol != "openai-chat-completions"
            and profile.max_output_tokens_field is not None
        ):
            raise ValueError(
                "output token field compatibility only applies to Chat Completions"
            )
        if profile.schema_version >= 2:
            if profile.effective_max_output_tokens is None:
                raise ValueError(
                    "model compatibility verification requires an effective output limit"
                )
            if profile.effective_max_output_tokens > provider.max_tokens:
                raise ValueError(
                    "effective output limit cannot exceed the configured output limit"
                )
            overlap = set(profile.supported_reasoning_efforts).intersection(
                profile.unsupported_reasoning_efforts
            )
            if overlap:
                raise ValueError(
                    "reasoning effort compatibility results cannot overlap"
                )

    async def _probe_model_provider_capabilities(
        self, provider: DesktopModelProviderRecord,
    ) -> dict[str, Any]:
        self = cast("DesktopV2Service", self)
        return await probe_model_provider_capabilities(
            provider,
            provider_factory=create_registered_model_provider,
            compatibility_fingerprint=self._model_compatibility_fingerprint,
            output_token_fallbacks=_OUTPUT_TOKEN_FALLBACKS,
            reasoning_disable_extras=_REASONING_DISABLE_EXTRAS,
            reasoning_efforts=_REASONING_EFFORTS,
        )

    async def get_agent_settings(self, agent_id: str, user_id: str) -> dict[str, Any]:
        self = cast("DesktopV2Service", self)
        agent = await self._agent(agent_id, user_id)
        config = dict(agent.config or {})
        deep_thinking, thinking_level = self._thinking_config(agent)
        runtime_variables = config.get("runtimeVariables")
        if runtime_variables is None:
            runtime_variables = config.get("systemContext")
        if runtime_variables is None:
            runtime_variables = config.get("system_context")
        if not isinstance(runtime_variables, dict):
            runtime_variables = {}
        return {
            "id": agent.agent_id,
            "name": agent.name,
            "description": config.get("description") or "",
            "system_prefix": config.get("systemPrefix")
            or config.get("system_prefix")
            or "",
            "runtime_variables": runtime_variables,
            "system_context": runtime_variables,
            "llm_provider_id": config.get("llm_provider_id"),
            "fast_llm_provider_id": config.get("fast_llm_provider_id"),
            "agent_mode": config.get("agentMode")
            or config.get("agent_mode")
            or "simple",
            "background_delegation": bool(config.get("backgroundDelegation")),
            "sub_agent_selection_mode": config.get("subAgentSelectionMode")
            or config.get("sub_agent_selection_mode")
            or "auto_all",
            "available_sub_agent_ids": list(
                config.get("availableSubAgentIds")
                or config.get("available_sub_agent_ids")
                or []
            ),
            "max_loop_count": int(
                config.get("maxLoopCount") or config.get("max_loop_count") or 100
            ),
            "deep_thinking": deep_thinking,
            "thinking_level": thinking_level,
            "memory": _agent_memory_behavior(agent).model_dump(mode="json"),
            "available_tools": list(config.get("availableTools") or []),
            "available_skills": list(config.get("availableSkills") or []),
            "default_visible_skills": config.get("defaultVisibleSkills"),
            "default_visible_skills_limit": config.get("defaultVisibleSkillsLimit", DEFAULT_VISIBLE_SKILLS_LIMIT),
            "approved_shell_commands": list(config.get("approvedShellCommands") or []),
            "shell_policy": shell_policy_summary(
                config.get("approvedShellCommands") or ()
            ),
            "is_default": agent.is_default,
            "updated_at": agent.updated_at.isoformat() if agent.updated_at else None,
        }

    async def patch_agent_settings(
        self,
        agent_id: str,
        patch: AgentSettingsPatch,
        user_id: str,
    ) -> dict[str, Any]:
        self = cast("DesktopV2Service", self)
        async with self._agent_update_lock:
            agent = await self._agent(agent_id, user_id)
            updated = await self._apply_agent_settings(agent, patch, user_id)
            await self._record_agent_version(agent)
            await self._record_agent_version(updated)
            await self.catalog.save_agent(updated)
        return await self.get_agent_settings(agent_id, user_id)

    async def _apply_agent_settings(self, agent, patch, user_id):
        self = cast("DesktopV2Service", self)
        agent_id = agent.agent_id
        config = dict(agent.config or {})
        fields = patch.model_fields_set
        updates: dict[str, Any] = {}
        if "name" in fields:
            name = str(patch.name or "").strip()
            if not name:
                raise ValueError("agent name cannot be empty")
            updates["name"] = name
            config["name"] = name
        mapping = {
            "description": "description",
            "system_prefix": "systemPrefix",
            "system_context": "systemContext",
            "runtime_variables": "systemContext",
            "llm_provider_id": "llm_provider_id",
            "fast_llm_provider_id": "fast_llm_provider_id",
            "agent_mode": "agentMode",
            "background_delegation": "backgroundDelegation",
            "sub_agent_selection_mode": "subAgentSelectionMode",
            "available_sub_agent_ids": "availableSubAgentIds",
            "max_loop_count": "maxLoopCount",
            "deep_thinking": "deepThinking",
            "thinking_level": "thinkingLevel",
            "available_tools": "availableTools",
            "available_skills": "availableSkills",
            "approved_shell_commands": "approvedShellCommands",
        }
        if "memory" in fields:
            if patch.memory is None or patch.memory.scope not in {"agent", "session", "principal"}:
                raise ValueError("memory requires scope agent, session or principal")
            config["memory"] = patch.memory.model_dump(mode="json")
        for field, target in mapping.items():
            if field in fields:
                config[target] = getattr(patch, field)
        for field in ("llm_provider_id", "fast_llm_provider_id"):
            if field in fields and (provider_id := getattr(patch, field)):
                if await self.catalog.get_model_provider(provider_id, user_id) is None:
                    raise ValueError(f"unknown model provider: {provider_id}")
        if "available_tools" in fields:
            selected_tools = _normalized_assignment_names(
                patch.available_tools, label="tool"
            )
            known = {value["name"] for value in await self.list_tools(user_id)}
            # Keep previously assigned external tools removable even when their
            # MCP server is temporarily unavailable during discovery.
            known.update(agent.config.get("availableTools") or ())
            unknown = set(selected_tools) - known
            if unknown:
                raise ValueError(f"unknown tools: {', '.join(sorted(unknown))}")
            config["availableTools"] = selected_tools
        if "available_sub_agent_ids" in fields:
            selected_agents = _normalized_assignment_names(
                patch.available_sub_agent_ids, label="sub-agent"
            )
            if agent_id in selected_agents:
                raise ValueError("an agent cannot include itself as a sub-agent")
            known_agents = {
                value.agent_id for value in await self.catalog.list_agents(user_id)
            }
            unknown = set(selected_agents) - known_agents
            if unknown:
                raise ValueError(f"unknown sub-agents: {', '.join(sorted(unknown))}")
            config["availableSubAgentIds"] = selected_agents
        if "available_skills" in fields:
            selected_skills = _normalized_assignment_names(
                patch.available_skills, label="skill"
            )
            known = {value["name"] for value in await self.list_skill_catalog(user_id)}
            known.update(agent.config.get("availableSkills") or ())
            unknown = set(selected_skills) - known
            if unknown:
                raise ValueError(f"unknown skills: {', '.join(sorted(unknown))}")
            config["availableSkills"] = selected_skills
        if fields & {"available_skills", "default_visible_skills", "default_visible_skills_limit"}:
            visible = config.get("defaultVisibleSkills")
            allowed = set(config.get("availableSkills") or ())
            if "default_visible_skills" in fields:
                visible = patch.default_visible_skills
                if visible is not None:
                    visible = _normalized_assignment_names(visible, label="skill")
            elif visible is not None:
                visible = [name for name in visible if name in allowed]
            limit = config.get("defaultVisibleSkillsLimit", DEFAULT_VISIBLE_SKILLS_LIMIT)
            if "default_visible_skills_limit" in fields:
                limit = patch.default_visible_skills_limit or DEFAULT_VISIBLE_SKILLS_LIMIT
            validate_default_visible_skills(visible, allowed, limit)
            if visible is None:
                config.pop("defaultVisibleSkills", None)
            else:
                config["defaultVisibleSkills"] = visible
            if limit == DEFAULT_VISIBLE_SKILLS_LIMIT:
                config.pop("defaultVisibleSkillsLimit", None)
            else:
                config["defaultVisibleSkillsLimit"] = limit
        if "approved_shell_commands" in fields:
            config["approvedShellCommands"] = sorted(
                {
                    normalized
                    for value in patch.approved_shell_commands or ()
                    if (normalized := normalize_shell_command(value))
                }
            )
        updates.update({"config": config, "updated_at": utc_now()})
        return agent.model_copy(update=updates)

    async def delete_agent(self, agent_id: str, user_id: str) -> list[dict[str, Any]]:
        self = cast("DesktopV2Service", self)
        async with self._agent_update_lock:
            agent = await self._agent(agent_id, user_id)
            if any(run["status"] in {"queued", "running"} for run in self.rsi_store.summaries(user_id, agent_id, "run")):
                raise ValueError("Cancel RSI before deleting this Agent")
            values = await self.catalog.list_agents(user_id)
            replacement = next(
                (value for value in values if value.agent_id != agent_id), None
            )
            if replacement is None:
                raise ValueError("Cannot delete the only agent")
            runs = self.rsi_store.summaries(user_id, agent_id, "run")
            if any(
                (task := self._rsi_tasks.get(run["id"])) is not None and not task.done()
                for run in runs
            ):
                raise ValueError("Cancel RSI before deleting this Agent")
            for run in runs:
                run_id = run["id"]
                if not run_id or not all(c.isalnum() or c in "_-" for c in run_id):
                    raise ValueError("Invalid RSI run directory identity")
                directory = self.runtime_root / "rsi" / run_id
                if directory.is_symlink():
                    directory.unlink()
                elif directory.exists():
                    await asyncio.to_thread(shutil.rmtree, directory)
                self._rsi_usage_readers.pop(run_id, None)
                self._rsi_tasks.pop(run_id, None)
                self._rsi_cursors = {key: value for key, value in self._rsi_cursors.items() if key[0] != run_id}
            scope = hashlib.sha256(f"{user_id}\0{agent_id}".encode()).hexdigest()
            for category in ("rsi-scorers", "rsi-user-simulators"):
                directory = self.runtime_root / category / scope
                if directory.is_symlink():
                    directory.unlink()
                elif directory.exists():
                    await asyncio.to_thread(shutil.rmtree, directory)
            await asyncio.to_thread(self.rsi_store.delete_agent, user_id, agent_id)
            if agent.is_default:
                await self.catalog.save_agent(
                    replacement.model_copy(update={"is_default": True})
                )
            await self.catalog.delete_agent(agent_id, user_id)

            async with self._settings_update_lock:
                settings = await self.get_settings()
                removed_workspaces = {
                    (self.runtime_root / "rsi" / run["id"] / "workspace").resolve()
                    for run in runs
                }
                projects = [
                    project for project in settings.projects
                    if Path(project.path).expanduser().resolve() not in removed_workspaces
                ]
                updates = {}
                if projects != settings.projects:
                    updates["projects"] = projects
                if settings.default_agent_id == agent_id:
                    updates["default_agent_id"] = replacement.agent_id
                if updates:
                    await self._save_settings_unlocked(
                        settings.model_copy(update=updates)
                    )
            return await self.list_agents(user_id)

    async def list_mcp_connections(self, user_id: str) -> list[dict[str, Any]]:
        self = cast("DesktopV2Service", self)
        await self._initialize_user(user_id)
        values = await self.catalog.list_mcp(user_id)
        discovered_by_source: dict[str, int] = {}
        connection_errors: dict[str, str] = {}
        plugin = await self._mcp_plugin(user_id)
        try:
            await plugin.list_tools(run_id="desktop-mcp-catalog")
        except SageV2Error as exc:
            for value in values:
                if not value.disabled:
                    connection_errors[value.name] = exc.info.message
        else:
            discovered_by_source.update(plugin.tool_counts_by_server())
            for name, error in plugin.discovery_errors().items():
                connection_errors[name] = error.message
        result = []
        for value in values:
            tool_count = 0 if value.disabled else discovered_by_source.get(value.name, 0)
            connection_error = "" if value.disabled else connection_errors.get(value.name, "")
            result.append(
                {
                    **value.model_dump(
                        mode="json",
                        exclude={"api_key", "user_id", "tools", "simulator"},
                    ),
                    "api_key_configured": bool(value.api_key),
                    "tool_count": tool_count,
                    "connection_error": connection_error,
                }
            )
        return result

    @staticmethod
    def _validate_mcp_connection_request(request: MCPConnectionRequest) -> None:
        if request.protocol == "stdio" and not str(request.command or "").strip():
            raise ValueError("stdio connection requires command")
        if request.protocol == "sse" and not str(request.sse_url or "").strip():
            raise ValueError("sse connection requires URL")
        if (
            request.protocol == "streamable_http"
            and not str(request.streamable_http_url or "").strip()
        ):
            raise ValueError("streamable HTTP connection requires URL")

    async def add_mcp_connection(
        self, request: MCPConnectionRequest, user_id: str
    ) -> dict[str, Any]:
        self = cast("DesktopV2Service", self)
        self._validate_mcp_connection_request(request)
        self._invalidate_mcp_plugins(user_id)
        await self.catalog.save_mcp(
            DesktopMcpRecord(
                user_id=user_id,
                name=request.name.strip(),
                protocol=request.protocol,
                streamable_http_url=request.streamable_http_url,
                sse_url=request.sse_url,
                api_key=request.api_key,
                command=request.command,
                args=tuple(request.args),
                env=request.env,
                timeout_seconds=request.timeout_seconds,
                call_timeout_seconds=request.call_timeout_seconds,
            )
        )
        values = await self.list_mcp_connections(user_id)
        return next(value for value in values if value["name"] == request.name.strip())

    async def update_mcp_connection(
        self, server_name: str, request: MCPConnectionRequest, user_id: str
    ) -> dict[str, Any]:
        self = cast("DesktopV2Service", self)
        record = next((value for value in await self.catalog.list_mcp(user_id)
                       if value.name == server_name), None)
        if record is None:
            raise ValueError("MCP connection not found")
        if record.kind != "external":
            raise ValueError("Built-in MCP connection settings cannot be edited")
        if request.name.strip() != server_name:
            raise ValueError("MCP connection name cannot be changed")
        self._validate_mcp_connection_request(request)
        settings = request.model_dump(exclude_unset=True, exclude={"name"})
        # Credentials are write-only. An omitted key retains the saved secret;
        # an explicitly submitted null or empty key clears it.
        if "api_key" not in request.model_fields_set:
            settings.pop("api_key", None)
        updated = DesktopMcpRecord.model_validate({**record.model_dump(), **settings})
        await self.catalog.save_mcp(updated)
        self._invalidate_mcp_plugins(user_id)
        values = await self.list_mcp_connections(user_id)
        return next(value for value in values if value["name"] == server_name)

    async def set_mcp_connection_enabled(
        self, server_name: str, enabled: bool, user_id: str
    ) -> dict[str, Any]:
        self = cast("DesktopV2Service", self)
        record = next(
            (
                value
                for value in await self.catalog.list_mcp(user_id)
                if value.name == server_name
            ),
            None,
        )
        if record is None:
            raise ValueError("MCP connection not found")
        self._invalidate_mcp_plugins(user_id)
        await self.catalog.save_mcp(record.model_copy(update={"disabled": not enabled}))
        values = await self.list_mcp_connections(user_id)
        return next(value for value in values if value["name"] == server_name)

    async def component_inventory(self, user_id: str) -> list[dict[str, Any]]:
        self = cast("DesktopV2Service", self)
        del user_id
        settings = await self.get_settings()
        result = []
        process_active = {
            "context.summary-store": self.summary_store_plugin_id,
            "memory.provider": self.memory_plugin_id,
            "session-memory.provider": self.session_memory_plugin_id,
            "observability.provider": self.observability_plugin_id,
            "session.store": self.session_plugin_id,
        }
        from sagents.v2.runtime.extensions.capability_contracts import (
            module_contract_inventory,
            module_contracts_for,
        )

        from .sdk_plugins import desktop_registrations

        inventory = module_contract_inventory(
            self.extensions, host_registrations=desktop_registrations(self)
        )
        for capability, component_spec in _DESKTOP_COMPONENTS.items():
            default_plugin_id = str(component_spec["default"])
            plugins = []
            for registration in self.extensions.registrations():
                descriptor = registration.descriptor
                if capability not in {
                    offer.capability for offer in descriptor.provides
                }:
                    continue
                if (
                    capability == "agent.continuation-policy"
                    and descriptor.plugin_id not in _CONTINUATION_COMPONENT_CHOICES
                ):
                    continue
                plugins.append(
                    {
                        "plugin_id": descriptor.plugin_id,
                        "name": descriptor.name,
                        "value": descriptor.description,
                        "available": descriptor.availability.available,
                        "built_in": descriptor.built_in,
                        "dependencies": [
                            dependency.capability
                            for dependency in descriptor.dependencies
                            if not dependency.optional
                        ],
                        "config_schema": desktop_component_config_schema(capability, descriptor.config_schema, language=settings.language, plugin_id=descriptor.plugin_id),
                    }
                )
            if capability == "agent.continuation-policy":
                order = {
                    plugin_id: index
                    for index, plugin_id in enumerate(_CONTINUATION_COMPONENT_CHOICES)
                }
                plugins.sort(key=lambda value: order[value["plugin_id"]])
            user_selectable = component_spec["selection_mode"] == "user"
            host_run_config = capability == "execution.sandbox"
            selected = (
                settings.component_selections.get(capability, default_plugin_id)
                if user_selectable or host_run_config
                else default_plugin_id
            )
            selected = _stable_component_id(capability, selected)
            active_plugin_id = process_active.get(capability, selected)
            apply_mode = str(component_spec["apply_mode"])
            result.append(
                {
                    "component": {
                        "component_id": capability,
                        "name": capability,
                        "value": capability,
                        "selection_mode": component_spec["selection_mode"],
                        "apply_mode": apply_mode,
                        "scope": component_spec["scope"],
                    },
                    "plugins": plugins,
                    "contracts": module_contracts_for(capability, inventory),
                    "selected_config": dict(settings.component_configs.get(capability, {})),
                    "active": {
                        "plugin_id": active_plugin_id,
                        "selected_plugin_id": selected,
                        "source": (
                            "user"
                            if user_selectable
                            and capability in settings.component_selections
                            else "host"
                            if host_run_config
                            and capability in settings.component_selections
                            else "default"
                        ),
                        "config": (
                            {"plugin": self.observability_plugin_id, "path": str(self.runtime_root / "logs"),
                             "log_root": str(self.runtime_root / "logs"),
                             "diagnostics_root": str(getattr(self.diagnostics, "root", ""))}
                            if capability == "observability.provider"
                            else {
                                "path": str(self.runtime_root / "memory"),
                                "recall": self.memory_plugin_id != "sage.memory.noop",
                                "auto_write": self.memory_plugin_id
                                != "sage.memory.noop",
                                "scope_mode": "agent",
                            }
                            if capability == "memory.provider"
                            else {
                                "path": str(self.runtime_root / "session-memory"),
                                "derived_from": "session.events",
                            }
                            if capability == "session-memory.provider"
                            else {
                                "path": str(self.runtime_root / "sessions"),
                                "authoritative": True,
                            }
                            if capability == "session.store"
                            else _continuation_component_config(active_plugin_id)
                            if capability == "agent.continuation-policy"
                            else _tool_selection_component_config(
                                selected, settings.component_configs.get(capability)
                            )
                            if capability == "tool.selection-policy"
                            else _resolved_sandbox_config(settings)[1]
                            if capability == "execution.sandbox"
                            else {}
                        ),
                        "pending_restart": (
                            user_selectable
                            and apply_mode == "restart"
                            and (selected != active_plugin_id or (capability == "observability.provider" and self._observation_pending(settings)))
                        ),
                    },
                }
            )
        return result

    def _observation_pending(self, settings):
        self = cast("DesktopV2Service", self)
        assert self.observability is not None
        from .package import desktop_v2_manifest
        from sagents.v2.runtime.observability.provider import ObservabilityConfig
        choice = desktop_v2_manifest(session_root=self.runtime_root,
            component_selections=settings.component_selections,
            component_configs=settings.component_configs).runtime.selections("observability.provider")[0]
        from .observability import normalize_observation_config
        config = normalize_observation_config(choice.plugin, choice.config, registry=self.extensions)
        return (choice.plugin != self.observability_plugin_id or
                ObservabilityConfig.model_validate(config).model_dump(mode="json") != self.observability.config)

    async def select_component(
        self,
        component_id: str,
        request: ComponentSelectionRequest,
        user_id: str,
    ) -> dict[str, Any]:
        self = cast("DesktopV2Service", self)
        del user_id
        component_spec = _DESKTOP_COMPONENTS.get(component_id)
        if component_spec is None or component_spec["selection_mode"] != "user":
            raise ValueError(f"component {component_id!r} is not user configurable")
        if (
            component_id == "agent.continuation-policy"
            and request.plugin_id not in _CONTINUATION_COMPONENT_CHOICES
        ):
            raise ValueError(
                f"completion policy {request.plugin_id!r} is not user selectable"
            )
        registration = self.extensions.get(request.plugin_id)
        if not registration.descriptor.availability.available:
            raise ValueError(f"extension {request.plugin_id!r} is unavailable")
        capabilities = {offer.capability for offer in registration.descriptor.provides}
        if component_id not in capabilities:
            raise ValueError(
                f"extension {request.plugin_id!r} does not provide {component_id!r}"
            )
        async with self._settings_update_lock:
            settings = await self.get_settings()
            normalized_config = dict(request.config)
            if component_id == "observability.provider":
                from .observability import normalize_observation_config
                normalized_config = normalize_observation_config(
                    request.plugin_id, normalized_config, registry=self.extensions,
                )
            if component_id == "tool.selection-policy":
                normalized_config = _tool_selection_component_config(
                    request.plugin_id, request.config
                )
            schema = desktop_component_config_schema(component_id, registration.descriptor.config_schema)
            # Runtime ports are supplied by the host, not the settings form.
            schema.pop("required", None)
            try:
                Draft202012Validator(schema).validate(normalized_config)
            except ValidationError as exc:
                raise ValueError(f"invalid plugin configuration: {exc.message}") from exc
            choices = dict(settings.component_selections)
            choices[component_id] = request.plugin_id
            configs = dict(settings.component_configs)
            configs[component_id] = normalized_config
            await self._save_settings_unlocked(
                settings.model_copy(
                    update={
                        "component_selections": choices,
                        "component_configs": configs,
                    }
                )
            )
        return {
            "component_id": component_id,
            "plugin_id": request.plugin_id,
            "config": normalized_config,
            "pending_restart": (
                component_spec["apply_mode"] == "restart" and (
                    self._observation_pending(settings.model_copy(update={
                        "component_selections": choices, "component_configs": configs,
                    })) if component_id == "observability.provider" else
                    request.plugin_id != {
                        "memory.provider": self.memory_plugin_id,
                        "session-memory.provider": self.session_memory_plugin_id,
                    }.get(component_id, request.plugin_id)
                )
            ),
        }
