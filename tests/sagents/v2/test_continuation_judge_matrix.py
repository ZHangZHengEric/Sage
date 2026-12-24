from __future__ import annotations

from typing import Any, cast

from sagents.v2.model.provider import ModelProvider

import asyncio
import json

import pytest

from sagents.v1.prompts.simple_agent_prompts import task_complete_template
from sagents.v2.agent.policy import (
    ContinuationAction,
    ContinuationContext,
    ExplicitStatusContinuationPolicy,
    HybridContinuationPolicy,
    InteractionDraft,
    LLMContinuationJudge,
    LLMJudgeContinuationPolicy,
)
from sagents.v2.agent.policy.plugins.continuation import CompositeContinuationPolicy
from sagents.v2.agent.policy.plugins.judge.prompts import LEGACY_V1_TASK_COMPLETE_TEMPLATE
from sagents.v2.contracts.items import JsonBlock, TextBlock, UsageSummary
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.model import (
    ModelEventKind,
    ModelMessage,
    ModelResponse,
    ModelStreamEvent,
    ModelToolCall,
)
from sagents.v2.testing.plugins.scripted_model import (
    ScriptedModelProvider,
    ScriptedModelStep,
)


def _response(text: str = "Work is complete.", *, tools=()) -> ModelResponse:
    return ModelResponse(
        response_id="main_response",
        text=text,
        tool_calls=tools,
        finish_reason="tool_calls" if tools else "stop",
    )


def _context(**updates) -> ContinuationContext:
    values: dict[str, Any] = {
        "run_id": "run_1",
        "step_number": 1,
        "max_steps": 10,
        "response": _response(),
        "language": "en",
        "agent_system_requirements": "Create files only after verification.",
        "available_tools": ("file_write", "todo_write"),
        "ledger": (
            ModelMessage(role="user", content=(TextBlock(text="Create the report."),)),
            ModelMessage(
                role="assistant", content=(TextBlock(text="Work is complete."),)
            ),
        ),
    }
    values.update(updates)
    return ContinuationContext(**values)


def _judge_step(
    decision: str,
    *,
    reason: str = "The requested result is present.",
    usage: UsageSummary | None = None,
    assertion=None,
) -> ScriptedModelStep:
    return ScriptedModelStep(
        assertion=assertion,
        events=(
            ModelStreamEvent(
                kind=ModelEventKind.COMPLETED,
                response=ModelResponse(
                    response_id="judge_response",
                    text=json.dumps({"decision": decision, "reason": reason}),
                    finish_reason="stop",
                    usage=usage or UsageSummary(),
                ),
            ),
        ),
    )


class SlowModel:
    def stream(self, request):
        async def events():
            await asyncio.sleep(60)
            if False:
                yield None

        return events()


def test_v2_vendors_the_v1_judge_prompts_without_modification():
    assert LEGACY_V1_TASK_COMPLETE_TEMPLATE == task_complete_template


@pytest.mark.asyncio
async def test_llm_judge_uses_v1_prompt_contract_and_reports_usage():
    def assert_request(request):
        assert request.model_binding == "fast"
        assert request.max_output_tokens is None
        assert request.response_format == "json_object"
        assert request.response_schema is None
        assert request.tools == ()
        assert request.metadata == {
            "purpose": "continuation_judge",
            "implementation": "v1",
            "response_language": "en",
        }
        assert tuple(m.role for m in request.messages) == ("system", "user")
        assert "Create the report." not in request.messages[0].content[0].text
        assert "Create the report." in request.messages[1].content[0].text
        prompt = "\n".join(m.content[0].text for m in request.messages)
        assert "Apply the Todo invariant first" in prompt
        assert "Create the report." in prompt
        assert "Create files only after verification." in prompt
        assert '["file_write", "todo_write"]' in prompt
        assert "confidence" not in prompt

    model = ScriptedModelProvider(
        (
            _judge_step(
                "completed",
                usage=UsageSummary(input_tokens=17, output_tokens=5),
                assertion=assert_request,
            ),
        )
    )
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, model)))

    decision = await policy.decide(_context())

    assert decision.action == ContinuationAction.COMPLETE_RUN
    assert decision.reason_code == "judge.completed"
    assert decision.usage.input_tokens == 17
    assert decision.usage.output_tokens == 5
    assert decision.metadata == {"policy": "llm_judge", "implementation": "v1"}


