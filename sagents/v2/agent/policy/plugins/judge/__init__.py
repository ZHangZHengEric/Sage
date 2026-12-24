"""V1-compatible model-backed completion policies for the V2 runtime."""

from __future__ import annotations
from sagents.v2.model.recovery_scope import scoped_recovery, reserve_additional_request
from sagents.v2.contracts.errors import SageV2Error, RuntimeErrorInfo, ErrorCategory

from sagents.v2.context.plugins.summarizer_model.auxiliary import stream_auxiliary_model

import json
import re
from html import unescape
from xml.sax.saxutils import escape
from typing import Any, Literal

from pydantic import Field

from sagents.v2.contracts.conversation import is_user_request
from sagents.v2.agent.policy.plugins._shared.continuation_rules import (
    QuestionnaireRule,
    BudgetRule,
    ResponseLimitRule,
    ExplicitStatusRule,
    FlowBoundaryRule,
    LoopRecoveryRule,
    InspectionProgressRule,
    LoopCorrectionRule,
    ToolOrTextRule,
    ToolOrTextRuleForPendingCalls,
)
from sagents.v2.agent.policy.continuation import (
    ContinuationAction,
    ContinuationContext,
    ContinuationDecision,
    InteractionDraft,
)
from sagents.v2.agent.policy.plugins.judge.prompts import LEGACY_V1_TASK_COMPLETE_TEMPLATE
from sagents.v2.contracts.common import StrictModel, new_id
from sagents.v2.contracts.items import (
    AudioBlock,
    FileBlock,
    ImageBlock,
    JsonBlock,
    ResourceRefBlock,
    TextBlock,
    UsageSummary,
)
from sagents.v2.model import ModelEventKind, ModelMessage, ModelProvider, ModelRequest
from sagents.v2.model.media_evidence import media_evidence, media_history_text
from sagents.v2.model.provider import (
    DEFAULT_AUXILIARY_MODEL_TIMEOUT_SECONDS,
    auxiliary_model_timeout_error,
)
from sagents.v2.i18n import recovery_payload, tr
from sagents.v2.prompt_i18n import prompt_language, prompt_text


_TOOL_RESULT_PREVIEW_CHARS = 500
_TODO_FIELD_MAX_CHARS = 300
_OPEN_TODO_ALLOWED_DECISIONS = frozenset({"continue", "need_user_input", "blocked"})


def _pending_usage(attempts: list[UsageSummary]) -> UsageSummary:
    # In a Run, failed attempts are recorded separately. Pass the provider's
    # exact usage through so pricing retains model identity and cache details.
    if not attempts:
        return UsageSummary()
    if len(attempts) == 1:
        return attempts[0]

    # Standalone callers can retry without a usage recorder. Keep their raw
    # reports separate rather than merging provider-specific billing fields.
    costs = [item.cost for item in attempts if item.cost is not None]
    return UsageSummary(
        reported=any(item.reported for item in attempts),
        input_tokens=sum(item.input_tokens for item in attempts),
        output_tokens=sum(item.output_tokens for item in attempts),
        cached_input_tokens=sum(item.cached_input_tokens for item in attempts),
        reasoning_tokens=sum(item.reasoning_tokens for item in attempts),
        cost=sum(costs) if costs else None,
        models=tuple(dict.fromkeys(model for item in attempts for model in item.models)),
        provider_usage={"judge_attempts": [item.provider_usage for item in attempts]},
    )


def _section(name: str, body: str) -> str:
    return f"<{name}>\n{body}\n</{name}>"


def _system_sections(context: ContinuationContext) -> tuple[str, str, str, str]:
    """Read provenance from the assembler, never infer boundaries from Skill prose."""
    text = context.agent_system_requirements
    layout = context.system_layout
    if not layout or sum(n for _, n in layout) + len(layout) - 1 != len(text):
        return text, "", "", ""
    requirements, goals, summaries, background = [], [], [], []
    offset = 0
    for key, length in layout:
        segment = text[offset:offset + length]
        offset += length + 1
        if key == "context_summary":
            summaries.append(segment.removeprefix("<conversation_summary>").removesuffix(
                "</conversation_summary>"
            ).strip())
        elif key == "goal_mode":
            goals.append(segment)
        elif key == "background_tasks":
            background.append(segment)
        elif key not in {"sandbox_environment", "available_skills", "runtime_state",
                          "managed_sessions", "system_reminder_hint", "runtime_context_hint",
                          "runtime_tool_index"}:
            requirements.append(segment)
    return ("\n".join(requirements), "\n".join(goals),
            "\n".join(summaries), "\n".join(background))


