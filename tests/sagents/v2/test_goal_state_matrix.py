
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from sagents.v2.agent.policy.continuation import ContinuationPolicy
    from sagents.v2.goal.state import GoalStateReader
    from sagents.v2.tool.official.runtime import OfficialToolRuntime

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sagents.v2.contracts.common import utc_now
from sagents.v2.contracts.events import (
    ContinuationEventData,
    ItemEventData,
    ToolEventData,
)
from sagents.v2.contracts.items import ItemSnapshot, ItemStatus, ToolCallItemData
from sagents.v2.contracts.run_state import RunState
from sagents.v2.goal.contracts import GoalBlock, GoalState
from sagents.v2.goal.state import GoalStateService
from sagents.v2.goal.context import GoalCompletionGatePolicy
from sagents.v2.agent.policy import ContinuationAction, ContinuationContext
from sagents.v2.model.contracts import ModelResponse, ModelToolCall
from sagents.v2.tool.official.planning import PlanningTools
from sagents.v2.i18n import tr


def tool_events(run_id, name, arguments, *, succeeded=True):
    call_id = f"{run_id}_{name}_{arguments.get('status', 'call')}"
    item = ItemSnapshot(
        item_id=call_id,
        run_id=run_id,
        status=ItemStatus.COMPLETED,
        created_at=utc_now(),
        updated_at=utc_now(),
        data=ToolCallItemData(
            tool_call_id=call_id, tool_name=name, arguments=arguments
        ),
    )
    events = [
        SimpleNamespace(
            type="item.completed",
            data=ItemEventData(operation="completed", item=item),
        )
    ]
    if succeeded:
        events.append(
            SimpleNamespace(
                type="tool.call.succeeded",
                data=ToolEventData(
                    tool_call_id=call_id, tool_name=name, state="completed"
                ),
            )
        )
    return events


def questionnaire_boundary(reason_code="tool.questionnaire_ready"):
    return SimpleNamespace(
        type="continuation.decided",
        data=ContinuationEventData(
            action="complete_run",
            reason_code=reason_code,
            reason="Awaiting an answer",
            decision_hash="test",
        ),
    )


class Journal:
    def __init__(self):
        self.runs = {}
        self.commands = {}
        self.events = {}
        self.sessions = {}

    def add(self, run_id, mode, events=(), *, state=RunState.COMPLETED, session="s"):
        history = self.sessions.setdefault(session, [])
        self.runs[run_id] = SimpleNamespace(
            session_id=session,
            base_session_sequence=len(history),
            state=state,
        )
        self.commands[run_id] = SimpleNamespace(
            invocation_mode=mode,
            background_delivery_of=None,
            background_of_run_id=None,
            config=SimpleNamespace(metadata={}),
        )
        self.events[run_id] = tuple(events)
        history.append(SimpleNamespace(run_id=run_id))

    async def get_run(self, run_id):
        return self.runs[run_id]

    async def get_start_command(self, run_id):
        return self.commands[run_id]

    async def read_events(self, run_id):
        return self.events[run_id]

    async def read_session_events(self, session_id, *, limit):
        return self.sessions[session_id][:limit]


@pytest.mark.parametrize("reason_code", ["tool.questionnaire_ready", "questionnaire.ready", "judge.inline_questionnaire"])
@pytest.mark.asyncio
async def test_approved_plan_survives_questionnaire_chain_and_ignores_future_runs(reason_code):
    journal = Journal()
    journal.add(
        "plan", "plan", tool_events("plan", "goal_submit", {"content": "Ship it"})
    )
    journal.add("question1", "goal", [questionnaire_boundary(reason_code)])
    journal.add("question2", "goal", [questionnaire_boundary(reason_code)])
    journal.add("answer", "goal")
    journal.add(
        "future",
        "goal",
        tool_events("future", "goal_submit", {"content": "Other task"}),
    )
    state = await GoalStateService(cast('GoalStateReader', journal)).get("answer")
    assert state is not None and state.content == "Ship it"
    assert state.source == "plan" and state.created_tool_call_id == "plan"
    assert not state.completed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boundary",
    [
        "completed_goal",
        "cancelled",
        "failed",
        "normal_mode",
        "plan_mode",
        "different_session",
        "different_finish",
        "unsuccessful_submit",
    ],
)
async def test_goal_is_not_inherited_across_unrelated_boundaries(boundary):
    journal = Journal()
    events = tool_events(
        "first",
        "goal_submit",
        {"content": "Original task"},
        succeeded=boundary != "unsuccessful_submit",
    )
    if boundary == "completed_goal":
        events += tool_events("first", "goal_complete", {"summary": "Verified"})
    if boundary != "different_finish":
        events.append(questionnaire_boundary())
    journal.add(
        "first",
        "goal",
        events,
        state={"cancelled": RunState.CANCELLED, "failed": RunState.FAILED}.get(
            boundary,
            RunState.COMPLETED,
        ),
    )
    if boundary in {"normal_mode", "plan_mode"}:
        journal.add("intervening", boundary.removesuffix("_mode"))
    journal.add(
        "answer", "goal", session="other" if boundary == "different_session" else "s"
    )
    assert await GoalStateService(cast('GoalStateReader', journal)).get("answer") is None


