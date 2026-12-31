from __future__ import annotations

import json
from typing import cast

from sagents.v2.contracts.items import TextBlock

import asyncio

import pytest
from ag_ui.core import RunAgentInput

from app.v2.server.conversations.agui.mapping import to_start_run
from app.v2.server.conversations.agui.sse import (
    CanonicalSseCursor,
    ClientOwnedUserTextFilter,
    canonical_agui_sse,
    frame_to_agui_event,
)
from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.interfaces.protocols.contracts import ProtocolFrame


def test_agui_preview_cursor_stays_after_canonical_boundary():
    canonical = CanonicalSseCursor(run_sequence=7, frame_index=1)
    preview = CanonicalSseCursor(
        run_sequence=7,
        frame_index=0,
        preview_sequence=3,
        preview_epoch="preview_one",
    )
    assert preview.follows(canonical)
    parsed = CanonicalSseCursor.parse(preview.encode())
    assert parsed == preview
    assert parsed.preview_epoch == "preview_one"
    assert CanonicalSseCursor(run_sequence=8, frame_index=0).follows(preview)


def _input(**overrides) -> RunAgentInput:
    payload = {
        "threadId": "thread-1",
        "runId": "run-1",
        "state": {},
        "messages": [{"id": "m1", "role": "user", "content": "hello"}],
        "tools": [],
        "context": [],
        "forwardedProps": {"agentId": "main"},
    }
    payload.update(overrides)
    return RunAgentInput.model_validate(payload)


def test_maps_latest_user_message_and_ids():
    thread_id, run_id, agent_id, command = to_start_run(
        _input(
            messages=[
                {"id": "old", "role": "user", "content": "ignore"},
                {"id": "new", "role": "user", "content": "hello"},
            ]
        ),
        composition_hash="sha256:test",
        default_agent_id="main",
    )
    assert thread_id == "thread-1"
    assert run_id == "run-1"
    assert agent_id == "main"
    assert command.session_id == "thread-1"
    assert command.idempotency_key == "run-1"
    assert cast(TextBlock, command.input[0].content[0]).text == "hello"
    assert command.config.enabled_skills is None


def test_maps_enabled_skills_from_catalog_bindings():
    *_, command = to_start_run(
        _input(),
        composition_hash="sha256:test",
        default_agent_id="main",
        enabled_skills=("demo",),
    )
    assert command.config.enabled_skills == ("demo",)


def test_maps_trusted_run_metadata_with_composition_snapshot():
    request = _input()
    metadata = {
        "server_v2.composition": {
            "agent": {"id": "main", "name": "Main"},
            "skills": [{"name": "demo", "version_id": "v1"}],
            "mcp_servers": [],
        }
    }

    *_, command = to_start_run(
        request,
        composition_hash="sha256:test",
        default_agent_id="main",
        enabled_skills=("demo",),
        metadata=cast('dict[str, object] | None', metadata),
    )

    assert command.config.metadata == metadata


def test_rejects_invalid_run_id():
    with pytest.raises(SageV2Error):
        to_start_run(
            _input(runId="r" * 200),
            composition_hash="sha256:test",
            default_agent_id="main",
        )


def test_rewrites_client_run_identity():
    frame = ProtocolFrame(
        protocol="ag-ui",
        protocol_version="0.1",
        frame_kind="event",
        name="RUN_STARTED",
        payload={"threadId": "sage-session", "runId": "sage-run"},
        source_event_id="event_1",
        source_run_sequence=1,
    )
    event = frame_to_agui_event(frame, thread_id="thread-1", run_id="run-1")
    assert event == {
        "type": "RUN_STARTED",
        "session_id": "thread-1",
        "threadId": "thread-1",
        "runId": "run-1",
    }


