"""Independent Fibre Runs and their bounded task projections."""

from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import sha256
from html import escape

from pydantic import Field
from sagents.v2.prompt_i18n import prompt_language, prompt_text
from sagents.v2.model.delivery_text import clean_delivery_text

from sagents.v2.contracts.commands import (
    BACKGROUND_NEXT_TURN,
    INTERRUPTED_BY_USER_MESSAGE,
    CancelRun,
    InputItem,
    StartRun,
    SteerRun,
)
from sagents.v2.contracts.common import Identifier, StrictModel
from sagents.v2.contracts.errors import (
    ErrorCategory,
    NotFoundError,
    RuntimeErrorInfo,
    SageV2Error,
)
from sagents.v2.contracts.events import ItemEventData, ToolEventData
from sagents.v2.contracts.interactions import InteractionStatus
from sagents.v2.contracts.items import (
    AudioBlock, FileBlock, ImageBlock, ItemStatus, MessageItemData, ResourceRefBlock,
    TextBlock, ToolResultItemData, Visibility,
)
from sagents.v2.contracts.run_state import RunSnapshot, RunState, TERMINAL_RUN_STATES
from sagents.v2.runtime.observability.logs import get_logger
from sagents.v2.runtime.session.access import AuthorizedSessionAccess

BACKGROUND_TOOLS = (
    "sys_submit_background_tasks",
    "sys_list_background_tasks",
    "sys_get_background_task",
    "sys_update_background_task",
    "sys_stop_background_task",
)
BACKGROUND_INVOCATION = "background_delegation"
_LOGGER = get_logger(__name__)
PROGRESS_TOOL = "sys_report_background_progress"
RESULT_PAGE_SIZE = 4096
MAX_DELIVERY_ATTEMPTS = 3
MAX_FOLLOWUP_DEPTH = 3


def _input_text(command):
    return "\n".join(
        block.text for item in command.input if item.role == "user"
        for block in item.content if isinstance(block, TextBlock)
    )


async def task_lineage(store, worker_id, session_id):
    """Resolve only durable worker -> source links from the same conversation."""
    chain = []
    while worker_id:
        worker = await store.get_start_command(worker_id)
        source_id = worker.background_of_run_id
        if not source_id or (await store.get_run(source_id)).session_id != session_id:
            raise ValueError("Invalid background task lineage")
        source = await store.get_start_command(source_id)
        chain.append((worker_id, source_id, source))
        if len(chain) > MAX_FOLLOWUP_DEPTH + 1:
            raise ValueError("Background follow-up depth exceeded")
        worker_id = source.background_delivery_of
    return chain


def delivery_message_id(result):
    """Publish only the last accepted answer, never a provisional model step."""
    if result is None or result.outcome != RunState.COMPLETED:
        return None
    for item in reversed(result.final_items):
        if (item.visibility == Visibility.PUBLIC and item.status == ItemStatus.COMPLETED
                and isinstance(item.data, MessageItemData) and item.data.role == "assistant"
                and any(isinstance(block, (FileBlock, ImageBlock, AudioBlock, ResourceRefBlock))
                        or (isinstance(block, TextBlock) and clean_delivery_text(block.text).strip())
                        for block in item.data.content)):
            return item.item_id
    return None


def _delivery_retryable(result):
    # A new Run has a new operation namespace. Never replay after tool work.
    return bool(
        result and result.outcome == RunState.FAILED and result.error
        and result.error.retryable and result.error.safe_to_resume
        and result.error.category in {ErrorCategory.PROVIDER_TRANSIENT, ErrorCategory.RATE_LIMITED}
        and not any(item.data.kind in {"tool_call", "tool_result"} for item in result.final_items)
    )


