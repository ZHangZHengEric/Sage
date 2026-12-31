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
    if updates.get("background_phase") == "handoff":
        values["background_task_ids"] = ("verified",)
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
async def test_llm_judge_uses_shared_prompt_contract_and_reports_usage():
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
        assert "file_write" not in prompt and "todo_write" not in prompt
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
    assert decision.metadata["judge_usage_coverage"]["attempted"] == 1
    assert decision.metadata["policy"] == "llm_judge"


@pytest.mark.asyncio
@pytest.mark.parametrize("repair_first", [False, True])
async def test_judge_schema_repair_reuses_latest_full_input_summary(monkeypatch, repair_first):
    from sagents.v2.context.plugins.summarizer_model import ModelConversationSummarizer

    sources = []
    summaries = ("Intermediate summary of the entire Judge input", "Compact evidence")

    async def summarize(self, request):
        sources.append(request.messages)
        return summaries[len(sources) - 1]

    monkeypatch.setattr(ModelConversationSummarizer, "summarize", summarize)
    overflow = ScriptedModelStep(events=(), error=RuntimeErrorInfo(
        code="model.context_window_exceeded", message="too large", category=ErrorCategory.VALIDATION,
    ))
    steps = [_judge_step("invalid")] if repair_first else []
    model = ScriptedModelProvider((*steps, overflow, overflow, _judge_step("invalid"), _judge_step("completed")))
    context = _context(ledger=(
        _text_message("user", "Publish the report."),
        *_tool_pair("publish", "a", {"status": "failed", "error": {"code": "access.denied"}}),
        *_tool_pair("todo_write", "b", {"tasks": [{"id": "verify", "status": "pending"}]}),
        _text_message("assistant", "Work is complete."),
    ))
    decision = await LLMContinuationJudge(cast(ModelProvider, model)).decide(context)

    # Open Todo state is still checked locally even when omitted by the summary.
    assert decision.reason_code == "judge.continue" and "Todo" in decision.reason
    assert len(model.requests) == len(steps) + 4
    first, retry, compact, repair = model.requests[-4:]
    assert sources == [first.messages[1:], retry.messages[1:]]
    original = sources[0][0].content[0].text
    for text in ("Create files only after verification.", "Publish the report.", "access.denied", "Work is complete."):
        assert text in original
    assert all(r.messages[0] == first.messages[0] for r in model.requests)
    assert retry.messages[1].content[0].text == summaries[0]
    assert compact.messages[1].content[0].text == summaries[1]
    assert repair.messages[:-1] == compact.messages
    assert "Return one JSON object" in repair.messages[-1].content[0].text


@pytest.mark.asyncio
async def test_judge_non_reducing_summary_stops_without_requesting_another_step(monkeypatch):
    from sagents.v2.context.plugins.summarizer_model import ModelConversationSummarizer

    async def summarize(self, request):
        return request.messages[0].content[0].text

    monkeypatch.setattr(ModelConversationSummarizer, "summarize", summarize)
    model = ScriptedModelProvider((ScriptedModelStep(events=(), error=RuntimeErrorInfo(
        code="model.context_window_exceeded", message="too large", category=ErrorCategory.VALIDATION,
    )),))
    with pytest.raises(SageV2Error) as caught:
        await LLMContinuationJudge(cast(ModelProvider, model)).decide(_context())
    assert caught.value.info.code == "context.summary_no_progress"
    assert len(model.requests) == 1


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
@pytest.mark.parametrize("phase", [None, "handoff", "worker", "delivery"])
async def test_llm_judge_scopes_authoritative_todos(phase):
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

    verdict = "delegated" if phase == "handoff" else "completed"
    model = ScriptedModelProvider((_judge_step(verdict, assertion=assert_request),))
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, model)))

    decision = await policy.decide(_context(ledger=ledger, background_phase=phase))
    if phase == "handoff":
        assert decision.action == ContinuationAction.COMPLETE_RUN
        assert decision.reason_code == "judge.delegated"
    else:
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
@pytest.mark.parametrize("language", ["zh", "en"])
async def test_shared_judge_rules_only_offer_delegated_for_verified_handoff(language):
    phases = [None, "handoff", "worker", "delivery"]
    model = ScriptedModelProvider(tuple(
        _judge_step("delegated" if phase == "handoff" else "completed") for phase in phases
    ))
    judge = LLMContinuationJudge(cast(ModelProvider, model))
    for phase in phases:
        await judge.decide(_context(language=language, background_phase=phase))
    assert len(model.requests) == len(phases)

    for phase, req in zip(phases, model.requests, strict=True):
        assert req.messages[1].content[0].text.startswith(
            f"<runtime_phase>{phase or 'normal'}</runtime_phase>"
        )
        system = req.messages[0].content[0].text
        assert ("delegated" in system) == (phase == "handoff")
        verdict = "delegated" if phase == "handoff" else "completed"
        assert f"continue|{verdict}|need_user_input|blocked" in system
        assert "Todo" in system and "{scope}" not in system


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", [None, "worker", "delivery", "handoff"])
async def test_wrong_phase_verdict_requires_judge_repair(phase):
    wrong = "completed" if phase == "handoff" else "delegated"
    model = ScriptedModelProvider((_judge_step(wrong), _judge_step("continue", reason="Missing evidence")))
    judge = LLMContinuationJudge(cast(ModelProvider, model))
    decision = await judge.decide(_context(background_phase=phase))
    assert len(model.requests) == 2
    assert decision.reason_code == "judge.continue"


