"""External Session subscriptions share the exact same journal for live and replay."""

import asyncio
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.v2.server.conversations import session_messages
from app.v2.server.main import create_app
from sagents.v2.contracts.common import utc_now
from sagents.v2.contracts.events import ItemEventData, RunEventData
from sagents.v2.contracts.items import (
    FileBlock, ImageBlock, ItemSnapshot, ItemStatus, JsonBlock, MessageItemData, TextBlock, Visibility,
)
from sagents.v2.contracts.run_state import RunState, SessionConcurrencyMode
from sagents.v2.runtime.session.contracts import EventDraft
from sagents.v2.runtime.session.state import SessionStoreCoordinator
from tests.app.v2.server.test_agui_chat import _parse_sse_frames
from tests.app.v2.server.test_external_chat import make_host, setup_agent
from tests.app.v2.server.test_external_run_lookup import _seed, _service

TENANT = {"SAGE-TENANT-ID": "tenant"}


def _send(client, base, sid, rid):
    response = client.post(base + "/runs", headers=TENANT, json={
        "threadId": sid, "runId": rid,
        "messages": [{"id": rid, "role": "user", "content": "private prompt"}],
    })
    assert response.status_code == 200 and "RUN_FINISHED" in response.text


def _messages(response):
    assert response.status_code == 200, response.text
    assert "private prompt" not in response.text
    return [(cursor, data) for cursor, data in _parse_sse_frames(response.text)
            if data["type"] == "message.completed"]


def test_http_history_batch_resume_and_restart(tmp_path):
    with TestClient(create_app(make_host(tmp_path))) as client:
        owner = setup_agent(client)
        agent = client.headers["SAGE-AGENT-ID"]
        auth = client.headers["Authorization"]
        base = f"/api/agents/{agent}"
        history = base + "/sessions/work/messages"
        stream = history + "/stream?follow=false&after_sequence=0"
        assert client.get(stream, headers=TENANT).status_code == 404
        assert client.get(stream, headers=[("SAGE-TENANT-ID", "tenant"), ("SAGE-TENANT-ID", "other")]).status_code == 422
        _send(client, base, "work", "first")
        _send(client, base, "work", "next")
        _send(client, base, "other", "third")
        page = client.get(history + "?limit=1", headers=TENANT).json()["data"]
        assert page["messages"] == [] and page["next_sequence"] == 1 and page["has_more"]
        response = client.get(stream, headers=TENANT)
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "private, no-store"
        first, second = _messages(response)
        assert first[1]["run_id"] == "first" and second[1]["run_id"] == "next"
        assert first[1]["content"][0]["text"] == "hello"
        assert first[0] == str(first[1]["session_sequence"])
        assert first[1]["event_id"] != second[1]["event_id"]
        assert first[1]["message_id"] != second[1]["message_id"]
        assert client.get(history, headers=TENANT).json()["data"]["messages"] == [first[1], second[1]]
        assert _messages(client.get(history + "/stream?follow=false", headers=TENANT)) == []
        batch = base + "/sessions/messages/stream?follow=false&session_id=work&session_id=other"
        replay = batch + "&after_sequence=0&after_sequence=0"
        messages = _messages(client.get(replay, headers=TENANT))
        assert [m["session_id"] for _, m in messages] == ["work", "work", "other"]
        resume = {**TENANT, "Last-Event-ID": messages[0][0]}
        assert _messages(client.get(batch, headers=resume)) == messages[1:]
        assert client.get(batch.replace("work", "unknown"), headers=resume).status_code == 422
        assert client.get(batch.replace("other", "unknown"), headers=TENANT).status_code == 404
        assert client.get(batch.replace("other", "work"), headers=TENANT).status_code == 422
        for cursor in ("-1", "99999999", "bad"):
            assert client.get(stream, headers={**TENANT, "Last-Event-ID": cursor}).status_code == 422
        assert client.get(stream, headers={"SAGE-TENANT-ID": "wrong"}).status_code == 404
        assert client.get(stream.replace(agent, "wrong-agent"), headers=TENANT).status_code == 403
        assert client.get(stream, headers={**TENANT, "Authorization": "Bearer invalid"}).status_code == 401
        key = client.post("/api/keys", headers={"Authorization": f"Bearer {owner}"}, json={
            "agent_id": agent, "name": "write only", "scopes": ["a2a:invoke"],
        }).json()["data"]["api_key"]
        assert client.get(stream, headers={**TENANT, "Authorization": f"Bearer {key}"}).status_code == 403

    with TestClient(create_app(make_host(tmp_path))) as client:
        headers = {**TENANT, "Authorization": auth, "Last-Event-ID": first[0]}
        assert _messages(client.get(stream, headers=headers)) == [second]


