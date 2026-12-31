from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, TypeVar
from time import perf_counter

from sagents.v2.contracts.events import RuntimeEvent, ItemEventData
from sagents.v2.contracts.items import MessageItemData, ReasoningItemData, TextBlock
from sagents.v2.interfaces.protocols.ag_ui import AgUiProtocolAdapter
from sagents.v2.interfaces.protocols.contracts import ProtocolFrame

# Completion frame positions must not depend on whether live deltas were
# observed. Replaying durable history may need to restore their full content.
_ITEM_COMPLETION_FRAME_INDEX = {
    "TEXT_MESSAGE_START": 0,
    "TEXT_MESSAGE_CONTENT": 1,
    "TEXT_MESSAGE_END": 2,
    "REASONING_START": 0,
    "REASONING_MESSAGE_START": 1,
    "REASONING_MESSAGE_CONTENT": 2,
    "REASONING_MESSAGE_END": 3,
    "REASONING_END": 4,
}
_RUN_ID_EVENTS = {"RUN_STARTED", "RUN_FINISHED"}
_TEXT_MESSAGE_EVENTS = {
    "TEXT_MESSAGE_START",
    "TEXT_MESSAGE_CONTENT",
    "TEXT_MESSAGE_END",
}
_CONTENT_BEFORE_END = {
    "TEXT_MESSAGE_END": "TEXT_MESSAGE_CONTENT",
    "REASONING_MESSAGE_END": "REASONING_MESSAGE_CONTENT",
}
_CONTENT_EVENTS = frozenset(_CONTENT_BEFORE_END.values())
_COMPLETION_EVENTS = {"message.completed", "reasoning.completed", "item.completed"}


def frame_to_agui_event(
    frame: ProtocolFrame,
    *,
    thread_id: str,
    run_id: str,
    client_thread_id: str | None = None,
) -> dict[str, Any]:
    payload = dict(frame.payload)
    if frame.name in _RUN_ID_EVENTS:
        payload["session_id"] = thread_id
        payload["threadId"] = client_thread_id or thread_id
        payload["runId"] = run_id
    return {"type": frame.name, **payload}


def format_sse(event_id: str, payload: dict[str, Any]) -> str:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"id: {event_id}\ndata: {body}\n\n"


def run_error_event(message: str, *, code: str | None = None) -> dict[str, Any]:
    event: dict[str, Any] = {"type": "RUN_ERROR", "message": message}
    if code:
        event["code"] = code
    return event


@dataclass(frozen=True, order=True, slots=True)
class CanonicalSseCursor:
    """Position of one AG-UI frame in the canonical or live preview stream."""

    run_sequence: int = 0
    frame_index: int = -1
    preview_sequence: int = 0
    preview_epoch: str | None = field(default=None, compare=False)

    def encode(self) -> str:
        if self.preview_sequence and self.preview_epoch:
            return (
                f"v2:{self.run_sequence}:{self.preview_sequence}:"
                f"{self.frame_index}:{self.preview_epoch}"
            )
        return f"v1:{self.run_sequence}:{self.frame_index}"

    @classmethod
    def parse(cls, value: str | None) -> "CanonicalSseCursor":
        parts = (value or "").strip().split(":")
        if len(parts) == 5 and parts[0] == "v2":
            try:
                run_sequence = int(parts[1])
                preview_sequence = int(parts[2])
                frame_index = int(parts[3])
            except ValueError:
                return cls()
            if (
                run_sequence < 1
                or preview_sequence < 1
                or frame_index < 0
                or not parts[4]
            ):
                return cls()
            return cls(run_sequence, frame_index, preview_sequence, parts[4])
        if len(parts) != 3 or parts[0] != "v1":
            return cls()
        try:
            run_sequence = int(parts[1])
            frame_index = int(parts[2])
        except ValueError:
            return cls()
        if run_sequence < 1 or frame_index < 0:
            return cls()
        return cls(run_sequence=run_sequence, frame_index=frame_index)

    def follows(self, cursor: "CanonicalSseCursor") -> bool:
        if self.run_sequence != cursor.run_sequence:
            return self.run_sequence > cursor.run_sequence
        if (
            self.preview_sequence
            and cursor.preview_sequence
            and self.preview_epoch != cursor.preview_epoch
        ):
            return True
        return (self.preview_sequence, self.frame_index) > (
            cursor.preview_sequence,
            cursor.frame_index,
        )