@pytest.mark.asyncio
async def test_delegated_requires_user_facing_acknowledgement():
    model = ScriptedModelProvider((_judge_step("delegated"),))
    judge = LLMContinuationJudge(cast(ModelProvider, model))
    decision = await judge.decide(_context(background_phase="handoff", response=_response("")))
    assert decision.action == ContinuationAction.CONTINUE_STEP
    assert decision.reason_code == "judge.explanation_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", [None, "handoff", "worker", "delivery"])
async def test_optional_action_only_closes_ordinary_replies_without_judge(phase):
    model = ScriptedModelProvider((_judge_step("continue", reason="Missing requested file"),))
    policy = LLMJudgeContinuationPolicy(LLMContinuationJudge(cast(ModelProvider, model)))
    decision = await policy.decide(_context(
        background_phase=phase, response=_response('Summary. <ling-action name="more" />')
    ))
    assert decision.reason_code == ("judge.continue" if phase else "judge.ling_action")
    assert len(model.requests) == int(phase is not None)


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


@pytest.mark.parametrize("missing_first", [True, False])
@pytest.mark.asyncio
async def test_judge_mixed_usage_keeps_partial_cost_and_coverage(missing_first):
    from sagents.v2.model.recovery_scope import RecoveryScope, recovery_scope

    known = UsageSummary(reported=True, input_tokens=13, cost=0.125)
    missing = UsageSummary()
    first, last = (missing, known) if missing_first else (known, missing)

    async def decide():
        model = ScriptedModelProvider((
            _judge_step("invalid", usage=first),
            _judge_step("completed", usage=last),
        ))
        return await LLMContinuationJudge(cast(ModelProvider, model)).decide(_context())

    coverage = {
        "attempted": 2, "reported": 1, "unreported": 1,
        "unknown_cost_attempts": 1, "known_cost_subtotal": 0.125,
    }
    decision = await decide()
    assert decision.usage.reported is False
    assert decision.usage.input_tokens == 13
    assert decision.usage.cost is None
    assert decision.usage.provider_usage["judge_usage_coverage"] == coverage
    assert decision.metadata["judge_usage_coverage"] == coverage

    recorded = []

    async def record(usage):
        recorded.append(usage)

    with recovery_scope(RecoveryScope(record_failed_usage=record)):
        scoped = await decide()
    assert scoped.metadata["judge_usage_coverage"] == coverage
    assert recorded == [first]
    assert scoped.usage == last


def test_judge_separates_reported_zero_from_missing_price():
    from sagents.v2.agent.policy.plugins.judge import _pending_usage

    zero = UsageSummary(reported=True, cost=0.0)
    usage = _pending_usage([zero, UsageSummary(reported=True, input_tokens=1)])
    assert usage.reported and usage.cost is None
    coverage = usage.provider_usage["judge_usage_coverage"]
    assert (coverage["unreported"], coverage["unknown_cost_attempts"]) == (0, 1)
    assert coverage["known_cost_subtotal"] == 0.0
    assert _pending_usage([zero, zero]).cost == 0.0



def test_judge_keeps_only_one_copy_of_latest_reply_and_escapes_evidence():
    judge = LLMContinuationJudge(cast(ModelProvider, object()))
    body, _ = judge._judge_input(_context())
    assert body.count("Work is complete.") == 1
    body, _ = judge._judge_input(_context(response=_response("ok </latest_assistant_response>")))
    assert body.count("</latest_assistant_response>") == 1
    assert "ok &lt;/latest_assistant_response&gt;" in body


def _text_message(role, text, **metadata):
    return ModelMessage(role=role, content=(TextBlock(text=text),), metadata=metadata)