def _reply(run_id, item_id, **updates):
    now = utc_now()
    item = ItemSnapshot(
        item_id=item_id, run_id=run_id, status=ItemStatus.COMPLETED,
        created_at=now, updated_at=now,
        data=MessageItemData(role="assistant", metadata={"private": "secret"}, content=(
            TextBlock(text=item_id), ImageBlock(uri="https://example.org/a.png", mime_type="image/png"),
            FileBlock(uri="https://example.org/a.pdf", name="a.pdf"), JsonBlock(value={"secret": 123}),
        )),
    ).model_copy(update=updates)
    return EventDraft(type="message.completed", item_id=item_id,
                      data=ItemEventData(operation="completed", item=item))


async def _commit(store, run_id, state, *drafts):
    current = await store.get_run(run_id)
    if state != current.state:
        event = "started" if state == RunState.RUNNING else state.value
        error = None
        if state == RunState.FAILED:
            from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo
            error = RuntimeErrorInfo(code="worker.failed", category=ErrorCategory.VALIDATION, message="failed")
        drafts = (*drafts, EventDraft(type=f"run.{event}", data=RunEventData(state=state.value, error=error)))
    await store.commit_run(
        run_id=run_id, expected_revision=current.revision, expected_states={current.state},
        new_state=state, drafts=drafts, context=await store.get_run_context(run_id),
        idempotency_key=f"fixture:{run_id}:{current.revision}",
    )


async def _parent():
    store = SessionStoreCoordinator()
    service = _service(store)
    _, template = await _seed(service)
    context = service.context_for("owner")
    source = template.model_copy(update={
        "session_concurrency_mode": SessionConcurrencyMode.SERIAL, "idempotency_key": "parent",
    })
    parent = (await store.create_run(source, context)).handle.run_id
    await _commit(store, parent, RunState.RUNNING)
    return service, store, source, parent