@pytest.mark.asyncio
async def test_llm_judge_timeout_is_reported_by_selected_plugin():
    policy = LLMJudgeContinuationPolicy(
        LLMContinuationJudge(cast(ModelProvider, SlowModel()), timeout_seconds=0.01)
    )

    with pytest.raises(SageV2Error) as caught:
        await policy.decide(_context())

    assert caught.value.info.code == "agent.continuation.judge_timeout"
    assert caught.value.info.category == ErrorCategory.PROVIDER_TRANSIENT
    assert caught.value.info.metadata["plugin_id"] == (
        "sage.agent.continuation.llm-judge"
    )


@pytest.mark.asyncio
async def test_llm_judge_never_skips_an_unsettled_tool_result():
    model = ScriptedModelProvider(())
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, model)))
    context = _context(
        response=_response(
            "",
            tools=(
                ModelToolCall(tool_call_id="call_1", name="file_read", arguments={}),
            ),
        )
    )

    decision = await policy.decide(context)

    assert decision.reason_code == "tool.pending"
    assert model.requests == []


@pytest.mark.parametrize(
    ("verdict", "expected_action", "expected_code"),
    [
        ("continue", ContinuationAction.CONTINUE_STEP, "judge.continue"),
        (
            "need_user_input",
            ContinuationAction.COMPLETE_RUN,
            "judge.need_user_input",
        ),
        ("blocked", ContinuationAction.COMPLETE_RUN, "judge.blocked"),
    ],
)
@pytest.mark.asyncio
async def test_llm_judge_preserves_all_v1_decisions(
    verdict, expected_action, expected_code
):
    model = ScriptedModelProvider((_judge_step(verdict, reason="v1 reason"),))
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, model)))

    decision = await policy.decide(_context())

    assert decision.action == expected_action
    assert decision.reason_code == expected_code
    assert decision.reason == "v1 reason"
    assert "confidence" not in decision.metadata


@pytest.mark.asyncio
async def test_llm_judge_need_user_input_completes_without_interaction():
    model = ScriptedModelProvider(
        (_judge_step("need_user_input", reason="Choose the deployment target."),)
    )
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, model)))

    decision = await policy.decide(
        _context(response=_response("Which deployment target should I use?"))
    )

    assert decision.action == ContinuationAction.COMPLETE_RUN
    assert decision.reason_code == "judge.need_user_input"
    assert decision.interaction is None
    assert decision.metadata["completion_status"] == "need_user_input"
    assert decision.metadata["needs_user_input"] is True


@pytest.mark.parametrize("policy_type", [LLMJudgeContinuationPolicy, HybridContinuationPolicy])
@pytest.mark.asyncio
async def test_judge_blocked_completes_without_interaction(policy_type):
    model = ScriptedModelProvider((_judge_step("blocked", reason="Access is denied."),))
    policy = policy_type(LLMContinuationJudge(cast(ModelProvider, model)))

    decision = await policy.decide(_context(response=_response("Access is denied.")))

    assert decision.action == ContinuationAction.COMPLETE_RUN
    assert decision.reason_code == "judge.blocked"
    assert decision.reason == "Access is denied."
    assert decision.interaction is None
    assert decision.metadata["completion_status"] == "blocked"


@pytest.mark.asyncio
async def test_judge_blocked_requires_user_facing_explanation():
    model = ScriptedModelProvider((_judge_step("blocked", reason="Access is denied."),))
    judge = LLMContinuationJudge(cast(ModelProvider, model))

    decision = await judge.decide(_context(response=_response("")))

    assert decision.action == ContinuationAction.CONTINUE_STEP
    assert decision.reason_code == "judge.explanation_required"
    assert decision.interaction is None


