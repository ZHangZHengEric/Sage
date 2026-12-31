"""Project canonical Session events into a provider-neutral model ledger."""

from __future__ import annotations

import json
import sqlite3
from collections import OrderedDict
from collections.abc import AsyncIterable
from contextlib import aclosing, closing
from datetime import datetime
from dataclasses import dataclass
from typing import Protocol

from sagents.v2.context.tool_feedback import with_recovery_feedback
from sagents.v2.context.contracts import ContextBudget, RunHistoryWindow
from sagents.v2.context.plugins.run_history_window import RecentRunHistoryWindow
from sagents.v2.context.message_time import FROZEN_TIME_KEY, frozen_time_context, historical_time_context
from sagents.v2.contracts.conversation import order_tool_context
from sagents.v2.contracts.commands import StartRun
from sagents.v2.contracts.events import ContinuationEventData, ItemEventData, RunEventData, RuntimeEvent
from sagents.v2.contracts.errors import RuntimeErrorInfo, SageV2Error, error_diagnostic_message
from sagents.v2.contracts.items import (
    ItemStatus,
    MessageItemData,
    TextBlock,
    ToolCallItemData,
    ToolResultItemData,
    Visibility,
)
from sagents.v2.contracts.run_state import (
    TERMINAL_RUN_STATES,
    RunSnapshot,
    SessionConcurrencyMode,
    SessionSnapshot,
)
from sagents.v2.contracts.session_commit import (
    SessionCommitProposal,
    SessionCommitProposalStatus,
)
from sagents.v2.model import ModelMessage, ModelToolCall
from sagents.v2.model.recovery_presentation import historical_failure_message
from sagents.v2.runtime.observability.timing import measure_framework_phase
from sagents.v2.runtime.session.write_format import LEGACY_SESSION_WRITES


_TIMED_EVENTS = ("continuation.decided", "run.failed")


class SessionHistoryReader(Protocol):
    """Read-only repository surface required for model-context reconstruction."""

    async def get_run(self, run_id: str) -> RunSnapshot: ...
    async def get_start_command(self, run_id: str) -> StartRun: ...
    async def get_session(self, session_id: str) -> SessionSnapshot: ...

    async def list_session_runs(self, session_id: str) -> tuple[RunSnapshot, ...]: ...

    async def list_session_commit_proposals(
        self, session_id: str
    ) -> tuple[SessionCommitProposal, ...]: ...

    async def read_session_events(
        self,
        session_id: str,
        *,
        after_sequence: int = 0,
        limit: int | None = None,
    ) -> tuple[RuntimeEvent, ...]: ...

    async def read_events(
        self,
        run_id: str,
        *,
        after_sequence: int = 0,
        limit: int | None = None,
    ) -> tuple[RuntimeEvent, ...]: ...

    async def read_fork_base_events(self, run_id: str) -> tuple[RuntimeEvent, ...]: ...


class RunLedgerRebuilder(Protocol):
    """Replaceable event-to-model ledger reconstruction boundary."""

    async def rebuild(
        self,
        command: StartRun,
        *,
        run_id: str,
        through_run_sequence: int | None = None,
    ) -> tuple[ModelMessage, ...]: ...


@dataclass
class _ProjectedMessage:
    message: ModelMessage
    step_key: tuple[str, str | None, str | None]


class _SeenHistoryItems:
    """Preserve first-snapshot semantics across pages with a disk-backed set."""

    def __init__(self, connection):
        self.connection = connection
        connection.execute("PRAGMA cache_size = -512")
        connection.execute("CREATE TABLE seen (id TEXT PRIMARY KEY) WITHOUT ROWID")

    def first(self, item_id):
        return self.connection.execute("INSERT OR IGNORE INTO seen VALUES (?)", (item_id,)).rowcount == 1


