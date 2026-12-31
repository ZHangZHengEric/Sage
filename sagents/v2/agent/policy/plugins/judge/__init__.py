"""V1-compatible model-backed completion policies for the V2 runtime."""

from __future__ import annotations

import json
from html import unescape
from typing import Any, Literal
from xml.sax.saxutils import escape

from pydantic import Field

from sagents.v2.agent.policy.continuation import (
    ContinuationAction,
    ContinuationContext,
    ContinuationDecision,
    InteractionDraft,
)
from sagents.v2.agent.policy.plugins._shared.continuation_rules import (
    BudgetRule,
    ExplicitStatusRule,
    FlowBoundaryRule,
    InspectionProgressRule,
    LoopCorrectionRule,
    LoopRecoveryRule,
    QuestionnaireRule,
    ResponseLimitRule,
    ToolOrTextRule,
    ToolOrTextRuleForPendingCalls,
)
from sagents.v2.agent.policy.plugins.judge.evidence import (
    EvidenceExtractor,
    tool_evidence,
)
from sagents.v2.context.plugins.summarizer_model.auxiliary import stream_auxiliary_model
from sagents.v2.contracts.common import StrictModel, new_id
from sagents.v2.contracts.conversation import is_user_request
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.contracts.items import (
    AudioBlock,
    FileBlock,
    ImageBlock,
    JsonBlock,
    ResourceRefBlock,
    TextBlock,
    UsageSummary,
)
from sagents.v2.i18n import recovery_payload, tr
from sagents.v2.model import ModelEventKind, ModelMessage, ModelProvider, ModelRequest
from sagents.v2.model.media_evidence import media_evidence, media_history_text
from sagents.v2.model.provider import (
    DEFAULT_AUXILIARY_MODEL_TIMEOUT_SECONDS,
    auxiliary_model_timeout_error,
)
from sagents.v2.model.recovery_scope import reserve_additional_request, scoped_recovery
from sagents.v2.prompt_i18n import prompt_language, prompt_text

_HISTORY_CHARS = 6_000
_SKILL_CHECK_CHARS = 2_400
_MEDIA_HISTORY_CHARS = 2_000
_TODO_FIELD_MAX_CHARS = 300
_OPEN_TODO_ALLOWED_DECISIONS = frozenset({"continue", "delegated", "need_user_input", "blocked"})


def _usage_coverage(attempts: list[UsageSummary]) -> dict:
    reported = sum(item.reported for item in attempts)
    costs = [item.cost for item in attempts if item.cost is not None]
    return {
        "attempted": len(attempts),
        "reported": reported,
        "unreported": len(attempts) - reported,
        "unknown_cost_attempts": len(attempts) - len(costs),
        "known_cost_subtotal": sum(costs) if costs else None,
    }


def _pending_usage(attempts: list[UsageSummary]) -> UsageSummary:
    # In a Run, failed attempts are recorded separately. Pass the provider's
    # exact usage through so pricing retains model identity and cache details.
    if not attempts:
        return UsageSummary()
    if len(attempts) == 1:
        return attempts[0]

    # Standalone callers can retry without a usage recorder. Keep their raw
    # reports separate rather than merging provider-specific billing fields.
    coverage = _usage_coverage(attempts)
    return UsageSummary(
        reported=coverage["unreported"] == 0,
        input_tokens=sum(item.input_tokens for item in attempts),
        output_tokens=sum(item.output_tokens for item in attempts),
        cached_input_tokens=sum(item.cached_input_tokens for item in attempts),
        reasoning_tokens=sum(item.reasoning_tokens for item in attempts),
        cost=None if coverage["unknown_cost_attempts"] else coverage["known_cost_subtotal"],
        models=tuple(dict.fromkeys(model for item in attempts for model in item.models)),
        provider_usage={
            "judge_attempts": [item.provider_usage for item in attempts],
            "judge_usage_coverage": coverage,
        },
    )


def _section(name: str, body: str) -> str:
    return f"<{name}>\n{body}\n</{name}>"