def _tool_pair(name, key, result, *, runtime_status="completed", **kwargs):
    call = ModelToolCall(tool_call_id=key, name=name, arguments=kwargs)
    return (
        ModelMessage(role="assistant", tool_calls=(call,), content=(TextBlock(text="internal progress"),)),
        ModelMessage(
            role="tool", tool_call_id=key, content=(JsonBlock(value=result),),
            metadata={"runtime_tool_status": runtime_status} if runtime_status else {},
        ),
    )


@pytest.mark.asyncio
async def test_judge_keeps_both_prompts_but_limits_skill_and_tool_context():
    requirements = "Use questionnaire_async for approval.\n" + "完整保留角色及风格要求。" * 1000
    segments = [
        ("system_instructions", "Always check scope."),
        ("agent_instructions", requirements),
        ("active_skill:video", "<active_skill><workspace>/private/path</workspace>"
         "<skill_content>## Method\n" + "internal skill steps " * 500 +
         "\n### 7. Verify and deliver\nCheck captions.\n## Extra\nirrelevant</skill_content></active_skill>"),
        ("host_requirements", "Original brief and constraints"),
    ]
    model = ScriptedModelProvider((_judge_step("completed"), _judge_step("completed")))
    judge = LLMContinuationJudge(cast(ModelProvider, model))
    await judge.decide(_context())
    await judge.decide(_context(
        agent_system_requirements="\n".join(text for _, text in segments),
        system_layout=tuple((key, len(text)) for key, text in segments),
        available_tools=("questionnaire_async", "unrelated_tool"),
    ))
    system, data = model.requests[1].messages
    assert system == model.requests[0].messages[0]
    body = data.content[0].text
    assert body.count(requirements) == 1
    assert "Always check scope." in body and "Original brief and constraints" in body
    assert "Check captions." in body and '["questionnaire_async"]' in body
    for excluded in ("/private/path", "internal skill steps", "irrelevant", "unrelated_tool"):
        assert excluded not in body


def test_judge_history_uses_closed_pairs_and_omits_unfinished_progress():
    messages = (
        _text_message("user", "Choose a cover."),
        _text_message("assistant", "premature completion"),
        _text_message("user", "retry guidance", runtime_continuation_guidance=True),
        *_tool_pair("read_cover", "old", {"status": "failed", "text": "hidden old output"}),
        _text_message("user", "Use blue.", steer_id="blue"),
        _text_message("assistant", "Cover B is blue."),
        _text_message("user", "Use that one."),
        _text_message("assistant", "unverified claim"),
        _text_message("user", "internal question", tool_context=True),
        _text_message("user", "Keep the logo.", steer_id="logo"),
        _text_message("assistant", "Done."),
    )
    judge = LLMContinuationJudge(cast(ModelProvider, object()))
    body, _ = judge._judge_input(_context(ledger=messages, response=_response("Done.")))
    for expected in ("Choose a cover.", "Use blue.", "Cover B is blue.", "Use that one.",
                     "Keep the logo.", "Done."):
        assert body.count(expected) == 1
    for hidden in ("premature completion", "retry guidance", "hidden old output", "read_cover",
                   "internal question", "internal progress", "unverified claim"):
        assert hidden not in body


def test_judge_compacts_retries_unknowns_and_delegated_results_without_raw_output():
    ledger = (
        _text_message("user", "Verify and publish."),
        *_tool_pair("publish", "a", {"status": "failed", "error": {"code": "fixed"}}, item_id="A"),
        *_tool_pair("publish", "b", {"status": "success", "artifact": "/private/film.mp4"}, item_id="A"),
        *_tool_pair("publish", "c", {"status": "failed", "error": {"code": "access.denied"}},
                    item_id="B", secret="private token"),
        *_tool_pair("execute_shell_command", "d", {"status": "running", "task_id": "job1"}),
        *_tool_pair("await_shell", "e", {"status": "completed", "exit_code": 1, "stdout": "private output"},
                    task_id="job1"),
        *_tool_pair("sys_team_delegate_task", "f", {"results": [
            {"agent_id": "editor", "outcome": "completed", "content": "private report"},
            {"agent_id": "reviewer", "outcome": "failed", "error": {"code": "review.failed"}},
        ]}),
        *_tool_pair("unconfirmed", "g", {"text": "Looks successful"}, runtime_status=None),
        _tool_pair("unanswered", "h", {})[0],
    )
    judge = LLMContinuationJudge(cast(ModelProvider, object()))
    body, _ = judge._judge_input(_context(ledger=ledger))
    trace = body.split("<execution_trace>\n")[1].split("\n</execution_trace>")[0]
    rows = [json.loads(line) for line in trace.splitlines()]
    statuses = {(row["tool"], row["status"]) for row in rows}
    assert statuses == {
        ("publish", "failed"), ("publish", "success"), ("await_shell", "failed"),
        ("sys_team_delegate_task", "completed"), ("sys_team_delegate_task", "failed"),
        ("unconfirmed", "unknown"), ("unanswered", "unknown"),
    }
    assert "film.mp4" in trace and "access.denied" in trace and "review.failed" in trace
    assert "private" not in body and "fixed" in trace and "Looks successful" not in body


