"""Public persistence contracts shared by the SQL SessionStore backends."""

import os
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from sagents.v2.contracts.checkpoint import Checkpoint
from sagents.v2.contracts.commands import InputItem, StartRun
from sagents.v2.contracts.common import utc_now
from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.contracts.events import RunEventData, RuntimeEvent
from sagents.v2.contracts.items import TextBlock
from sagents.v2.contracts.principals import (
    ActorRef,
    PrincipalType,
    RequestContext,
    TraceContext,
)
from sagents.v2.contracts.run_state import RunState
from sagents.v2.runtime.session.access import AuthorizedSessionAccess
from sagents.v2.runtime.session.contracts import EventDraft
from sagents.v2.runtime.session.plugins.mysql import MysqlSessionStore
from sagents.v2.runtime.session.plugins.postgres import PostgresSessionStore
from sagents.v2.runtime.session.state import SessionStoreCoordinator


CONTEXT = RequestContext(
    actor=ActorRef(
        principal_id="user_test",
        principal_type=PrincipalType.USER,
        tenant_id="tenant_test",
    ),
    trace=TraceContext(correlation_id="correlation_test"),
)


def command():
    return StartRun(
        agent_id="agent_test",
        input=(InputItem(role="user", content=(TextBlock(text="hello"),)),),
        resolved_spec_hash="sha256:spec",
        idempotency_key="start_1",
    )




@pytest.fixture(params=["MYSQL", "POSTGRES"])
async def durable_store_factory(request):
    backend = request.param
    variable = f"SAGE_V2_TEST_{backend}_DSN"
    dsn = os.environ.get(variable, "").strip()
    if not dsn:
        pytest.skip(f"set {variable} to run live {backend} tests")
    namespace = f"sage_v2_{uuid.uuid4().hex[:12]}"
    options = {"table_prefix": namespace}
    stores = []

    def open_store():
        factory = MysqlSessionStore if backend == "MYSQL" else PostgresSessionStore
        store = factory(dsn, **options)
        stores.append(store)
        return store

    try:
        yield open_store
    finally:
        for store in reversed(stores):
            await store.close()


async def test_small_sql_execution_snapshot_accepts_already_validated_events():
    from sagents.v2.runtime.session.plugins._shared.aggregate import DurableAggregateCache

    source = SessionStoreCoordinator()
    handle = (await source.create_run(command(), CONTEXT)).handle
    payload = await source.export_session_state(handle.session_id)
    expected = await source.read_events(handle.run_id)
    payload["run_events"][handle.run_id] = list(expected)

    prepared, cache_bytes = DurableAggregateCache._prepare_session(payload)

    assert cache_bytes > 0
    assert await prepared.read_events(handle.run_id) == expected


@pytest.mark.parametrize("head, sequences, detail", [
    (2, [1, 2, 3], "observed_last=3)"),
    (3, [1, 2], "observed_last=2)"),
    (3, [], "observed_last=None)"),
    (3, [1, 3, 4], "observed_last=4, expected=2, observed=3)"),
    (3, [1, 2, 2], "observed_last=2, expected=3, observed=2)"),
])
async def test_sql_run_sequence_error_reports_boundaries_without_content(head, sequences, detail):
    from sagents.v2.runtime.session.plugins._shared.aggregate import DurableAggregateCache

    source = SessionStoreCoordinator()
    handle = (await source.create_run(command(), CONTEXT)).handle
    payload = await source.export_session_state(handle.session_id)
    payload["runs"][0]["last_run_sequence"] = head
    events = payload["run_events"][handle.run_id]
    del events[len(sequences):]
    for event, sequence in zip(events, sequences, strict=True):
        event["run_sequence"] = sequence

    with pytest.raises(SageV2Error) as caught:
        DurableAggregateCache._prepare_session(payload)
    info = caught.value.info
    assert info.code == "session_store.corrupt_sequence"
    assert f"session_revision={payload['sessions'][0]['revision']}, run_revision=0, state=queued" in info.message
    assert f"last_run_sequence={head}, event_count={len(sequences)}, {detail}" in info.message
    assert "hello" not in info.message


