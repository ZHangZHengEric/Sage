"""Typed goal-mode state derived from canonical Run events."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from sagents.v2.contracts.common import Identifier, StrictModel


class GoalBlock(StrictModel):
    """Legacy structured blocker retained for replay of pre-summary journals."""

    reason: str = Field(min_length=1)
    attempted_alternatives: tuple[Annotated[str, Field(min_length=1)], ...]
    remaining_work: str = Field(min_length=1)
    resume_conditions: str = Field(min_length=1)


class GoalState(StrictModel):
    """The single goal submitted by a Plan or Goal Run."""

    content: str = Field(min_length=1)
    created_tool_call_id: Identifier
    source: Literal["direct", "plan"] = "direct"
    completed: bool = False
    completion_summary: str | None = None
    completed_tool_call_id: Identifier | None = None
    blocked_summary: str | None = None
    blocker: GoalBlock | None = None
    blocked_tool_call_id: Identifier | None = None

    @property
    def blocked(self) -> bool:
        return self.blocked_summary is not None or self.blocker is not None

    @property
    def status(self) -> Literal["active", "completed", "blocked"]:
        if self.blocked:
            return "blocked"
        return "completed" if self.completed else "active"