@pytest.mark.parametrize("policy_type", [LLMJudgeContinuationPolicy, HybridContinuationPolicy, CompositeContinuationPolicy, ExplicitStatusContinuationPolicy])
@pytest.mark.asyncio
async def test_explicit_questionnaire_completes_without_interaction(policy_type):
    model = ScriptedModelProvider(())
    policy = (
        policy_type(LLMContinuationJudge(cast(ModelProvider, model)))
        if policy_type in {LLMJudgeContinuationPolicy, HybridContinuationPolicy}
        else policy_type()
    )
    questionnaire = InteractionDraft(
        interaction_type="questionnaire",
        allowed_decisions=("submit", "cancel"),
        payload={
            "title": "Choose a target",
            "questions": [
                {
                    "id": "target",
                    "type": "single",
                    "title": "Where should I deploy?",
                    "options": ["staging", "production"],
                }
            ],
            "source": "questionnaire_async",
        },
    )

    decision = await policy.decide(
        _context(
            response=_response(
                "",
                tools=(
                    ModelToolCall(
                        tool_call_id="questionnaire_1",
                        name="questionnaire_async",
                        arguments={"questions": []},
                    ),
                ),
            ),
            explicit_status="need_user_input",
            explicit_status_note="Choose a target",
            requested_interaction=questionnaire,
        )
    )

    assert decision.action == ContinuationAction.COMPLETE_RUN
    assert decision.reason_code == "questionnaire.ready"
    assert decision.interaction is None
    assert decision.metadata["questionnaire"] == questionnaire.payload
    assert decision.metadata["source"] == "explicit_questionnaire"
    assert model.requests == []


@pytest.mark.asyncio
async def test_llm_judge_repeated_plain_text_requests_recovery_guidance():
    ledger = (
        ModelMessage(role="user", content=(TextBlock(text="Find the questionnaire."),)),
        ModelMessage(role="assistant", content=(TextBlock(text="I checked here."),)),
        ModelMessage(role="assistant", content=(TextBlock(text="I checked there."),)),
        ModelMessage(
            role="assistant",
            content=(TextBlock(text="Which questionnaire do you mean?"),),
        ),
    )
    model = ScriptedModelProvider(
        (_judge_step("need_user_input", reason="The questionnaire is ambiguous."),)
    )
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, model)))

    decision = await policy.decide(
        _context(
            response=_response("Which questionnaire do you mean?"),
            ledger=ledger,
        )
    )

    assert decision.action == ContinuationAction.REQUEST_INTERACTION
    assert decision.reason_code == "judge.plain_text_no_progress"
    assert decision.interaction is not None
    assert decision.interaction.interaction_type == "loop_recovery"
    assert decision.interaction.payload["stop_reason"] == "plain_text_no_progress"
    assert model.requests == []


@pytest.mark.asyncio
async def test_judge_repair_preserves_unrecorded_billing_and_excludes_recorded_attempts():
    from sagents.v2.model.recovery_scope import RecoveryScope, recovery_scope

    first = UsageSummary(
        reported=True, input_tokens=7, output_tokens=1, models=("judge-a",),
        cost=0.25, provider_usage={"cache_creation_input_tokens": 4},
    )
    second = UsageSummary(
        reported=True, input_tokens=11, output_tokens=2, models=("judge-b",),
        cost=0.5, provider_usage={"cached_tokens": 3}, cached_input_tokens=3,
    )

    async def decide():
        model = ScriptedModelProvider((
            _judge_step("invalid", usage=first),
            _judge_step("completed", usage=second),
        ))
        return await LLMContinuationJudge(cast(ModelProvider, model)).decide(_context())

    usage = (await decide()).usage
    assert usage.models == ("judge-a", "judge-b")
    assert usage.cost == 0.75
    assert (usage.input_tokens, usage.cached_input_tokens, usage.output_tokens) == (18, 3, 3)
    assert usage.provider_usage["judge_attempts"] == [first.provider_usage, second.provider_usage]

    recorded = []

    async def record(usage):
        recorded.append(usage)

    with recovery_scope(RecoveryScope(record_failed_usage=record)):
        assert (await decide()).usage == second
    assert recorded == [first]


@pytest.mark.asyncio
async def test_llm_judge_invalid_output_stops_after_bounded_repairs():
    invalid = ScriptedModelStep(
        events=(
            ModelStreamEvent(
                kind=ModelEventKind.COMPLETED,
                response=ModelResponse(
                    response_id="invalid",
                    text="not-json",
                    finish_reason="stop",
                    usage=UsageSummary(input_tokens=3, output_tokens=1),
                ),
            ),
        )
    )
    model = ScriptedModelProvider((invalid, invalid, invalid))
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, model)))

    with pytest.raises(SageV2Error) as caught:
        await policy.decide(_context())
    assert caught.value.info.code == "model.structured_output_invalid"
    assert caught.value.info.metadata["usage"]["input_tokens"] == 9
    assert len(model.requests) == 3
    for index, request in enumerate(model.requests):
        assert [message.role for message in request.messages] == ["system", "user"]
        text = request.messages[1].content[0].text
        assert text.count("<latest_assistant_response>") == 1
        assert text.count("Return one JSON object with decision") == int(index > 0)