async def test_authorization_loads_persisted_session_before_owner_check():
    source = SessionStoreCoordinator()
    created = await source.create_run(command(), CONTEXT)
    session_id = created.handle.session_id
    dsn = "mysql://unused/test"
    reopened = MysqlSessionStore(dsn)
    reopened._coordinator._ensure_ready = AsyncMock()
    reopened._coordinator._fetch_session = AsyncMock(
        return_value=source._dump_state_locked()
    )

    try:
        assert session_id not in reopened._coordinator._sessions
        await reopened.authorize_session_actor(session_id, CONTEXT)
        assert session_id in reopened._coordinator._sessions
        reopened._coordinator._fetch_session.assert_awaited_once_with(
            session_id, validate_events=True, defer_terminal_events=True,
        )

        other = CONTEXT.model_copy(
            update={
                "actor": CONTEXT.actor.model_copy(update={"principal_id": "other_user"})
            }
        )
        with pytest.raises(SageV2Error) as denied:
            await reopened.authorize_session_actor(session_id, other)
        assert denied.value.info.code == "session.actor_not_authorized"
    finally:
        await reopened.close()


@pytest.mark.parametrize("backend", [MysqlSessionStore, PostgresSessionStore])
async def test_cold_authorized_result_pages_run_events_without_loading_session(backend):
    source = SessionStoreCoordinator()
    created = await source.create_run(command(), CONTEXT)
    rid, sid = created.handle.run_id, created.handle.session_id
    await source.commit_run(
        run_id=rid,
        expected_revision=created.handle.run_revision,
        expected_states={RunState.QUEUED},
        new_state=RunState.CANCELLED,
        drafts=(),
        context=CONTEXT,
        idempotency_key="cancel-for-result",
    )
    expected = await source.get_run_result(rid)
    run = (await source.get_run(rid)).model_dump(mode="json")
    events = await source.read_events(rid)
    dsn = "mysql://unused/test" if backend is MysqlSessionStore else "postgresql://unused/test"
    store = backend(dsn)
    cursor = AsyncMock()
    cursor.fetchone.side_effect = ((sid,), (CONTEXT.actor.model_dump(mode="json"),),
                                     (1, run), None)
    cursor.fetchall.side_effect = ([], [(event.model_dump(mode="json"),) for event in events])
    @asynccontextmanager
    async def cursor_context():
        yield cursor

    connection = AsyncMock()
    connection.cursor = cursor_context

    @asynccontextmanager
    async def reader_connection():
        yield connection

    store._ensure_ready = AsyncMock()
    store._begin_snapshot = AsyncMock()
    store._reader_connection = reader_connection
    store._fetch_session = AsyncMock(side_effect=AssertionError("materialized Session"))
    store._pool = object()
    try:
        assert await AuthorizedSessionAccess(store).get_run_result(rid, CONTEXT) == expected
        assert all(call.args[0].startswith("SELECT") for call in cursor.execute.await_args_list)
        assert cursor.execute.await_args_list[-1].args[1] == (
            rid, sid, 0, len(events), len(events),
        )
        assert not store._loaded_session_ids
    finally:
        store._pool = None
        await store.close()