def test_judge_bounds_history_and_tool_groups_but_preserves_current_request_and_todo():
    ledger = []
    for i in range(20):
        ledger.extend((_text_message("user", f"question {i} " + "a" * 3000),
                       _text_message("assistant", f"reply {i} " + "b" * 3000)))
    request = "user brief " + "需" * 9000
    ledger.append(_text_message("user", request))
    ledger.extend(_tool_pair("verify", "check", {"status": "failed", "content": "secret"}, item_id="first"))
    for i in range(120):
        ledger.extend(_tool_pair(f"lookup_{i}", f"call_{i}", {"status": "success", "data": "secret"}))
    ledger.extend(_tool_pair("todo_write", "todo", {"status": "success", "tasks": [
        {"id": "1", "content": "completed details", "status": "completed"},
        {"id": "2", "content": "Review captions", "status": "pending"},
    ]}))
    judge = LLMContinuationJudge(cast(ModelProvider, object()))
    body, pending = judge._judge_input(_context(ledger=tuple(ledger)))
    assert pending and "Review captions" in body and '"completed_count":1' in body
    assert "completed details" not in body and "secret" not in body
    assert request in body and "reply 19" in body and "reply 0 " not in body
    history = body.split("<history_summary>\n")[1].split("\n</history_summary>")[0]
    trace = body.split("<execution_trace>\n")[1].split("\n</execution_trace>")[0]
    assert len(history) <= 6000 and len(trace) <= 2400
    assert "first" in trace and "failed" in trace and "omitted_records" in trace


def test_judge_keeps_failures_across_reduction_and_uncertain_retries():
    request = _text_message("user", "Check the final cut.")
    ledger = (
        request,
        *_tool_pair("review", "a", {"status": "failed"}, item_id="cut"),
        _text_message("user", "tool followup", source_tool_call_id="a"),
        _text_message("user", "hidden metadata", hidden_from_chat=True),
        _tool_pair("review", "b", {}, item_id="cut")[0],
        ModelMessage(role="tool", tool_call_id="b", content=(TextBlock(text="raw unverified output"),)),
    )
    judge = LLMContinuationJudge(cast(ModelProvider, object()))
    body, _ = judge._judge_input(_context(ledger=ledger, projected_messages=(request,)))
    assert "Check the final cut." in body and "failed" in body and "unknown" in body
    assert "tool followup" not in body and "hidden metadata" not in body
    assert "raw unverified output" not in body


def test_judge_todo_budget_never_clears_open_work():
    tasks = [{"id": str(i), "content": "t" * 400, "status": "pending"} for i in range(50)]
    tasks.append({"id": "active", "content": "Review the cut", "status": "in_progress"})
    ledger = (_text_message("user", "Finish the work."),
              *_tool_pair("todo_write", "todos", {"tasks": tasks}))
    judge = LLMContinuationJudge(cast(ModelProvider, object()))
    body, pending = judge._judge_input(_context(ledger=ledger))
    plan = json.loads(body.split("<current_todo_plan>\n")[1].split("\n</current_todo_plan>")[0])
    assert pending and plan["open_count"] == 51
    assert plan["tasks"][0]["id"] == "active"
    assert plan["omitted_open_count"] == 51 - len(plan["tasks"]) > 0


def _judge_receipts(*pairs):
    from sagents.v2.agent.policy.plugins.judge.evidence import tool_evidence

    trace = tool_evidence(tuple(message for pair in pairs for message in pair))
    return [json.loads(line) for line in trace.splitlines()]


def test_judge_uses_structured_object_versions_without_interpreting_local_directories():
    group, = _judge_receipts(
        _tool_pair("read", "a", {"status": "success", "item_id": "doc", "run_id": "v1"}),
        _tool_pair("read", "b", {"status": "success", "data": {"item_id": "doc", "run_id": "v2"}}),
        _tool_pair("read", "c", {"status": "success"}, file_path="/private/opaque/base.txt"),
    )
    assert group["distinct_items"] == 1
    assert group["targets"] == [
        {"file": "base.txt"}, {"item_id": "doc", "run_id": "v2"}, {"item_id": "doc", "run_id": "v1"},
    ]