class SessionEventModelProjector:
    """Convert authoritative completed Items into ordered ModelMessages.

    Tool-call Items are folded into the assistant message from the same Step,
    and ToolResult Items become provider-neutral `tool` messages. Cancellation
    closes missing tool pairs with explicit unknown-outcome messages. A failed
    Run contributes one bounded report at its terminal event. Other
    lifecycle, reasoning, usage, policy, and protocol events are ignored. The
    normal ContextAssembler sanitizer performs the final complete-pair check.
    """

    _MODEL_VISIBLE_STATUSES = frozenset(
        {ItemStatus.COMPLETED, ItemStatus.FAILED, ItemStatus.DECLINED}
    )
    _MODEL_VISIBLE_VISIBILITIES = frozenset(
        {Visibility.PUBLIC, Visibility.MODEL_VISIBLE}
    )

    def __init__(self, *, judge_metadata: bool = True, include_run_failures: bool = not LEGACY_SESSION_WRITES):
        self.include_run_failures = include_run_failures
        self.judge_metadata = judge_metadata

    def project(self, events: tuple[RuntimeEvent, ...]) -> tuple[ModelMessage, ...]:
        projected: list[_ProjectedMessage] = []
        cancelled: set[str] = set()
        self._append(events, projected, set(), cancelled)
        return self._finish(projected, cancelled)

    async def project_batches(
        self, batches: AsyncIterable[tuple[RuntimeEvent, ...]], *, item_times: dict[str, datetime] | None,
    ) -> tuple[ModelMessage, ...]:
        projected: list[_ProjectedMessage] = []
        cancelled: set[str] = set()
        seen_items: set[str] = set()
        event_times: dict[str, datetime] = {}
        async for events in batches:
            self._append(events, projected, seen_items, cancelled)
            if item_times is not None:
                for event in events:
                    if event.type in _TIMED_EVENTS:
                        event_times[event.event_id] = event.occurred_at
                    data = event.data
                    if (isinstance(data, ItemEventData) and data.item is not None
                            and data.operation in {"completed", "snapshot"}):
                        item_times.setdefault(data.item.item_id, event.occurred_at)
        if item_times is not None:
            item_times.update(event_times)
        return self._finish(projected, cancelled)

    def _append(self, events, projected, seen_items, cancelled):
        for event in events:
            if event.type == "run.cancelled":
                cancelled.add(event.run_id)
            data = event.data
            if event.type == "run.failed" and isinstance(data, RunEventData):
                if self.include_run_failures:
                    projected.append(self._failure(event, data.error))
                continue
            if (
                event.type == "continuation.decided"
                and isinstance(data, ContinuationEventData)
                and data.action == "complete_run"
                and isinstance(data.details.get("questionnaire"), dict)
            ):
                # Explicit questionnaires live in policy events rather than tool
                # Items. Preserve the actual questions for the next Run too.
                projected.append(_ProjectedMessage(
                    message=ModelMessage(
                        role="assistant",
                        content=(TextBlock(text="Questionnaire presented to the user:\n" + json.dumps(
                            data.details["questionnaire"], ensure_ascii=False,
                        )),),
                        metadata={
                            "source": "questionnaire", "run_id": event.run_id,
                            **self._metadata(event, event.event_id),
                        },
                    ),
                    step_key=(event.run_id, event.turn_id, event.step_id),
                ))
                continue
            if not isinstance(data, ItemEventData) or data.item is None:
                continue
            if data.operation not in {"completed", "snapshot"}:
                continue
            item = data.item
            if isinstance(seen_items, _SeenHistoryItems):
                if not seen_items.first(item.item_id):
                    continue
            elif item.item_id in seen_items:
                continue
            else:
                seen_items.add(item.item_id)
            if item.status not in self._MODEL_VISIBLE_STATUSES:
                continue
            if item.visibility not in self._MODEL_VISIBLE_VISIBILITIES:
                continue

            step_key = (event.run_id, event.turn_id, event.step_id)
            source = item.data
            if isinstance(source, MessageItemData):
                # Tool messages require a tool_call_id, which MessageItemData
                # intentionally does not carry. Native tool history is rebuilt
                # from ToolResultItemData below instead.
                if source.role == "tool":
                    continue
                # The delivery instruction belongs only to its StartRun. Future
                # turns should see the assistant report, including in the judge.
                if item.visibility == Visibility.MODEL_VISIBLE and source.metadata.get("background_delivery_of"):
                    continue
                projected.append(
                    _ProjectedMessage(
                        message=ModelMessage(
                            role=source.role,
                            content=source.content,
                            metadata={
                                **source.metadata,
                                **({"hidden_from_chat": True} if self.judge_metadata and source.role == "assistant" and (
                                    item.visibility != Visibility.PUBLIC or data.display_in_conversation is False
                                ) else {}),
                                **self._metadata(event, item.item_id),
                            },
                            provider_state=source.provider_state,
                        ),
                        step_key=step_key,
                    )
                )
            elif isinstance(source, ToolCallItemData):
                arguments = self._tool_arguments(source)
                if arguments is None:
                    continue
                call = ModelToolCall(
                    tool_call_id=source.tool_call_id,
                    name=source.tool_name,
                    arguments=arguments,
                )
                assistant = self._assistant_for_step(projected, step_key)
                if assistant is None:
                    projected.append(
                        _ProjectedMessage(
                            message=ModelMessage(
                                role="assistant",
                                tool_calls=(call,),
                                metadata=self._metadata(event, item.item_id),
                            ),
                            step_key=step_key,
                        )
                    )
                else:
                    assistant.message = assistant.message.model_copy(
                        update={"tool_calls": (*assistant.message.tool_calls, call)}
                    )
            elif isinstance(source, ToolResultItemData):
                content = source.content
                if not content and source.error is not None:
                    content = (TextBlock(text=error_diagnostic_message(source.error)),)
                elif (
                    source.error is not None
                    and source.metadata.get("tool_result_received") is not True
                    and isinstance(content[0], TextBlock)
                    and content[0].text == source.error.message
                    and source.error.metadata.get("diagnostic_message")
                ):
                    # Older sessions persisted only the UI summary in content.
                    # Restore their model-facing details without rewriting disk.
                    content = (
                        TextBlock(text=error_diagnostic_message(source.error)),
                        *content[1:],
                    )
                if source.error is not None and source.metadata.get("autonomous_error_recovery"):
                    content = with_recovery_feedback(content, source.error)
                metadata = dict(source.metadata)
                if self.judge_metadata:
                    metadata["runtime_tool_status"] = (
                        ItemStatus.FAILED.value if source.error is not None else item.status.value
                    )
                projected.append(
                    _ProjectedMessage(
                        message=ModelMessage(
                            role="tool",
                            tool_call_id=source.tool_call_id,
                            content=content,
                            metadata={**metadata, **self._metadata(event, item.item_id)},
                        ),
                        step_key=step_key,
                    )
                )
    @staticmethod
    def _finish(projected, cancelled):
        # Cancellation ends the Run even if a remote tool never replied. Close
        # its model protocol pairs without inventing an execution receipt or
        # resuming the cancelled work. This also repairs older Session history.
        results = {
            (value.step_key[0], value.message.tool_call_id)
            for value in projected if value.message.role == "tool"
        }
        messages = []
        for value in projected:
            messages.append(value.message)
            if value.step_key[0] not in cancelled:
                continue
            for call in value.message.tool_calls:
                if (value.step_key[0], call.tool_call_id) in results:
                    continue
                messages.append(ModelMessage(
                    role="tool",
                    tool_call_id=call.tool_call_id,
                    content=(TextBlock(text=(
                        "Run cancelled. No tool result was received. The external "
                        "execution outcome is unknown; do not assume success or "
                        "automatically resume or repeat this operation."
                    )),),
                    metadata={
                        "source_run_id": value.step_key[0],
                        "tool_result_received": False,
                        "execution_outcome": "unknown",
                        "run_cancelled": True,
                        "synthetic": True,
                    },
                ))
        return order_tool_context(tuple(messages))

    @staticmethod
    def _assistant_for_step(
        projected: list[_ProjectedMessage],
        step_key: tuple[str, str | None, str | None],
    ) -> _ProjectedMessage | None:
        for value in reversed(projected):
            if value.step_key == step_key and value.message.role == "assistant":
                return value
            if value.step_key != step_key:
                break
        return None

    @staticmethod
    def _tool_arguments(source: ToolCallItemData) -> dict | None:
        if source.arguments is not None:
            return source.arguments
        if source.arguments_json is None:
            return {}
        try:
            decoded = json.loads(source.arguments_json)
        except json.JSONDecodeError:
            return None
        return decoded if isinstance(decoded, dict) else None

    @classmethod
    def _failure(cls, event: RuntimeEvent, error: RuntimeErrorInfo | None) -> _ProjectedMessage:
        facts = {}
        if error is not None:
            facts.update(error_code=error.code, category=error.category.value)
            stage = error.metadata.get("stage")
            if stage in ("tool_selection", "memory_recall", "request_preparation", "model", "continuation", "preload"):
                facts["stage"] = stage
            if stage == "tool_selection" and error.metadata.get("tool_execution_started") is False:
                facts["tool_execution_started"] = False
            if message := historical_failure_message(error):
                facts["message"] = message
        text = (
            "Historical run failed. Explain only recorded facts. If the cause or outcome is unknown, "
            "say so. Do not infer a tool failure or repeat an operation from this report alone.\n"
            + json.dumps(facts, separators=(",", ":"))
        )
        return _ProjectedMessage(
            message=ModelMessage(
                role="assistant", content=(TextBlock(text=text),),
                metadata={**cls._metadata(event, event.event_id), "source": "run_failure", "synthetic": True},
            ),
            step_key=(event.run_id, event.turn_id, event.step_id),
        )

    @staticmethod
    def _metadata(event: RuntimeEvent, item_id: str) -> dict[str, str]:
        return {
            "source_session_id": event.session_id,
            "source_run_id": event.run_id,
            "source_item_id": item_id,
        }


