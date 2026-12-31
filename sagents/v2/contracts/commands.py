"""SAgents V2 module for contracts/commands.py."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import Field, model_serializer, model_validator

from sagents.v2.contracts.common import Identifier, SkillName, StrictModel, ToolName
from sagents.v2.contracts.errors import RuntimeErrorInfo
from sagents.v2.contracts.execution import ExecutionConfigurationSnapshot
from sagents.v2.contracts.items import ContentBlock
from sagents.v2.contracts.model_recovery import ModelRecoveryConfig
from sagents.v2.contracts.run_state import SessionConcurrencyMode
from sagents.v2.contracts.runtime_skills import RuntimeSkillAttachment


class CommandDecision(str, Enum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    DUPLICATE = "duplicate"


class InputItem(StrictModel):
    # A new Run may carry an already-rendered conversation ledger. Tool rows are
    # deliberately excluded: only the Kernel may create trusted tool results.
    role: Literal["user", "assistant", "system", "developer"]
    content: tuple[ContentBlock, ...]
    metadata: dict[str, Any] = Field(default_factory=dict)


class RunConfig(StrictModel):
    """Per-Run overrides narrowed against the Agent policy ceiling.

    With automatic_stage_continuation enabled, max_steps bounds each stage;
    deadlines and total token budgets continue to bound the complete Run.
    """

    model_bindings: dict[str, str] = Field(default_factory=dict)
    # ``None`` means that a compatibility host did not provide a per-Run grant
    # and the resolved Agent defaults apply.  An empty tuple is an explicit
    # least-privilege grant of no package Tools/Skills. Runtime attachments use
    # the independent App authorization ceiling and never grant execution tools.
    enabled_tools: tuple[ToolName, ...] | None = None
    enabled_skills: tuple[SkillName, ...] | None = None
    skill_attachments: tuple[RuntimeSkillAttachment, ...] = ()
    max_steps: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    max_total_tokens: int | None = Field(default=None, gt=0)
    deadline_seconds: float | None = Field(default=None, gt=0)
    # Legacy explicit integers remain supported; None now selects finite defaults.
    transient_retry_limit: int | None = Field(default=None, ge=0)
    model_recovery: ModelRecoveryConfig = Field(default_factory=ModelRecoveryConfig)

    @model_validator(mode="after")
    def validate_recovery_config(self):
        if self.transient_retry_limit is not None:
            if ("model_recovery" in self.model_fields_set
                and "transient_retries" in self.model_recovery.model_fields_set
                and self.model_recovery.transient_retries != self.transient_retry_limit):
                raise ValueError("transient_retry_limit conflicts with model_recovery.transient_retries")
            object.__setattr__(self, "model_recovery", self.model_recovery.model_copy(
                update={"transient_retries": self.transient_retry_limit}))
        return self

    # Legacy hosts can explicitly retain manual recovery interactions.
    autonomous_error_recovery: bool = True
    automatic_stage_continuation: bool = True
    max_stages: int | None = Field(default=None, gt=0)
    flow_boundary: Literal["complete_node", "continue_node"] | None = None
    priority: int = Field(default=0, ge=-100, le=100)
    execution_policy: dict[str, Any] | None = None
    # Set by standard admission, never used as a host override. The driver
    # consumes this exact persisted value on first execution and recovery.
    execution_snapshot: ExecutionConfigurationSnapshot | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


INTERRUPTED_BY_USER_MESSAGE = "interrupted_by_user_message"


class StartRun(StrictModel):
    """Request one execution in a new, existing, or forked Session.

    `session_id` selects the context container; it is not the execution id. The
    SessionStore returns a new `run_id` unless this is an idempotent duplicate of
    the same StartRun request.
    """

    session_id: Identifier | None = None
    agent_id: Identifier
    input: tuple[InputItem, ...]
    config: RunConfig = Field(default_factory=RunConfig)
    session_concurrency_mode: SessionConcurrencyMode = SessionConcurrencyMode.SERIAL
    # Admission only. Never inherit this capability or change a replay digest.
    interrupt_existing: bool = Field(default=False, strict=True, exclude=True)
    base_session_revision: int | None = Field(default=None, ge=0)
    resolved_spec_hash: str
    idempotency_key: Identifier
    parent_run_id: Identifier | None = None
    background_of_run_id: Identifier | None = None
    background_delivery_of: Identifier | None = None
    continuation_of_run_id: Identifier | None = None
    continuation_instruction: str | None = Field(default=None, max_length=16_000)
    invocation_mode: str | None = None

    def with_interrupt(self, enabled: bool) -> "StartRun":
        if not isinstance(enabled, bool):
            raise TypeError("interrupt_existing must be a boolean")
        return self.model_copy(update={"interrupt_existing": True}) if enabled else self

    @model_validator(mode="after")
    def validate_fork(self) -> "StartRun":
        if self.background_of_run_id is not None and (
            self.parent_run_id is not None
            or self.session_id is not None
            or self.session_concurrency_mode != SessionConcurrencyMode.SERIAL
        ):
            raise ValueError("background delegation requires a new independent serial session")
        if (
            self.session_concurrency_mode == SessionConcurrencyMode.FORK
            and self.session_id is None
        ):
            raise ValueError("fork mode requires a parent session_id")
        if self.continuation_of_run_id is not None:
            if (
                self.session_id is None
                or self.session_concurrency_mode != SessionConcurrencyMode.SERIAL
                or self.parent_run_id is not None
                or self.input
                or not (self.continuation_instruction or "").strip()
            ):
                raise ValueError("continuation requires the original serial session, empty input, and an instruction")
        elif self.continuation_instruction is not None:
            raise ValueError("continuation instruction requires a source run")
        return self

    @model_serializer(mode="wrap")
    def serialize_start_run(self, handler):
        value = handler(self)
        if self.background_of_run_id is None:
            value.pop("background_of_run_id", None)
        if self.background_delivery_of is None:
            value.pop("background_delivery_of", None)
        if self.continuation_of_run_id is None:
            value.pop("continuation_of_run_id", None)
            value.pop("continuation_instruction", None)
        return value


class RunCommand(StrictModel):
    """Base for commands that mutate an existing Run with optimistic CAS."""

    run_id: Identifier
    idempotency_key: Identifier
    expected_revision: int = Field(ge=0)


class PauseRun(RunCommand):
    reason: str = "user_requested"


class ResumeRun(RunCommand):
    suspension_id: Identifier
    expected_suspension_revision: int = Field(ge=0)


class CancelRun(RunCommand):
    reason: str = "user_requested"


class SteerRun(StrictModel):
    """Append input to an active Turn, independently of execution revisions."""

    run_id: Identifier
    idempotency_key: Identifier
    expected_turn_id: Identifier
    input: tuple[InputItem, ...]
    mode: str = "queue_next_step"
    # Accepted for older callers; inbox appends do not use execution CAS.
    expected_revision: int | None = Field(default=None, ge=0)


BACKGROUND_NEXT_TURN = "background-next-turn"


class SteerInboxStatus(str, Enum):
    PENDING = "pending"
    APPLIED = "applied"
    REJECTED = "rejected"


class SteerInboxEntry(StrictModel):
    steer_id: Identifier
    run_id: Identifier
    expected_turn_id: Identifier
    inbox_sequence: int = Field(ge=1)
    input: tuple[InputItem, ...]
    mode: str
    status: SteerInboxStatus = SteerInboxStatus.PENDING
    created_at: datetime
    applied_at: datetime | None = None
    rejected_at: datetime | None = None
    rejection_reason: str | None = None


class ReplyInteraction(RunCommand):
    """Resolve a persisted runtime request, not create a conversational Run."""

    suspension_id: Identifier
    interaction_id: Identifier
    expected_suspension_revision: int = Field(ge=0)
    expected_interaction_revision: int = Field(ge=0)
    decision: str
    payload: dict[str, Any] = Field(default_factory=dict)


class CommandReceipt(StrictModel):
    """Immediate command acceptance; later execution facts arrive as events."""

    command_id: Identifier
    decision: CommandDecision
    target_id: Identifier | None = None
    current_revision: int | None = Field(default=None, ge=0)
    result: dict[str, Any] | None = None
    error: RuntimeErrorInfo | None = None

    @model_validator(mode="after")
    def validate_decision(self) -> "CommandReceipt":
        if self.decision == CommandDecision.REJECTED and self.error is None:
            raise ValueError("rejected command requires error")
        if self.decision != CommandDecision.REJECTED and self.error is not None:
            raise ValueError("accepted or duplicate command cannot contain error")
        return self
