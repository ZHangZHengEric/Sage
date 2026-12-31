"""Agent declarations and package entrypoints."""

from __future__ import annotations

from typing import Any, Literal

from sagents.v2.agent.policy.approval_config import ToolApprovalConfig
from pydantic import Field, field_validator, model_serializer, model_validator

from sagents.v2.contracts.common import (
    Identifier,
    SkillName,
    StrictModel,
    ToolName,
    VerbatimText,
)


class Instructions(StrictModel):
    inline: VerbatimText | None = None
    path: str | None = None

    @model_validator(mode="after")
    def exactly_one_source(self) -> "Instructions":
        if (self.inline is None) == (self.path is None):
            raise ValueError("instructions require exactly one of inline or path")
        return self


class AgentBudgets(StrictModel):
    max_steps: int | None = Field(default=None, gt=0)
    input_tokens: int | None = Field(default=None, gt=0)
    output_tokens: int | None = Field(default=None, gt=0)
    total_tokens: int | None = Field(default=None, gt=0)
    wall_time_seconds: float | None = Field(default=None, gt=0)

    @model_validator(mode="before")
    @classmethod
    def retire_estimated_budgets(cls, value):
        from sagents.v2.package.manifest.runtime import retire_budget_fields

        return retire_budget_fields(value)


class AgentMemoryBehavior(StrictModel):
    recall: bool = False
    auto_write: bool = False
    scope: str = "agent"


class AgentEntrypoint(StrictModel):
    type: Literal["loop", "flow"] = "loop"
    loop: Identifier | None = "react"
    flow: Identifier | None = None
    config: dict[str, Any] = Field(default_factory=dict)


class AgentSandboxConfig(StrictModel):
    # A request to the host, never an authorization to exceed host policy.
    network: Literal["none", "public_only", "unrestricted"] = "none"
    claw_mode: bool = Field(default=True, strict=True)
    read_dirs: tuple[str, ...] | None = Field(default=None, max_length=128)
    write_dirs: tuple[str, ...] | None = Field(default=None, max_length=128)

    @field_validator("read_dirs", "write_dirs")
    @classmethod
    def check_directories(cls, dirs):
        if dirs is None:
            return None
        for path in dirs:
            if (len(path) > 1024 or path != path.strip() or "\\" in path or ":" in path
                    or any(ord(c) < 32 for c in path)
                    or any(part in {"", ".", ".."} for part in path.split("/"))):
                raise ValueError("Use workspace-relative directory names without dot segments")
        return tuple(dict.fromkeys(dirs))

    @property
    def restricted(self) -> bool:
        return self.read_dirs is not None or self.write_dirs is not None

    @model_serializer(mode="wrap")
    def serialize_sandbox(self, handler):
        # Preserve archived package hashes when no Agent override is present.
        data = handler(self)
        if self.claw_mode:
            data.pop("claw_mode", None)
        for key in ("read_dirs", "write_dirs"):
            if getattr(self, key) is None:
                data.pop(key, None)
        return data


DEFAULT_VISIBLE_SKILLS_LIMIT = 20


def validate_default_visible_skills(visible, skills, limit: int) -> None:
    if visible is None:
        return
    if set(visible) - set(skills):
        raise ValueError("default_visible_skills must be a subset of skills")
    if len(visible) > limit:
        raise ValueError(f"default_visible_skills must contain at most {limit} items")


class AgentDefinition(StrictModel):
    name: str
    description: str | None = None
    instructions: Instructions
    # Flow remains an entrypoint kind.  This mode controls only the standard
    # Agent body and is deliberately explicit so a non-empty ``subagents`` list
    # never grants delegation by inference.
    mode: Literal["simple", "fibre", "team"] = "simple"
    background_delegation: bool = False
    models: dict[Identifier, Identifier] = Field(default_factory=dict)
    # Defaults in models do not override a parent's per-Run selection. Use this
    # explicit map when this Agent must select a different route as a child.
    delegation_model_bindings: dict[Identifier, Identifier] = Field(
        default_factory=dict
    )
    entrypoint: AgentEntrypoint = Field(default_factory=AgentEntrypoint)
    tools: tuple[ToolName, ...] = ()
    direct_tools: tuple[ToolName, ...] = ()
    tool_approval: ToolApprovalConfig | None = None
    skills: tuple[SkillName, ...] = ()
    preload_skills: tuple[SkillName, ...] = ()
    default_visible_skills: tuple[SkillName, ...] | None = None
    default_visible_skills_limit: int = Field(default=DEFAULT_VISIBLE_SKILLS_LIMIT, gt=0, strict=True)
    subagents: tuple[Identifier, ...] = ()
    budgets: AgentBudgets = Field(default_factory=AgentBudgets)
    memory: AgentMemoryBehavior = Field(default_factory=AgentMemoryBehavior)
    sandbox: AgentSandboxConfig = Field(default_factory=AgentSandboxConfig)

    @model_serializer(mode="wrap")
    def serialize_agent(self, handler):
        data = handler(self)
        if not self.direct_tools:
            data.pop("direct_tools", None)
        if not self.background_delegation:
            data.pop("background_delegation", None)
        if self.default_visible_skills is None:
            data.pop("default_visible_skills", None)
        if self.default_visible_skills_limit == DEFAULT_VISIBLE_SKILLS_LIMIT:
            data.pop("default_visible_skills_limit", None)
        return data

    @model_validator(mode="after")
    def validate_direct_tools(self):
        outside_direct = set(self.direct_tools) - set(self.tools)
        if outside_direct:
            raise ValueError(f"direct_tools must be a subset of tools: {sorted(outside_direct)}")
        if "tool_expand_tools" in self.direct_tools or len(set(self.direct_tools)) != len(self.direct_tools):
            raise ValueError("direct_tools cannot contain expansion tools or duplicates")
        return self

    @model_validator(mode="after")
    def validate_preload_skills(self) -> "AgentDefinition":
        outside = set(self.preload_skills) - set(self.skills)
        if outside:
            raise ValueError(f"preload_skills must be a subset of skills: {sorted(outside)}")
        validate_default_visible_skills(self.default_visible_skills, self.skills, self.default_visible_skills_limit)
        return self


class ApplicationEntrypoint(StrictModel):
    agent: Identifier | None = None
    flow: Identifier | None = None

    @model_validator(mode="after")
    def exactly_one_target(self) -> "ApplicationEntrypoint":
        if (self.agent is None) == (self.flow is None):
            raise ValueError("entrypoint requires exactly one of agent or flow")
        return self