@pytest.mark.asyncio
async def test_exiting_goal_mode_does_not_inherit_questionnaire_goal():
    journal = Journal()
    journal.add(
        "first",
        "goal",
        [
            *tool_events("first", "goal_submit", {"content": "Original task"}),
            questionnaire_boundary(),
        ],
    )
    journal.add("answer", "normal")
    journal.read_session_events = AsyncMock(
        side_effect=AssertionError("must not inherit")
    )
    assert await GoalStateService(cast('GoalStateReader', journal)).get("answer") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name,text,expected",
    [
        ("goal_update", "调用 goal_update。", ContinuationAction.CONTINUE_STEP),
        ("goal_update", "", ContinuationAction.CONTINUE_STEP),
        ("file_read", "正在检查文件。", ContinuationAction.CONTINUE_STEP),
        (None, "", ContinuationAction.CONTINUE_STEP),
        (None, "已交付网页，完成代码检查。", ContinuationAction.COMPLETE_RUN),
        ("turn_status", "已交付网页，完成代码检查。", ContinuationAction.COMPLETE_RUN),
    ],
)
async def test_completed_goal_waits_for_post_tool_summary(tool_name, text, expected):
    goals = SimpleNamespace(
        is_goal_mode=AsyncMock(return_value=True),
        get=AsyncMock(return_value=GoalState(content="Ship", created_tool_call_id="submit", completed=True, completion_summary="Done")),
    )
    base = SimpleNamespace(decide=AsyncMock())
    response = ModelResponse(
        response_id="completion",
        text=text,
        tool_calls=(ModelToolCall(tool_call_id="call", name=tool_name, arguments={}),)
        if tool_name
        else (),
        finish_reason="tool_calls" if tool_name else "stop",
    )
    decision = await GoalCompletionGatePolicy(cast('ContinuationPolicy', base), cast('GoalStateService', goals)).decide(
        ContinuationContext(
            run_id="run", step_number=2, max_steps=10, response=response
        )
    )
    assert decision.action == expected
    base.decide.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("completed", [False, True])
async def test_goal_update_returns_summary_guidance_including_repeated_call(
    completed,
):
    state = SimpleNamespace(
        completed=completed,
        blocked=False,
        content="Deliver the page",
        completion_summary="Saved summary",
    )
    goals = SimpleNamespace(
        is_goal_mode=AsyncMock(return_value=True), get=AsyncMock(return_value=state)
    )
    invocation = SimpleNamespace(
        call=SimpleNamespace(owner_run_id="run"),
        request_context=SimpleNamespace(language="zh"),
    )
    result = await PlanningTools(
        cast('OfficialToolRuntime', SimpleNamespace(goal_state_service=goals))
    ).goal_update("completed", invocation, summary="Verified summary")
    assert result["summary"] == ("Saved summary" if completed else "Verified summary")
    assert result["next_step"] == tr("goal.explanation_required", "zh")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,state",
    [("goal", None), ("goal", GoalState(content="Ship", created_tool_call_id="submit")), ("plan", None)],
)
@pytest.mark.parametrize("action", list(ContinuationAction))
async def test_completion_gate_preserves_host_decisions_and_only_blocks_completion(
    mode, state, action
):
    from sagents.v2.agent.policy import ContinuationDecision, InteractionDraft
    from sagents.v2.contracts.items import UsageSummary
    from sagents.v2.plan import PlanCompletionGatePolicy

    original = ContinuationDecision(
        action=action,
        reason_code="host.recovery",
        reason="Change the failed approach; attempt 2 of 3.",
        metadata={"host_autonomous_replan": True, "recovery_attempt": 2},
        usage=UsageSummary(input_tokens=13, output_tokens=5, cost=0.01),
        interaction=InteractionDraft(
            interaction_type="recovery", allowed_decisions=("submit",)
        )
        if action == ContinuationAction.REQUEST_INTERACTION
        else None,
    )
    base = SimpleNamespace(decide=AsyncMock(return_value=original))
    goals = SimpleNamespace(
        is_goal_mode=AsyncMock(return_value=mode == "goal"),
        is_plan_mode=AsyncMock(return_value=mode == "plan"),
        get=AsyncMock(return_value=state),
    )
    gate = GoalCompletionGatePolicy if mode == "goal" else PlanCompletionGatePolicy
    decision = await gate(cast('ContinuationPolicy', base), cast('GoalStateService', goals)).decide(
        ContinuationContext(
            run_id="r",
            step_number=2,
            max_steps=10,
            response=ModelResponse(
                response_id="response", text="I am done", finish_reason="stop"
            ),
        )
    )
    assert decision.usage == original.usage
    assert decision.metadata == original.metadata
    if action in {
        ContinuationAction.CONTINUE_STEP,
        ContinuationAction.FAIL,
        ContinuationAction.REQUEST_INTERACTION,
    }:
        assert decision is original
    else:
        assert decision.action == ContinuationAction.CONTINUE_STEP
        assert decision.reason_code == (
            "goal.incomplete" if mode == "goal" else "plan.required"
        )
        assert decision.reason != original.reason
    base.decide.assert_awaited_once()


