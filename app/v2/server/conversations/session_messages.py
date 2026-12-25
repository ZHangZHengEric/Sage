"""Read-only public assistant messages across Runs, backed by the Session journal."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING

from sagents.v2.contracts.errors import ErrorCategory, SageV2Error
from sagents.v2.contracts.events import EventDurability, EventSourceType, ItemEventData, RunEventData, RuntimeEvent
from sagents.v2.contracts.items import (
    AudioBlock, FileBlock, ImageBlock, ItemStatus, MessageItemData, ResourceRefBlock,
    TextBlock, Visibility,
)
from sagents.v2.contracts.principals import RequestContext
from sagents.v2.contracts.run_state import RunState, SessionConcurrencyMode, TERMINAL_RUN_STATES
from sagents.v2.model.delivery_text import clean_delivery_text

from .agui.sse import events_with_heartbeats, format_sse
from .bindings import SessionBinding, require_binding
from .external_runs import _error, _require_run_binding

if TYPE_CHECKING:
    from .agui.service import ConversationService

PAGE_SIZE = 64
HEARTBEAT_SECONDS = 15
MAX_SESSIONS = 32


def _invalid_cursor():
    return _error("invalid_event_cursor", ErrorCategory.VALIDATION, "Invalid session message cursor")


def _public_item(event: RuntimeEvent, agent_id: str):
    data = event.data
    if (
        event.type not in {"message.completed", "item.completed"}
        or event.durability != EventDurability.DURABLE
        or event.preview_sequence is not None
        or event.source.source_type not in {EventSourceType.RUNTIME, EventSourceType.AGENT, EventSourceType.MODEL}
        or not isinstance(data, ItemEventData)
        or data.operation != "completed" or data.display_in_conversation is False
        or data.error is not None
    ):
        return None
    item = data.item
    if (
        not item or item.run_id != event.run_id or item.status != ItemStatus.COMPLETED
        or item.visibility != Visibility.PUBLIC or item.owner_agent_id not in (None, agent_id)
        or not isinstance(item.data, MessageItemData) or item.data.role != "assistant"
    ):
        return None
    return item


@dataclass
class _Watch:
    """Shared for the lifetime of overlapping streams. Never holds messages or credentials."""

    head: int
    next_poll: float = 0
    reconcile_at: float = 0
    delay: float = 1


@dataclass
class MessageFeed:
    service: ConversationService
    tenant_id: str
    agent_id: str
    session_id: str
    internal_id: str
    context: RequestContext
    position: int
    head: int
    watch: _Watch
    # Never retain a StartRun, model input, or unbounded per-Run history.
    last_run: str | None = None
    identity: dict | None = None
    waiting_for: str | None = None
    delivery_checked: bool = False

    @classmethod
    async def open(cls, service, tenant_id, agent_id, session_id, after):
        owner, internal = await service._scope(tenant_id, agent_id, session_id, bind_legacy=False)
        context = service.context_for(owner)
        session = await service.session_access.get_session(internal, context)
        if after is not None and not 0 <= after <= session.last_sequence:
            raise _invalid_cursor()
        key = (owner, tenant_id, agent_id, internal, session.created_at)
        watch = service.message_watches.setdefault(key, _Watch(session.last_sequence))
        watch.head = max(watch.head, session.last_sequence)
        return cls(service, tenant_id, agent_id, session_id, internal, context,
                   session.last_sequence if after is None else after, session.last_sequence, watch)

    async def reauthorize(self):
        binding = await self.service.threads.binding(self.internal_id)
        if binding is not None:
            require_binding(binding, SessionBinding(
                self.internal_id, self.context.actor.principal_id, self.tenant_id, self.agent_id,
            ))
            return
        owner, internal = await self.service._scope(
            self.tenant_id, self.agent_id, self.session_id, bind_legacy=False,
        )
        if internal != self.internal_id or self.service.context_for(owner).actor != self.context.actor:
            raise _error("forbidden", ErrorCategory.AUTHORIZATION, "Session binding changed")

    async def _run_identity(self, run_id):
        if run_id != self.last_run:
            command = await self.service.session_access.get_start_command(run_id, self.context)
            self.identity = None
            self.delivery_checked = False
            # Snapshot-isolated proposals and delegated tasks are not public replies.
            if (command.session_id == self.internal_id and not command.parent_run_id
                    and not command.background_of_run_id
                    and command.session_concurrency_mode == SessionConcurrencyMode.SERIAL):
                _require_run_binding(command, self.agent_id, self.tenant_id)
                client_id = command.config.metadata.get("server_v2.external.run_id")
                # Fibre copies the originating config, including its external Run ID.
                delivery = bool(command.background_delivery_of)
                self.identity = {
                    "run_id": run_id if delivery or not client_id else client_id,
                    "native_run_id": run_id,
                    "background_delivery": delivery,
                }
                if delivery and client_id:
                    self.identity["origin_run_id"] = client_id
            self.last_run = run_id
        return self.identity

    async def _delivery_ready(self, run_id):
        # Match BackgroundTasks._detail. A completed model step in a delivery
        # Run is provisional until the Run itself can publish its report.
        if self.delivery_checked:
            return True
        access = self.service.session_access
        run = await access.get_run(run_id, self.context)
        if run.state not in TERMINAL_RUN_STATES:
            self.waiting_for = run_id
            return False
        self.waiting_for = None
        self.delivery_checked = True
        if run.state == RunState.FAILED:
            # Read only the terminal error, never reconstruct a long RunResult.
            tail = await access.read_events(
                run_id, self.context, after_sequence=run.last_run_sequence - 1, limit=1,
            )
            if (tail and tail[0].type == "run.failed" and isinstance(tail[0].data, RunEventData)
                    and tail[0].data.error and tail[0].data.error.code == "judge.plain_text_no_progress"):
                return True
        if run.state != RunState.COMPLETED:
            self.identity = None
        return True

    async def page(self, limit=PAGE_SIZE, *, follow=True):
        if self.waiting_for and not await self._delivery_ready(self.waiting_for):
            return []
        if not follow:
            limit = min(limit, self.head - self.position)
            if not limit:
                return []
        page = await self.service.session_access.read_session_event_page(
            self.internal_id, self.context, after_sequence=self.position, limit=limit,
        )
        if page.total < self.head:
            raise _invalid_cursor()
        self.watch.head = max(self.watch.head, page.total)
        if follow:
            self.head = page.total
        result = []
        cursor = self.position
        for event in page.events:
            if event.session_id != self.internal_id or event.session_sequence != cursor + 1:
                raise _error("event_gap", ErrorCategory.CORRUPT_STATE, "Session sequence gap")
            cursor += 1
            item = _public_item(event, self.agent_id)
            if not item:
                continue
            identity = await self._run_identity(event.run_id)
            if not identity:
                continue
            if identity["background_delivery"]:
                if not await self._delivery_ready(event.run_id):
                    cursor -= 1
                    break
                if not self.identity:
                    continue
            content = []
            for block in item.data.content:
                if not isinstance(block, (TextBlock, FileBlock, ImageBlock, AudioBlock, ResourceRefBlock)):
                    continue
                value = block.model_dump(mode="json", exclude={"kind"}, exclude_none=True)
                if isinstance(block, TextBlock):
                    value["text"] = clean_delivery_text(block.text)
                    if not value["text"].strip():
                        continue
                content.append({"type": block.kind, **value})
            if content:
                result.append({
                    "type": "message.completed", "event_id": event.event_id,
                    "session_id": self.session_id, "session_sequence": cursor,
                    "message_id": item.item_id, "role": "assistant", "content": content,
                    "created_at": event.occurred_at.isoformat(), **identity,
                })
        if cursor == self.position and cursor < self.head and not self.waiting_for:
            raise _error("event_gap", ErrorCategory.CORRUPT_STATE, "Missing session events")
        self.position = cursor
        return result


async def open_stream(service, caller, sessions, after, last_id, follow, check_key):
    if not 1 <= len(sessions) <= MAX_SESSIONS or len(set(sessions)) != len(sessions):
        raise _error("invalid_sessions", ErrorCategory.VALIDATION, "Expected 1 to 32 distinct sessions")
    # A batch checkpoint must never be applied to a different subscription order.
    scope = json.dumps([caller.tenant_id, caller.agent_id, sessions]).encode()
    prefix = "" if len(sessions) == 1 else "v1." + hashlib.sha256(scope).hexdigest()[:24] + "."
    if last_id is not None:
        if not last_id.startswith(prefix):
            raise _invalid_cursor()
        parts = last_id[len(prefix):].split(".")
        if len(parts) != len(sessions) or not all(re.fullmatch(r"[0-9]{1,19}", p) for p in parts):
            raise _invalid_cursor()
        after = [int(p) for p in parts]
    if after is not None and len(after) != len(sessions):
        raise _invalid_cursor()
    # Resolve every tenant binding before sending HTTP 200, even for an empty stream.
    feeds = [
        await MessageFeed.open(service, caller.tenant_id, caller.agent_id, sid,
                               None if after is None else after[index])
        for index, sid in enumerate(sessions)
    ]
    if len({feed.internal_id for feed in feeds}) != len(feeds):
        raise _error("invalid_sessions", ErrorCategory.VALIDATION, "Duplicate session binding")
    return _stream(feeds, prefix, follow, check_key)


async def _poll(feeds):
    """One pipeline for due Redis heads. A missing hint falls back to a bounded journal page."""
    now = monotonic()
    due = {}
    for feed in feeds:
        watch = feed.watch
        if (feed.position < watch.head and not feed.waiting_for) or watch.next_poll > now:
            continue
        # Reserve before awaiting so overlapping subscribers share the probe.
        watch.next_poll = now + 1
        due[feed.internal_id] = feed
    if not due:
        return set()
    access = feeds[0].service.session_access
    hints = await access.cached_session_sequences({sid: feed.context for sid, feed in due.items()})
    reads = set()
    for sid, feed in due.items():
        watch = feed.watch
        if hints.get(sid) == (feed.head if feed.waiting_for else feed.position) and now < watch.reconcile_at:
            continue
        reads.add(sid)
        watch.reconcile_at = now + 30
        if sid not in hints:
            watch.next_poll = now + watch.delay
            watch.delay = min(watch.delay * 2, 10)
    return reads


async def _frames(feeds: list[MessageFeed], prefix: str, follow: bool,
                  check_key: Callable[[], Awaitable[None]]) -> AsyncIterator[str]:
    positions = [feed.position for feed in feeds]

    def checkpoint():
        return prefix + ".".join(map(str, positions))

    refresh = monotonic() + HEARTBEAT_SECONDS
    async def refresh_key():
        nonlocal refresh
        if monotonic() >= refresh:
            await check_key()
            refresh = monotonic() + HEARTBEAT_SECONDS

    yield format_sse(checkpoint(), {"type": "stream.ready"})
    while True:
        await refresh_key()
        reads = await _poll(feeds) if follow else set()
        for index, feed in enumerate(feeds):
            if (follow and feed.internal_id not in reads
                    and (feed.head if feed.waiting_for else feed.position) >= feed.watch.head):
                continue
            previous = feed.position
            messages = await feed.page(follow=follow)
            if feed.position != previous:
                feed.watch.delay = 1
                feed.watch.next_poll = min(feed.watch.next_poll, monotonic() + 1)
            # Check the tenant binding on actual delivery, not once per
            # idle Session per heartbeat. Each connection checks its own key.
            if messages:
                await feed.reauthorize()
            for message in messages:
                await refresh_key()
                positions[index] = message["session_sequence"]
                yield format_sse(checkpoint(), message)
            # Only checkpoint skipped internal events after all preceding public
            # messages have been yielded, including when several share a page.
            if positions[index] < feed.position:
                positions[index] = feed.position
                yield format_sse(checkpoint(), {"type": "stream.cursor"})
        if not any(feed.position < feed.head and not feed.waiting_for for feed in feeds):
            if not follow:
                return
            await asyncio.sleep(1)


async def _stream(feeds, prefix, follow, check_key):
    frames = _frames(feeds, prefix, follow, check_key)
    try:
        async with aclosing(events_with_heartbeats(frames, heartbeat_seconds=HEARTBEAT_SECONDS)) as events:
            async for frame in events:
                yield frame if frame is not None else ": heartbeat\n\n"
    except SageV2Error as exc:
        # No SSE id on errors: reconnect from the last acknowledged frame.
        yield "data: " + json.dumps({"type": "stream.error", "code": exc.info.code}) + "\n\n"