class JudgeVerdict(StrictModel):
    """The unchanged structured result requested by the V1 Judge prompt."""

    decision: Literal["continue", "completed", "need_user_input", "blocked"]
    reason: str = Field(default="", max_length=4_000)


class LLMContinuationJudge:
    """Run the V1 completion Judge contract through V2 model ports.

    The prompt, four decisions, legacy boolean parsing,
    and Todo invariant match V1. Invalid verdicts use bounded private repair. V2
    adapts the result into typed runtime actions and records model usage.
    """

    def __init__(
        self,
        model: ModelProvider,
        *,
        model_binding: str = "fast",
        timeout_seconds: float = DEFAULT_AUXILIARY_MODEL_TIMEOUT_SECONDS,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be greater than zero")
        self.model = model
        self.model_binding = model_binding
        self.timeout_seconds = float(timeout_seconds)

    @scoped_recovery
    async def decide(self, context: ContinuationContext) -> ContinuationDecision:
        judge_input, has_open_todo = self._judge_input(context)
        language = prompt_language(context.language)
        instructions = LEGACY_V1_TASK_COMPLETE_TEMPLATE[language].format(
            messages="<judge_input>The following user message contains the conversation and execution evidence to assess.</judge_input>"
        )
        instructions += (
            "\nOrdinary tool errors should be handled by the Agent through input correction, "
            "status checks or safe alternatives. A tool error alone does not justify "
            "need_user_input. Approval and genuinely unavailable task information, "
            "credentials or resources may require the user. Never blindly repeat an unverified write."
        )
        request = ModelRequest(
            request_id=new_id("continuation_judge"),
            run_id=context.run_id,
            model_binding=self.model_binding,
            messages=(
                ModelMessage(role="system", content=(TextBlock(text=instructions),)),
                ModelMessage(role="user", content=(TextBlock(text=judge_input),)),
            ),
            response_format="json_object",
            metadata={
                "purpose": "continuation_judge",
                "implementation": "v1",
                "response_language": prompt_language(context.language),
            },
        )
        original = request
        pending: list[UsageSummary] = []
        from sagents.v2.model.recovery_scope import current_recovery_scope
        scope = current_recovery_scope()
        limit = scope.config.argument_repairs if scope else 2
        for attempt in range(limit + 1):
            completed = None
            async for event in stream_auxiliary_model(
                self.model, request, timeout_seconds=self.timeout_seconds,
                timeout_error=auxiliary_model_timeout_error(
                    code="agent.continuation.judge_timeout", operation="LLM continuation Judge",
                    timeout_seconds=self.timeout_seconds, plugin_id="sage.agent.continuation.llm-judge",
                ).info,
            ):
                if event.kind == ModelEventKind.COMPLETED:
                    completed = event.response
            reason = "Judge returned an invalid structured verdict"
            if completed is not None:
                pending.append(completed.usage)
            usage = _pending_usage(pending)
            if completed is not None:
                try:
                    result = self._parse_json(completed.text.strip() or completed.reasoning.strip())
                except (TypeError, ValueError):
                    result = None
                if isinstance(result, dict) and not completed.tool_calls:
                    decision = self._decision(context, result, has_open_todo, usage)
                    if decision.reason_code != "judge.invalid_output":
                        return decision
                    reason = decision.reason
            error = RuntimeErrorInfo(code="model.structured_output_invalid", category=ErrorCategory.VALIDATION,
                message=reason, safe_to_resume=True, metadata={"usage": usage.model_dump(mode="json")})
            if completed is not None and scope is not None and scope.record_failed_usage is not None:
                await scope.record_failed_usage(completed.usage)
                # These failed verdicts are already durable usage; a later
                # successful decision must not count them a second time.
                pending.clear()
            if attempt == limit:
                raise SageV2Error(error)
            await reserve_additional_request("arguments", purpose="judge_schema", error=error)
            correction = (
                "\n\nReturn one JSON object with decision (continue, completed, "
                "need_user_input, or blocked) and reason. Judge only the supplied "
                "evidence; do not execute the task or invent missing results."
            )
            request = original.model_copy(update={
                "request_id": new_id("judge_repair"),
                "messages": (
                    original.messages[0],
                    ModelMessage(role="user", content=(TextBlock(text=judge_input + correction),)),
                ),
            })
        raise AssertionError("unreachable Judge recovery state")

    def _prompt(self, context: ContinuationContext) -> tuple[str, bool]:
        judge_input, has_open_todo = self._judge_input(context)
        language = prompt_language(context.language)
        return LEGACY_V1_TASK_COMPLETE_TEMPLATE[language].format(
            messages=judge_input
        ), has_open_todo

    def _judge_input(self, context: ContinuationContext) -> tuple[str, bool]:
        language = prompt_language(context.language)
        canonical = self._recent_request_trace(context.ledger)
        view = context.projected_messages
        requirements, goal, summary, background = _system_sections(context)
        # The inference view precedes the response. In standalone calls the
        # ledger can already contain it, so remove only that final copy.
        messages = canonical if view is None else self._recent_request_trace(view)
        if view is None and messages and messages[-1].role == "assistant":
            last = messages[-1]
            if not last.tool_calls and self._content_text(last, language=language).strip() == (
                _redact_base64_data_urls(context.response.text).strip()
            ):
                messages = messages[:-1]
        requests = [
            self._content_text(m, language=language) for m in canonical if is_user_request(m)
        ]
        trace = self._format_messages(tuple(
            m for m in messages
            if m.role not in {"system", "developer"}
            and not is_user_request(m)
            and not m.metadata.get("runtime_continuation_guidance")
        ), language=language)
        # Client video reads take place inside a model turn, outside the tool ledger.
        evidence = media_evidence(context.response.provider_metadata)
        if evidence:
            kind = "Video" if "video_reads" in evidence else "Audio"
            trace += (
                f"\n{kind} inputs delivered to the answering model within this turn "
                "(delivery records document coverage, not interpretation). "
                "Media observations are intermediate notes only. The last segment's "
                "findings may appear only in the assistant reply. Consider both. "
                "Do not infer a missing read from absent replay bytes or notes.\n"
                + json.dumps(evidence, ensure_ascii=False, allow_nan=False)
            )
        # A compressed-away todo_write still governs completion.
        todo_plan, has_open_todo = self._todo_plan(canonical)
        task = [_section("user_request", escape(text)) for text in requests]
        if goal:
            task.append(goal)
        agent = [
            _section("agent_system_requirements",
                     prompt_text("judge_reference", language) + "\n" + requirements),
            _section("available_tools", json.dumps(list(context.available_tools), ensure_ascii=False)),
        ]
        sections = [
            _section("agent_context", "\n".join(agent)),
            _section("task", "\n".join(task)),
            _section("history_summary", escape(summary)),
            _section("execution_trace", escape(trace)),
            _section("task_state", "\n".join(filter(None, (todo_plan, background)))),
            _section("latest_assistant_response", escape(_redact_base64_data_urls(context.response.text))),
        ]
        return "\n\n".join(sections), has_open_todo

    @staticmethod
    def _recent_request_trace(
        messages: tuple[ModelMessage, ...],
    ) -> tuple[ModelMessage, ...]:
        last_user_index = None
        for index, message in enumerate(messages):
            if is_user_request(message) and (
                last_user_index is None or not message.metadata.get("steer_id")
            ):
                last_user_index = index
        selected = (
            messages[last_user_index:] if last_user_index is not None else messages
        )
        # Steering refines the current request without starting another task.
        return tuple(selected)

    @classmethod
    def _format_messages(
        cls, messages: tuple[ModelMessage, ...], *, language: str = "en"
    ) -> str:
        lines: list[str] = []
        tool_call_names: dict[str, str] = {}
        for message in messages:
            if message.role == "assistant" and (receipt := media_history_text(message.metadata)):
                lines.append("assistant: " + receipt)
                # A tool call can accompany an observation about the preceding media.
                if message.tool_calls and (observed := cls._content_text(message, language=language).strip()):
                    lines.append("assistant: " + observed[:2000])
            if message.tool_calls:
                names = []
                for call in message.tool_calls:
                    # Only short identifiers are evidence here. Free-form
                    # arguments can contain credentials or entire media payloads.
                    identifiers = {
                        key: value for key, value in (call.arguments or {}).items()
                        if key in {"task_id", "item_id", "run_id", "agent_id", "status"}
                        and isinstance(value, (str, int)) and len(str(value)) <= 128
                    }
                    names.append(
                        call.name + (" " + json.dumps(identifiers, ensure_ascii=False)
                                     if identifiers else "")
                    )
                    tool_call_names[call.tool_call_id] = call.name
                lines.append(
                    "assistant: ["
                    + prompt_text("judge_tools", language)
                    + " "
                    + ", ".join(names)
                    + "]"
                )
                continue
            if message.role == "tool":
                tool_name = tool_call_names.get(message.tool_call_id or "") or (
                    message.tool_call_id or "unknown"
                )
                preview = cls._content_text(message, language=language).strip()
                # Structured statuses can otherwise fall beyond the preview.
                for block in message.content:
                    if isinstance(block, JsonBlock) and isinstance(block.value, dict):
                        status = block.value.get("status")
                        if isinstance(status, str) and re.fullmatch(r"[\w.-]{1,48}", status):
                            tool_name += f" (status={status})"
                        break
                if len(preview) > _TOOL_RESULT_PREVIEW_CHARS:
                    preview = (
                        preview[:_TOOL_RESULT_PREVIEW_CHARS]
                        + "\n...["
                        + prompt_text("judge_tool_truncated", language)
                        + " "
                        + str(len(preview))
                        + "]"
                    )
                lines.append(
                    f"tool: [{prompt_text('judge_result', language, name=tool_name)}: {preview or prompt_text('judge_empty', language)}]"
                )
                continue
            text = cls._content_text(message, language=language).strip()
            if not text:
                continue
            if len(text) > 2_000:
                text = text[:2_000] + (
                    f"\n...[{prompt_text('judge_truncated', language)} {len(text)}]"
                )
            lines.append(f"{message.role}: {text}")
        return "\n\n".join(lines)

    @staticmethod
    def _content_text(message: ModelMessage, *, language: str = "en") -> str:
        parts: list[str] = []
        for block in message.content:
            if isinstance(block, TextBlock):
                parts.append(_redact_base64_data_urls(block.text))
            elif isinstance(block, JsonBlock):
                parts.append(
                    _redact_base64_data_urls(json.dumps(block.value, ensure_ascii=False, sort_keys=True))
                )
            elif isinstance(block, ImageBlock):
                parts.append(prompt_text("attachment_image", language))
            elif isinstance(block, AudioBlock):
                parts.append(prompt_text("attachment_audio", language))
            elif isinstance(block, FileBlock):
                parts.append(prompt_text("attachment_file", language))
            elif isinstance(block, ResourceRefBlock):
                parts.append(prompt_text("attachment_resource_ref", language))
        return "\n".join(parts)

    @classmethod
    def _todo_plan(cls, messages: tuple[ModelMessage, ...]) -> tuple[str, bool]:
        call_names = {
            call.tool_call_id: call.name
            for message in messages
            for call in message.tool_calls
        }
        latest_tasks: list[dict[str, Any]] | None = None
        for message in messages:
            if message.role != "tool":
                continue
            if call_names.get(message.tool_call_id or "") != "todo_write":
                continue
            payload = cls._content_payload(message)
            tasks = payload.get("tasks") if isinstance(payload, dict) else None
            if isinstance(tasks, list):
                latest_tasks = [value for value in tasks if isinstance(value, dict)]
        if not latest_tasks:
            return "", False
        has_open_todo = any(cls._todo_status(value) != "completed" for value in latest_tasks)
        compact = []
        for task in latest_tasks:
            item = {
                "id": cls._bounded_todo_field(task.get("id")),
                "status": cls._todo_status(task),
                "content": cls._bounded_todo_field(
                    task.get("content") or task.get("name") or task.get("title")
                ),
            }
            conclusion = cls._bounded_todo_field(task.get("conclusion"))
            if conclusion:
                item["conclusion"] = conclusion
            compact.append(item)
        payload = {
            "source": "latest_todo_write_result",
            "authoritative": True,
            "tasks": compact,
        }
        return (
            "<current_todo_plan>\n"
            + escape(json.dumps(payload, ensure_ascii=False, indent=2))
            + "\n</current_todo_plan>",
            has_open_todo,
        )

    @classmethod
    def _content_payload(cls, message: ModelMessage) -> dict[str, Any] | None:
        for block in message.content:
            if isinstance(block, JsonBlock) and isinstance(block.value, dict):
                return block.value
        text = cls._content_text(message).strip()
        try:
            payload = json.loads(text)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        nested = payload.get("content")
        if isinstance(nested, dict):
            return nested
        if isinstance(nested, str):
            try:
                decoded = json.loads(nested)
            except json.JSONDecodeError:
                pass
            else:
                if isinstance(decoded, dict):
                    return decoded
        return payload

    @staticmethod
    def _bounded_todo_field(value: Any) -> str:
        text = re.sub(r"\s+", " ", str(value or "")).strip()
        if len(text) <= _TODO_FIELD_MAX_CHARS:
            return text
        return text[:_TODO_FIELD_MAX_CHARS].rstrip() + "... [truncated]"

    @staticmethod
    def _todo_status(task: dict[str, Any]) -> str:
        status = str(task.get("status") or "").strip().lower()
        if not status:
            status = "completed" if task.get("completed") is True else "pending"
        return status

    @staticmethod
    def _parse_json(value: str) -> object:
        text = value.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if len(lines) >= 3 and lines[-1].strip() == "```":
                text = "\n".join(lines[1:-1])
                if text.lstrip().lower().startswith("json\n"):
                    text = text.lstrip()[5:]
        return json.loads(text)

    @classmethod
    def _decision(
        cls,
        context: ContinuationContext,
        result: dict[str, Any],
        has_open_todo: bool,
        usage: UsageSummary,
    ) -> ContinuationDecision:
        raw_decision = result.get("decision")
        decision = raw_decision.strip().lower() if isinstance(raw_decision, str) else ""
        reason = result.get("reason")
        reason = reason if isinstance(reason, str) else ""
        if not decision and "task_interrupted" in result:
            interrupted = cls._parse_legacy_boolean(result.get("task_interrupted"))
            interrupted = cls._normalize_legacy_interruption(reason, interrupted)
            decision = "completed" if interrupted else "continue"
        if decision not in {"continue", "completed", "need_user_input", "blocked"}:
            return cls._invalid("Judge returned an invalid decision", usage)
        if has_open_todo and decision not in _OPEN_TODO_ALLOWED_DECISIONS:
            decision = "continue"
            reason = "authoritative Todo still has pending/in_progress items"
        metadata = {"policy": "llm_judge", "implementation": "v1"}
        if decision == "continue":
            if context.step_number >= context.max_steps:
                return ContinuationDecision(
                    action=ContinuationAction.REQUEST_INTERACTION,
                    reason_code="budget.max_steps",
                    reason=tr("recovery.max_steps", context.language),
                    interaction=InteractionDraft(
                        interaction_type="loop_recovery",
                        allowed_decisions=("submit", "cancel"),
                        payload={
                            **recovery_payload(
                                "recovery.max_steps",
                                context.language,
                                reason_code="budget.max_steps",
                            ),
                            "reset_step_budget": True,
                        },
                    ),
                    usage=usage,
                    metadata=metadata,
                )
            return ContinuationDecision(
                action=ContinuationAction.CONTINUE_STEP,
                reason_code="judge.continue",
                reason=reason,
                usage=usage,
                metadata=metadata,
            )
        # A Judge verdict closes this conversational Run; approval and recovery
        # interactions retain a suspended execution that must be resumed.
        if not context.response.text.strip():
            return ContinuationDecision(
                action=ContinuationAction.CONTINUE_STEP,
                reason_code="judge.explanation_required",
                reason={
                    "completed": "Judge completion requires user-facing final text",
                    "need_user_input": "Judge need_user_input requires a user-facing question",
                    "blocked": "Judge blocked requires a user-facing explanation",
                }[decision],
                usage=usage,
                metadata=metadata,
            )
        return ContinuationDecision(
            action=ContinuationAction.COMPLETE_RUN,
            reason_code=f"judge.{decision}",
            reason=reason,
            usage=usage,
            metadata={
                **metadata,
                **({"completion_status": decision} if decision != "completed" else {}),
                **({"needs_user_input": True} if decision == "need_user_input" else {}),
            },
        )

    @staticmethod
    def _invalid(reason: str, usage: UsageSummary) -> ContinuationDecision:
        return ContinuationDecision(
            action=ContinuationAction.CONTINUE_STEP,
            reason_code="judge.invalid_output",
            reason=reason,
            usage=usage,
            metadata={
                "policy": "llm_judge",
                "implementation": "v1",
                "invalid_output": True,
            },
        )

    @staticmethod
    def _parse_legacy_boolean(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized == "true":
                return True
            if normalized == "false":
                return False
        return False

    @staticmethod
    def _normalize_legacy_interruption(reason: str, interrupted: bool) -> bool:
        lowered = reason.strip().lower()
        continue_markers = (
            "waiting for tool call",
            "waiting for generation",
            "waiting for tool",
            "missing execution evidence",
            "missing tool evidence",
            "no execution evidence",
            "no tool result",
            "等待工具调用",
            "等待生成",
            "处理中",
            "缺少执行证据",
            "没有执行证据",
            "缺少工具结果",
            "没有工具结果",
            "aguardando chamada de ferramenta",
            "aguardando geração",
            "sem evidência de execução",
            "sem resultado de ferramenta",
        )
        if any(value in lowered for value in continue_markers):
            return False
        user_markers = (
            "waiting for user",
            "waiting user",
            "need user input",
            "need user confirmation",
            "awaiting user",
            "等待用户",
            "等待用户确认",
            "等待用户输入",
            "需要用户确认",
            "需要用户输入",
            "用户补充",
            "aguardando usuário",
            "aguardando confirmação",
            "entrada do usuário",
            "confirmação do usuário",
        )
        if any(value in lowered for value in user_markers):
            return True
        return interrupted


class LLMJudgeContinuationPolicy:
    """V1 Judge behavior with only V2 runtime safety boundaries retained."""

    plugin_id = "sage.agent.continuation.llm-judge"
    name = "No-tool-call LLM Judge completion policy"
    description = (
        "Uses a judge model to decide completion when no tool call is pending."
    )

    def __init__(self, judge: LLMContinuationJudge) -> None:
        self.judge = judge
        self._budget = BudgetRule()
        self._output_limit = ResponseLimitRule()
        self._flow = FlowBoundaryRule()
        self._pending_tools = ToolOrTextRuleForPendingCalls()
        self._tool_guards = (
            InspectionProgressRule(),
            LoopCorrectionRule(),
            LoopRecoveryRule(6),
        )

    async def decide(self, context: ContinuationContext) -> ContinuationDecision:
        questionnaire = await QuestionnaireRule().evaluate(context)
        if questionnaire is not None:
            return questionnaire
        if context.requested_interaction is not None:
            return ContinuationDecision(
                action=ContinuationAction.REQUEST_INTERACTION,
                reason_code="interaction.requested",
                reason=(
                    context.explicit_status_note
                    or str(context.requested_interaction.payload.get("title") or "")
                    or str(context.requested_interaction.payload.get("prompt") or "")
                    or "an explicit interaction requires user input"
                ),
                interaction=context.requested_interaction,
                metadata={
                    "policy": "llm_judge",
                    "implementation": "v1",
                    "response_language": prompt_language(context.language),
                    "source": "explicit_interaction",
                },
            )
        budget = await self._budget.evaluate(context)
        if budget is not None:
            return budget
        output_limit = await self._output_limit.evaluate(context)
        if output_limit is not None:
            return output_limit
        if context.response.tool_calls:
            for rule in self._tool_guards:
                decision = await rule.evaluate(context)
                if decision is not None:
                    return decision
            pending = await self._pending_tools.evaluate(context)
            assert pending is not None
            return pending
        flow = await self._flow.evaluate(context)
        if flow is not None:
            return flow
        protocol = _v1_protocol_decision(context)
        if protocol is not None:
            return protocol
        if (
            not context.validated_output_progress
            and _trailing_plain_assistant_responses(context.ledger) >= 3
        ):
            return ContinuationDecision(
                action=ContinuationAction.REQUEST_INTERACTION,
                reason_code="judge.plain_text_no_progress",
                reason=tr("recovery.plain_text", context.language),
                interaction=InteractionDraft(
                    interaction_type="loop_recovery",
                    allowed_decisions=("submit", "cancel"),
                    payload={
                        **recovery_payload(
                            "recovery.plain_text",
                            context.language,
                            reason_code="judge.plain_text_no_progress",
                        ),
                        "stop_reason": "plain_text_no_progress",
                    },
                ),
                metadata={"policy": "llm_judge", "implementation": "v1"},
            )
        return await self.judge.decide(context)


class HybridContinuationPolicy:
    """Use typed deterministic rules first and the V1 Judge for final text."""

    plugin_id = "sage.agent.continuation.hybrid"
    name = "Hybrid deterministic and LLM Judge policy"
    description = (
        "Combines deterministic safety rules with an LLM judge for completion."
    )

    def __init__(
        self,
        judge: LLMContinuationJudge,
        *,
        repeat_threshold: int = 3,
    ) -> None:
        self.judge = judge
        self._rules = (
            QuestionnaireRule(),
            BudgetRule(),
            ResponseLimitRule(),
            ExplicitStatusRule(),
            InspectionProgressRule(),
            LoopCorrectionRule(),
            LoopRecoveryRule(repeat_threshold),
            FlowBoundaryRule(),
        )
        self._fallback = ToolOrTextRule()

    async def decide(self, context: ContinuationContext) -> ContinuationDecision:
        for rule in self._rules:
            decision = await rule.evaluate(context)
            if decision is not None:
                return decision
        deterministic = await self._fallback.evaluate(context)
        if deterministic.reason_code != "text.final":
            return deterministic
        judged = await self.judge.decide(context)
        if judged.metadata.get("invalid_output"):
            raise SageV2Error(RuntimeErrorInfo(code="model.structured_output_invalid",
                category=ErrorCategory.VALIDATION, message="Judge returned an invalid verdict",
                safe_to_resume=True, metadata={"usage": judged.usage.model_dump(mode="json")}))
        return judged.model_copy(
            update={"metadata": {**judged.metadata, "policy": "hybrid"}}
        )


def _v1_protocol_decision(
    context: ContinuationContext,
) -> ContinuationDecision | None:
    text = context.response.text.strip()
    if _has_ling_action(text):
        return ContinuationDecision(
            action=ContinuationAction.COMPLETE_RUN,
            reason_code="judge.ling_action",
            reason="ling-action marks a closed reply awaiting an optional user action",
            metadata={"policy": "llm_judge", "implementation": "v1"},
        )
    if text.endswith((":", "：", "...")):
        return ContinuationDecision(
            action=ContinuationAction.CONTINUE_STEP,
            reason_code="judge.v1_must_continue",
            reason="assistant text ends with continuation punctuation",
            metadata={"policy": "llm_judge", "implementation": "v1"},
        )
    return None


def _has_ling_action(text: str) -> bool:
    for fragment in unescape(text).split("<")[1:]:
        raw_tag = fragment.split(">", 1)[0].strip()
        if not raw_tag or raw_tag[0] in "/!?":
            continue
        if raw_tag.split(None, 1)[0].rstrip("/").lower() == "ling-action":
            return True
    return False


def _trailing_plain_assistant_responses(
    messages: tuple[ModelMessage, ...],
) -> int:
    count = 0
    for message in reversed(messages):
        if message.metadata.get("runtime_continuation_guidance"):
            continue
        if message.role in {"user", "tool"}:
            break
        if message.role == "assistant":
            if message.tool_calls:
                break
            if LLMContinuationJudge._content_text(message).strip():
                count += 1
    return count


def _redact_base64_data_urls(value: str) -> str:
    return re.sub(
        r"data:[^;\s]+;base64,[A-Za-z0-9+/=_-]+",
        "[base64 data URL redacted]",
        value,
    )