async def test_live_cold_results_and_history_pages_leave_session_unloaded(durable_store_factory, monkeypatch):
    from sagents.v2.runtime.session.plugins._shared import aggregate, sql

    first = durable_store_factory()
    created = await first.create_run(command(), CONTEXT)
    rid, sid = created.handle.run_id, created.handle.session_id
    checkpoint = Checkpoint(
        checkpoint_id="checkpoint-test",
        checkpoint_codec_version="test",
        session_id=sid,
        run_id=rid,
        run_sequence=(await first.get_run(rid)).last_run_sequence,
        session_revision=2,
        state={"safe_point": True},
        resolved_spec_hash="sha256:spec",
        created_at=utc_now(),
    )
    running = await first.commit_run(
        run_id=rid,
        expected_revision=created.handle.run_revision,
        expected_states={RunState.QUEUED},
        new_state=RunState.RUNNING,
        drafts=(),
        context=CONTEXT,
        idempotency_key="start-for-cold-recovery",
        checkpoint=checkpoint,
    )
    cold = durable_store_factory()
    cold._fetch_session = AsyncMock(side_effect=AssertionError("materialized Session"))
    recovered = await cold.read_interrupted_run_recovery_state(rid)
    assert recovered is not None
    assert recovered.run == running.run
    assert recovered.command == await first.get_start_command(rid)
    assert recovered.checkpoint == checkpoint
    await first.commit_run(
        run_id=rid,
        expected_revision=running.run.revision,
        expected_states={RunState.RUNNING},
        new_state=RunState.CANCELLED,
        drafts=(),
        context=CONTEXT,
        idempotency_key="cancel-for-cold-result",
    )
    expected = await first.get_run_result(rid)
    access = AuthorizedSessionAccess(cold)
    selected = await access.find_start_run(sid, command().idempotency_key, CONTEXT)
    assert selected is not None and selected[0].run_id == rid
    assert await access.get_run_result(rid, CONTEXT) == expected
    assert (await access.read_session_event_page(sid, CONTEXT, before_sequence=3, limit=1)).events == (
        (await first.read_session_events(sid, after_sequence=1, limit=1))[0],
    )
    assert await cold.read_context_canonical_run_ids(sid, through_sequence=3) == {rid}
    assert [event.type async for page in cold.iter_context_session_event_pages(
        sid, through_sequence=3, page_size=1,
    ) for event in page] == ["message.completed"]
    assert [event async for page in cold.iter_context_session_event_pages(
        sid, after_sequence=3, through_sequence=3, page_size=1,
    ) for event in page] == []
    assert await cold._query_has_session_event_prefix(sid, 1, 3)
    assert not await cold._query_has_session_event_prefix(sid, 100, 3)
    assert not cold._loaded_session_ids
    expected_state = await first.export_session_state(sid)
    monkeypatch.setattr(sql, "_LARGE_AGGREGATE_EVENT_COUNT", 1)
    monkeypatch.setattr(aggregate, "_LARGE_AGGREGATE_EVENT_COUNT", 1)
    paged = durable_store_factory()
    assert await paged.export_session_state(sid) == expected_state
    assert await paged.get_session(sid) == await first.get_session(sid)
    assert await paged.read_events(rid) == await first.read_events(rid)


async def test_cold_admission_and_run_commit_keep_terminal_events_in_sql(durable_store_factory, monkeypatch):
    from sagents.v2.runtime.session.plugins._shared import aggregate, sql

    first = durable_store_factory()
    old = await first.create_run(command(), CONTEXT)
    sid, rid = old.handle.session_id, old.handle.run_id
    await first.commit_run(
        run_id=rid, expected_revision=old.handle.run_revision,
        expected_states={RunState.QUEUED}, new_state=RunState.CANCELLED,
        drafts=(), context=CONTEXT, idempotency_key="close-old",
    )
    old_events = await first.read_events(rid)
    expected = await first.get_run_result(rid)
    monkeypatch.setattr(sql, "_LARGE_AGGREGATE_EVENT_COUNT", 1)
    monkeypatch.setattr(aggregate, "_LARGE_AGGREGATE_EVENT_COUNT", 1)
    cold = durable_store_factory()
    cold.snapshot_interval = 1
    current = await cold.create_run(command().model_copy(update={
        "session_id": sid, "idempotency_key": "cold-admission",
    }), CONTEXT)
    assert cold._deferred_run_events[sid] == {rid}
    assert not cold._run_events[rid]
    await cold.commit_run(
        run_id=current.handle.run_id, expected_revision=current.handle.run_revision,
        expected_states={RunState.QUEUED}, new_state=RunState.RUNNING,
        drafts=(), context=CONTEXT, idempotency_key="start-current",
    )
    assert await cold.read_events(rid) == old_events
    assert await AuthorizedSessionAccess(cold).get_run_result(rid, CONTEXT) == expected
    assert await cold.get_start_command(rid) == await first.get_start_command(rid)
    assert cold._deferred_run_events[sid] == {rid}
    backup = await cold.export_session_backup(sid, context=CONTEXT)
    assert tuple(RuntimeEvent.model_validate(event) for event in backup["state"]["run_events"][rid]) == old_events
    assert cold._deferred_run_events[sid] == {rid}
    assert await cold.restore_session_backup(backup, context=CONTEXT) == await cold.get_session(sid)
    assert cold._deferred_run_events[sid] == {rid}
    assert await cold.read_session_events(sid, limit=len(old_events)) == old_events
    await cold.read_session_events(sid)
    assert sid not in cold._deferred_run_events