def _delivery_notice(command: StartRun, task: dict, language: str) -> str:
    brief = task["brief"].strip()
    original = (command.config.metadata.get("original_task") or "").strip() or brief
    zh = prompt_language(language) == "zh"
    state = task["state"]
    if zh:
        state = {"completed": "已完成", "failed": "失败", "waiting_for_user": "等待用户"}.get(state, state)
    fields = [
        ("任务ID" if zh else "Task ID", task["task_id"]),
        ("任务名称" if zh else "Task name", task["title"]),
        ("任务状态" if zh else "Status", state),
    ]
    if task["interaction"] is not None:
        fields.append(("交互类型" if zh else "Interaction type", task["interaction"]["interaction_type"]))
    fields.append(("原始任务要求" if zh else "Original request", original))
    if brief and brief != original:
        fields.append(("委派执行要求" if zh else "Delegated instructions", brief))
    if task.get("source_request"):
        fields.append(("用户请求" if zh else "User request", task["source_request"]))
    if task.get("previous_reply"):
        fields.append(("此前已回复" if zh else "Previously sent", task["previous_reply"]))
    result = task.get("result_text") or task["summary"]
    references = json.dumps(task.get("artifacts", [])[:10], ensure_ascii=False)
    if task.get("artifacts"):
        fields.append(("产物" if zh else "Artifacts", references[:2048]))
    if task.get("evidence"):
        fields.append(("操作记录" if zh else "Operations", json.dumps(task["evidence"], ensure_ascii=False)))
    if task.get("siblings"):
        fields.append(("相关任务" if zh else "Related tasks", json.dumps(task["siblings"], ensure_ascii=False)))
    if len(result) > RESULT_PAGE_SIZE or len(task.get("artifacts", ())) > 10 or len(references) > 2048:
        fields.append(("截断" if zh else "Truncated",
                       f"true; result_chars={len(result)}, artifacts={len(task['artifacts'])}; "
                       "sys_get_background_task(task_id, offset=0, artifact_offset=0)"))
    fields.append(("执行结果" if zh else "Result", result[:RESULT_PAGE_SIZE]))
    separator = "：" if zh else ": "
    data = "\n".join(f"{label}{separator}{escape(value, quote=False)}" for label, value in fields)
    return (
        "<background_task_notification>\n"
        + prompt_text("fibre_background_delivery", language)
        + f"\n\n<task>\n{data}\n</task>\n</background_task_notification>"
    )


class BackgroundTaskInstruction(StrictModel):
    request_id: Identifier
    text: str = Field(min_length=1, max_length=16_000)


class BackgroundTaskStop(StrictModel):
    request_id: Identifier


class BackgroundInteractionRevision(StrictModel):
    interaction_id: Identifier
    revision: int = Field(ge=0)
    suspension_revision: int = Field(ge=0)
    interaction_revision: int = Field(ge=0)


class BackgroundTaskReply(StrictModel):
    decision: Identifier
    expected: BackgroundInteractionRevision
    payload: dict = Field(default_factory=dict)


async def _outcome_boundary(access, run, context):
    """Resource cleanup can advance the Run revision after its outcome.

    Each resource commit appends one sandbox event. Walk only this suffix so
    a release cannot hide a cancellation or change a worker result's identity.
    """
    end = run.last_run_sequence
    revision = run.revision
    while end:
        start = max(0, end - 16)
        events = await access.read_events(run.run_id, context, after_sequence=start, limit=end - start)
        for event in reversed(events):
            if not event.type.startswith("sandbox."):
                interrupted = event.type == "run.cancelled" and event.data.reason == INTERRUPTED_BY_USER_MESSAGE
                return revision, interrupted
            revision -= 1
        end = start
    return run.revision, False


@dataclass(frozen=True)
class DeliveryHistory:
    key: str
    runs: tuple[RunSnapshot, ...]
    failures: int
    interrupted: bool

    @property
    def next_key(self):
        return self.key if not self.runs else f"{self.key}:retry:{len(self.runs) + 1}"


async def delivery_history(access, run, session_id, context):
    """Resolve prior reports from durable receipts. User interrupts cost no provider retries."""
    revision, _ = await _outcome_boundary(access, run, context)
    # Older versions could admit the first report during or after cleanup.
    # Reuse that receipt if present. New reports use the outcome revision.
    for candidate in range(revision, run.revision + 1):
        prefix = f"background-delivery:{run.run_id}:{candidate}"
        found = await access.find_start_run(session_id, prefix, context)
        if found is not None:
            break
    else:
        return DeliveryHistory(f"background-delivery:{run.run_id}:{revision}", (), 0, False)

    history = []
    failures = 0
    interrupted = False
    while found is not None:
        delivery, command = found
        if command.background_delivery_of != run.run_id:
            raise ValueError("Invalid background delivery receipt")
        history.append(delivery)
        interrupted = False
        if delivery.state == RunState.CANCELLED:
            _, interrupted = await _outcome_boundary(access, delivery, context)
        if delivery.state == RunState.FAILED:
            failures += 1
            if failures >= MAX_DELIVERY_ATTEMPTS:
                break
        elif not interrupted:
            break
        found = await access.find_start_run(session_id, f"{prefix}:retry:{len(history) + 1}", context)
    return DeliveryHistory(prefix, tuple(history), failures, interrupted)


