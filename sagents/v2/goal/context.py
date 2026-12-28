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
from sagents.v2.i18n import tr
from sagents.v2.prompt_i18n import run_prompt_language

from .state import GoalStateService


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
            if state.blocked:
                status = "blocked"
                instructions = tr("goal.blocked_explanation", language)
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
        if state is not None and (state.completed or state.blocked):
            # A settled goal bypasses the judge. Text in the tool-calling response
            # precedes the result, so collect one user-facing reply afterwards.
            blocked = state.blocked
            status = state.status
            summary = state.blocked_summary if blocked else state.completion_summary
            needs_tool_result = any(
                call.name != "turn_status" for call in context.response.tool_calls
            )
            if needs_tool_result or not context.response.text.strip():
                return ContinuationDecision(
                    action=ContinuationAction.CONTINUE_STEP,
                    reason_code="goal.explanation_required",
                    reason=tr(
                        "goal.blocked_explanation" if blocked else "goal.explanation_required",
                        context.language,
                    ),
                    metadata={"goal_status": status, "goal_summary": summary},
                )
            return ContinuationDecision(
                action=ContinuationAction.COMPLETE_RUN,
                reason_code="goal.blocked" if blocked else "goal.complete",
                reason=summary if blocked and summary else tr("goal.complete_reason", context.language),
                metadata={"goal_status": status},
            )

        decision = await self.base.decide(context)
        # A verified handoff releases only the foreground Run. The delivery
        # Run resumes this same goal and still has to satisfy the goal gate.
        if context.judge_phase == "handoff" and decision.reason_code == "judge.delegated":
            return decision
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