@pytest.mark.parametrize("legacy_writes", [True, False])
async def test_sql_command_retry_reads_legacy_receipt_and_new_event_reference(
    durable_store_factory, monkeypatch, legacy_writes,
):
    from sagents.v2.runtime.session.plugins._shared import aggregate

    first = durable_store_factory()
    first.snapshot_interval = 1
    created = await first.create_run(command(), CONTEXT)
    sid, rid = created.handle.session_id, created.handle.run_id
    start = dict(
        run_id=rid, expected_revision=created.handle.run_revision,
        expected_states={RunState.QUEUED}, new_state=RunState.RUNNING,
        drafts=(EventDraft(type="run.started", data=RunEventData(state="running")),),
        context=CONTEXT, idempotency_key="legacy-receipt",
    )
    with monkeypatch.context() as compatibility:
        compatibility.setattr(aggregate, "LEGACY_SESSION_WRITES", legacy_writes)
        started = await first.commit_run(**start)
    async with first._writer_connection() as connection:
        async with connection.cursor() as cursor:
            table = first._table("sessions")
            await cursor.execute(f"SELECT compact_state FROM {table} WHERE session_id = %s", (sid,))
            compact = aggregate._decode_json((await cursor.fetchone())[0])
            stored = compact["command_results"][0]["result"]
            if legacy_writes:
                assert [event["run_sequence"] for event in stored["events"]] == [
                    event.run_sequence for event in started.events
                ]
                assert "event_sequences" not in stored
            else:
                assert stored["event_sequences"] == [event.run_sequence for event in started.events]
                assert "events" not in stored

    finish = dict(
        run_id=rid, expected_revision=started.run.revision,
        expected_states={RunState.RUNNING}, new_state=RunState.CANCELLED,
        drafts=(EventDraft(type="run.cancelled", data=RunEventData(state="cancelled")),),
        context=CONTEXT, idempotency_key="referenced-receipt",
    )
    writer = durable_store_factory()
    finished = await writer.commit_run(**finish)
    reader = durable_store_factory()
    for args, original in ((start, started), (finish, finished)):
        duplicate = await reader.commit_run(**args)
        assert duplicate.duplicate
        assert (duplicate.run, duplicate.session, duplicate.events) == (
            original.run, original.session, original.events,
        )
    exported = await reader.export_session_state(sid)
    assert all("events" in receipt["result"] for receipt in exported["command_results"])


@pytest.mark.parametrize("legacy_writes,explicit_window", [(True, True), (False, True), (False, False)])
async def test_sql_history_window_preserves_omitted_history_for_on_demand_recall(
    durable_store_factory, tmp_path, monkeypatch, legacy_writes, explicit_window,
):
    from sagents.v2.context import DefaultContextAssembler
    from sagents.v2.context import session_history
    from sagents.v2.context.contracts import ContextBudget
    from sagents.v2.context.plugins.run_history_window import RecentRunHistoryWindow
    from sagents.v2.session_memory import SessionMemoryService, SqliteBm25SessionMemoryProvider

    monkeypatch.setattr(session_history, "LEGACY_SESSION_WRITES", legacy_writes)
    writer = durable_store_factory()
    sid = None
    for key, text in (("old", "Old archive contains Saturn. " + "past " * 2000), ("recent", "Recent Neptune")):
        inputs = (InputItem(role="user", content=(TextBlock(text=text),)),)
        if key == "old" and not explicit_window:
            inputs += (InputItem(role="assistant", content=(TextBlock(text="Tail of oversized Run"),)),)
        request = command().model_copy(update={"session_id": sid, "idempotency_key": key, "input": inputs})
        accepted = (await writer.create_run(request, CONTEXT)).handle
        sid = accepted.session_id
        await writer.commit_run(
            run_id=accepted.run_id, expected_revision=accepted.run_revision,
            expected_states={RunState.QUEUED}, new_state=RunState.CANCELLED,
            drafts=(EventDraft(type="run.cancelled", data=RunEventData(state="cancelled")),),
            context=CONTEXT, idempotency_key=f"cancel-{key}",
        )
    current = command().model_copy(update={"session_id": sid, "idempotency_key": "current"})
    rid = (await writer.create_run(current, CONTEXT)).handle.run_id
    cold = durable_store_factory()
    memory = SessionMemoryService(SqliteBm25SessionMemoryProvider(tmp_path))
    assembler = DefaultContextAssembler(
        history_reader=cold,
        history_window=RecentRunHistoryWindow(max_turns=2, max_bytes=4000) if explicit_window else None,
        budget=ContextBudget(max_input_tokens=2100, reserve_output_tokens=100) if not explicit_window else None,
        projection_observer=memory,
    )
    messages = await assembler.initial_ledger(current, run_id=rid)
    assert (assembler.storage_history_base(rid) is None) == legacy_writes
    expected = ["Recent Neptune", "hello"]
    if not explicit_window:
        expected.insert(0, "Tail of oversized Run")
    assert [message.content[0].text for message in messages[-len(expected):]] == expected
    assert len(messages) == len(expected) + legacy_writes
    projection = await assembler.prepare_projection(current, messages, run_id=rid)
    assert "Saturn" not in str(projection.messages)
    first = await memory.recall(run_id=rid, session_id=sid, text="Saturn", limit=1)
    assert first and "Saturn" in first[0].record.content
    await assembler.prepare_projection(current, messages, run_id=rid)
    assert await memory.recall(run_id=rid, session_id=sid, text="Saturn", limit=1) == first
    page = await AuthorizedSessionAccess(cold).read_session_event_page(sid, CONTEXT, after_sequence=0, limit=10)
    assert any("Saturn" in str(event.data) for event in page.events)