def test_host_evidence_is_opt_in_bounded_and_cannot_replace_execution_status():
    def extract(name, path, result):
        assert name == "import_rows" and path == "/private/report.csv"
        return {
            "status": "success", "item_id": "replacement", "run_id": "v4",
            "verification": {"passed": True, "rows": result["loaded"], "nested": {"text": "private"}},
            "observed": {"log": "/private/opaque", "body": "x" * 1000},
        }

    pair = _tool_pair("import_rows", "i", {"validation": {"passed": False}, "loaded": 9},
                      file_path="/private/report.csv", item_id="original")
    ctx = _context(ledger=(_text_message("user", "Import CSV"), *pair))
    plain = LLMContinuationJudge(cast(ModelProvider, object()))
    enriched = LLMContinuationJudge(cast(ModelProvider, object()), evidence_extractor=extract)
    baseline, _ = plain._judge_input(ctx)
    body, _ = enriched._judge_input(ctx)
    assert "v4" not in baseline and '"rows"' not in baseline
    assert '"status":"failed"' in body and '"passed":false' in body
    assert '"rows":9' in body and "v4" in body and "original" in body
    assert "replacement" not in body and "private" not in body and "x" * 100 not in body
    assert plain._judge_input(ctx)[0] == baseline


def test_shell_exit_status_alone_does_not_infer_verification_from_text():
    group, = _judge_receipts(_tool_pair("execute_shell_command", "c", {
        "exit_code": 0, "stdout": "/private/sample.csv 4242\n",
    }))
    assert group["exit_only_count"] == 1
    assert "sample.csv" not in str(group) and "4242" not in str(group)


def test_verification_keeps_measures_and_rejects_false_success_without_leaking_urls():
    failed, done = _judge_receipts(
        _tool_pair("export", "a", {
            "status": "success", "validation": {"passed": False, "failed_count": 2, "details": "private"},
            "size_bytes": 5500, "passed_count": 6,
        }, file_path="https://example.org/private?token=private", item_id="cut"),
        _tool_pair("file_write", "b", {"status": "success",
                   "validation": {"status": "skipped", "passed": True}}, file_path="/private/notes.md"),
    )
    assert failed["status"] == "failed"
    assert failed["targets"][0]["verification"] == {
        "passed": False, "failed_count": 2, "size_bytes": 5500, "passed_count": 6,
    }
    assert done["targets"] == [{"file": "notes.md", "verification": {"status": "skipped"}}]
    assert "private" not in str((failed, done))


def test_many_targets_have_explicit_omissions_without_truncating_json():
    pairs = [_tool_pair("review", f"call{i}", {"status": "success", "item_id": f"clip-{i}", "run_id": str(i)})
             for i in range(300)]
    pairs.append(_tool_pair("review", "err", {"status": "failed", "item_id": "unverified"}))
    failed, ok = _judge_receipts(*pairs)
    assert failed["targets"] == [{"item_id": "unverified"}]
    assert ok["distinct_items"] == 300 == len(ok["targets"]) + ok["omitted_details"]
    assert len("\n".join(json.dumps(row, separators=(",", ":")) for row in (failed, ok))) <= 6000


def test_judge_keeps_result_order_without_assuming_anonymous_checks_are_retries():
    def run(*codes):
        rows = _judge_receipts(*(
            _tool_pair("execute_shell_command", str(i), {"exit_code": code}, command="private")
            for i, code in enumerate(codes)
        ))
        assert "private" not in str(rows)
        return {row["status"]: row["last_result_seq"] for row in rows}

    assert run(1, 0) == {"failed": 1, "success": 2}
    assert run(0, 1) == {"success": 1, "failed": 2}
    assert run(0, 1, 0) == {"failed": 2, "success": 3}
    rows = _judge_receipts(*(
        _tool_pair("check", str(i), {"passed": ok})
        for i, ok in enumerate((True, False, False, True))
    ))
    assert {r["status"]: r["recent_result_seqs"] for r in rows} == {
        "success": [4, 1], "failed": [3, 2],
    }


@pytest.mark.parametrize(("tool", "first", "second", "ids"), [
    ("file_write", "draft-A.txt", "draft-B.txt", {"run_id": "run-1"}),
    ("verify", "doc/v1.txt", "doc/v2.txt", {"run_id": "run-1", "item_id": "doc"}),
    ("verify", "v1/doc.txt", "v2/doc.txt", {"item_id": "doc"}),
])
def test_judge_keeps_failures_across_files_and_versions(tool, first, second, ids):
    rows = _judge_receipts(
        _tool_pair(tool, "a", {"status": "failed", **ids}, file_path=first),
        _tool_pair(tool, "b", {"status": "success", **ids}, file_path=second),
    )
    assert {r["status"]: r["targets"][0]["file"] for r in rows} == {
        "failed": first.split("/")[-1], "success": second.split("/")[-1],
    }
    assert "/" not in str(rows)