def _excerpt(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = (limit - 7) // 2
    return text[:half] + " [...] " + text[-half:]


def _skill_checks(segment: str) -> str:
    """Read Markdown headings and nested sections, ignoring fenced examples."""
    _, tag, body = segment.partition("<skill_content>")
    text = unescape(body.partition("</skill_content>")[0]) if tag else segment
    if len(text) <= 240 and "#" not in text:
        return escape(text)
    checks = []
    depth = 0
    fence = ""
    for line in text.splitlines():
        marker = line.lstrip(" ")
        if fence:
            if len(marker.rstrip()) >= len(fence) and not marker.rstrip().strip(fence[0]):
                fence = ""
        elif len(line) - len(marker) <= 3:
            if marker.startswith(("~~~", "```")):
                fence = marker[:len(marker) - len(marker.lstrip(marker[0]))]
            elif marker.startswith("#"):
                title = marker.lstrip("#")
                level = len(marker) - len(title)
                if level <= 6 and title[:1].isspace() and (not depth or level <= depth):
                    heading = title.casefold().replace("-", " ")
                    words = set(heading.split())
                    matched = words.intersection({
                        "acceptance", "verification", "verify", "checklist", "completion",
                        "deliverables", "deliverable", "delivery", "deliver", "handoff",
                        "validation", "validate",
                    }) or any(key in heading for key in (
                        "验收", "交付", "核验", "完成标准", "验证", "最终检查", "质量检查",
                        "hand off", "quality check", "final check", "definition of done",
                    ))
                    depth = level if matched else 0
        if depth:
            checks.append(line)
    return escape(_excerpt("\n".join(checks).strip() or text, 1_200))


def _share_check_budget(checks: list[str]) -> str:
    """Share space across active Skills, returning unused space to longer ones."""
    remaining = _SKILL_CHECK_CHARS - len(checks) + 1
    if remaining < 16 * len(checks):
        return _excerpt("\n".join(checks), _SKILL_CHECK_CHARS)
    excerpts = checks.copy()
    shortest_first = sorted(range(len(checks)), key=lambda i: len(checks[i]))
    for position, index in enumerate(shortest_first):
        limit = remaining // (len(checks) - position)
        excerpts[index] = _excerpt(checks[index], limit)
        remaining -= len(excerpts[index])
    return "\n".join(excerpts)


def _system_sections(context: ContinuationContext) -> tuple[str, str, str]:
    """Read provenance from the assembler, never infer boundaries from Skill prose."""
    text = context.agent_system_requirements
    layout = context.system_layout
    if not layout or sum(n for _, n in layout) + len(layout) - 1 != len(text):
        return text, "", ""
    requirements, summaries, background = [], [], []
    checks = []
    offset = 0
    for key, length in layout:
        segment = text[offset:offset + length]
        offset += length + 1
        if key == "context_summary":
            summaries.append(segment.strip().removeprefix("<conversation_summary>").removesuffix(
                "</conversation_summary>"
            ).strip())
        elif key == "background_tasks":
            background.append(segment)
        elif key.startswith("active_skill:"):
            if excerpt := _skill_checks(segment):
                checks.append(excerpt)
        elif key not in {"sandbox_environment", "available_skills", "runtime_state",
                          "managed_sessions", "system_reminder_hint", "runtime_context_hint",
                          "runtime_tool_index"}:
            requirements.append(segment)
    if checks:
        requirements.append(_section("skill_checks", _share_check_budget(checks)))
    return ("\n".join(requirements),
            "\n".join(summaries), "\n".join(background))


class JudgeVerdict(StrictModel):
    """Superset of verdicts. The active phase narrows the success verdict."""

    decision: Literal["continue", "completed", "delegated", "need_user_input", "blocked"]
    reason: str = Field(default="", max_length=4_000)


class LLMContinuationJudge:
    """Judge the current scope with bounded evidence and private schema repair."""

    def __init__(
        self,
        model: ModelProvider,
        *,
        model_binding: str = "fast",
        evidence_extractor: EvidenceExtractor | None = None,
        timeout_seconds: float = DEFAULT_AUXILIARY_MODEL_TIMEOUT_SECONDS,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be greater than zero")
        self.evidence_extractor = evidence_extractor
        self.model = model
        self.model_binding = model_binding
        self.timeout_seconds = float(timeout_seconds)

    @scoped_recovery
    async def decide(self, context: ContinuationContext) -> ContinuationDecision:
        judge_input, has_open_todo = self._judge_input(context)
        language = prompt_language(context.language)
        phase = context.judge_phase or "normal"
        verdict = "delegated" if phase == "handoff" else "completed"
        instructions = prompt_text(
            "judge_system", language, scope=prompt_text(f"judge_scope_{phase}", language),
            verdict=verdict,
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
                **({"background_phase": context.judge_phase} if context.judge_phase else {}),
                "implementation": "v1",
                "response_language": prompt_language(context.language),
            },
        )
        original = request
        evidence = request.messages[1]

        def remember_summary(message: ModelMessage) -> None:
            # Schema repairs must not restore an input already rejected for size.
            nonlocal evidence
            evidence = message

        attempts: list[UsageSummary] = []
        from sagents.v2.model.recovery_scope import current_recovery_scope
        scope = current_recovery_scope()
        record_failed = scope.record_failed_usage if scope else None
        limit = scope.config.argument_repairs if scope else 2
        for attempt in range(limit + 1):
            completed = None
            async for event in stream_auxiliary_model(
                self.model, request, timeout_seconds=self.timeout_seconds, on_summary=remember_summary,
                timeout_error=auxiliary_model_timeout_error(
                    code="agent.continuation.judge_timeout", operation="LLM continuation Judge",
                    timeout_seconds=self.timeout_seconds, plugin_id="sage.agent.continuation.llm-judge",
                ).info,
            ):
                if event.kind == ModelEventKind.COMPLETED:
                    completed = event.response
            reason = "Judge returned an invalid structured verdict"
            current = completed.usage if completed is not None else UsageSummary()
            attempts.append(current)
            # Coverage spans the whole decision. Only return usage that the
            # failure recorder has not already persisted.
            usage = current if record_failed is not None else _pending_usage(attempts)
            coverage = _usage_coverage(attempts)
            if completed is not None:
                try:
                    result = self._parse_json(completed.text.strip() or completed.reasoning.strip())
                except (TypeError, ValueError):
                    result = None
                if isinstance(result, dict) and not completed.tool_calls:
                    decision = self._decision(context, result, has_open_todo, usage)
                    if decision.reason_code != "judge.invalid_output":
                        return decision.model_copy(update={
                            "metadata": {**decision.metadata, "judge_usage_coverage": coverage},
                        })
                    reason = decision.reason
            error = RuntimeErrorInfo(code="model.structured_output_invalid", category=ErrorCategory.VALIDATION,
                message=reason, safe_to_resume=True, metadata={
                    "usage": usage.model_dump(mode="json"), "judge_usage_coverage": coverage,
                })
            if record_failed is not None:
                await record_failed(current)
            if attempt == limit:
                raise SageV2Error(error)
            await reserve_additional_request("arguments", purpose="judge_schema", error=error)
            correction = (
                f"\n\n{reason}. Return one JSON object with decision (continue, {verdict}, "
                "need_user_input, or blocked) and reason. Judge only the supplied "
                "evidence; do not execute the task or invent missing results."
            )
            request = original.model_copy(update={
                "request_id": new_id("judge_repair"),
                "messages": (
                    original.messages[0],
                    evidence,
                    ModelMessage(role="user", content=(TextBlock(text=correction),),
                                 metadata={"inference_view_only": True, "runtime_continuation_guidance": True}),
                ),
            })
        raise AssertionError("unreachable Judge recovery state")

    def _judge_input(self, context: ContinuationContext) -> tuple[str, bool]:
        language = prompt_language(context.language)
        view = context.projected_messages
        requirements, summary, background = _system_sections(context)
        if context.judge_phase == "delivery":
            # Intervening chat is outside the delivery notice.
            summary = ""
            view = context.ledger
        history = context.ledger if view is None else view
        messages = self._recent_request_trace(history)
        previous = history[:len(history) - len(messages)]
        canonical = self._recent_request_trace(context.ledger) if context.ledger else messages
        requests = [
            self._request_text(m, language) for m in canonical if self._is_request(m)
        ]
        # A summary may cover a failed result. Derive compact outcomes from
        # the current task in the windowed ledger, never from summary prose.
        trace = tool_evidence(canonical, extractor=self.evidence_extractor)
        receipts = []
        for message in messages:
            if message.role != "assistant":
                continue
            if receipt := media_history_text(message.metadata):
                receipts.append(receipt)
                if message.tool_calls:
                    receipts.append(self._content_text(message, language=language))
        if receipts:
            trace += "\n" + _excerpt("\n".join(receipts), _MEDIA_HISTORY_CHARS)
        verified = ""
        if context.judge_phase == "handoff":
            # Only verified receipts can establish coverage of the requested work.
            accepted_ids = set(context.background_task_ids)
            submissions = {
                call.tool_call_id: call.arguments.get("tasks")
                for message in canonical if message.role == "assistant"
                for call in message.tool_calls if call.name == "sys_submit_background_tasks"
            }
            briefs = []
            for message in canonical:
                requested = submissions.get(message.tool_call_id)
                if message.role != "tool" or not isinstance(requested, list):
                    continue
                for block in message.content:
                    if not isinstance(block, JsonBlock) or not isinstance(block.value, dict):
                        continue
                    tasks = block.value.get("tasks")
                    if not isinstance(tasks, list) or len(tasks) != len(requested):
                        continue
                    if all(isinstance(t, dict) and t.get("task_id") in accepted_ids for t in tasks):
                        briefs.extend(requested)
            verified = _section("verified_briefs", escape(_excerpt(json.dumps(briefs, ensure_ascii=False), 6000)))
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
        agent = [_section(
            "agent_system_requirements", prompt_text("judge_reference", language) + "\n" + requirements
        )]
        # The unchanged judge instructions check availability of mandated
        # interaction tools. Do not resend the entire tool catalog.
        # Compare complete tool identifiers, so "ask" cannot match "task".
        identifiers = set("".join(
            c if c.isascii() and (c.isalnum() or c in "_-") else " " for c in requirements
        ).split())
        relevant = [name for name in context.available_tools if name in identifiers]
        if relevant:
            agent.append(_section("available_tools", json.dumps(relevant, ensure_ascii=False)))
        earlier = self._earlier_replies(canonical, context.response.text, language)
        history_text = self._history(
            previous, summary, language, budget=_HISTORY_CHARS - len(earlier)
        )
        sections = [
            f"<runtime_phase>{context.judge_phase or 'normal'}</runtime_phase>",
            _section("agent_context", "\n".join(agent)),
            _section("task", "\n".join(task)),
            _section("history_summary", escape(history_text)) if history_text else "",
            earlier,
            _section("execution_trace", escape(trace)) if trace else "",
            verified,
            _section("task_state", "\n".join(filter(None, (todo_plan, background)))) if todo_plan or background else "",
            _section("latest_assistant_response", escape(_redact_base64_data_urls(context.response.text))),
        ]
        return "\n\n".join(filter(None, sections)), has_open_todo

    @staticmethod
    def _is_request(message: ModelMessage) -> bool:
        if message.role == "user" and message.metadata.get("background_delivery_of"):
            return True
        return (is_user_request(message)
                and not message.metadata.get("source_tool_call_id")
                and not message.metadata.get("hidden_from_chat"))

    @classmethod
    def _request_text(cls, message: ModelMessage, language: str) -> str:
        text = cls._content_text(message, language=language)
        if message.metadata.get("runtime_context_injected"):
            _, marker, user = text.partition("</runtime_context>\n\n<user_request>\n")
            if marker:
                return user.removesuffix("\n</user_request>")
        return text

    @classmethod
    def _recent_request_trace(
        cls, messages: tuple[ModelMessage, ...],
    ) -> tuple[ModelMessage, ...]:
        last_user_index = None
        for index, message in enumerate(messages):
            if cls._is_request(message) and (
                last_user_index is None or not message.metadata.get("steer_id")
            ):
                last_user_index = index
        selected = (
            messages[last_user_index:] if last_user_index is not None else messages
        )
        # Steering refines the current request without starting another task.
        return tuple(selected)

    @classmethod
    def _earlier_replies(
        cls, messages: tuple[ModelMessage, ...], latest: str, language: str
    ) -> str:
        # An earlier reply may have been rejected by continuation policy. Never
        # mix it with receipts or use it as the candidate final response.
        excerpts = []
        latest = _redact_base64_data_urls(latest).strip()
        for message in reversed(messages):
            if cls._is_request(message):
                break  # Do not revive a draft superseded by user steering.
            if (message.role != "assistant" or message.tool_calls
                    or message.metadata.get("hidden_from_chat")
                    or message.metadata.get("runtime_continuation_guidance")):
                continue
            text = cls._content_text(message, language=language).strip()
            if text and text != latest:
                excerpts.append(text)
                if len(excerpts) == 2:
                    break
        if not excerpts:
            return ""
        limit = 1_400 // len(excerpts)
        context = "\n".join(_excerpt(escape(text), limit) for text in reversed(excerpts))
        return _section("earlier_assistant_responses", _section("context_only", context))

    @classmethod
    def _history(
        cls, messages: tuple[ModelMessage, ...], summary: str, language: str, *,
        budget: int = _HISTORY_CHARS,
    ) -> str:
        """Keep recent closed user/answer pairs within the projected history."""
        pairs = []
        users: list[str] = []
        answer = ""
        for message in messages:
            if message.metadata.get("runtime_continuation_guidance"):
                answer = ""
                continue
            if cls._is_request(message):
                if not message.metadata.get("steer_id"):
                    if users and answer:
                        pairs.append((users, answer))
                    users = []
                users.append(cls._request_text(message, language))
                answer = ""
            elif message.role == "assistant" and not message.metadata.get("hidden_from_chat"):
                # A tool call invalidates any earlier progress-only text.
                answer = "" if message.tool_calls else cls._content_text(message, language=language)
        if users and answer:
            pairs.append((users, answer))
        summary = _excerpt(summary, budget // 2 if pairs else budget)
        remaining = budget - len(summary)
        recent = []
        for questions, reply in reversed(pairs[-2:]):
            if remaining < 200:
                break
            limit = min(1_500, (remaining - 24) // 2)
            request = _excerpt("\n".join(questions), limit)
            pair = f"user: {request}\nassistant: {_excerpt(reply, limit)}"
            recent.append(pair)
            remaining -= len(pair) + 1
        return "\n".join(filter(None, (summary, *reversed(recent))))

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
            if message.metadata.get("runtime_tool_status") in {"failed", "cancelled", "declined"}:
                continue
            if call_names.get(message.tool_call_id or "") != "todo_write":
                continue
            payload = cls._content_payload(message)
            tasks = payload.get("tasks") if isinstance(payload, dict) else None
            if isinstance(tasks, list):
                latest_tasks = [value for value in tasks if isinstance(value, dict)]
        if not latest_tasks:
            return "", False
        pending = [task for task in latest_tasks if cls._todo_status(task) != "completed"]
        compact = []
        # Keep the hard gate independent of how many descriptions fit.
        remaining = 2_000
        for task in sorted(pending, key=lambda item: cls._todo_status(item) != "in_progress"):
            item = {
                "id": cls._bounded_todo_field(task.get("id")),
                "status": cls._bounded_todo_field(cls._todo_status(task)),
                "content": cls._bounded_todo_field(
                    task.get("content") or task.get("name") or task.get("title")
                ),
            }
            conclusion = cls._bounded_todo_field(task.get("conclusion"))
            if conclusion:
                item["conclusion"] = conclusion
            size = len(json.dumps(item, ensure_ascii=False))
            if size > remaining:
                break
            compact.append(item)
            remaining -= size
        payload = {
            "source": "latest_todo_write_result",
            "authoritative": True,
            "completed_count": len(latest_tasks) - len(pending),
            "open_count": len(pending),
            "omitted_open_count": len(pending) - len(compact),
            "tasks": compact,
        }
        return (
            "<current_todo_plan>\n"
            + escape(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            + "\n</current_todo_plan>",
            bool(pending),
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
        text = " ".join(str(value or "").split())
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
        if decision == "delegated" and context.judge_phase != "handoff":
            return cls._invalid("Use a verdict allowed for this phase", usage)
        if decision == "completed" and context.judge_phase == "handoff":
            return cls._invalid("Use delegated for a sufficient handoff or identify what is missing", usage)
        if decision not in {"continue", "completed", "delegated", "need_user_input", "blocked"}:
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
                    "delegated": "A handoff requires a user-facing acknowledgement",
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
    if context.judge_phase is None and _has_ling_action(text):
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
    output = []
    pos = 0
    while (start := value.find("data:", pos)) >= 0:
        end = start + 5
        while end < len(value) and value[end] != ";" and not value[end].isspace():
            end += 1
        output.append(value[pos:start])
        if not value.startswith(";base64,", end):
            output.append(value[start:end])
            pos = end
            continue
        pos = end + len(";base64,")
        while pos < len(value) and value[pos].isascii() and (value[pos].isalnum() or value[pos] in "+/=_-"):
            pos += 1
        output.append("[base64 data URL redacted]")
    return "".join((*output, value[pos:]))