@pytest.mark.asyncio
async def test_llm_judge_empty_output_has_a_stable_non_parser_reason():
    empty = ScriptedModelStep(
        events=(
            ModelStreamEvent(
                kind=ModelEventKind.COMPLETED,
                response=ModelResponse(
                    response_id="empty",
                    text="",
                    finish_reason="stop",
                ),
            ),
        )
    )
    policy = LLMJudgeContinuationPolicy(
        LLMContinuationJudge(cast(ModelProvider, ScriptedModelProvider((empty, empty))))
    )

    with pytest.raises(SageV2Error) as caught:
        await policy.decide(_context())
    assert caught.value.info.code == "model.empty_semantic_response"
    assert caught.value.info.metadata["recovery"]["reason"] == "recovery_attempts_exhausted"
    assert "line 1 column 1" not in caught.value.info.message


@pytest.mark.asyncio
async def test_llm_judge_propagates_permanent_provider_rejection():
    rejected = ScriptedModelStep(
        events=(),
        error=RuntimeErrorInfo(
            code="model.provider_permanent",
            category=ErrorCategory.PROVIDER_PERMANENT,
            message="reasoning_effort rejected",
            provider_code="422",
            safe_to_resume=True,
        ),
    )
    model = ScriptedModelProvider((rejected,))
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, model)))

    with pytest.raises(SageV2Error) as caught:
        await policy.decide(_context())

    assert caught.value.info.code == "model.provider_permanent"
    assert caught.value.info.provider_code == "422"
    assert len(model.requests) == 1


@pytest.mark.asyncio
async def test_llm_judge_accepts_structured_verdict_from_reasoning_fallback():
    reasoning_only = ScriptedModelStep(
        events=(
            ModelStreamEvent(
                kind=ModelEventKind.COMPLETED,
                response=ModelResponse(
                    response_id="reasoning_only",
                    text="",
                    reasoning=(
                        '{"decision":"completed","reason":"Result is present."}'
                    ),
                    finish_reason="stop",
                ),
            ),
        )
    )
    policy = LLMJudgeContinuationPolicy(
        LLMContinuationJudge(cast(ModelProvider, ScriptedModelProvider((reasoning_only,))))
    )

    decision = await policy.decide(_context())

    assert decision.action == ContinuationAction.COMPLETE_RUN
    assert decision.reason_code == "judge.completed"


@pytest.mark.asyncio
async def test_llm_judge_applies_v1_authoritative_todo_invariant():
    todo_call = ModelToolCall(
        tool_call_id="todo_1",
        name="todo_write",
        arguments={"tasks": []},
    )
    ledger = (
        ModelMessage(role="user", content=(TextBlock(text="Build it."),)),
        ModelMessage(role="assistant", tool_calls=(todo_call,)),
        ModelMessage(
            role="tool",
            tool_call_id="todo_1",
            content=(
                JsonBlock(
                    value={
                        "status": "success",
                        "tasks": [{"id": "1", "content": "Build", "status": "pending"}],
                    }
                ),
            ),
        ),
        ModelMessage(role="assistant", content=(TextBlock(text="Done."),)),
    )

    def assert_request(request):
        assert "<current_todo_plan>" in request.messages[-1].content[0].text

    model = ScriptedModelProvider((_judge_step("completed", assertion=assert_request),))
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, model)))

    decision = await policy.decide(_context(ledger=ledger))

    assert decision.action == ContinuationAction.CONTINUE_STEP
    assert decision.reason == "authoritative Todo still has pending/in_progress items"


@pytest.mark.asyncio
async def test_llm_judge_v1_continuation_punctuation_skips_judge():
    model = ScriptedModelProvider(())
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, model)))

    decision = await policy.decide(
        _context(response=_response("Next:"), ledger=(_context().ledger[0],))
    )

    assert decision.reason_code == "judge.v1_must_continue"
    assert "force_tool_choice_required_next" not in decision.metadata
    assert model.requests == []


@pytest.mark.asyncio
async def test_hybrid_uses_explicit_status_without_calling_judge():
    model = ScriptedModelProvider(())
    policy = HybridContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, model)))

    decision = await policy.decide(_context(explicit_status="task_done"))

    assert decision.reason_code == "status.complete"
    assert model.requests == []