def test_judge_keeps_lost_result_even_when_retry_succeeds():
    call, result = _tool_pair("publish", "a", {"passed": True}, item_id="doc")
    lost = result.model_copy(update={"metadata": {
        "runtime_tool_status": "completed", "tool_result_received": False,
    }})
    rows = _judge_receipts(
        (call, lost), _tool_pair("publish", "b", {"passed": True}, item_id="doc"),
    )
    assert {r["status"]: r["last_result_seq"] for r in rows} == {"unknown": 1, "success": 2}
    assert "verification" not in next(r for r in rows if r["status"] == "unknown")["targets"][0]


def test_judge_distinguishes_legacy_claims_from_execution_receipts():
    rows = _judge_receipts(
        _tool_pair("verify", "a", {"passed": True}, runtime_status=None),
        _tool_pair("verify", "b", {"passed": True}),
    )
    targets = {r["status"]: r["targets"][0] for r in rows}
    assert targets["unverified"] == {"claimed_status": "success", "claimed_verification": {"passed": True}}
    assert targets["success"] == {"verification": {"passed": True}}


def test_runtime_receipt_is_call_evidence_only_and_never_overrides_failure():
    from sagents.v2.agent.engine import AgentLoopEngine
    from sagents.v2.tool.contracts import ToolExecutionResult

    def read(key, content, **metadata):
        call, _ = _tool_pair("read", key, {}, item_id="doc")
        result = ToolExecutionResult(tool_call_id=key, operation_id=key,
                                     content=content, metadata=metadata)
        return call, AgentLoopEngine._tool_result_message(result)

    result = (JsonBlock(value={"data": "private"}),)
    good = read("a", result, tool_result_received=True)
    failed = read("b", (JsonBlock(value={"passed": False}),))
    assert _judge_receipts(good)[0]["status"] == "call_succeeded"
    assert "private" not in str(_judge_receipts(good))
    assert {r["status"] for r in _judge_receipts(failed, good)} == {"failed", "call_succeeded"}
    assert _judge_receipts(read("c", (TextBlock(text="read back"),)))[0]["status"] == "call_succeeded"
    for pair in (
        read("d", ()), read("e", (TextBlock(text="  "),)),
        read("f", result, tool_result_received=False),
        read("g", result, mcp_result_truncated=True),
        read("h", result, execution_outcome="unknown"),
        read("i", (JsonBlock(value={}),)),
    ):
        assert _judge_receipts(pair)[0]["status"] == "unknown"


def test_judge_earlier_replies_are_bounded_context_separate_from_final_and_tools():
    report = "REPORT " + "x" * 7000 + " END </earlier_assistant_responses>"
    final = "See previous reply."
    ledger = (
        _text_message("user", "Earlier request"),
        _text_message("assistant", "p" * 8000),
        _text_message("user", "Report"),
        _text_message("assistant", report),
        _text_message("user", "guidance", runtime_continuation_guidance=True),
        _text_message("assistant", "private note", hidden_from_chat=True),
        *_tool_pair("read", "one", {"ok": True}),
        _text_message("assistant", final),
    )
    judge = LLMContinuationJudge(cast(ModelProvider, object()))
    body, _ = judge._judge_input(_context(ledger=ledger, response=_response(final)))
    earlier = body.split("<earlier_assistant_responses>\n")[1].split("\n</earlier_assistant_responses>")[0]
    history = body.split("<history_summary>\n")[1].split("\n</history_summary>")[0]
    assert len(earlier) + len(history) <= 6000
    assert "REPORT" in earlier and "END" in earlier and "internal progress" not in body
    assert body.count("</earlier_assistant_responses>") == body.count(final) == 1
    assert "private note" not in body and "guidance" not in body
    assert body.endswith(f"<latest_assistant_response>\n{final}\n</latest_assistant_response>")


def test_skill_checks_include_nested_acceptance_and_share_budget_across_skills():
    from sagents.v2.agent.policy.plugins.judge import _skill_checks, _system_sections

    source = ("<skill_content>## Review and deliver\n### Final pass\nInspect output\n"
              "#### Audio\nCheck mix\n## Internal\nprivate\n~~~md\n## Validation\nfake\n~~~\n"
              "## Validation\nConfirm length\n## Notes\nomit\n"
              "## Accept and hand off\nMeasure noise\n</skill_content>")
    checks = _skill_checks(source)
    assert all(s in checks for s in ("Inspect output", "Check mix", "Confirm length", "Measure noise"))
    assert all(s not in checks for s in ("private", "fake", "omit"))
    skills = [f"<skill_content>## Validation\nCheck-{i}\n{'x' * 1800}</skill_content>" for i in range(4)]
    requirements, *_ = _system_sections(_context(
        agent_system_requirements="\n".join(skills),
        system_layout=tuple((f"active_skill:{i}", len(skill)) for i, skill in enumerate(skills)),
    ))
    excerpt = requirements.split("<skill_checks>\n")[1].split("\n</skill_checks>")[0]
    assert len(excerpt) <= 2400 and all(f"Check-{i}" in excerpt for i in range(4))