def _reconcile_completion(
    event: RuntimeEvent,
    frames: tuple[ProtocolFrame, ...],
    previews: dict[str, list[str]],
    messages_at_cursor: set[str],
) -> tuple[ProtocolFrame, ...]:
    item = event.data.item if isinstance(event.data, ItemEventData) else None
    if item is None or not isinstance(item.data, (MessageItemData, ReasoningItemData)):
        return frames
    chunks = previews.get(item.item_id, ())
    replace = item.item_id in messages_at_cursor
    if not chunks and not replace:
        return frames
    for index, frame in enumerate(frames):
        if frame.name in _CONTENT_EVENTS:
            return frames  # The adapter already emitted the durable content.
        kind = _CONTENT_BEFORE_END.get(frame.name)
        if kind is None:
            continue
        # The adapter saw a delta, but the store may discard later previews
        # once completion is readable. Keep the durable text authoritative.
        text = "\n".join(block.text for block in item.data.content if isinstance(block, TextBlock))
        prefix = "".join(chunks)
        payload: dict[str, Any] = {"messageId": item.item_id}
        if replace or not text.startswith(prefix):
            payload.update(delta=text, replace=True)
        elif len(text) > len(prefix):
            payload["delta"] = text[len(prefix):]
        else:
            return frames
        content = frame.model_copy(update={"name": kind, "payload": payload})
        return (*frames[:index], content, *frames[index:])
    return frames