def test_skips_client_owned_user_text_but_keeps_assistant():
    filt = ClientOwnedUserTextFilter()
    assert filt.allow({"type": "TEXT_MESSAGE_START", "messageId": "u1", "role": "user"}) is False
    assert filt.allow({"type": "TEXT_MESSAGE_CONTENT", "messageId": "u1", "delta": "hi"}) is False
    assert filt.allow({"type": "TEXT_MESSAGE_END", "messageId": "u1"}) is False
    assert filt.allow({"type": "TEXT_MESSAGE_START", "messageId": "a1", "role": "assistant"}) is True
    assert filt.allow({"type": "TEXT_MESSAGE_CONTENT", "messageId": "a1", "delta": "hello"}) is True
    assert filt.allow({"type": "RUN_ERROR", "message": "no model"}) is True


@pytest.mark.asyncio
async def test_canonical_stream_keeps_idle_connection_alive():
    async def delayed_events():
        await asyncio.Event().wait()
        if False:
            yield None

    stream = canonical_agui_sse(
        delayed_events(),
        thread_id="thread-1",
        run_id="run-1",
        last_event_id=None,
        heartbeat_seconds=0.001,
    )

    assert await anext(stream) == ": heartbeat\n\n"
    await getattr(stream, 'aclose')()


@pytest.mark.asyncio
async def test_interrupted_marker_replays_after_message_end_cursor():
    from app.v2.server.conversations.agui.sse import canonical_agui_sse
    from tests.sagents.v2.test_protocol_adapters_matrix import event, item_snapshot
    from sagents.v2.contracts.events import ItemEventData, RunEventData
    from sagents.v2.contracts.items import ItemStatus, MessageItemData, TextBlock

    item = item_snapshot('partial', MessageItemData(role='assistant', content=(TextBlock(text='partial'),))).model_copy(update={'status': ItemStatus.CANCELLED})
    events = [
        event('run.started', sequence=1, data=RunEventData(state='running')),
        event('message.delta', sequence=2, item_id='partial', data=ItemEventData(operation='delta', delta='partial')),
        event('item.completed', sequence=3, item_id='partial', data=ItemEventData(operation='completed', item=item)),
        event('run.completed', sequence=4, data=RunEventData(state='completed')),
    ]
    async def source():
        for value in events:
            yield value

    async def frames(cursor):
        output = []
        async for chunk in canonical_agui_sse(source(), thread_id='session_1', run_id='run_1', last_event_id=cursor):
            lines = chunk.splitlines()
            data = next((line[6:] for line in lines if line.startswith('data: ')), None)
            if data:
                output.append((next(line[4:] for line in lines if line.startswith('id: ')), json.loads(data)))
        return output

    live = await frames(None)
    end_cursor = next(cursor for cursor, frame in live if frame['type'] == 'TEXT_MESSAGE_END')
    replay = await frames(end_cursor)
    marker_cursor, marker = replay[0]
    assert marker['name'] == 'sage.message.interrupted'
    assert marker_cursor.endswith(':5')
    assert not any(frame['type'] == 'TEXT_MESSAGE_CONTENT' for _, frame in replay)
    assert not any(frame.get('name') == 'sage.message.interrupted' for _, frame in await frames(marker_cursor))


@pytest.mark.asyncio
@pytest.mark.parametrize("family,content_type", [("message", "TEXT_MESSAGE_CONTENT"),
                                                ("reasoning", "REASONING_MESSAGE_CONTENT")])
