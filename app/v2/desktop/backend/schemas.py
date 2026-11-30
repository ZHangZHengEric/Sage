from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.v2.desktop.backend.catalog import DesktopModelCompatibilityProfile
from sagents.v2.contracts.run_state import SessionConcurrencyMode
from sagents.v2.package.manifest.agents import AgentMemoryBehavior


class DesktopProject(BaseModel):
    id: str
    name: str
    path: str
    source: Literal["user", "rsi"] = "user"


class DesktopV2Settings(BaseModel):
    theme_mode: Literal["system", "light", "dark"] = "system"
    language: Literal[
        "system", "zh", "en", "pt", "es", "fr", "de", "ja", "ko", "ru"
    ] = "system"
    default_agent_id: str | None = None
    default_interactive_ui: bool = False
    projects: list[DesktopProject] = Field(default_factory=list)
    agent_workspace_path: str = ""
    max_preview_bytes: int = Field(default=2_000_000, ge=1, le=20_000_000)
    max_tree_entries: int = Field(default=6_000, ge=100, le=50_000)
    component_selections: dict[str, str] = Field(default_factory=dict)
    component_configs: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @field_validator("component_selections", "component_configs")
    @classmethod
    def reject_removed_capabilities(cls, value):
        from sagents.v2.package.manifest.runtime import REMOVED_CAPABILITIES

        removed = REMOVED_CAPABILITIES.intersection(value)
        if removed:
            raise ValueError(f"removed capability configuration: {', '.join(sorted(removed))}")
        return value


class ComponentSelectionRequest(BaseModel):
    plugin_id: str = Field(min_length=1, max_length=192)
    config: dict[str, Any] = Field(default_factory=dict)


class AgentSettingsPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=500)
    system_prefix: str | None = Field(default=None, max_length=20_000)
    runtime_variables: dict[str, Any] | None = None
    system_context: dict[str, Any] | None = None  # Legacy API alias.
    llm_provider_id: str | None = None
    fast_llm_provider_id: str | None = None
    agent_mode: Literal["simple", "fibre", "team"] | None = None
    background_delegation: bool = False
    sub_agent_selection_mode: Literal["auto_all", "manual"] | None = None
    available_sub_agent_ids: list[str] | None = None
    max_loop_count: int | None = Field(default=None, ge=1, le=10_000)
    deep_thinking: bool | None = None
    thinking_level: (
        Literal["minimal", "low", "medium", "high", "xhigh", "max"] | None
    ) = None
    memory: AgentMemoryBehavior | None = None
    available_tools: list[str] | None = None
    available_skills: list[str] | None = None
    default_visible_skills: list[str] | None = None
    default_visible_skills_limit: int | None = Field(default=None, gt=0, strict=True)
    approved_shell_commands: list[str] | None = None

    model_config = {"extra": "forbid"}


class AgentCreate(BaseModel):
    """Create an independently persisted Agent from the default template."""

    name: str = Field(min_length=1, max_length=255)
    source_agent_id: str | None = None
    preset: Literal["simple", "fibre", "fibre_background", "team"] | None = None
    settings: AgentSettingsPatch | None = None
    model_config = {"extra": "forbid"}


class MCPConnectionRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    protocol: Literal["stdio", "sse", "streamable_http"]
    streamable_http_url: str | None = None
    sse_url: str | None = None
    api_key: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=30, gt=0)
    call_timeout_seconds: float | None = Field(default=7200, gt=0, allow_inf_nan=False)


class ModelProviderPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    protocol: (
        Literal[
            "openai-chat-completions",
            "openai-responses",
            "anthropic-messages",
            "gemini-generate-content",
        ]
        | None
    ) = None
    model: str | None = Field(default=None, min_length=1, max_length=255)
    base_url: str | None = Field(default=None, min_length=1, max_length=2_000)
    api_keys: list[str] | None = None
    supports_multimodal: bool | None = None
    supports_structured_output: bool | None = None
    supports_tool_calling: bool | None = None
    is_default: bool | None = None
    max_tokens: int | None = Field(default=None, gt=0)
    temperature: float | None = None
    top_p: float | None = None
    max_model_len: int | None = Field(default=None, gt=0)
    compatibility_profile: DesktopModelCompatibilityProfile | None = None
    model_config = {"extra": "forbid"}


class ModelProviderCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    protocol: Literal[
        "openai-chat-completions",
        "openai-responses",
        "anthropic-messages",
        "gemini-generate-content",
    ] = "openai-responses"
    model: str = Field(min_length=1, max_length=255)
    base_url: str = Field(min_length=1, max_length=2_000)
    api_keys: list[str] = Field(default_factory=list)
    supports_multimodal: bool = True
    supports_structured_output: bool = True
    supports_tool_calling: bool = True
    is_default: bool = False
    max_tokens: int = Field(default=8192, gt=0)
    temperature: float | None = None
    top_p: float | None = None
    max_model_len: int = Field(default=128_000, gt=0)
    compatibility_profile: DesktopModelCompatibilityProfile | None = None
    model_config = {"extra": "forbid"}


class RunMessageTextContent(BaseModel):
    type: Literal["text"] = "text"
    text: str


class RunMessageReferenceContent(BaseModel):
    type: Literal["reference"] = "reference"
    name: str
    path: str
    quote: str = ""
    is_directory: bool = False
    citation_label: str | None = None


RunMessageContent = Annotated[
    RunMessageTextContent | RunMessageReferenceContent,
    Field(discriminator="type"),
]


class RunMessage(BaseModel):
    # System/developer instructions are composed by trusted Context providers.
    # The Desktop request boundary accepts conversation facts only.
    role: Literal["user", "assistant"]
    text: str = ""
    content: list[RunMessageContent] = Field(default_factory=list)

    @model_validator(mode="after")
    def require_content(self):
        if not self.text.strip() and not self.content:
            raise ValueError("message must include text or content")
        return self


class DesktopMcpBinding(BaseModel):
    """Select a catalog server and supply non-secret, run-specific environment."""

    model_config = {"extra": "forbid"}
    name: str = Field(min_length=1)
    env: dict[str, str] = Field(default_factory=dict)
    required: bool = True


class DesktopRunContext(BaseModel):
    """Overrides for one invocation; never written back to the agent catalog."""

    model_config = {"extra": "forbid"}
    system_context: dict[str, Any] = Field(default_factory=dict)
    model_provider_id: str | None = None
    fast_model_provider_id: str | None = None
    tools: list[str] | None = None
    mcp_bindings: list[DesktopMcpBinding] | None = None


class OpenUiAction(BaseModel):
    model_config = {"extra": "forbid"}
    surface_id: str = Field(min_length=1, max_length=80)
    revision: int = Field(ge=1)
    action: str = Field(min_length=1, max_length=64)
    values: dict[str, Any] = Field(default_factory=dict, max_length=100)


class DesktopRunRequest(BaseModel):
    desktop_client_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{16,96}$")
    ui_preference: Literal["auto", "interactive"] = "auto"
    openui_action: OpenUiAction | None = None
    studio_id: str | None = None
    studio_member_id: str | None = None
    studio_message_id: str | None = None
    agent_id: str
    messages: list[RunMessage]
    session_id: str | None = None
    workspace_id: str | None = None
    run_context: DesktopRunContext = Field(default_factory=DesktopRunContext)
    response_language: str | None = None
    preferred_skills: list[str] = Field(default_factory=list)
    attachment_paths: list[str] = Field(default_factory=list)
    approval_mode: Literal["always_ask", "high_risk", "auto_approve"] = "high_risk"
    invocation_mode: Literal["normal", "plan", "goal"] = "normal"
    plan_mode: bool | None = None
    idempotency_key: str | None = None
    session_concurrency_mode: SessionConcurrencyMode = SessionConcurrencyMode.SERIAL
    base_session_revision: int | None = Field(default=None, ge=0)
    fork_source_run_id: str | None = None

    @model_validator(mode="after")
    def migrate_legacy_plan_mode(self):
        studio_fields = (self.studio_id, self.studio_member_id, self.studio_message_id)
        if any(value is not None for value in studio_fields) and not all(studio_fields):
            raise ValueError("Studio identity requires group, member and message IDs")
        if self.plan_mode is True:
            if self.invocation_mode not in {"normal", "plan"}:
                raise ValueError("plan_mode conflicts with invocation_mode")
            self.invocation_mode = "plan"
        return self


__all__ = [
    "AgentCreate",
    "AgentSettingsPatch",
    "ComponentSelectionRequest",
    "DesktopProject",
    "DesktopMcpBinding",
    "DesktopRunContext",
    "DesktopRunRequest",
    "DesktopV2Settings",
    "MCPConnectionRequest",
    "ModelProviderCreate",
    "ModelProviderPatch",
    "RunMessage",
    "RunMessageContent",
    "RunMessageReferenceContent",
    "RunMessageTextContent",
]
