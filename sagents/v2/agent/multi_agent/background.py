"""Independent Fibre Runs and their bounded task projections."""

from __future__ import annotations

from hashlib import sha256
from html import escape

from pydantic import Field
from sagents.v2.prompt_i18n import prompt_language, prompt_text
from sagents.v2.model.delivery_text import clean_delivery_text

from sagents.v2.contracts.commands import (
    BACKGROUND_NEXT_TURN,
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
    ItemStatus, MessageItemData, TextBlock, ToolResultItemData, Visibility,
)
from sagents.v2.contracts.run_state import RunState, TERMINAL_RUN_STATES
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
    fields.append(("执行结果" if zh else "Result", task["summary"][:1200]))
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
        self, run, command, origin_session_id, context, *, include_result=False
    ):
        summary = ""
        result_text = ""
        artifacts = []
        interaction = None
        expected = None
        delivery_run_id = None
        delivery_finished = False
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
            delivery = await self.access.find_start_run(
                origin_session_id, self._delivery_key(run), context
            )
            if delivery is not None:
                delivered = delivery[0]
                delivery_run_id = delivered.run_id
                if delivered.state in TERMINAL_RUN_STATES:
                    delivery_finished = True
                    # Older clients cached a synthetic chat message at this key.
                    hidden_delivery_message_ids.append(self._delivery_key(run))
                    result = await self.store.get_run_result(delivered.run_id)
                    can_publish = result is not None and (
                        delivered.state == RunState.COMPLETED
                        or result.error is not None
                        and result.error.code == "judge.plain_text_no_progress"
                    )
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
                            if text and can_publish:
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
            "delivery_messages": delivery_messages,
            "hidden_delivery_message_ids": hidden_delivery_message_ids,
            **({
                "result_text": result_text,
                "brief": "\n".join(
                    block.text for item in command.input if item.role == "user"
                    for block in item.content if isinstance(block, TextBlock)
                ),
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
            except NotFoundError:
                # The source or worker Session was removed by the owner.
                await self.store.mark_background_delivery_settled(session_id)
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
        for run in await self.store.list_session_runs(session_id):
            command = await self.store.get_start_command(run.run_id)
            if command.background_of_run_id is None or run.state not in {
                *TERMINAL_RUN_STATES,
                RunState.SUSPENDED,
            }:
                continue
            if run.state == RunState.CANCELLED:
                await self.store.mark_background_delivery_settled(session_id)
                return
            context = await self.store.get_run_context(command.background_of_run_id)
            origin = await self.access.get_run(command.background_of_run_id, context)
            source = await self.store.get_start_command(origin.run_id)
            key = self._delivery_key(run)
            terminal = run.state in TERMINAL_RUN_STATES
            if await self.access.find_start_run(origin.session_id, key, context):
                if terminal:
                    await self.store.mark_background_delivery_settled(session_id)
                return
            if (
                await self.access.get_session(origin.session_id, context)
            ).active_serial_run_id:
                return
            task = await self._detail(run, command, origin.session_id, context, include_result=True)
            if not terminal and task["interaction"] is None:
                return
            trusted_context = context.model_copy(
                update={
                    "deadline": None,
                    "actor": context.actor.model_copy(
                        update={
                            "scopes": tuple(
                                dict.fromkeys(
                                    (*context.actor.scopes, "session.trusted_input")
                                )
                            )
                        }
                    ),
                }
            )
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
                    config=source.config.model_copy(
                        update={
                            "enabled_tools": (),
                            "enabled_skills": (),
                            "skill_attachments": (),
                        }
                    ),
                ),
                trusted_context,
            )
            if terminal:
                await self.store.mark_background_delivery_settled(session_id)

    @staticmethod
    def _delivery_key(run):
        return f"background-delivery:{run.run_id}:{run.revision}"