@pytest.mark.parametrize("preview,expected", [
    ("先显示", [("后半段", False)]),
    ("先显示后半段", []),
    ("先显示半段", [("先显示后半段", True)]),
])
async def test_canonical_stream_reconciles_a_preview_before_finishing(family, content_type, preview, expected):
    from sagents.v2.contracts.events import ItemEventData, RunEventData
    from sagents.v2.contracts.items import MessageItemData, ReasoningItemData
    from tests.sagents.v2.test_protocol_adapters_matrix import event, item_snapshot

    content = (TextBlock(text="先显示后半段"),)
    item = item_snapshot("answer", MessageItemData(role="assistant", content=content)
                         if family == "message" else ReasoningItemData(content=content))
    sources = (
        event("run.started", sequence=1, data=RunEventData(state="running")),
        event(f"{family}.started", sequence=2, item_id="answer"),
        event(f"{family}.delta", sequence=2, item_id="answer",
              data=ItemEventData(operation="delta", delta=preview)).model_copy(
                  update={"preview_sequence": 1, "preview_epoch": "epoch"}),
        event(f"{family}.completed", sequence=3, item_id="answer",
              data=ItemEventData(operation="completed", item=item)),
        event("run.completed", sequence=4, data=RunEventData(state="completed")),
    )

    async def project(cursor=None):
        async def source():
            for value in sources:
                yield value

        output = []
        async for frame in canonical_agui_sse(
            source(), thread_id="session_1", run_id="run_1", last_event_id=cursor,
        ):
            lines = frame.splitlines()
            output.append((lines[0][4:], json.loads(lines[1][6:])))
        return output

    live = await project()
    assert live[-1][1]["type"] == "RUN_FINISHED"
    assert [(f["delta"], f.get("replace", False)) for _, f in live if f["type"] == content_type] == [
        (preview, False), *expected,
    ]
    if expected:
        repair_cursor = "v1:3:1" if family == "message" else "v1:3:2"
        repair_index = next(i for i, (cursor, _) in enumerate(live) if cursor == repair_cursor)
        assert live[repair_index + 1][1]["type"] == content_type.replace("CONTENT", "END")
        # The previous connection may have consumed a different subset of the previews.
        replayed = await project("v2:2:1:0:epoch")
        assert [(cursor, f["delta"], f.get("replace", False)) for cursor, f in replayed if f["type"] == content_type] == [
            (repair_cursor, "先显示后半段", True),
        ]
        assert all(f["type"] != content_type for _, f in await project(repair_cursor))


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["step.started", "run.completed"])
async def test_worker_restart_closes_previews_once_across_reconnects(boundary):
    from sagents.v2.contracts.events import ItemEventData, RunEventData
    from tests.sagents.v2.test_protocol_adapters_matrix import event

    events = [
        event("run.started", sequence=1, data=RunEventData(state="running")),
        event("reasoning.started", sequence=2, item_id="thought"),
        event("message.started", sequence=3, item_id="partial"),
    ]
    preview = event("message.delta", sequence=3, item_id="partial",
                    data=ItemEventData(operation="delta", delta="partial")).model_copy(
                        update={"preview_sequence": 1, "preview_epoch": "old"})
    if boundary == "step.started":
        events.append(event("step.started", sequence=4))
    events.append(event("run.completed", sequence=len(events) + 1, data=RunEventData(state="completed")))

    async def project(cursor=None):
        async def source():
            for value in events:
                yield value
                if value.run_sequence == 3 and cursor is None:
                    yield preview

        output = []
        async for chunk in canonical_agui_sse(source(), thread_id="session_1", run_id="run_1",
                                              last_event_id=cursor):
            position, payload = chunk.splitlines()[:2]
            output.append((position[4:], json.loads(payload[6:])))
        return output

    live = await project()
    start = next(i for i, (_, f) in enumerate(live) if f["type"] == "TEXT_MESSAGE_CONTENT")
    tail = [f for _, f in live[start + 1:]]
    assert [f["type"] for f in tail if f["type"] != "CUSTOM"] == [
        "TEXT_MESSAGE_END", "REASONING_MESSAGE_END", "REASONING_END", "RUN_FINISHED",
    ]
    interrupted = [f["value"]["message_id"] for f in tail if f.get("name") == "sage.message.interrupted"]
    assert interrupted == ["partial", "thought"]
    for i in range(start, len(live)):
        cursor = live[i][0]
        assert await project(cursor) == live[i + 1:]