def _effect_pair(name, key, level, result):
    call, message = _tool_pair(name, key, result)
    return call, message.model_copy(update={"metadata": {**message.metadata, "runtime_side_effect_level": level}})


def test_judge_many_images_cannot_hide_changes_or_delegations():
    pairs = [
        _tool_pair("apply_patch", f"change{i}", {"status": "success", "item_id": f"doc-{i}"})
        for i in range(24)
    ]
    pairs.append(_tool_pair("sys_team_delegate_task", "tasks", {"results": [
        {"run_id": f"child-{i}", "outcome": "completed"} for i in range(7)
    ]}))
    pairs.extend(_tool_pair("register", f"reg{i}", {"ok": True, "item_id": f"new-{i}"})
                 for i in range(2))
    pairs.extend(_tool_pair("analyze_image", f"img{i}", {
        "status": "success", "file_path": f"/private/image-{i}-{'x' * 75}.png",
        "item_id": f"shot-{i}", "run_id": f"20261214T030336654604Z-{i}",
    }) for i in range(39))
    rows = _judge_receipts(*pairs)
    assert all("omitted_records" not in row for row in rows)
    by_tool = {row["tool"]: row for row in rows}
    assert {k: (r["count"], r["last_result_seq"]) for k, r in by_tool.items()} == {
        "apply_patch": (24, 24), "sys_team_delegate_task": (7, 31),
        "register": (2, 33), "analyze_image": (39, 72),
    }
    for name in ("apply_patch", "sys_team_delegate_task", "register"):
        assert len(by_tool[name]["targets"]) == by_tool[name]["count"]
    images = by_tool["analyze_image"]
    assert len(images["targets"]) + images["omitted_details"] == 39
    assert "private" not in str(rows)


@pytest.mark.parametrize("level", ["write", "reversible", "irreversible"])
def test_judge_prioritizes_by_tool_contract_not_tool_spelling(level):
    pairs = [_effect_pair("lookup", "one", level, {"ok": True, "item_id": "important"})]
    pairs.extend(_effect_pair("publish", f"r{i}", "read", {
        "ok": True, "item_id": f"read-{i}", "file_path": "x" * 105 + ".csv",
    }) for i in range(70))
    rows = {r["tool"]: r for r in _judge_receipts(*pairs)}
    assert rows["lookup"]["targets"] == [{"item_id": "important"}]
    assert rows["publish"]["omitted_details"] > 0
    assert "runtime_side_effect_level" not in str(rows)


def test_judge_summary_reserves_all_headers_before_filling_one_group():
    pairs = [_tool_pair(f"op_{i}", f"id_{i}", {"ok": True, "item_id": f"item-{i}"})
             for i in range(62)]
    pairs.extend(_tool_pair("inspect", f"probe_{i}", {
        "passed": True, "file_path": "z" * 95 + ".txt", "item_id": f"check-{i}",
    }) for i in range(60))
    rows = _judge_receipts(*pairs)
    assert len(rows) == 63
    assert all({"tool", "status", "count", "last_result_seq"} <= r.keys() for r in rows)
    assert len("\n".join(json.dumps(r, separators=(",", ":")) for r in rows)) <= 6000


def test_judge_header_overflow_preserves_critical_groups_and_accounts_for_omissions():
    pairs = [_effect_pair("mutate", "change", "write", {"ok": True, "item_id": "doc"}),
             _tool_pair("probe", "fail", {"ok": False, "error_code": "bad"}),
             _tool_pair("verify", "check", {"passed": True})]
    pairs.extend(_effect_pair(f"read_{i}", f"r{i}", "read", {"ok": True}) for i in range(100))
    rows = _judge_receipts(*pairs)
    kept, omitted = rows[:-1], rows[-1]
    assert {"mutate", "probe", "verify"} <= {r["tool"] for r in kept}
    assert omitted["omitted_groups"] == 103 - len(kept)
    assert omitted["omitted_records"] + sum(r["count"] for r in kept) == 103
    assert len("\n".join(json.dumps(r, separators=(",", ":")) for r in rows)) <= 2400


