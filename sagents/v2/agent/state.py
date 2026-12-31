"""Serializable working state for pausing and resuming the Agent Loop."""

from __future__ import annotations

from enum import Enum
from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter

from sagents.v2.model.contracts import ModelMessage
from sagents.v2.runtime.session.write_format import LEGACY_SESSION_WRITES
from sagents.v2.contracts.model_recovery import ModelRecoveryState
from sagents.v2.agent.policy.tool_policy import ToolPolicyDecision
from sagents.v2.tool.contracts import ToolCall
from sagents.v2.contracts.common import Identifier, StrictModel


class AgentLoopCheckpointState(StrictModel):
    """Control state needed to resume without replaying a completed side effect.

    `messages` is live in-process working state only. New checkpoint payloads
    exclude it and store `ledger_digest`; resume reconstructs messages from
    canonical completed Item events and verifies that digest. The optional field
    remains readable solely so pre-v2 checkpoint payloads can be recovered.
    """

    skill_state: dict | None = None
    state_version: str = "2"
    # Running checkpoints are safe restart boundaries, not unresolved human
    # interactions. Legacy/suspension checkpoints retain their existing codec.
    execution_checkpoint: bool = False
    turn_id: Identifier
    step_number: int = Field(ge=1)
    messages: tuple[ModelMessage, ...] = ()
    ledger_digest: str | None = None
    # Older checkpoints hashed a ledger without terminal failure reports.
    history_includes_failures: bool = not LEGACY_SESSION_WRITES
    # Present only for SQL-selected, size-limited history windows. Legacy
    # checkpoints still verify the original full ledger against their hash.
    storage_history_base: tuple[ModelMessage, ...] | None = None
    recovery_run_prefix: tuple[ModelMessage, ...] | None = None
    pending_tool_call: ToolCall | None = None
    # The following fields form one resumable tool barrier. They identify
    # whether the Run paused before authorization or because the external side
    # effect may have happened but its result is uncertain.
    pending_tool_policy: ToolPolicyDecision | None = None
    pending_tool_phase: str | None = None
    pending_tool_step_id: Identifier | None = None
    pending_tool_error: dict | None = None
    pending_tool_result: dict | None = None
    pending_child_interactions: tuple[dict, ...] = ()
    # Resume the unfinished response before asking the model for another one.
    # Calls/results remain authoritative in the canonical Item ledger.
    pending_response_step_id: Identifier | None = None
    pending_response_finish_reason: str = "tool_calls"
    pending_response_has_message: bool = True
    pending_response_system_requirements: str = ""
    pending_response_system_layout: tuple[tuple[str, int], ...] = ()
    pending_response_tool_names: tuple[str, ...] = ()
    background_task_ids: tuple[Identifier, ...] = ()
    pending_questionnaire_completed: bool = False
    retry_model_step: bool = False
    model_recovery: ModelRecoveryState = Field(default_factory=ModelRecoveryState)
    rejected_input_characters: int | None = None
    provider_retry_attempts: int = Field(default=0, ge=0)
    provider_retry_at: datetime | None = None
    automatic_resume_at: datetime | None = None
    automatic_resume_reason: str | None = None
    stage_number: int = Field(default=1, ge=1)
    # Run-wide recovery budget, persisted before another inference is sent.
    model_argument_recovery_attempts: int = Field(default=0, ge=0)
    # V1 LLM-Judge continuation requires the next direct model response to use
    # a Tool and injects the Judge reason only into that inference request.
    force_tool_choice_required_next: bool = False
    pending_continuation_reason: str | None = None
    goal_reply_summary: str | None = None
    # A Flow boundary is a one-shot host signal. It remains checkpointed while
    # tools run or the Run is suspended, then is consumed by FlowBoundaryRule.
    pending_flow_boundary: Literal["complete_node", "continue_node"] | None = None
    # Run-scoped Tool projection state. Persisting exact names makes
    # tool_expand_tools survive suspension and process restart.
    expanded_tool_names: tuple[str, ...] = ()
    # Private capability revisions must survive pause/restart alongside this Run.
    self_configuration_revision: int | None = None
    # Completed text and settled tool results have separate fingerprints.
    # Keep them across checkpoints so a worker restart does not reset detection.
    response_fingerprints: tuple[str, ...] = ()
    inspection_evidence: tuple[str, ...] = ()
    no_progress_steps: int = Field(default=0, ge=0)
    total_input_tokens: int = Field(default=0, ge=0)
    total_output_tokens: int = Field(default=0, ge=0)


class PendingToolPhase(str, Enum):
    APPROVAL = "approval"
    DELEGATION_INTERACTION = "delegation_interaction"
    RECONCILIATION = "reconciliation"


class NoPendingBarrier(StrictModel):
    kind: Literal["none"] = "none"


class ModelRetryBarrier(StrictModel):
    kind: Literal["model_retry"] = "model_retry"