async def test_live_fibre_delivery_follows_original_session_and_replays_once(monkeypatch):
    from sagents.v2.agent.multi_agent.background import BackgroundTasks
    from sagents.v2.contracts.events import ToolEventData

    service, store, source, parent = await _parent()
    caller = SimpleNamespace(agent_id="agent", tenant_id="tenant")
    context = service.context_for("owner")
    child_command = source.model_copy(update={
        "session_id": None, "background_of_run_id": parent, "idempotency_key": "worker",
        "config": source.config.model_copy(update={"metadata": {"task_name": "stock"}}),
    })
    child = (await store.create_run(child_command, context)).handle.run_id
    await _commit(store, child, RunState.RUNNING)
    monkeypatch.setattr(session_messages, "HEARTBEAT_SECONDS", 0.05)
    check_key = AsyncMock()
    async with aclosing(await session_messages.open_stream(
        service, caller, ["work"], None, None, True, check_key,
    )) as stream:
        ready = await anext(stream)
        assert "stream.ready" in ready
        # A public stage is committed before the initiating Run finishes.
        await _commit(store, parent, RunState.RUNNING,
                      _reply(parent, "hidden", visibility=Visibility.MODEL_VISIBLE),
                      _reply(parent, "partial", status=ItemStatus.SUSPENDED),
                      _reply(parent, "foreign", owner_agent_id="another"),
                      EventDraft(type="tool.call.started", data=ToolEventData(
                          tool_call_id="tool", tool_name="private", state="started",
                          arguments={"private": "secret"})),
                      _reply(parent, "stage"))
        stage = await anext(stream)
        [(cursor, payload)] = _parse_sse_frames(stage)
        assert payload["message_id"] == "stage" and "secret" not in stage
        assert [block["type"] for block in payload["content"]] == ["text", "image", "file"]
        await _commit(store, parent, RunState.COMPLETED)
        assert await anext(stream) == ": heartbeat\n\n"
        await _commit(store, child, RunState.COMPLETED, _reply(child, "worker-private"))

        reports = []

        async def submit(origin, command, trusted):
            assert origin == parent and command.background_delivery_of == child
            reports.append((await store.create_run(command, trusted)).handle.run_id)

        tasks = BackgroundTasks(SimpleNamespace(session_store=store))
        await tasks.settle_deliveries(submit)
        report, = reports
        await _commit(store, report, RunState.RUNNING, _reply(report, "provisional"))
        assert (await store.get_run(child)).session_id in await store.list_background_delivery_sessions()
        await tasks.settle_deliveries(submit)
        assert reports == [report]
        await _commit(store, report, RunState.RUNNING, _reply(report, "inventory"))
        feed = await session_messages.MessageFeed.open(service, "tenant", "agent", "work", int(cursor))
        assert not await feed.page() and feed.waiting_for == report
        await _commit(store, report, RunState.COMPLETED)
        async with asyncio.timeout(5):
            async for frame in stream:
                assert "worker-private" not in frame
                if "message.completed" in frame:
                    break
        [(report_id, result)] = _parse_sse_frames(frame)
        assert result["message_id"] == "inventory"
        assert result["origin_run_id"] == "first" and result["run_id"] == report
        assert result["background_delivery"] and int(report_id) > int(cursor)
        assert check_key.await_count
    replay = await session_messages.open_stream(service, caller, ["work"], None, cursor, False, check_key)
    assert [item async for item in replay if "message.completed" in item] == [frame]
    service.runs.start_detached_run.assert_not_called()


async def test_idle_watch_coalesces_consumers_and_batches_hints(monkeypatch):
    service, _, _, _ = await _parent()
    await _seed(service, session="second", client_id="another")
    now = 100
    monkeypatch.setattr(session_messages, "monotonic", lambda: now)
    open_feed = session_messages.MessageFeed.open
    subscribers = [await open_feed(service, "tenant", "agent", "work", None) for _ in range(20)]
    second = await open_feed(service, "tenant", "agent", "second", None)
    access = service.session_access
    hints = {"work": subscribers[0].position, "second": second.position}
    probe = AsyncMock(return_value=hints)
    monkeypatch.setattr(access, "cached_session_sequences", probe)
    pages = 0
    for tick in range(60):
        now += 1
        for index, subscriber in enumerate(subscribers):
            reads = await session_messages._poll([subscriber, second] if index == 0 else [subscriber])
            pages += len(reads)
    assert pages == 4  # initial verification + one reconciliation per Session
    assert probe.await_count == 60
    assert all(set(call.args[0]) == {"work", "second"} for call in probe.await_args_list)
    hints["work"] += 1
    now += 1
    # Second 61 is the next scheduled reconciliation for both Sessions.
    assert await session_messages._poll([subscribers[0], second]) == {"work", "second"}
    now += 1
    assert await session_messages._poll([subscribers[0], second]) == {"work"}
    assert subscribers[0].position == hints["work"] - 1


