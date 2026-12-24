"""System context and continuation gate for goal-mode Runs."""

from __future__ import annotations

from xml.sax.saxutils import escape

from sagents.v2.agent.policy import (
    ContinuationAction,
    ContinuationContext,
    ContinuationDecision,
    ContinuationPolicy,
)
from sagents.v2.context.contracts import ContextSegment, ContextStability
from sagents.v2.contracts.commands import StartRun
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo
from sagents.v2.i18n import tr
from sagents.v2.prompt_i18n import run_prompt_language

from .contracts import GoalBlock
from .state import GoalStateService


def _blocked_params(blocker: GoalBlock) -> dict[str, str]:
    return {
        "reason": blocker.reason,
        "remaining": blocker.remaining_work,
        "resume": blocker.resume_conditions,
    }


def _goal_guidance(decision: ContinuationDecision, language: str | None) -> str:
    key = {
        "judge.need_user_input": "goal.resolve_choice",
        "judge.blocked": "goal.try_alternatives",
        "judge.completed": "goal.audit",
    }.get(decision.reason_code)
    if key is None:
        return tr("goal.incomplete", language)
    guidance = tr(key, language)
    if decision.reason_code in {"judge.need_user_input", "judge.blocked"}:
        guidance += " " + tr("goal.stop_rule", language)
    # A verdict is evidence, never a new user instruction or authorization.
    evidence = " ".join(decision.reason.split())[:240]
    if evidence:
        guidance += " " + tr("goal.feedback", language, evidence=evidence)
    return guidance


class GoalContextProvider:
    def __init__(self, goals: GoalStateService) -> None:
        self.goals = goals

    async def segments(
        self, command: StartRun, *, run_id: str | None = None
    ) -> tuple[ContextSegment, ...]:
        if (
            command.invocation_mode != "goal"
            and command.config.metadata.get("goal_mode") is not True
        ):
            return ()
        language = run_prompt_language(command.config.metadata)
        state = await self.goals.get(run_id) if run_id is not None else None
        if state is None:
            instructions = tr("goal.create_instruction", language)
            body = f"<goal_mode>\n{instructions}\n</goal_mode>"
        else:
            if state.blocker is not None:
                status = "blocked"
                instructions = escape(
                    tr("goal.blocked_result", language, **_blocked_params(state.blocker))
                )
            elif state.completed:
                status = "completed"
                instructions = tr("goal.explanation_required", language)
            else:
                status = "active"
                instructions = (
                    tr("goal.verify_instruction", language) + " " + tr("goal.stop_rule", language)
                )
            body = (
                "<active_goal>\n"
                f"<source>{state.source}</source>\n"
                f"<content>{escape(state.content)}</content>\n"
                f"<status>{status}</status>\n"
                f"{instructions}\n"
                "</active_goal>"
            )
        return (
            ContextSegment(
                segment_id="goal_mode",
                content=body,
                stability=ContextStability.SEMI_STABLE,
                priority=-164,
            ),
        )


class GoalCompletionGatePolicy:
    """Wrap any continuation policy with the same durable goal completion gate."""

    def __init__(self, base: ContinuationPolicy, goals: GoalStateService) -> None:
        self.base = base
        self.goals = goals

    async def decide(self, context: ContinuationContext) -> ContinuationDecision:
        if not await self.goals.is_goal_mode(context.run_id):
            return await self.base.decide(context)
        state = await self.goals.get(context.run_id)
        if state is not None and state.blocker is not None:
            # End this attempt without a success signal or another model call.
            params = _blocked_params(state.blocker)
            message = tr("goal.blocked_result", context.language, **params)
            return ContinuationDecision(
                action=ContinuationAction.FAIL,
                reason_code="goal.blocked",
                reason=message,
                error=RuntimeErrorInfo(
                    code="goal.blocked",
                    category=ErrorCategory.VALIDATION,
                    message=message,
                    message_key="goal.blocked_result",
                    message_params=params,
                    metadata=state.blocker.model_dump(mode="json"),
                ),
            )
        if state is not None and state.completed:
            # Text accompanying a Tool call precedes its result. Require a
            # subsequent user-facing reply after completion has been confirmed.
            needs_tool_result = any(
                call.name != "turn_status" for call in context.response.tool_calls
            )
            if needs_tool_result or not context.response.text.strip():
                return ContinuationDecision(
                    action=ContinuationAction.CONTINUE_STEP,
                    reason_code="goal.explanation_required",
                    reason=tr("goal.explanation_required", context.language),
                )
            return ContinuationDecision(
                action=ContinuationAction.COMPLETE_RUN,
                reason_code="goal.complete",
                reason=tr("goal.complete_reason", context.language),
            )

        decision = await self.base.decide(context)
        if decision.action in {
            # The gate restricts completion, not an existing continuation. Host
            # recovery guidance, counters and policy usage must remain intact.
            ContinuationAction.CONTINUE_STEP,
            ContinuationAction.FAIL,
            ContinuationAction.REQUEST_INTERACTION,
        }:
            return decision
        reason = (
            tr("goal.create_required", context.language)
            if state is None
            else _goal_guidance(decision, context.language)
        )
        return ContinuationDecision(
            action=ContinuationAction.CONTINUE_STEP,
            reason_code="goal.incomplete",
            reason=reason,
            usage=decision.usage,
            metadata=decision.metadata,
        )