async def canonical_agui_sse(
    events: AsyncIterator[RuntimeEvent],
    *,
    thread_id: str,
    run_id: str,
    last_event_id: str | None,
    client_thread_id: str | None = None,
    restarted_after: int = 0,
    heartbeat_seconds: float = 20.0,
    logger=None,
    started_at: float | None = None,
) -> AsyncIterator[str]:
    """Project canonical Run events and live previews into an AG-UI SSE stream.

    Replaying from the beginning is intentional: the AG-UI adapter has small
    item-lifecycle state, so rebuilding it makes a cursor inside a multi-frame
    RuntimeEvent exact without introducing a second persisted projection log.

    ``restarted_after`` is where the Run's log stood when this request put it
    back in flight, and is zero for a Run that was merely started. It exists
    because a resumed Run has already recorded the suspension that stopped it:
    replaying that far would otherwise close the stream on the very pause this
    request just ended.
    """

    cursor = CanonicalSseCursor.parse(last_event_id)
    adapter = AgUiProtocolAdapter(enable_sage_extensions=True)
    owned_user_text = ClientOwnedUserTextFilter()
    opened = False
    first_text_logged = False
    assistant_messages: set[str] = set()
    messages_at_cursor: set[str] = set()
    previews: dict[str, list[str]] = {}
    async for event in events_with_heartbeats(
        events, heartbeat_seconds=heartbeat_seconds
    ):
        if event is None:
            yield ": heartbeat\n\n"
            continue
        frames = adapter.translate(event).frames
        is_completion = event.type in _COMPLETION_EVENTS
        if is_completion:
            frames = _reconcile_completion(event, frames, previews, messages_at_cursor)
        for frame_index, frame in enumerate(frames):
            payload = frame_to_agui_event(
                frame,
                thread_id=thread_id,
                run_id=run_id,
                client_thread_id=client_thread_id,
            )
            # Initial inbound user text belongs to the client. Steering input
            # becomes a new canonical Message only when the driver applies it.
            steered_message = (
                isinstance(event.data, ItemEventData) and event.data.item is not None
                and isinstance(event.data.item.data, MessageItemData)
                and bool(event.data.item.data.metadata.get("steer_id"))
            )
            if not steered_message and not owned_user_text.allow(payload):
                continue
            kind = payload.get("type")
            if frame.name in _CONTENT_BEFORE_END:
                previews.pop(payload["messageId"], None)
                messages_at_cursor.discard(payload["messageId"])
                assistant_messages.discard(payload["messageId"])
            if kind == "TEXT_MESSAGE_START" and payload.get("role") == "assistant":
                assistant_messages.add(str(payload.get("messageId")))
            if not opened:
                if kind == "RUN_STARTED":
                    opened = True
                elif kind == "RUN_ERROR":
                    opened = True
                else:
                    # AG-UI requires its run lifecycle frame first. Native
                    # accepted/queued/input facts remain in the canonical log.
                    continue
            if is_completion:
                frame_index = _ITEM_COMPLETION_FRAME_INDEX.get(frame.name, frame_index)
                if payload.get("name") == "sage.message.interrupted":
                    # Completion may omit already-streamed start/content frames.
                    # Keep this marker after every possible end-frame cursor.
                    frame_index = 5
            position = CanonicalSseCursor(
                event.run_sequence,
                frame_index,
                event.preview_sequence or 0,
                event.preview_epoch,
            )
            if not position.follows(cursor):
                if kind in {"TEXT_MESSAGE_START", "REASONING_MESSAGE_START"}:
                    messages_at_cursor.add(payload["messageId"])
                continue
            if kind in _CONTENT_EVENTS:
                if is_completion and payload["messageId"] in messages_at_cursor:
                    payload["replace"] = True
                elif event.type in {"message.delta", "reasoning.delta"}:
                    previews.setdefault(payload["messageId"], []).append(payload["delta"] or "")
            if (not first_text_logged and kind == "TEXT_MESSAGE_CONTENT" and payload.get("delta")
                    and str(payload.get("messageId")) in assistant_messages):
                first_text_logged = True
                if logger is not None and started_at is not None:
                    logger.debug("agui.first_text", "首段 Assistant 正文已就绪，准备发送 SSE",
                        run_id=event.run_id, session_id=event.session_id,
                        attributes={"thread_id": thread_id, "client_run_id": run_id,
                                    "replayed": bool(last_event_id),
                                    "duration_ms": round((perf_counter() - started_at) * 1000, 3)})
            yield format_sse(position.encode(), payload)
        if event.type in {
            "run.suspended",
            "run.completed",
            "run.failed",
            "run.cancelled",
        } and event.run_sequence > restarted_after:
            return


_Event = TypeVar("_Event")


async def events_with_heartbeats(
    events: AsyncIterator[_Event], *, heartbeat_seconds: float
) -> AsyncIterator[_Event | None]:
    iterator = events.__aiter__()
    async def next_event() -> _Event:
        return await anext(iterator)

    pending = asyncio.create_task(next_event())
    try:
        while True:
            done, _ = await asyncio.wait((pending,), timeout=heartbeat_seconds)
            if not done:
                yield None
                continue
            try:
                event = pending.result()
            except StopAsyncIteration:
                return
            yield event
            pending = asyncio.create_task(next_event())
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        closer = getattr(iterator, "aclose", None)
        if closer is not None:
            await closer()


async def single_error_sse(message: str, *, code: str, session_id: str | None = None) -> AsyncIterator[str]:
    """Return a pre-acceptance error; it has no canonical Run cursor."""

    event = run_error_event(message, code=code)
    if session_id is not None:
        event.update(session_id=session_id, threadId=session_id)
    body = json.dumps(
        event,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    yield f"data: {body}\n\n"


class ClientOwnedUserTextFilter:
    """Drop inbound user TEXT_MESSAGE frames; the AG-UI client already has them."""

    def __init__(self) -> None:
        self._skip_ids: set[str] = set()

    def allow(self, event: dict[str, Any]) -> bool:
        kind = event.get("type")
        message_id = str(event.get("messageId") or "")
        if kind == "TEXT_MESSAGE_START" and event.get("role") == "user":
            if message_id:
                self._skip_ids.add(message_id)
            return False
        if kind in _TEXT_MESSAGE_EVENTS and message_id in self._skip_ids:
            return False
        return True