@pytest.mark.parametrize("terminal", [RunState.CANCELLED, RunState.FAILED])
async def test_unpublished_delivery_is_never_forwarded(terminal):
    from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo

    service, store, source, parent = await _parent()
    await _commit(store, parent, RunState.COMPLETED)
    feed = await session_messages.MessageFeed.open(service, "tenant", "agent", "work", None)
    delivery = source.model_copy(update={"idempotency_key": "delivery", "background_delivery_of": "worker"})
    context = service.context_for("owner")
    run_id = (await store.create_run(delivery, context)).handle.run_id
    await _commit(store, run_id, RunState.RUNNING, _reply(run_id, "draft"))
    assert await feed.page() == [] and feed.waiting_for
    current = await store.get_run(run_id)
    error = RuntimeErrorInfo(code="fixture.failed", message="secret", category=ErrorCategory.INTERNAL)
    await store.commit_run(
        run_id=run_id, expected_revision=current.revision, expected_states={current.state},
        new_state=terminal, drafts=(EventDraft(type=f"run.{terminal.value}", data=RunEventData(
            state=terminal.value, error=error if terminal == RunState.FAILED else None,
        )),), context=context, idempotency_key="finish",
    )
    assert await feed.page() == [] and not feed.waiting_for
    assert feed.position == feed.head


async def test_session_stream_survives_suspend_and_stops_on_key_revocation(monkeypatch):
    from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error

    service, store, _, parent = await _parent()
    caller = SimpleNamespace(agent_id="agent", tenant_id="tenant")
    now = 100
    monkeypatch.setattr(session_messages, "monotonic", lambda: now)
    check = AsyncMock()
    async with aclosing(await session_messages.open_stream(
        service, caller, ["work"], None, None, True, check,
    )) as stream:
        await anext(stream)
        await _commit(store, parent, RunState.SUSPENDED, _reply(parent, "phase"))
        assert "phase" in await anext(stream)
        assert "stream.cursor" in await anext(stream)
        now += 20
        check.side_effect = SageV2Error(RuntimeErrorInfo(
            code="revoked", category=ErrorCategory.AUTHENTICATION, message="private",
        ))
        error = await asyncio.wait_for(anext(stream), timeout=3)
        assert "stream.error" in error and "id:" not in error and "private" not in error
        with pytest.raises(StopAsyncIteration):
            await anext(stream)


async def test_large_replay_is_paged_and_disconnect_cannot_ack_the_rest_of_a_page(monkeypatch):
    service, store, _, parent = await _parent()
    caller = SimpleNamespace(agent_id="agent", tenant_id="tenant")
    await _commit(store, parent, RunState.COMPLETED, *[
        _reply(parent, f"answer-{index}") for index in range(140)
    ])
    access = service.session_access
    pages = AsyncMock(wraps=access.read_session_event_page)
    monkeypatch.setattr(access, "read_session_event_page", pages)
    monkeypatch.setattr(access, "get_run_result", AsyncMock(side_effect=AssertionError("full replay")))
    async with aclosing(await session_messages.open_stream(
        service, caller, ["work"], [0], None, False, AsyncMock(),
    )) as stream:
        await anext(stream)
        [(cursor, first)] = _parse_sse_frames(await anext(stream))
        assert first["message_id"] == "answer-0"
        assert pages.await_count == 1
    resumed = await session_messages.open_stream(service, caller, ["work"], None, cursor, False, AsyncMock())
    data = _parse_sse_frames("".join([frame async for frame in resumed]))
    assert [m["message_id"] for _, m in data if m["type"] == "message.completed"] == [
        f"answer-{i}" for i in range(1, 140)
    ]
    assert pages.await_count == 4
    assert max(call.kwargs["limit"] for call in pages.await_args_list) == 64


async def test_idle_without_cache_backs_off_and_does_not_move_cursor(monkeypatch):
    service, _, _, _ = await _parent()
    feed = await session_messages.MessageFeed.open(service, "tenant", "agent", "work", None)
    cursor = feed.position
    now = 100
    monkeypatch.setattr(session_messages, "monotonic", lambda: now)
    checks = []
    for tick in range(60):
        if await session_messages._poll([feed]):
            checks.append(tick)
        now += 1
    assert checks == [0, 1, 3, 7, 15, 25, 35, 45, 55]
    assert feed.position == cursor