@pytest.mark.asyncio
async def test_hybrid_accepts_v1_judge_continuation():
    model = ScriptedModelProvider(
        (_judge_step("continue", reason="A required verification remains."),)
    )
    policy = HybridContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, model)))

    decision = await policy.decide(_context())

    assert decision.action == ContinuationAction.CONTINUE_STEP
    assert decision.reason_code == "judge.continue"
    assert decision.metadata["policy"] == "hybrid"


@pytest.mark.asyncio
async def test_hybrid_invalid_judge_output_cannot_complete_the_run():
    invalid = ScriptedModelStep(
        events=(
            ModelStreamEvent(
                kind=ModelEventKind.COMPLETED,
                response=ModelResponse(
                    response_id="invalid",
                    text="{}",
                    finish_reason="stop",
                ),
            ),
        )
    )
    model = ScriptedModelProvider((invalid, invalid, invalid))
    policy = HybridContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, model)))

    with pytest.raises(SageV2Error) as caught:
        await policy.decide(_context())
    assert caught.value.info.code == "model.structured_output_invalid"
    assert len(model.requests) == 3


@pytest.mark.asyncio
async def test_explicit_status_only_requests_guidance_at_step_limit():
    policy = ExplicitStatusContinuationPolicy()

    missing = await policy.decide(_context())
    exhausted = await policy.decide(_context(step_number=10))
    complete = await policy.decide(_context(explicit_status="task_done"))

    assert missing.reason_code == "status.required"
    assert exhausted.action == ContinuationAction.REQUEST_INTERACTION
    assert exhausted.reason_code == "status.missing_at_limit"
    assert exhausted.interaction is not None
    assert complete.reason_code == "status.complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason", ["length", "max_tokens", "max_output_tokens", "MAX_TOKENS"])
@pytest.mark.parametrize(
    "policy_name", ["deterministic", "explicit", "hybrid", "judge"]
)
async def test_truncated_text_continues_without_spending_a_judge_call(
    finish_reason, policy_name
):
    from sagents.v2.agent.policy.plugins.continuation import CompositeContinuationPolicy

    class UnexpectedJudge:
        async def decide(self, context):
            raise AssertionError("output-limit continuation needs no model judge")

    policies = {
        "deterministic": CompositeContinuationPolicy(),
        "explicit": ExplicitStatusContinuationPolicy(),
        "hybrid": HybridContinuationPolicy(cast('LLMContinuationJudge', UnexpectedJudge())),
        "judge": LLMJudgeContinuationPolicy(cast('LLMContinuationJudge', UnexpectedJudge())),
    }
    context = _context(
        response=_response("The remaining steps are:").model_copy(
            update={"finish_reason": finish_reason}
        )
    )
    decision = await policies[policy_name].decide(context)
    assert decision.action == ContinuationAction.CONTINUE_STEP
    assert decision.reason_code == "response.output_limit"
    assert "without repeating" in decision.reason
    limited = context.model_copy(update={"step_number": context.max_steps})
    assert (
        await policies[policy_name].decide(limited)
    ).action != ContinuationAction.CONTINUE_STEP


@pytest.mark.parametrize("policy_type", [LLMJudgeContinuationPolicy, HybridContinuationPolicy])
@pytest.mark.parametrize("text", [
    '<questionnaire title="Target" />',
    'Choose a target.\n```yiii-questionnaire\ntitle: Target\n```',
])
@pytest.mark.asyncio
async def test_inline_questionnaire_completes_without_interaction(policy_type, text):
    model = ScriptedModelProvider(())
    policy = policy_type(LLMContinuationJudge(cast(ModelProvider, model)))
    decision = await policy.decide(_context(response=_response(text), no_progress_steps=5, repeated_fingerprint_count=5))
    assert decision.action == ContinuationAction.COMPLETE_RUN
    assert decision.interaction is None
    assert decision.metadata["awaiting_user_input"] is True
    assert model.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("goal", [False, True])