@pytest.mark.asyncio
async def test_goal_update_blocked_requires_active_goal_and_valid_evidence():
    invocation = SimpleNamespace(call=SimpleNamespace(owner_run_id="run"), request_context=SimpleNamespace(language="en"))
    active = GoalState(content="Deliver", created_tool_call_id="submit")
    blocker = GoalBlock(
        reason="No permission", attempted_alternatives=(),
        remaining_work="Publish", resume_conditions="Grant permission",
    )
    goals = SimpleNamespace(
        is_goal_mode=AsyncMock(return_value=False), get=AsyncMock(return_value=active)
    )
    tools = PlanningTools(
        cast("OfficialToolRuntime", SimpleNamespace(goal_state_service=goals))
    )
    args = {"summary": "  Need permission to publish.  "}
    with pytest.raises(ValueError, match="only in goal mode"):
        await tools.goal_update("blocked", invocation=invocation, **args)
    goals.is_goal_mode.return_value = True
    for invalid in (
        {"status": "paused", "summary": "Waiting"},
        {"status": "completed", "summary": "  "},
        {"status": "blocked", "summary": "  "},
        {"status": "blocked", "summary": None},
    ):
        with pytest.raises(ValueError):
            await tools.goal_update(invocation=invocation, **invalid)
    result = await tools.goal_update("blocked", invocation=invocation, **args)
    assert result == {
        "status": "blocked", "summary": args["summary"].strip(),
        "next_step": tr("goal.blocked_explanation", "en"),
    }
    for state in (
        None,
        active.model_copy(update={"completed": True}),
        active.model_copy(update={"blocker": blocker}),
    ):
        goals.get.return_value = state
        with pytest.raises(ValueError):
            await tools.goal_update("blocked", invocation=invocation, **args)
    with pytest.raises(ValueError, match="blocked"):
        await tools.goal_update("completed", invocation, summary="Verified")


@pytest.mark.asyncio
@pytest.mark.parametrize("succeeded", [False, True])
@pytest.mark.parametrize("legacy", [True, False])
async def test_goal_replay_respects_first_successful_terminal_call(succeeded, legacy):
    journal = Journal()
    journal.add("run", "goal", [
        *tool_events("run", "goal_submit", {"content": "Original task"}),
        *tool_events("run", "goal_blocked" if legacy else "goal_update", {
            **({} if legacy else {"status": "blocked"}),
            "reason": "Missing license", "attempted_alternatives": [],
            "remaining_work": "Publish", "resume_conditions": "Get license",
        }, succeeded=succeeded),
        *tool_events("run", "goal_complete" if legacy else "goal_update", {
            **({} if legacy else {"status": "completed"}), "summary": "Verified",
        }),
    ])
    state = await GoalStateService(cast("GoalStateReader", journal)).get("run")
    assert state and state.blocked == succeeded and state.completed != succeeded
    if succeeded:
        assert state.blocker and state.blocker.resume_conditions == "Get license"
        assert state.blocked_summary and "Missing license" in state.blocked_summary
        assert state.status == "blocked"


@pytest.mark.asyncio
async def test_verified_fibre_handoff_releases_run_but_delivery_keeps_goal():
    from sagents.v2.agent.policy import ContinuationDecision

    journal = Journal()
    journal.add("root", "goal", tool_events("goal", "goal_submit", {"content": "Verify the report"}))
    journal.add("worker", "background", session="child")
    journal.commands["worker"].background_of_run_id = "root"
    journal.add("chat", "normal")
    journal.add("delivery", "goal")
    journal.commands["delivery"].background_delivery_of = "worker"
    goals = GoalStateService(cast("GoalStateReader", journal))
    verdict = ContinuationDecision(action=ContinuationAction.COMPLETE_RUN,
                                   reason_code="judge.delegated", reason="Accepted")
    base = SimpleNamespace(decide=AsyncMock(return_value=verdict))
    gate = GoalCompletionGatePolicy(cast("ContinuationPolicy", base), goals)
    context = ContinuationContext(
        run_id="root", step_number=2, max_steps=10,
        background_phase="handoff", background_task_ids=("worker",),
        response=ModelResponse(response_id="r", text="Accepted", finish_reason="stop"),
    )
    assert await gate.decide(context) is verdict
    goal = await goals.get("delivery")
    assert goal and goal.status == "active" and goal.content == "Verify the report"
    base.decide.return_value = verdict.model_copy(update={"reason_code": "judge.completed"})
    result = await gate.decide(context.model_copy(update={"run_id": "delivery", "background_phase": "delivery"}))
    assert result.reason_code == "goal.incomplete"
    journal.add("other", "goal", session="different")
    journal.commands["other"].background_delivery_of = "worker"
    assert await goals.get("other") is None