@pytest.mark.parametrize("retry_until", [1, 3])
async def test_delivery_recovery_is_bounded_and_settles_only_after_terminal_run(retry_until):
    from sagents.v2.agent.multi_agent.background import BackgroundTasks
    from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo

    service, store, source, parent = await _parent()
    context = service.context_for("owner")
    await _commit(store, parent, RunState.COMPLETED)
    command = source.model_copy(update={
        "session_id": None, "background_of_run_id": parent, "idempotency_key": "retry-child",
        "config": source.config.model_copy(update={"metadata": {"task_name": "compute"}}),
    })
    child = (await store.create_run(command, context)).handle.run_id
    await _commit(store, child, RunState.RUNNING)
    await _commit(store, child, RunState.COMPLETED, _reply(child, "worker"))
    runtime = SimpleNamespace(session_store=store)
    attempts = []

    async def submit(origin, delivery, actor):
        assert origin == parent and actor.actor == context.actor
        assert delivery.config == source.config
        attempts.append((await store.create_run(delivery, actor)).handle.run_id)

    for attempt in range(1, 4):
        tasks = BackgroundTasks(runtime)
        await tasks.settle_deliveries(submit)
        assert len(attempts) == attempt
        run_id = attempts[-1]
        await _commit(store, run_id, RunState.RUNNING)
        running = await tasks.detail(child, context)
        assert running["delivery_attempt"] == attempt and not running["delivery_finished"]
        if attempt > retry_until:
            await _commit(store, run_id, RunState.COMPLETED, _reply(run_id, "final"))
            break
        run = await store.get_run(run_id)
        error = RuntimeErrorInfo(
            code="model.timeout", category=ErrorCategory.PROVIDER_TRANSIENT,
            message="timeout", retryable=True, safe_to_resume=True,
        )
        await store.commit_run(
            run_id=run_id, expected_revision=run.revision, expected_states={run.state},
            new_state=RunState.FAILED, drafts=(EventDraft(
                type="run.failed", data=RunEventData(state="failed", error=error),
            ),), context=context, idempotency_key=f"fail-{attempt}",
        )
    await tasks.settle_deliveries(submit)
    assert not await store.list_background_delivery_sessions()
    detail = await tasks.detail(child, context)
    assert detail["delivery_finished"]
    assert detail["delivery_succeeded"] == (retry_until == 1)
    assert len(attempts) == min(3, retry_until + 1)


async def test_sibling_deliveries_wait_for_chat_and_skip_cancelled_work():
    from sagents.v2.agent.multi_agent.background import BackgroundTasks, BACKGROUND_INVOCATION

    service, store, source, parent = await _parent()
    context = service.context_for("owner")
    tasks = BackgroundTasks(SimpleNamespace(session_store=store))
    expected = {}
    for label, state in (("alpha", RunState.COMPLETED), ("partial", RunState.COMPLETED),
                         ("failed", RunState.FAILED), ("cancelled", RunState.CANCELLED)):
        command = source.model_copy(update={
            "session_id": None, "background_of_run_id": parent, "invocation_mode": BACKGROUND_INVOCATION,
            "idempotency_key": label,
            "config": source.config.model_copy(update={"metadata": {"task_name": label}}),
        })
        worker = (await store.create_run(command, context)).handle.run_id
        await _commit(store, worker, RunState.RUNNING)
        await _commit(store, worker, state, _reply(worker, f"evidence-{label}"))
        if state != RunState.CANCELLED:
            expected[worker] = label
    admissions = {}

    async def submit(origin, delivery, actor):
        worker = delivery.background_delivery_of
        notice = delivery.input[0].content[0].text
        assert origin == parent and worker not in admissions
        assert f"evidence-{expected[worker]}" in notice
        assert notice.count("evidence-") == 1
        assert all(other in notice for other in expected)
        admissions[worker] = (await store.create_run(delivery, actor)).handle.run_id

    await tasks.settle_deliveries(submit)
    assert not admissions
    await _commit(store, parent, RunState.COMPLETED)
    chat = (await store.create_run(source.model_copy(update={"idempotency_key": "other-chat"}), context)).handle.run_id
    await _commit(store, chat, RunState.RUNNING)
    await tasks.settle_deliveries(submit)
    assert not admissions
    await _commit(store, chat, RunState.COMPLETED, _reply(chat, "unrelated"))
    for count in range(1, 4):
        await tasks.settle_deliveries(submit)
        assert len(admissions) == count
        run_id = list(admissions.values())[-1]
        await _commit(store, run_id, RunState.RUNNING)
        await _commit(store, run_id, RunState.COMPLETED, _reply(run_id, f"final-{count}"))
    await tasks.settle_deliveries(submit)
    assert admissions.keys() == expected.keys()
    assert not await store.list_background_delivery_sessions()