async def test_judge_consumes_projected_history_and_preserves_canonical_task_and_todo(goal):
    from sagents.v2.context import (
        ContextSegment, ContextStability, DefaultContextAssembler, StaticContextProvider,
    )
    from sagents.v2.agent.engine import AgentLoopEngine
    from tests.sagents.v2.test_context_pipeline_matrix import command

    def msg(role, text, **kwargs):
        return ModelMessage(role=role, content=(TextBlock(text=text),), **kwargs)

    class Reducer:
        calls = 0

        async def reduce(self, messages, budget=None, *, scope=None):
            from sagents.v2.context import ContextProjection

            self.calls += 1
            systems = tuple(m for m in messages if m.role == "system")
            summary = msg("system", "<conversation_summary>Prior work</conversation_summary>",
                          metadata={"context_summary": True})
            return ContextProjection(
                messages=(*systems, summary, *messages[-3:]), source_message_count=len(messages)
            )

    reducer = Reducer()
    sections = [
        ("agent_instructions", "Review every clip"),
        ("available_skills", "unused catalog"),
        ("active_skill:review", "Keep <required> quality"),
        ("sandbox_environment", "private working directory"),
        ("background_tasks", "<active_background_tasks>job7</active_background_tasks>"),
    ]
    if goal:
        sections.append(("goal_mode", "<active_goal>Deliver film</active_goal>"))
    assembler = DefaultContextAssembler(
        providers=(StaticContextProvider(tuple(
            ContextSegment(segment_id=key, content=value, stability=ContextStability.STABLE)
            for key, value in sections
        )),), reducer=reducer,
    )
    ledger = (
        msg("user", "Previous unrelated request"),
        msg("user", "Original " + "x" * 2300 + " requirement"),
        ModelMessage(role="assistant", tool_calls=(
            ModelToolCall(tool_call_id="write", name="todo_write", arguments={}),
        )),
        ModelMessage(role="tool", tool_call_id="write", content=(
            JsonBlock(value={"tasks": [{"id": "one", "content": "Finish sound", "status": "pending"}]}),
        )),
        msg("assistant", "covered old evidence"),
        msg("user", "Also check pace", metadata={"steer_id": "correction"}),
        ModelMessage(role="assistant", tool_calls=(
            ModelToolCall(tool_call_id="check", name="inspect",
                          arguments={"item_id": "shot-8", "credential": "must not leak"}),
        )),
        ModelMessage(role="tool", tool_call_id="check", content=(
            JsonBlock(value={"data": "z" * 2000, "status": "failed"}),
        )),
    )
    view = await assembler.prepare_messages(command(), ledger)
    final = "Final answer " + "f" * 5000 + " END"
    view = (
        *view,
        msg("developer", "hidden index", metadata={"runtime_tool_index": True}),
        msg("user", "internal reminder", metadata={"runtime_continuation_guidance": True}),
    )
    context = _context(
        ledger=(*ledger, msg("assistant", final)), response=_response(final),
        projected_messages=view,
        agent_system_requirements=AgentLoopEngine._system_requirements(view),
        system_layout=AgentLoopEngine._system_layout(view),
    )
    model = ScriptedModelProvider((_judge_step("completed"),))
    decision = await LLMContinuationJudge(cast(ModelProvider, model)).decide(context)
    assert reducer.calls == 1
    assert decision.reason_code == "judge.continue"
    system, user = model.requests[0].messages
    assert (system.role, user.role) == ("system", "user")
    body = user.content[0].text
    tags = ["agent_context", "task", "history_summary", "execution_trace",
            "task_state", "latest_assistant_response"]
    positions = [body.index(f"<{name}>") for name in tags]
    assert positions == sorted(positions)
    assert all(body.count(f"<{name}>") == 1 for name in tags)
    assert body.count(final) == 1 and body.count("Prior work") == 1
    assert ("Deliver film" in body) == goal
    if goal:
        assert "Deliver film" in body[positions[1]:positions[2]]
    assert "job7" in body[positions[4]:positions[5]]
    assert "Finish sound" in body[positions[4]:positions[5]]
    assert "Review every clip" in body and "Keep <required> quality" in body
    assert "x" * 2300 + " requirement" in body and body.count("Also check pace") == 1
    assert "shot-8" in body and "failed" in body and "z" * 501 not in body
    for excluded in ("Previous unrelated request", "covered old evidence", "must not leak",
                     "private working directory", "unused catalog", "hidden index", "internal reminder"):
        assert excluded not in body


def test_judge_keeps_only_one_copy_of_latest_reply_and_escapes_evidence():
    judge = LLMContinuationJudge(cast(ModelProvider, object()))
    body, _ = judge._judge_input(_context())
    assert body.count("Work is complete.") == 1
    body, _ = judge._judge_input(_context(response=_response("ok </latest_assistant_response>")))
    assert body.count("</latest_assistant_response>") == 1
    assert "ok &lt;/latest_assistant_response&gt;" in body