class SessionHistoryLedgerBuilder:
    """Rebuild model history from canonical completed Item events.

    Serial Runs read their own Session through ``base_session_sequence``. Fork
    Runs read the immutable parent prefix copied into the child at acceptance,
    so deleting a parent does not break the child. Snapshot Runs may read a
    stale boundary. Their output enters later canonical history only after a
    published SessionCommitProposal reaches the reader's boundary.
    """

    def __init__(
        self,
        reader: SessionHistoryReader,
        projector: SessionEventModelProjector | None = None,
        *,
        history_window: RunHistoryWindow | None = None,
        context_budget: ContextBudget | None = None,
        storage_window: bool = False,
    ) -> None:
        self.reader = reader
        self.projector = projector or SessionEventModelProjector()
        self.history_window = history_window
        self.context_budget = context_budget or (ContextBudget(max_input_tokens=32_768) if history_window is None else None)
        self.storage_window = storage_window
        self._storage_bases: OrderedDict[str, tuple[ModelMessage, ...]] = OrderedDict()
        self._window_starts: OrderedDict[str, int] = OrderedDict()
        self._message_times: OrderedDict[str, str | None] = OrderedDict()

    async def with_message_times(
        self, messages: tuple[ModelMessage, ...], *, run_id: str
    ) -> tuple[ModelMessage, ...]:
        """Enrich the inference view while preserving checkpoint ledger hashes."""
        prepared = []
        for message in messages:
            source_run = message.metadata.get("source_run_id")
            if message.role != "user" or historical_time_context(message) or not source_run:
                prepared.append(message)
                continue
            if source_run not in self._message_times:
                try:
                    command = await self.reader.get_start_command(source_run)
                    frozen = frozen_time_context(command.config.metadata)
                    if frozen is None and "server_v2.external.run_id" in command.config.metadata:
                        original = await self.reader.get_run(source_run)
                        frozen = frozen_time_context(
                            command.config.metadata, accepted_at=original.created_at,
                        )
                except SageV2Error as exc:
                    if not exc.info.code.endswith("not_found"):
                        raise
                    # A fork preserves immutable Items even if its source Run
                    # has been deleted. Their creation time is still durable.
                    events = await self.reader.read_fork_base_events(run_id)
                    source = next((
                        event.data.item for event in events
                        if isinstance(event.data, ItemEventData)
                        and event.data.item is not None
                        and event.data.item.item_id == message.metadata.get("source_item_id")
                    ), None)
                    frozen = frozen_time_context({}, accepted_at=source.created_at) if source else None
                self._message_times[source_run] = frozen
                if len(self._message_times) > 128:
                    self._message_times.popitem(last=False)
            self._message_times.move_to_end(source_run)
            frozen = self._message_times[source_run]
            if frozen:
                message = message.model_copy(update={"metadata": {
                    **message.metadata, FROZEN_TIME_KEY: frozen,
                }})
            prepared.append(message)
        return tuple(prepared)

    async def build(
        self, command: StartRun, *, run_id: str
    ) -> tuple[ModelMessage, ...]:
        """Build the initial ledger, including only the current acceptance prefix."""

        base_ledger = await self._build_base(
            run_id, select_window=command.continuation_of_run_id is None, use_storage_window=True,
        )
        current_prefix = []
        for event in await self.reader.read_events(run_id):
            if event.type == "run.started":
                break
            current_prefix.append(event)
        current_ledger = self.projector.project(tuple(current_prefix))
        if not current_ledger:
            # This fallback supports custom repositories that accept the Run
            # but intentionally do not expose canonical input Items.
            current_ledger = tuple(
                ModelMessage(
                    role=item.role, content=item.content, metadata=item.metadata
                )
                for item in command.input
            )
        return (*base_ledger, *current_ledger)

    async def window_start(self, run_id: str) -> int:
        if self.history_window is None:
            return 0
        if run_id not in self._window_starts:
            await self._build_base(run_id)
        self._window_starts.move_to_end(run_id)
        return self._window_starts[run_id]

    _CONTEXT_PAGE_SIZE = 512

    def storage_base(self, run_id: str) -> tuple[ModelMessage, ...] | None:
        return self._storage_bases.get(run_id)

    def release_history(self, run_id: str) -> None:
        self._storage_bases.pop(run_id, None)
        self._window_starts.pop(run_id, None)

    def restore_storage_base(self, run_id: str, base: tuple[ModelMessage, ...]) -> None:
        self._storage_bases[run_id] = base
        self._storage_bases.move_to_end(run_id)
        self._window_starts[run_id] = 0
        self._window_starts.move_to_end(run_id)
        if len(self._storage_bases) > 128:
            self._storage_bases.popitem(last=False)
        if len(self._window_starts) > 128:
            self._window_starts.popitem(last=False)

    async def _read_storage_base(self, run):
        window = self.history_window
        read = getattr(self.reader, "read_recent_context_window", None)
        if (LEGACY_SESSION_WRITES or not self.storage_window
                or type(self.projector) is not SessionEventModelProjector
                or run.concurrency_mode != SessionConcurrencyMode.SERIAL
                or not callable(read)):
            return None
        if window is not None and type(window) is not RecentRunHistoryWindow:
            return None
        budget = self.context_budget
        # This is a storage I/O allowance for serialized events. The model's
        # existing context accounting still controls the final request.
        budget_bytes = None if budget is None else 4 * max(
            0, budget.max_input_tokens - budget.reserve_input_tokens - budget.reserve_output_tokens,
        )
        explicit_bytes = window.max_bytes if window is not None else None
        limits = [value for value in (budget_bytes, explicit_bytes) if value is not None]
        if not limits:
            return None
        selection = await read(run.session_id, through_sequence=run.base_session_sequence,
                               max_turns=window.max_turns if window else None, max_bytes=min(limits))
        if selection is None:
            return None
        events, selected = selection
        messages = self.projector.project(events)
        if {message.metadata.get("source_run_id") for message in messages} - selected:
            return None
        if window is not None and window.max_age_seconds is not None:
            item_times = {}
            for event in events:
                if event.type in _TIMED_EVENTS:
                    item_times[event.event_id] = event.occurred_at
                data = event.data
                if isinstance(data, ItemEventData) and data.item is not None:
                    item_times.setdefault(data.item.item_id, event.occurred_at)
            start = window.history_start(messages, accepted_at=run.created_at, item_times=item_times)
            return messages[start:]
        return messages

    @property
    def supports_serial_index(self):
        return (type(self.projector) is SessionEventModelProjector
                and callable(getattr(self.reader, "iter_serial_memory_pages", None)))

    def committed_memory_events(self, run_id):
        read = getattr(self.reader, "committed_memory_events", None)
        return read(run_id) if callable(read) else None

    async def memory_anchor(self, run_id, *, terminal=False):
        run = await self._history_anchor(run_id)
        if run.concurrency_mode != SessionConcurrencyMode.SERIAL:
            return None
        end = run.base_session_sequence
        if terminal:
            if run.state not in TERMINAL_RUN_STATES or not run.last_run_sequence:
                return None
            events = await self.reader.read_events(
                run_id, after_sequence=run.last_run_sequence - 1, limit=1,
            )
            if not events or not events[0].session_sequence or events[0].run_sequence != run.last_run_sequence:
                return None
            end = events[0].session_sequence
        read_created = getattr(self.reader, "memory_session_created_at", None)
        if callable(read_created):
            created = await read_created(run.session_id)
            if created is None:
                return None
        else:
            created = (await self.reader.get_session(run.session_id)).created_at.isoformat()
        return run.session_id, created, run.base_session_sequence, end

    async def terminal_messages(self, run_id, after, through):
        # A new Redis session may not have an SQL archive yet. Only accept a
        # complete, contiguous single-Run suffix in that case.
        if not 0 < through - after <= self._CONTEXT_PAGE_SIZE:
            return None
        events = await self.reader.read_events(run_id, limit=through - after)
        if len(events) != through - after or any(
            e.run_id != run_id or e.session_sequence != i
            for i, e in enumerate(events, after + 1)
        ):
            return None
        return self.projector.project(events)

    async def iter_omitted_memory(self, run_id, retained):
        """Project complete serial Runs, carrying a split Run across page boundaries."""
        read = getattr(self.reader, "iter_serial_memory_pages", None)
        run = await self._history_anchor(run_id)
        if (not callable(read) or type(self.projector) is not SessionEventModelProjector
                or run.concurrency_mode != SessionConcurrencyMode.SERIAL):
            yield await self.omitted_storage_base(run_id, retained)
            return

        async with aclosing(self.iter_serial_messages(
            run.session_id, 0, run.base_session_sequence, retained,
        )) as pages:
            async for page in pages:
                if page is None:
                    break
                yield page
            else:
                return
        yield await self.omitted_storage_base(run_id, retained)

    async def iter_serial_messages(self, session_id, after, through, retained=()):
        """Only resume at a complete serial Run boundary."""
        read = getattr(self.reader, "iter_serial_memory_pages")

        def identity(message):
            return (message.metadata.get("source_run_id"), message.metadata.get("source_item_id"),
                    message.role, message.tool_call_id)

        retained_ids = {identity(message) for message in retained}
        pending = []
        batch = []

        def finish_run():
            # Memory records only read provenance, content and calls. Frozen
            # request time is inference metadata and needs no per-Run SQL lookup.
            projected, cancelled = [], set()
            self.projector._append(pending, projected, seen, cancelled)
            batch.extend(message for message in self.projector._finish(projected, cancelled)
                         if identity(message) not in retained_ids)
            pending.clear()

        with closing(sqlite3.connect("")) as connection:
            seen = _SeenHistoryItems(connection)
            async with aclosing(read(
                session_id, through_sequence=through, page_size=self._CONTEXT_PAGE_SIZE,
                **({"after_sequence": after} if after else {}),
            )) as pages:
                async for page in pages:
                    if page is None:
                        break
                    for event in page:
                        if pending and pending[-1].run_id != event.run_id:
                            finish_run()
                            if len(batch) >= self._CONTEXT_PAGE_SIZE:
                                yield tuple(batch)
                                batch.clear()
                        pending.append(event)
                else:
                    if pending:
                        finish_run()
                    if batch:
                        yield tuple(batch)
                    return
        yield None

    async def omitted_storage_base(self, run_id: str, retained: tuple[ModelMessage, ...]):
        run = await self._history_anchor(run_id)
        full = await self._project_base(run)
        start = len(full) - len(retained)
        if start >= 0 and full[start:] == retained:
            omitted = full[:start]
        else:
            # A partial Run can project a repeated snapshot or a repaired tool
            # group differently from the complete Run. Match canonical Items
            # by provenance so those differences do not break history recall.
            def identity(message):
                return (message.metadata.get("source_run_id"), message.metadata.get("source_item_id"),
                        message.role, message.tool_call_id)

            retained_ids = {identity(message) for message in retained}
            omitted = tuple(message for message in full if identity(message) not in retained_ids)
        return await self.with_message_times(omitted, run_id=run_id)

    async def rebuild_from_storage_base(
        self, command, *, run_id, base, through_run_sequence=None, events=None,
    ):
        self.restore_storage_base(run_id, base)
        return await self._rebuild_current(
            command, run_id, base, through_run_sequence=through_run_sequence, events=events,
        )

    async def _history_anchor(self, run_id: str) -> RunSnapshot:
        read = getattr(self.reader, "read_run_history_anchor", None)
        if callable(read):
            anchor = await read(run_id)
            if anchor is not None:
                return anchor
        return await self.reader.get_run(run_id)

    async def _project_base(self, run, *, item_times=None) -> tuple[ModelMessage, ...]:
        read_pages = getattr(self.reader, "iter_context_session_event_pages", None)
        if (
            type(self.projector) is SessionEventModelProjector
            and run.concurrency_mode != SessionConcurrencyMode.FORK
            and run.base_session_sequence > self._CONTEXT_PAGE_SIZE
            and callable(read_pages)
        ):
            canonical = await self._canonical_run_ids(run)

            async def pages():
                async with aclosing(read_pages(
                    run.session_id, through_sequence=run.base_session_sequence,
                    page_size=self._CONTEXT_PAGE_SIZE,
                )) as batches:
                    async for events in batches:
                        yield tuple(event for event in events if event.run_id in canonical)

            async with aclosing(pages()) as batches:
                return await self.projector.project_batches(batches, item_times=item_times)
        events = await self._base_events(run)
        if item_times is not None:
            for event in reversed(events):
                data = event.data
                if (isinstance(data, ItemEventData) and data.item is not None
                        and data.operation in {"completed", "snapshot"}):
                    item_times[data.item.item_id] = event.occurred_at
            item_times.update(
                (event.event_id, event.occurred_at)
                for event in events if event.type in _TIMED_EVENTS
            )
        return self.projector.project(events)

    async def _build_base(
        self, run_id: str, *, select_window: bool = True, use_storage_window: bool = False,
    ) -> tuple[ModelMessage, ...]:
        run = await self._history_anchor(run_id)
        if select_window and use_storage_window:
            with measure_framework_phase("context_storage_window"):
                base = await self._read_storage_base(run)
            if base is not None:
                self.restore_storage_base(run_id, base)
                return base
        needs_window = select_window and self.history_window is not None and run_id not in self._window_starts
        item_times: dict[str, datetime] | None = {} if needs_window else None
        with measure_framework_phase("context_history_replay"):
            messages = await self._project_base(run, item_times=item_times)
        if self.history_window is not None and item_times is not None:
            # Recovery recomputes from the same accepted base and timestamp.
            start = self.history_window.history_start(
                messages, accepted_at=run.created_at, item_times=item_times
            )
            if not 0 <= start <= len(messages):
                raise ValueError("history window returned an invalid start index")
            self._window_starts[run_id] = start
            if len(self._window_starts) > 128:
                self._window_starts.popitem(last=False)
        return messages

    async def rebuild(
        self,
        command: StartRun,
        *,
        run_id: str,
        through_run_sequence: int | None = None,
    ) -> tuple[ModelMessage, ...]:
        """Rebuild an active Run ledger through an exact checkpoint boundary."""

        base_ledger = await self._build_base(
            run_id, select_window=command.continuation_of_run_id is None,
        )
        return await self._rebuild_current(
            command, run_id, base_ledger, through_run_sequence=through_run_sequence,
        )

    async def rebuild_before_judge_metadata(self, command, *, run_id, base, through_run_sequence, events):
        """Reproduce the original agent-loop/4 projection for hash verification only."""
        legacy = SessionHistoryLedgerBuilder(
            self.reader, SessionEventModelProjector(
                judge_metadata=False, include_run_failures=self.projector.include_run_failures,
            ),
            history_window=self.history_window, context_budget=self.context_budget,
        )
        if base is None:
            base = await legacy._build_base(run_id, select_window=command.continuation_of_run_id is None)
        return await legacy._rebuild_current(
            command, run_id, base, through_run_sequence=through_run_sequence, events=events,
        )

    async def prepare_rebuild(self, run_id: str):
        """Reuse the immutable accepted prefix when recovery checks two cursors."""
        base_ledger = None

        async def rebuild(command, *, run_id: str, through_run_sequence=None):
            nonlocal base_ledger
            if base_ledger is None:
                base_ledger = await self._build_base(
                    run_id, select_window=command.continuation_of_run_id is None,
                )
            return await self._rebuild_current(
                command, run_id, base_ledger, through_run_sequence=through_run_sequence,
            )

        return rebuild

    async def _rebuild_current(self, command, run_id, base_ledger, *, through_run_sequence, events=None):
        if events is not None:
            current_events = events if through_run_sequence is None else tuple(
                event for event in events if event.run_sequence <= through_run_sequence
            )
        elif through_run_sequence is None:
            current_events = await self.reader.read_events(run_id)
        elif through_run_sequence <= 0:
            current_events = ()
        else:
            current_events = await self.reader.read_events(run_id, limit=through_run_sequence)
            # Custom readers may return sparse ranges or ignore the limit.
            current_events = tuple(
                event for event in current_events if event.run_sequence <= through_run_sequence
            )
        current_ledger = self.projector.project(current_events)
        # Run-scoped notices are absent from projected events even when a
        # checkpoint already contains assistant output. Older notices are not.
        if not current_ledger or (
            command.background_delivery_of is not None
            and any(item.metadata.get("background_delivery_of") for item in command.input)
            and not any(m.metadata.get("background_delivery_of") for m in current_ledger)
        ):
            current_ledger = tuple(
                ModelMessage(
                    role=item.role, content=item.content, metadata=item.metadata
                )
                for item in command.input
            ) + current_ledger
        return (*base_ledger, *current_ledger)

    async def _base_events(self, run: RunSnapshot) -> tuple[RuntimeEvent, ...]:
        session = await self.reader.get_session(run.session_id)
        if run.concurrency_mode == SessionConcurrencyMode.FORK:
            if session.parent_session_id is None:
                raise ValueError("fork Run requires a parent Session")
            return await self.reader.read_fork_base_events(run.run_id)

        history_session_id = run.session_id
        canonical_run_ids = await self._canonical_run_ids(run)
        base_events = (
            await self.reader.read_session_events(
                history_session_id, limit=run.base_session_sequence
            )
            if run.base_session_sequence > 0
            else ()
        )
        base_events = tuple(
            event
            for event in base_events
            if event.session_sequence is not None
            and event.session_sequence <= run.base_session_sequence
            and event.run_id in canonical_run_ids
        )

        return base_events

    async def _canonical_run_ids(self, run: RunSnapshot) -> set[str]:
        read = getattr(self.reader, "read_context_canonical_run_ids", None)
        if callable(read):
            ids = await read(run.session_id, through_sequence=run.base_session_sequence)
            if ids is not None:
                return ids
        history_session_id = run.session_id

        history_runs = await self.reader.list_session_runs(history_session_id)
        proposals = await self.reader.list_session_commit_proposals(history_session_id)
        # Publication becomes effective only at its own durable Session event.
        # A Run accepted from an earlier boundary must not retroactively see a
        # proposal that happened to be published before context assembly.
        published_snapshot_run_ids = {
            value.source_run_id
            for value in proposals
            if value.status == SessionCommitProposalStatus.PUBLISHED
            and value.published_session_sequence is not None
            and value.published_session_sequence <= run.base_session_sequence
        }
        return {
            value.run_id
            for value in history_runs
            if value.concurrency_mode != SessionConcurrencyMode.SNAPSHOT_ISOLATED
            or value.run_id in published_snapshot_run_ids
        }