@pytest.mark.parametrize("interrupt_source", [False, True])
async def test_repeated_chat_interrupts_do_not_exhaust_delivery_retries(interrupt_source):
    from sagents.v2.agent.multi_agent.background import BackgroundTasks
    from sagents.v2.runtime.kernel import HarnessRuntime

    service, store, source, parent = await _parent()
    context = service.context_for("owner")
    runtime = HarnessRuntime(store)
    child = (await store.create_run(source.model_copy(update={
        "session_id": None, "background_of_run_id": parent, "idempotency_key": "stock-worker",
        "config": source.config.model_copy(update={"metadata": {"task_name": "stock"}}),
    }), context)).handle.run_id
    await _commit(store, child, RunState.RUNNING)
    await _commit(store, child, RunState.COMPLETED, _reply(child, "inventory-47-44-3"))
    if interrupt_source:
        user = await runtime.start_run(source.model_copy(update={"idempotency_key": "new"}),
                                       context, interrupt_existing=True)
        await _commit(store, user.run_id, RunState.COMPLETED)
    else:
        await _commit(store, parent, RunState.COMPLETED)
    reports = []

    async def submit(origin, delivery, actor):
        assert origin == parent and delivery.background_delivery_of == child
        assert delivery.config == source.config
        assert "inventory-47-44-3" in delivery.input[0].content[0].text
        reports.append((await store.create_run(delivery, actor)).handle.run_id)

    async def cleanup(run_id, state):
        from sagents.v2.contracts.events import SandboxEventData

        await _commit(store, run_id, state, EventDraft(
            type="sandbox.released", data=SandboxEventData(sandbox_id="sandbox", state="released"),
        ))

    for index in range(4):
        tasks = BackgroundTasks(runtime)
        await tasks.settle_deliveries(submit)
        assert len(reports) == index + 1
        await _commit(store, reports[-1], RunState.RUNNING, _reply(reports[-1], f"draft-{index}"))
        user = await runtime.start_run(source.model_copy(update={"idempotency_key": f"new-{index}"}),
                                       context, interrupt_existing=True)
        if index == 0:
            # Both resource releases can arrive after the corresponding outcome.
            await cleanup(child, RunState.COMPLETED)
            await cleanup(reports[-1], RunState.CANCELLED)
        detail = await tasks.detail(child, context)
        assert detail["delivery_state"] == "retry_pending" and not detail["delivery_finished"]
        await tasks.settle_deliveries(submit)
        assert len(reports) == index + 1
        await _commit(store, user.run_id, RunState.COMPLETED, _reply(user.run_id, f"user-{index}"))
    tasks = BackgroundTasks(runtime)
    await tasks.settle_deliveries(submit)
    await _commit(store, reports[-1], RunState.COMPLETED, _reply(reports[-1], "inventory"))
    await tasks.settle_deliveries(submit)
    assert len(reports) == 5
    assert not await store.list_background_delivery_sessions()
    feed = await session_messages.MessageFeed.open(service, "tenant", "agent", "work", 0)
    messages = await feed.page()
    assert [m["message_id"] for m in messages] == ["user-0", "user-1", "user-2", "user-3", "inventory"]