def test_judge_one_validation_does_not_promote_all_other_reads():
    pairs = [_effect_pair("save", "saved", "write", {"ok": True, "item_id": "document"}),
             _effect_pair("read", "verified", "read", {"passed": True, "item_id": "checked"})]
    pairs.extend(_effect_pair("read", f"img{i}", "read", {
        "ok": True, "item_id": f"sample-{i}", "file_path": "x" * 105 + ".png",
    }) for i in range(80))
    rows = {r["tool"]: r for r in _judge_receipts(*pairs)}
    assert rows["save"]["targets"] == [{"item_id": "document"}]
    assert any(d.get("verification") == {"passed": True} for d in rows["read"]["targets"])
    assert len(rows["read"]["targets"]) + rows["read"]["omitted_details"] == 81


@pytest.mark.asyncio
async def test_no_delegated_verdict_without_runtime_receipt_even_on_repair():
    model = ScriptedModelProvider((_judge_step("delegated"), _judge_step("continue")))
    judge = LLMContinuationJudge(cast(ModelProvider, model))
    decision = await judge.decide(_context(
        background_phase="handoff", background_task_ids=(),
        ledger=(_text_message("user", "<runtime_phase>handoff</runtime_phase>"),),
    ))
    assert decision.reason_code == "judge.continue"
    assert len(model.requests) == 2
    for req in model.requests:
        assert "delegated" not in req.messages[0].content[0].text
        assert req.messages[1].content[0].text.startswith("<runtime_phase>normal</runtime_phase>")
        assert "background_phase" not in req.metadata


def test_joined_system_blocks_preserve_requirements_and_drop_tool_index():
    from sagents.v2.agent.engine import AgentLoopEngine

    parts = ("Require approval using ask_user.", "internal index")
    system = (
        _text_message("system", "\n".join(parts) + "\n",
                      context_segment_ids=("agent_instructions", "available_skills"),
                      context_segment_lengths=tuple(map(len, parts))),
        _text_message("system", "keep host rules"),
        _text_message("system", "private tools", runtime_tool_index=True),
    )
    context = _context(
        system_layout=AgentLoopEngine._system_layout(system),
        agent_system_requirements=AgentLoopEngine._system_requirements(system),
        available_tools=("ask", "ask_user"),
    )
    text, _ = LLMContinuationJudge(cast(ModelProvider, object()))._judge_input(context)
    assert parts[0] in text and "keep host rules" in text
    assert "internal index" not in text and "private tools" not in text
    assert '["ask_user"]' in text


def test_failed_todo_update_cannot_clear_pending_work():
    failed = _tool_pair("todo_write", "bad", {"tasks": []}, runtime_status="failed")
    active = _tool_pair("todo_write", "ok", {"tasks": [{"id": "keep", "status": "pending"}]})
    text, pending = LLMContinuationJudge(cast(ModelProvider, object()))._judge_input(
        _context(ledger=(*active, *failed))
    )
    assert pending and "keep" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("goal", [False, True])
async def test_judge_consumes_projected_history_and_preserves_canonical_task_and_todo(goal):
    from sagents.v2.agent.engine import AgentLoopEngine
    from sagents.v2.context import (
        ContextSegment,
        ContextStability,
        DefaultContextAssembler,
        StaticContextProvider,
    )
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
    assert "job7" in body[positions[4]:positions[5]]
    assert "Finish sound" in body[positions[4]:positions[5]]
    assert "Review every clip" in body and "Keep &lt;required&gt; quality" in body
    assert "x" * 2300 + " requirement" in body and body.count("Also check pace") == 1
    assert "shot-8" in body and "failed" in body and "z" * 501 not in body
    for excluded in ("Previous unrelated request", "covered old evidence", "must not leak",
                     "private working directory", "unused catalog", "hidden index", "internal reminder"):
        assert excluded not in body


def test_delivery_excludes_intervening_chat_and_keeps_original_notice():
    notice = _text_message("user", "Original brief and worker result", background_delivery_of="worker")
    chat = (_text_message("user", "intervening question"), _text_message("assistant", "intervening reply"))
    summary = "intervening summary"
    context = _context(
        background_phase="delivery", ledger=(notice,), projected_messages=(*chat, notice),
        system_layout=(("context_summary", len(summary)),), agent_system_requirements=summary,
    )
    body, _ = LLMContinuationJudge(cast(ModelProvider, object()))._judge_input(context)
    assert body.count("Original brief and worker result") == 1 and "intervening" not in body


def test_judge_redacts_inline_media_without_losing_adjacent_text():
    text = "检查 data:image/png;base64,Aa0+/=后继续 data:audio/wav;base64,YQ==。"
    body, _ = LLMContinuationJudge(cast(ModelProvider, object()))._judge_input(
        _context(response=_response(text))
    )
    assert body.count("[base64 data URL redacted]") == 2
    assert "后继续" in body and "Aa0" not in body and "YQ==" not in body