async def test_restart_round_trip_and_idempotent_start(durable_store_factory):
    first = durable_store_factory()
    created = await first.create_run(command(), CONTEXT)
    await first.put_derived_state(created.handle.session_id, "notes", "title", "hello")
    await first.close()

    second = durable_store_factory()
    await second.authorize_session_actor(created.handle.session_id, CONTEXT)
    run = await second.get_run(created.handle.run_id)
    session = await second.get_session(created.handle.session_id)
    events = await second.read_events(created.handle.run_id)
    duplicate = await second.create_run(command(), CONTEXT)

    assert second.capabilities["durable_across_process_restart"] is True
    assert second.capabilities["multi_process_writes"] is False
    assert run.state == RunState.QUEUED
    assert session.revision == 1
    assert [event.type for event in events] == [
        "run.accepted",
        "run.queued",
        "message.completed",
    ]
    assert duplicate.duplicate is True
    assert duplicate.handle.run_id == created.handle.run_id
    assert (
        await second.get_derived_state(created.handle.session_id, "notes", "title")
        == "hello"
    )


@pytest.mark.parametrize(
    "explicit_event", [False, True], ids=("state-transition", "explicit-event")
)
async def test_run_events_are_appended_across_commits(
    durable_store_factory, explicit_event
):
    store = durable_store_factory()
    created = await store.create_run(command(), CONTEXT)
    committed = await store.commit_run(
        run_id=created.handle.run_id,
        expected_revision=created.handle.run_revision,
        expected_states={RunState.QUEUED},
        new_state=RunState.RUNNING,
        drafts=(EventDraft(type="run.started", data=RunEventData(state="running")),)
        if explicit_event
        else (),
        context=CONTEXT,
        idempotency_key="start-execution",
    )
    assert [event.type for event in committed.events] == (
        ["run.started"] if explicit_event else []
    )
    await store.close()

    restored = durable_store_factory()
    assert (await restored.get_run(created.handle.run_id)).state == RunState.RUNNING
    events = await restored.read_events(created.handle.run_id)
    assert [event.type for event in events] == [
        "run.accepted",
        "run.queued",
        "message.completed",
    ] + (["run.started"] if explicit_event else [])
    assert [event.run_sequence for event in events] == list(range(1, len(events) + 1))


async def test_delete_session_removes_durable_rows(durable_store_factory):
    store = durable_store_factory()
    created = await store.create_run(command(), CONTEXT)
    await store.commit_run(
        run_id=created.handle.run_id,
        expected_revision=created.handle.run_revision,
        expected_states={RunState.QUEUED},
        new_state=RunState.CANCELLED,
        drafts=(),
        context=CONTEXT,
        idempotency_key="cancel-run",
    )
    session_id = created.handle.session_id
    await store.delete_session(session_id)
    with pytest.raises(SageV2Error) as missing:
        await store.get_session(session_id)
    assert missing.value.info.code == "session.not_found"
    await store.close()

    restored = durable_store_factory()
    with pytest.raises(SageV2Error) as missing:
        await restored.get_session(session_id)
    assert missing.value.info.code == "session.not_found"