class BackgroundTasks:
    def __init__(self, runtime, *, enqueue=None):
        self.runtime = runtime
        self.store = runtime.session_store
        self.access = AuthorizedSessionAccess(self.store, runtime=runtime)
        self._enqueue = enqueue

    async def enqueue(self, handle, context):
        if handle.state != RunState.QUEUED:
            return
        try:
            await self._enqueue(handle, context)
        except Exception as exc:
            # The accepted root Run is recovered by the dispatcher's durable
            # intent scan, including when the process exits before submission.
            _LOGGER.exception(
                "background.enqueue_failed",
                "Background Run remains queued",
                exc,
                run_id=handle.run_id,
            )

    async def find_legacy_submission(self, command, context):
        source_run_id = command.background_of_run_id
        await self.access.get_run(source_run_id, context)
        for child in await self.store.managed_session_heads(source_run_id):
            if child.first.invocation_mode != BACKGROUND_INVOCATION:
                continue
            found = await self.access.find_start_run(
                child.first.session_id, command.idempotency_key, context
            )
            if found is None:
                continue
            run, accepted = found
            if (
                accepted.background_of_run_id == source_run_id
                and accepted.agent_id == command.agent_id
                and accepted.input == command.input
                and accepted.config.metadata.get("workspace_policy") == "private_child"
                and command.config.metadata.get("workspace_policy") == "shared_parent"
            ):
                return run
        return None

    async def _authorized(self, task_id, context, source_session_id=None):
        run = await self.access.get_run(task_id, context)
        command = await self.store.get_start_command(task_id)
        if command.background_of_run_id is not None:
            origin = await self.access.get_run(command.background_of_run_id, context)
            if source_session_id is None or origin.session_id == source_session_id:
                return run, command, origin
        raise NotFoundError(
            RuntimeErrorInfo(
                code="background.task_not_found",
                category=ErrorCategory.VALIDATION,
                message="Background task not found",
            )
        )

    async def detail(
        self, task_id, context, *, source_session_id=None, include_result=False
    ):
        run, command, origin = await self._authorized(
            task_id, context, source_session_id
        )
        return await self._detail(
            run, command, origin.session_id, context, include_result=include_result
        )

    async def _detail(
        self, run, command, origin_session_id, context, *, include_result=False, history=None
    ):
        summary = ""
        result_text = ""
        artifacts = []
        interaction = None
        expected = None
        delivery_run_id = None
        delivery_finished = False
        delivery_state = "cancelled" if run.state == RunState.CANCELLED else "pending"
        delivery_attempt = 0
        evidence = []
        delivery_messages = []
        hidden_delivery_message_ids = []
        latest_activity = None
        state = run.state.value
        if run.state in TERMINAL_RUN_STATES:
            result = await self.store.get_run_result(run.run_id)
            if result is not None:
                messages = [
                    "\n".join(
                        block.text
                        for block in item.data.content
                        if isinstance(block, TextBlock)
                    )
                    for item in result.final_items
                    if isinstance(item.data, MessageItemData)
                    and item.data.role == "assistant"
                ]
                result_text = next(
                    (text for text in reversed(messages) if text.strip()), ""
                )
                if not result_text and result.error is not None:
                    result_text = result.error.message
                summary = result_text[:1200]
                if include_result:
                    names = {item.data.tool_call_id: item.data.tool_name for item in result.final_items
                             if item.data.kind == "tool_call"}
                    evidence = [
                        {"tool": names.get(item.data.tool_call_id), "call_id": item.data.tool_call_id,
                         "error": item.data.error.code if item.data.error else None}
                        for item in result.final_items if isinstance(item.data, ToolResultItemData)
                    ][-12:]
                artifacts = [
                    value.model_dump(mode="json") for value in result.artifacts
                ]
        elif run.state == RunState.SUSPENDED:
            suspension = (
                await self.store.get_suspension(run.suspension_id)
                if run.suspension_id
                else None
            )
            waiting = (
                await self.store.get_interaction(suspension.interaction_id)
                if suspension and suspension.interaction_id
                else None
            )
            if waiting is not None and waiting.status == InteractionStatus.PENDING:
                interaction = waiting.model_dump(mode="json")
                expected = BackgroundInteractionRevision(
                    interaction_id=waiting.interaction_id,
                    revision=run.revision,
                    suspension_revision=suspension.expected_revision,
                    interaction_revision=waiting.expected_revision,
                ).model_dump(mode="json")
            state = "waiting_for_user"
        elif run.state in {RunState.RESUMING, RunState.SUSPEND_REQUESTED}:
            state = "running"
        if run.state not in TERMINAL_RUN_STATES and run.state != RunState.QUEUED:
            events = await self.store.read_events(
                run.run_id, after_sequence=max(0, run.last_run_sequence - 200)
            )
            summary = next(
                (
                    progress
                    for event in reversed(events)
                    if (progress := self._progress(event))
                ),
                "",
            )
            latest_activity = next(
                (
                    {
                        "tool_name": event.data.tool_name,
                        "type": event.type,
                        "at": event.occurred_at.isoformat(),
                    }
                    for event in reversed(events)
                    if isinstance(event.data, ToolEventData)
                    and event.type in {
                        "tool.call.started", "tool.call.succeeded", "tool.call.failed",
                        "tool.call.awaiting_approval",
                    }
                ),
                None,
            )
        if (
            run.state in {RunState.COMPLETED, RunState.FAILED}
            or interaction is not None
        ):
            if history is None:
                history = await delivery_history(self.access, run, origin_session_id, context)
            delivery_attempt = len(history.runs)
            if history.runs:
                delivered = history.runs[-1]
                delivery_run_id = delivered.run_id
                delivery_state = delivered.state.value
                if delivered.state in TERMINAL_RUN_STATES:
                    delivery_finished = True
                    # Older clients cached a synthetic chat message at this key.
                    hidden_delivery_message_ids.append(history.key)
                    result = await self.store.get_run_result(delivered.run_id)
                    final_id = delivery_message_id(result)
                    if final_id:
                        delivery_state = "delivered"
                    elif delivered.state == RunState.COMPLETED:
                        delivery_state = "no_answer"
                    elif (history.interrupted
                          or (history.failures < MAX_DELIVERY_ATTEMPTS and _delivery_retryable(result))):
                        delivery_finished = False
                        delivery_state = "retry_pending"
                    if result is not None:
                        for item in result.final_items:
                            if (
                                item.status != ItemStatus.COMPLETED
                                or item.visibility != Visibility.PUBLIC
                                or not isinstance(item.data, MessageItemData)
                                or item.data.role != "assistant"
                            ):
                                continue
                            original = "\n".join(
                                block.text for block in item.data.content
                                if isinstance(block, TextBlock)
                            ).strip()
                            text = clean_delivery_text(original)
                            if text and item.item_id == final_id:
                                delivery_messages.append({
                                    "id": item.item_id,
                                    "created_at": item.created_at.isoformat(),
                                    "text": text,
                                })
                            elif original:
                                hidden_delivery_message_ids.append(item.item_id)
        return {
            "task_id": run.run_id,
            "session_id": run.session_id,
            "source_session_id": origin_session_id,
            "source_run_id": command.background_of_run_id,
            "tool_call_id": command.config.metadata.get("parent_tool_call_id"),
            "title": command.config.metadata["task_name"],
            "state": state,
            "updated_at": run.updated_at.isoformat(),
            "summary": summary,
            "latest_activity": latest_activity,
            "artifacts": artifacts,
            "interaction": interaction,
            "interaction_expected": expected,
            "delivery_run_id": delivery_run_id,
            "delivery_finished": delivery_finished,
            "delivery_state": delivery_state,
            "delivery_attempt": delivery_attempt,
            "delivery_succeeded": delivery_state == "delivered",
            "summary_truncated": len(result_text) > len(summary),
            "delivery_messages": delivery_messages,
            "hidden_delivery_message_ids": hidden_delivery_message_ids,
            **({
                "result_text": result_text,
                "evidence": evidence,
                "brief": _input_text(command),
            } if include_result else {}),
            "cursor": run.last_run_sequence,
        }

    async def page(self, session_ids, context, *, state=None, cursor=None, limit=50):
        rows = []
        for session_id in session_ids:
            await self.access.authorize_session(session_id, context)
            runs = await self.access.list_session_runs(session_id, context)
            if runs:
                rows.extend(
                    child.first.run_id
                    for child in await self.store.managed_session_heads(runs[-1].run_id)
                    if child.first.invocation_mode == BACKGROUND_INVOCATION
                )
        items = []
        for task_id in sorted(set(rows), reverse=True):
            if cursor and task_id >= cursor:
                continue
            item = await self.detail(task_id, context)
            if state is None or item["state"] == state:
                items.append(item)
                if len(items) > limit:
                    break
        return {
            "items": items[:limit],
            "next_cursor": items[limit - 1]["task_id"] if len(items) > limit else None,
        }

    async def events(self, task_id, context, *, after=0, limit=100):
        await self._authorized(task_id, context)
        events = await self.access.read_events(
            task_id, context, after_sequence=after, limit=limit
        )
        return {
            "items": [
                {
                    "type": event.type,
                    "cursor": event.run_sequence,
                    "at": event.occurred_at.isoformat(),
                    **(
                        {"progress": progress}
                        if (progress := self._progress(event))
                        else {}
                    ),
                }
                for event in events
            ],
            "cursor": events[-1].run_sequence if events else after,
        }

    async def artifact(self, task_id, artifact_id, context):
        run, _, _ = await self._authorized(task_id, context)
        result = await self.access.get_run_result(task_id, context)
        reference = next(
            (value for value in result.artifacts if value.artifact_id == artifact_id),
            None,
        )
        if reference is None:
            raise NotFoundError(
                RuntimeErrorInfo(
                    code="background.artifact_not_found",
                    category=ErrorCategory.VALIDATION,
                    message="Task artifact not found",
                )
            )
        _, content = await self.store.get_attachment(
            run.session_id, artifact_id, context=context
        )
        return reference, content

    @staticmethod
    def _progress(event):
        if (
            event.type == "item.completed"
            and isinstance(event.data, ItemEventData)
            and event.data.item
        ):
            result = event.data.item.data
            if isinstance(result, ToolResultItemData) and not result.error:
                progress = result.metadata.get("background_progress")
                if isinstance(progress, str):
                    return progress[:280]
        return ""

    async def steer(
        self, task_id, text, request_id, context, *, source_session_id=None
    ):
        await self._authorized(task_id, context, source_session_id)
        text = text.strip()
        if not text or len(text) > 16_000:
            raise ValueError(
                "Task instructions must contain between 1 and 16000 characters"
            )
        receipt = await self.runtime.steer_run(
            SteerRun(
                run_id=task_id,
                expected_turn_id=BACKGROUND_NEXT_TURN,
                idempotency_key="background-update:"
                + sha256(f"{task_id}:{request_id}".encode()).hexdigest(),
                input=(InputItem(role="user", content=(TextBlock(text=text),)),),
            ),
            context,
        )
        if receipt.error is not None:
            raise SageV2Error(receipt.error)
        return {"task_id": task_id, "accepted": True}

    async def stop(self, task_id, request_id, context, *, source_session_id=None):
        run, _, _ = await self._authorized(task_id, context, source_session_id)
        if run.state not in TERMINAL_RUN_STATES:
            receipt = await self.runtime.cancel_run(
                CancelRun(
                    run_id=task_id,
                    expected_revision=run.revision,
                    idempotency_key="background-stop:"
                    + sha256(f"{task_id}:{request_id}".encode()).hexdigest(),
                ),
                context,
            )
            if receipt.error is not None:
                current = await self.access.get_run(task_id, context)
                if current.state not in TERMINAL_RUN_STATES:
                    raise SageV2Error(receipt.error)
        return await self.detail(task_id, context, source_session_id=source_session_id)

    async def settle_deliveries(self, submit):
        for session_id in await self.store.list_background_delivery_sessions():
            try:
                await self._deliver_session(session_id, submit)
            except SageV2Error as exc:
                if exc.info.category != ErrorCategory.CONFLICT:
                    _LOGGER.exception(
                        "background.delivery_failed",
                        "Background result delivery failed",
                        exc,
                        session_id=session_id,
                    )
            except Exception as exc:
                _LOGGER.exception(
                    "background.delivery_failed",
                    "Background result delivery failed",
                    exc,
                    session_id=session_id,
                )

    async def _deliver_session(self, session_id, submit):
        try:
            runs = await self.store.list_session_runs(session_id)
        except NotFoundError:
            await self.store.mark_background_delivery_settled(session_id)
            return
        for run in runs:
            command = await self.store.get_start_command(run.run_id)
            if command.background_of_run_id is None or run.state not in {
                *TERMINAL_RUN_STATES,
                RunState.SUSPENDED,
            }:
                continue
            if run.state == RunState.CANCELLED:
                await self.store.mark_background_delivery_settled(session_id)
                return
            try:
                context = await self.store.get_run_context(command.background_of_run_id)
                origin = await self.access.get_run(command.background_of_run_id, context)
                source = await self.store.get_start_command(origin.run_id)
            except NotFoundError:
                # Only a missing source is conclusive. Admission errors remain recoverable.
                await self.store.mark_background_delivery_settled(session_id)
                return
            terminal = run.state in TERMINAL_RUN_STATES
            if origin.state == RunState.CANCELLED:
                _, interrupted = await _outcome_boundary(self.access, origin, context)
                if not interrupted:
                    await self.store.mark_background_delivery_settled(session_id)
                    return
            history = await delivery_history(self.access, run, origin.session_id, context)
            if history.runs:
                delivered = history.runs[-1]
                if delivered.state not in TERMINAL_RUN_STATES:
                    return
                if not history.interrupted:
                    result = await self.store.get_run_result(delivered.run_id)
                    if result is None:
                        return
                    if history.failures >= MAX_DELIVERY_ATTEMPTS or not _delivery_retryable(result):
                        if terminal:
                            await self.store.mark_background_delivery_settled(session_id)
                        return
            key = history.next_key
            if (
                await self.access.get_session(origin.session_id, context)
            ).active_serial_run_id:
                return
            task = await self._detail(run, command, origin.session_id, context, include_result=True, history=history)
            if not terminal and task["interaction"] is None:
                return
            root = source
            if source.background_delivery_of:
                chain = await task_lineage(self.store, run.run_id, origin.session_id)
                root = chain[-1][2]
            task["source_request"] = _input_text(root)[:4096]
            if origin.state in TERMINAL_RUN_STATES:
                previous = await self.store.get_run_result(origin.run_id)
                if previous is not None:
                    task["previous_reply"] = "\n".join(
                        block.text for item in previous.final_items
                        if isinstance(item.data, MessageItemData) and item.data.role == "assistant"
                        for block in item.data.content if isinstance(block, TextBlock)
                    )[-1200:]
            task["siblings"] = []
            for child in await self.store.managed_session_heads(origin.run_id):
                if (child.first.invocation_mode != BACKGROUND_INVOCATION
                        or child.first.created_at < origin.created_at
                        or child.first.run_id == run.run_id or child.latest.state == RunState.CANCELLED):
                    continue
                related = await self.store.get_start_command(child.first.run_id)
                if related.background_of_run_id == origin.run_id:
                    task["siblings"].append({"task_id": child.first.run_id, "state": child.latest.state.value})
                    if len(task["siblings"]) == 16:
                        break
            delivery_context = context.model_copy(update={"deadline": None})
            language = source.config.metadata.get("response_language") or context.language
            await submit(
                origin.run_id,
                StartRun(
                    session_id=origin.session_id,
                    agent_id=source.agent_id,
                    resolved_spec_hash=origin.resolved_spec_hash,
                    idempotency_key=key,
                    background_delivery_of=run.run_id,
                    input=(
                        InputItem(
                            role="user",
                            metadata={"background_delivery_of": run.run_id},
                            content=(TextBlock(text=_delivery_notice(command, task, language)),),
                        ),
                    ),
                    config=source.config,
                    invocation_mode=source.invocation_mode,
                ),
                delivery_context,
            )
            # Admission only. The scanner observes terminal delivery on a later pass.
            return