class ToolBarrierState(StrictModel):
    kind: Literal["tool"] = "tool"
    call: ToolCall
    policy: ToolPolicyDecision | None = None
    phase: PendingToolPhase | None = None
    step_id: Identifier | None = None
    error: dict | None = None
    result: dict | None = None
    child_interactions: tuple[dict, ...] = ()


PendingBarrierState = Annotated[
    NoPendingBarrier | ModelRetryBarrier | ToolBarrierState,
    Field(discriminator="kind"),
]
_PENDING_ADAPTER = TypeAdapter(PendingBarrierState)


class AgentLoopCheckpointCodec:
    """Encode v4 recovery reservations/barriers and read legacy checkpoints."""

    version = "agent-loop/4"

    @staticmethod
    def encode(
        state: AgentLoopCheckpointState, *, ledger_digest: str, include_history_base: bool = True,
    ) -> dict:
        excluded = {
            "messages",
            "pending_tool_call",
            "pending_tool_policy",
            "pending_tool_phase",
            "pending_tool_step_id",
            "pending_tool_error",
            "pending_tool_result",
            "pending_child_interactions",
            "retry_model_step",
            "recovery_run_prefix",
        }
        if not state.history_includes_failures:
            excluded.add("history_includes_failures")
        if state.goal_reply_summary is None:
            excluded.add("goal_reply_summary")
        if not include_history_base:
            excluded.add("storage_history_base")
        payload = state.model_dump(mode="json", exclude=excluded)
        if not state.pending_response_system_layout:
            payload.pop("pending_response_system_layout", None)
        payload["state_version"] = "4"
        payload["ledger_digest"] = ledger_digest
        if state.storage_history_base is None:
            payload.pop("storage_history_base", None)
        elif state.pending_response_step_id is None and state.pending_tool_call is None:
            # Only simple safe points can resume from a saved current-Run
            # prefix. Larger current Runs retain event-verifying recovery.
            base_count = len(state.storage_history_base)
            if (0 <= len(state.messages) - base_count <= 128
                    and state.messages[:base_count] == state.storage_history_base):
                encoded = []
                size = 0
                for message in state.messages[base_count:]:
                    size += len(message.model_dump_json().encode())
                    if size > 256 * 1024:
                        break
                    encoded.append(message.model_dump(mode="json"))
                if size <= 256 * 1024:
                    payload["recovery_run_prefix"] = encoded
        if state.pending_tool_call is not None:
            pending: PendingBarrierState = ToolBarrierState(
                call=state.pending_tool_call,
                policy=state.pending_tool_policy,
                phase=(
                    PendingToolPhase(state.pending_tool_phase)
                    if state.pending_tool_phase is not None
                    else None
                ),
                step_id=state.pending_tool_step_id,
                error=state.pending_tool_error,
                result=state.pending_tool_result,
                child_interactions=state.pending_child_interactions,
            )
        elif state.retry_model_step:
            pending = ModelRetryBarrier()
        else:
            pending = NoPendingBarrier()
        payload["pending"] = pending.model_dump(mode="json")
        return payload

    @staticmethod
    def decode(payload: dict) -> AgentLoopCheckpointState:
        payload = dict(payload)
        payload.setdefault("history_includes_failures", False)
        if "model_recovery" not in payload:
            transient = int(payload.get("provider_retry_attempts") or 0)
            arguments = int(payload.get("model_argument_recovery_attempts") or 0)
            payload["model_recovery"] = ModelRecoveryState(
                counts={"transient": transient, "arguments": arguments},
                episode_requests=transient + arguments, run_requests=transient + arguments,
            ).model_dump(mode="json")
        if str(payload.get("state_version") or "1") not in {"3", "4"}:
            return AgentLoopCheckpointState.model_validate(payload)
        pending = _PENDING_ADAPTER.validate_python(payload.get("pending", {"kind": "none"}))
        flattened = {key: value for key, value in payload.items() if key != "pending"}
        if isinstance(pending, ToolBarrierState):
            flattened.update(
                {
                    "pending_tool_call": pending.call,
                    "pending_tool_policy": pending.policy,
                    "pending_tool_phase": (
                        pending.phase.value if pending.phase is not None else None
                    ),
                    "pending_tool_step_id": pending.step_id,
                    "pending_tool_error": pending.error,
                    "pending_tool_result": pending.result,
                    "pending_child_interactions": pending.child_interactions,
                }
            )
        elif isinstance(pending, ModelRetryBarrier):
            flattened["retry_model_step"] = True
        return AgentLoopCheckpointState.model_validate(flattened)


__all__ = [
    "AgentLoopCheckpointCodec",
    "AgentLoopCheckpointState",
    "ModelRetryBarrier",
    "NoPendingBarrier",
    "PendingBarrierState",
    "PendingToolPhase",
    "ToolBarrierState",
]
