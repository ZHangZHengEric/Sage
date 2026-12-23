"""Cold Session loading must not rebuild unrelated live state."""

from typing import Any, TYPE_CHECKING, cast

if TYPE_CHECKING:
    from asyncio import Task
    from sagents.v2.runtime.session.contracts import SessionStore

import asyncio
from unittest.mock import AsyncMock, MagicMock
from contextlib import asynccontextmanager
import json
import os

import pytest

from sagents.v2.runtime.session.plugins.mysql.state import _MysqlSessionState
from sagents.v2.runtime.session.state import SessionStoreCoordinator
from tests.sagents.v2.test_mysql_session_store_matrix import command, CONTEXT
from sagents.v2.runtime.session.access import AuthorizedSessionAccess
from sagents.v2.contracts.run_state import RunState
from sagents.v2.contracts.events import RunEventData
from sagents.v2.runtime.session.contracts import EventDraft
from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.runtime.session.plugins.mysql import MysqlSessionStore
from uuid import uuid4


@pytest.fixture
def mysql_dsn():
    dsn = os.environ.get("SAGE_V2_TEST_MYSQL_DSN", "").strip()
    if not dsn:
        pytest.skip("set SAGE_V2_TEST_MYSQL_DSN to run live MySQL tests")
    return dsn


async def snapshot(key):
    source = SessionStoreCoordinator()
    created = await source.create_run(command(key), CONTEXT)
    return created.handle, await source.export_session_state(created.handle.session_id)


async def test_legacy_checkpoint_mutations_recover_only_their_own_event_boundaries():
    from sagents.v2.runtime.session.plugins._shared.aggregate import SessionJournalReplay

    _, payload = await snapshot("legacy-checkpoints")
    head, = payload["sessions"]
    revision, last = head["revision"], head["last_sequence"]
    head["revision_sequences"] = {"0": 0}
    replay = SessionJournalReplay(payload)
    for offset in (1, 2):
        updated = {**head, "revision": revision + offset, "last_sequence": last + offset - 1}
        replay.apply_rows(((revision + offset, {"upserts": {"sessions": [updated]}}),))
    result = replay.finish(revision + 2, last + 1)
    assert result["sessions"][0]["revision_sequences"] == {
        "0": 0, str(revision): last, str(revision + 1): last, str(revision + 2): last + 1,
    }


async def test_install_preserves_unrelated_live_row_identity_and_never_exports_global_state():
    first, payload = await snapshot("first")
    second, other = await snapshot("second")
    state = _MysqlSessionState("mysql://unused/test")
    state._install_session_locked(payload)
    live_row = state._runs[first.run_id]
    live_events = state._run_events[first.run_id]
    state._dump_state_locked = lambda: pytest.fail("cold load serialized unrelated Sessions")
    state._install_session_locked(other)
    assert state._runs[first.run_id] is live_row
    assert state._run_events[first.run_id] is live_events
    assert (await state.get_run(second.run_id)).session_id == second.session_id


async def test_different_cold_sessions_fetch_concurrently_and_same_session_fetches_once():
    first, a = await snapshot("first")
    second, b = await snapshot("second")
    state = _MysqlSessionState("mysql://unused/test")
    state._ensure_ready = AsyncMock()
    arrivals, release = set(), asyncio.Event()
    counts = {}

    async def fetch(sid, **options):
        counts[sid] = counts.get(sid, 0) + 1
        arrivals.add(sid)
        if len(arrivals) == 2:
            release.set()
        await release.wait()
        return {first.session_id: a, second.session_id: b}[sid]

    setattr(state, '_fetch_session', fetch)
    await asyncio.wait_for(asyncio.gather(
        state._ensure_session_loaded(first.session_id),
        state._ensure_session_loaded(second.session_id),
        state._ensure_session_loaded(first.session_id),
    ), 1)
    assert counts == {first.session_id: 1, second.session_id: 1}
    assert len(state._runs) == 2


async def test_cold_descendant_hydration_reads_journals_in_one_snapshot():
    source = SessionStoreCoordinator()
    root = await source.create_run(command("bulk-root"), CONTEXT)
    payloads, bases, deltas = {}, {}, {}
    for index in range(129):
        child = await source.create_run(command(f"bulk-child-{index}").model_copy(
            update={"parent_run_id": root.handle.run_id}), CONTEXT)
        sid, rid = child.handle.session_id, child.handle.run_id
        bases[sid] = _MysqlSessionState._compact_state(await source.export_session_state(sid))
        await source.commit_run(run_id=rid, expected_revision=child.handle.run_revision,
            expected_states={RunState.QUEUED}, new_state=RunState.CANCELLED, drafts=(),
            context=CONTEXT, idempotency_key=f"cancel-{index}")
        payloads[sid] = await source.export_session_state(sid)
        deltas[sid] = {"upserts": {name: rows for name, rows in payloads[sid].items()
            if isinstance(rows, list)}}
    state = _MysqlSessionState("mysql://unused/test")
    state._ensure_ready = AsyncMock()
    state._fetch_session = AsyncMock(side_effect=AssertionError("per-child aggregate fetch"))
    state._list_descendant_ids = AsyncMock(return_value=[*payloads, "deleted-child"])
    state._install_session_locked(await source.export_session_state(root.handle.session_id))
    cursor, connection = AsyncMock(), MagicMock()
    connection.begin = AsyncMock()
    connection.cursor.return_value.__aenter__.return_value = cursor
    async def execute(statement, parameters=()):
        if not statement.lstrip().startswith("SELECT"):
            return
        sid = parameters[0]
        if "SELECT compact_state, revision, last_sequence" in statement:
            head = payloads[sid]["sessions"][0] if sid in payloads else None
            cursor.fetchone.return_value = (
                (json.dumps(bases[sid]), head["revision"], head["last_sequence"])
                if head else None
            )
        elif "SELECT revision, mutation" in statement:
            assert parameters[2] - parameters[1] <= 32
            cursor.fetchall.return_value = [(payloads[sid]["sessions"][0]["revision"], json.dumps(deltas[sid]))]
        elif "SELECT run_id, run_sequence, event" in statement:
            assert "ORDER BY" not in statement
            cursor.fetchall.return_value = [
                (rid, event["run_sequence"], json.dumps(event))
                for rid, events in payloads[sid]["run_events"].items()
                for event in reversed(events)
            ]
        else:
            assert not statement.lstrip().startswith("SELECT"), statement
    cursor.execute.side_effect = execute
    @asynccontextmanager
    async def reader():
        yield connection
    state._reader_connection = reader
    async with state._session_cache.operation():
        await state._ensure_descendants_loaded(root.handle.session_id)
        for sid, expected in payloads.items():
            assert await SessionStoreCoordinator.export_session_state(state, sid) == expected
        assert "deleted-child" not in state._sessions
        assert set(payloads) <= state._session_cache.users.keys()
    queries = [call for call in cursor.execute.await_args_list if call.args[0].lstrip().startswith("SELECT")]
    assert len(queries) == 3 * len(payloads) + 1
    connection.begin.assert_awaited_once()


async def test_large_archive_compacts_old_checkpoints_in_pages():
    from sagents.v2.runtime.session.plugins.mysql.archive import MysqlSessionArchive

    source = SessionStoreCoordinator()
    created = await source.create_run(command("large-archive"), CONTEXT)
    sid, rid = created.handle.session_id, created.handle.run_id
    archive = MysqlSessionArchive("mysql://unused/test")
    base = archive._compact_state(await source.export_session_state(sid))
    head = base["sessions"][0]
    first = head["revision"] + 1
    last = first + 64
    checkpoint_body = "history" * 45_000
    pages, writes = [], []
    cursor = AsyncMock()
    cursor.mogrify = MagicMock(side_effect=lambda sql, params: sql % params)

    async def execute(statement, parameters=()):
        if statement.startswith("SELECT JSON_STORAGE_SIZE"):
            cursor.fetchone.return_value = (len(json.dumps(base)), 64 << 20)
            return
        if statement.startswith("SELECT @@SESSION.max_allowed_packet"):
            cursor.fetchone.return_value = (64 << 20,)
            return
        if statement.startswith("SELECT compact_state"):
            cursor.fetchone.return_value = (json.dumps(base),)
            return
        if "SELECT revision,JSON_STORAGE_SIZE(mutation)" in statement:
            _, start, end = parameters
            cursor.fetchall.return_value = [(n, len(checkpoint_body)) for n in range(start + 1, end + 1)]
            return
        if "SELECT revision,mutation" not in statement:
            writes.append((statement, parameters))
            return
        _, begin, end = parameters
        start = begin - 1
        pages.append((begin, end))
        cursor.fetchall.return_value = [
            (
                revision,
                json.dumps({
                    "upserts": {
                        "sessions": [{**head, "revision": revision}],
                        "checkpoints": [{
                            "checkpoint_id": f"checkpoint-{revision}",
                            "checkpoint_codec_version": "agent-loop/4",
                            "session_id": sid,
                            "run_id": rid,
                            "run_sequence": 0,
                            "session_revision": revision,
                            "state": {"storage_history_base": checkpoint_body},
                            "resolved_spec_hash": base["runs"][0]["resolved_spec_hash"],
                            "created_at": head["created_at"],
                        }],
                    },
                    "patches": {"runs": [{"run_id": rid, "checkpoint_id": f"checkpoint-{revision}"}]},
                    "deletes": {"checkpoints": [[f"checkpoint-{revision - 1}"]]},
                }),
            )
            for revision in range(start + 1, end + 1)
        ]

    cursor.execute.side_effect = execute
    compact = await archive._compact_archive_metadata(cursor, sid, last + 1, last)
    assert len(checkpoint_body) * (last - first + 1) > 16 * 1024**2
    assert [n for begin, end in pages for n in range(begin, end + 1)] == list(range(first, last + 1))
    assert all((end - begin + 1) * len(checkpoint_body) <= 4 * 1024**2 for begin, end in pages)
    assert compact["sessions"][0]["revision"] == last
    assert compact["runs"][0]["checkpoint_id"] == f"checkpoint-{last}"
    checkpoint, = compact["checkpoints"]
    assert checkpoint["state"]["storage_history_base"] == checkpoint_body
    assert [sql.split()[0] for sql, _ in writes] == ["UPDATE", "DELETE", "DELETE"]
    assert writes[1][1] == (sid, last)
    assert "derived_state" in writes[2][0] and writes[2][1][0] == sid


async def test_old_run_receipt_hydrates_only_its_events():
    source = SessionStoreCoordinator()
    first = await source.create_run(command("old-receipt-first"), CONTEXT)
    sid = first.handle.session_id

    async def cancel(run, key):
        return await source.commit_run(
            run_id=run.run_id, expected_revision=run.run_revision,
            expected_states={RunState.QUEUED}, new_state=RunState.CANCELLED,
            drafts=(EventDraft(type="run.cancelled", data=RunEventData(state="cancelled")),),
            context=CONTEXT, idempotency_key=key,
        )

    await cancel(first.handle, "first-cancel")
    second = await source.create_run(
        command("old-receipt-second").model_copy(update={"session_id": sid}), CONTEXT,
    )
    await cancel(second.handle, "second-cancel")
    complete = await source.export_session_state(sid)
    deferred = {first.handle.run_id, second.handle.run_id}
    projection = {
        **complete, "run_events": {}, "command_results": [],
        "_deferred_run_events": list(deferred), "_deferred_command_receipts": True,
    }
    state = _MysqlSessionState("mysql://unused/test")
    state._install_session_locked(projection)
    state._fetch_session_for_install = AsyncMock(side_effect=AssertionError("loaded all receipts"))
    state._read_run_command_receipts = AsyncMock(side_effect=lambda _, _sid, rid: [
        row for row in complete["command_results"] if row["run_id"] == rid
    ])
    cursor, connection = AsyncMock(), MagicMock()
    connection.begin = AsyncMock()
    connection.cursor.return_value.__aenter__.return_value = cursor

    @asynccontextmanager
    async def reader():
        yield connection

    state._reader_connection = reader

    async def load_events(_cursor, session_id, payload, **options):
        assert session_id == sid and options["validate_events"]
        from sagents.v2.contracts.events import RuntimeEvent
        for row in payload["runs"]:
            run_id = row["run_id"]
            payload["run_events"][run_id] = [
                RuntimeEvent.model_validate(event) for event in complete["run_events"][run_id]
            ]
        return 100

    state._load_session_event_pages = AsyncMock(side_effect=load_events)
    state._ensure_ready = AsyncMock()
    state._commit_storage_locked = AsyncMock()
    resumed = await state.create_run(command("old-receipt-continue").model_copy(update={
        "session_id": sid,
        "input": (),
        "continuation_of_run_id": first.handle.run_id,
        "continuation_instruction": "Continue from the preceding Run.",
    }), CONTEXT)
    assert resumed.handle.session_id == sid
    assert state._deferred_run_events[sid] == {second.handle.run_id}
    assert (first.handle.run_id, "first-cancel") in state._command_results
    assert (second.handle.run_id, "second-cancel") not in state._command_results
    assert not state._run_events[second.handle.run_id]
    await state._ensure_resource_loaded("runs", "run_id", second.handle.run_id)
    assert sid not in state._deferred_run_events
    assert sid not in state._deferred_command_receipts
    assert (second.handle.run_id, "second-cancel") in state._command_results
    assert len(state._session_events[sid]) == state._sessions[sid].last_sequence
    await state._session_cache.close()


async def test_short_archived_runs_share_one_query_and_keep_event_order():
    source = SessionStoreCoordinator()
    first = (await source.create_run(command("short-first"), CONTEXT)).handle
    sid = first.session_id
    terminal = await source.commit_run(
        run_id=first.run_id, expected_revision=first.run_revision, expected_states={RunState.QUEUED},
        new_state=RunState.CANCELLED,
        drafts=(EventDraft(type="run.cancelled", data=RunEventData(state="cancelled")),),
        context=CONTEXT, idempotency_key="short-first-end",
    )
    second = (await source.create_run(
        command("short-second").model_copy(update={"session_id": sid}), CONTEXT,
    )).handle
    events = {
        run_id: list(await source.read_events(run_id)) for run_id in (first.run_id, second.run_id)
    }
    assert events[first.run_id][-1] == terminal.events[-1]
    rows = [
        (run_id, event.run_sequence, event.model_dump_json())
        for run_id, ledger in events.items() for event in ledger
    ]
    cursor = AsyncMock()
    cursor.fetchall.return_value = tuple(reversed(rows))
    state = _MysqlSessionState("mysql://unused/test")
    boundaries = {rid: len(ledger) for rid, ledger in events.items()}
    assert await state._read_short_run_ledgers(cursor, sid, boundaries) == events
    cursor.execute.assert_awaited_once()
    sql, params = cursor.execute.await_args.args
    assert "ORDER BY" not in sql
    assert params == (sid, first.run_id, boundaries[first.run_id], second.run_id, boundaries[second.run_id])
    cursor.fetchall.return_value = rows[1:]
    with pytest.raises(ValueError, match="sequence gap"):
        await state._read_short_run_ledgers(cursor, sid, boundaries)


async def test_sql_receipt_replay_keeps_revision_order_and_deletions():
    state = _MysqlSessionState("mysql://unused/test")
    cursor = AsyncMock()
    base = {"run_id": "target", "idempotency_key": "base", "result": "legacy"}
    changed = {"run_id": "target", "idempotency_key": "base", "result": "changed"}
    live = {"run_id": "target", "idempotency_key": "latest", "result": "latest"}
    cursor.fetchall.side_effect = [
        [(2, 4, json.dumps(base))],
        [(4, json.dumps(live)), (3, json.dumps(changed))],
        [(3, "base")],
    ]
    assert await state._read_run_command_receipts(cursor, "session", "target") == (live,)
    assert [call.args[1] for call in cursor.execute.await_args_list] == [
        ("target", "session"), ("target", "session", 2, 4), ("target", "session", 2, 4),
    ]


async def test_bulk_loading_shares_existing_single_session_load_lock():
    first, a = await snapshot("bulk-first")
    second, b = await snapshot("bulk-second")
    state = _MysqlSessionState("mysql://unused/test")
    state._ensure_ready = AsyncMock()
    entered, release = asyncio.Event(), asyncio.Event()
    async def fetch_many(ids):
        entered.set()
        await release.wait()
        return {sid: {first.session_id: a, second.session_id: b}[sid] for sid in ids}
    state._fetch_sessions = AsyncMock(side_effect=fetch_many)
    state._fetch_session = AsyncMock(side_effect=AssertionError("duplicate single fetch"))
    bulk = asyncio.create_task(state._ensure_sessions_loaded([first.session_id, second.session_id]))
    await asyncio.wait_for(entered.wait(), 1)
    single_entered = asyncio.Event()
    async def load_single():
        single_entered.set()
        await state._ensure_session_loaded(first.session_id)
    single = asyncio.create_task(load_single())
    await asyncio.wait_for(single_entered.wait(), 1)
    release.set()
    await asyncio.wait_for(asyncio.gather(bulk, single), 1)
    state._fetch_sessions.assert_awaited_once()
    assert len(state._sessions) == 2
    assert all(not lock.locked() for lock in state._load_locks.values())


async def test_cancelled_bulk_load_releases_locks_and_cache_pins_for_retry():
    handle, payload = await snapshot("bulk-cancel")
    state = _MysqlSessionState("mysql://unused/test")
    state._ensure_ready = AsyncMock()
    entered = asyncio.Event()
    async def blocked_fetch(_ids):
        entered.set()
        await asyncio.Event().wait()
    setattr(state, '_fetch_sessions', blocked_fetch)
    async def load():
        async with state._session_cache.operation():
            await state._ensure_sessions_loaded([handle.session_id])
    pending = asyncio.create_task(load())
    await asyncio.wait_for(entered.wait(), 1)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert not state._session_cache.users
    state._fetch_sessions = AsyncMock(return_value={handle.session_id: payload})
    await asyncio.wait_for(load(), 1)
    assert handle.session_id in state._sessions
    assert not state._session_cache.users


async def test_authorized_history_page_reads_only_the_page_without_installing_session():
    handle, payload = await snapshot("history")
    state = _MysqlSessionState("mysql://unused/test")
    cursor, connection = AsyncMock(), AsyncMock()
    connection.cursor = MagicMock()
    connection.cursor.return_value.__aenter__.return_value = cursor
    cursor.fetchone.side_effect = (
        (json.dumps(CONTEXT.actor.model_dump(mode="json")),), (3,),
    )
    cursor.fetchall.return_value = [(json.dumps(payload["run_events"][handle.run_id][-1]),)]

    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield connection

    state._pool = Pool()
    state._fetch_session = AsyncMock(side_effect=AssertionError("history installed entire aggregate"))
    page = await AuthorizedSessionAccess(cast('SessionStore', state)).read_session_event_page(
        handle.session_id, CONTEXT, after_sequence=2, limit=1,
    )
    assert page.total == 3 and page.after_sequence == 2
    assert len(page.events) == 1 and page.events[0].session_sequence == 3
    assert not state._sessions
    statements = cursor.execute.await_args_list
    assert any("LIMIT %s" in call.args[0] and call.args[1] == (handle.session_id, 2, 3, 1)
               for call in statements)


async def test_idle_session_cache_evicts_only_unpinned_stopped_sessions_and_reloads():
    a, payload = await snapshot("first")
    b, other = await snapshot("second")
    state = _MysqlSessionState("mysql://unused/test", max_cached_sessions=1)
    state._ensure_ready = AsyncMock()
    state._fetch_session = AsyncMock(side_effect=lambda sid, **options: {a.session_id: payload, b.session_id: other}[sid])
    # Terminal fixtures retain their canonical log while becoming cache-eligible.
    for value in (payload, other):
        value["runs"][0]["state"] = "completed"
    async with state._session_cache.operation():
        await state.get_session(a.session_id)
        await state.get_session(b.session_id)
        assert len(state._sessions) == 2, "both Sessions are pinned by this operation"
    assert len(state._sessions) == 1
    remaining = next(iter(state._sessions))
    evicted = a.session_id if remaining == b.session_id else b.session_id
    restored = await state.get_session(evicted)
    assert restored.last_sequence == 3
    assert len(state._sessions) == 1


async def test_real_mysql_history_pages_and_latest_journal_command(mysql_dsn):
    prefix = "review_" + uuid4().hex[:12]
    store = MysqlSessionStore(mysql_dsn, table_prefix=prefix)
    try:
        created = await store.create_run(command("first"), CONTEXT)
        running = await store.commit_run(run_id=created.handle.run_id,
            expected_revision=created.handle.run_revision, expected_states={RunState.QUEUED},
            new_state=RunState.RUNNING, drafts=(EventDraft(type="run.started", data=RunEventData(state="running")),),
            context=CONTEXT, idempotency_key="running")
        completed = await store.commit_run(run_id=created.handle.run_id,
            expected_revision=running.run.revision, expected_states={RunState.RUNNING},
            new_state=RunState.COMPLETED, drafts=(EventDraft(type="run.completed", data=RunEventData(state="completed")),),
            context=CONTEXT, idempotency_key="completed")
        second_command = command("second").model_copy(update={"session_id": created.handle.session_id})
        await store.create_run(second_command, CONTEXT)
        await store.close()
        store = MysqlSessionStore(mysql_dsn, table_prefix=prefix)
        access = AuthorizedSessionAccess(cast('SessionStore', store))
        page = await access.read_session_event_page(created.handle.session_id, CONTEXT, limit=2)
        assert len(page.events) == 2
        assert page.events[-1].session_sequence == page.total
        assert page.total > completed.session.last_sequence
        assert not store._coordinator._sessions
        latest = await access.latest_session_start_command(created.handle.session_id, CONTEXT)
        assert latest == second_command
        assert not store._coordinator._sessions
        stranger = CONTEXT.model_copy(update={"actor": CONTEXT.actor.model_copy(update={"principal_id": "stranger"})})
        with pytest.raises(SageV2Error, match="actor does not own"):
            await access.read_session_event_page(created.handle.session_id, stranger, limit=2)
    finally:
        await store.close()


async def test_active_session_is_not_evicted_to_meet_idle_cache_capacity():
    a, payload = await snapshot("active")
    b, other = await snapshot("stopped")
    other["runs"][0]["state"] = "completed"
    state = _MysqlSessionState("mysql://unused/test", max_cached_sessions=1)
    state._ensure_ready = AsyncMock()
    state._fetch_session = AsyncMock(side_effect=lambda sid, **options: {a.session_id: payload, b.session_id: other}[sid])
    await state.get_session(a.session_id)
    await state.get_session(b.session_id)
    assert a.session_id in state._sessions
    assert state._runs[a.run_id].state == RunState.QUEUED
    assert len(state._sessions) == 1


@pytest.mark.parametrize('operation', ['get', 'put', 'delete'])
async def test_derived_query_keeps_session_pinned_until_database_work_finishes(operation):
    a, payload = await snapshot('derived')
    b, other = await snapshot('other')
    for value in (payload, other):
        value['runs'][0]['state'] = 'completed'
    state = _MysqlSessionState('mysql://unused/test', max_cached_sessions=1)
    state._ensure_ready = AsyncMock()
    state._fetch_session = AsyncMock(side_effect=lambda sid, **options: {a.session_id: payload, b.session_id: other}[sid])
    cursor, connection = AsyncMock(), AsyncMock()
    cursor.fetchone.return_value = None
    connection.cursor = MagicMock()
    connection.cursor.return_value.__aenter__.return_value = cursor
    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield connection
    state._pool = Pool()
    original = state._ensure_session_loaded
    loaded, release = asyncio.Event(), asyncio.Event()
    async def pause_loaded(sid, **kwargs):
        await original(sid, **kwargs)
        if sid == a.session_id and cast('Task[Any]', asyncio.current_task()).get_name() == 'derived-query':
            loaded.set()
            await release.wait()
    setattr(state, '_ensure_session_loaded', pause_loaded)
    call = getattr(state, f'{operation}_derived_state')
    args = (a.session_id, 'todo', 'plan') + (({'step': 1},) if operation == 'put' else ())
    task = asyncio.create_task(call(*args), name='derived-query')
    try:
        await asyncio.wait_for(loaded.wait(), 1)
        await state.get_session(b.session_id)
        assert a.session_id in state._sessions, 'another request evicted a Session in use'
    finally:
        release.set()
        await task
    assert len(state._sessions) <= 1
    assert not state._session_cache.users


async def test_derived_only_reads_apply_the_session_cache_capacity():
    state = _MysqlSessionState('mysql://unused/test', max_cached_sessions=1)
    state._ensure_ready = AsyncMock()
    cursor, connection = AsyncMock(), AsyncMock()
    cursor.fetchone.return_value = None
    connection.cursor = MagicMock()
    connection.cursor.return_value.__aenter__.return_value = cursor
    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield connection
    state._pool = Pool()
    payloads = {}
    for key in ('first', 'second', 'third'):
        handle, value = await snapshot(key)
        value['runs'][0]['state'] = 'completed'
        payloads[handle.session_id] = value
    state._fetch_session = AsyncMock(side_effect=lambda sid, **options: payloads[sid])
    for sid in payloads:
        await state.get_derived_state(sid, 'todo', 'plan')
        assert len(state._sessions) <= 1


async def test_cancelled_subscription_setup_releases_its_retained_session():
    from sagents.v2.contracts.run_state import EventCursor
    handle, payload = await snapshot('subscribe')
    payload['runs'][0]['state'] = 'completed'
    state = _MysqlSessionState('mysql://unused/test', cache_idle_seconds=0)
    state._install_session_locked(payload)
    stream = state.subscribe_events(EventCursor(run_id=handle.run_id))
    async with state._lock:
        task = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    await stream.aclose()
    await state._session_cache.prune()
    assert not state._session_cache.users
    assert handle.session_id not in state._sessions


async def test_subscription_can_be_closed_by_a_different_task_without_retained_pins():
    from sagents.v2.contracts.run_state import EventCursor
    handle, payload = await snapshot('cross-task')
    payload['runs'][0]['state'] = 'completed'
    state = _MysqlSessionState('mysql://unused/test', cache_idle_seconds=0)
    state._install_session_locked(payload)
    stream = state.subscribe_events(EventCursor(run_id=handle.run_id))
    event = await asyncio.create_task(anext(stream))
    assert event.run_id == handle.run_id
    assert handle.session_id in state._sessions
    assert state._session_cache.users[handle.session_id] == 1
    await asyncio.create_task(stream.aclose())
    assert not state._session_cache.users
    assert handle.session_id not in state._sessions


async def test_cache_eviction_drops_only_session_memory_and_idle_synchronization():
    handle, payload = await snapshot('evict-projection')
    payload['runs'][0]['state'] = 'completed'
    state = _MysqlSessionState('mysql://unused/test', cache_idle_seconds=0)
    state._install_session_locked(payload)
    state._derived_state[(handle.session_id, 'todo', 'plan')] = {'large': 'x' * 100_000}
    state._derived_state[('unrelated', 'todo', 'plan')] = {'keep': True}
    state._session_locks[handle.session_id] = asyncio.Lock()
    state._subscribers[handle.run_id] = set()
    state.forget_session = AsyncMock(side_effect=AssertionError('eviction deleted durable projection'))
    await state._session_cache.prune()
    assert (handle.session_id, 'todo', 'plan') not in state._derived_state
    assert state._derived_state[('unrelated', 'todo', 'plan')] == {'keep': True}
    assert handle.session_id not in state._session_locks
    assert handle.run_id not in state._subscribers
    state.forget_session.assert_not_awaited()


async def test_forced_reload_eviction_preserves_in_use_lock_and_subscriber_identity():
    handle, payload = await snapshot('recover')
    state = _MysqlSessionState('mysql://unused/test')
    state._install_session_locked(payload)
    lock = state._session_locks[handle.session_id] = asyncio.Lock()
    subscriber = object()
    cast('dict[str, Any]', state._subscribers)[handle.run_id] = {subscriber}
    async with state._session_cache.operation():
        state._session_cache.pin(handle.session_id)
        async with lock:
            state._evict_session_locked(handle.session_id)
            assert state._session_locks[handle.session_id] is lock
            assert state._subscribers[handle.run_id] == {subscriber}
            state._install_session_locked(payload)
    assert state._session_locks[handle.session_id] is lock
    assert state._subscribers[handle.run_id] == {subscriber}


async def test_real_mysql_eviction_keeps_durable_projection_and_attachment(mysql_dsn):
    prefix = 'cache_' + uuid4().hex[:12]
    store = MysqlSessionStore(mysql_dsn, table_prefix=prefix, cache_idle_seconds=0)
    try:
        created = await store.create_run(command('projection-attachment'), CONTEXT)
        sid, rid = created.handle.session_id, created.handle.run_id
        running = await store.commit_run(run_id=rid, expected_revision=created.handle.run_revision,
            expected_states={RunState.QUEUED}, new_state=RunState.RUNNING,
            drafts=(EventDraft(type='run.started', data=RunEventData(state='running')),),
            context=CONTEXT, idempotency_key='running')
        await store.commit_run(run_id=rid, expected_revision=running.run.revision,
            expected_states={RunState.RUNNING}, new_state=RunState.COMPLETED,
            drafts=(EventDraft(type='run.completed', data=RunEventData(state='completed')),),
            context=CONTEXT, idempotency_key='completed')
        assert not store._sessions
        value = {'plan': 'durable projection'}
        await store.put_derived_state(sid, 'todo', 'plan', value)
        assert not store._sessions and not store._derived_state
        assert await store.get_derived_state(sid, 'todo', 'plan') == value
        assert await store.get_run_context(rid) == CONTEXT
        async def content():
            yield b'durable attachment'
        await store.put_attachment(sid, artifact_id='proof', media_type='text/plain', content=content(), context=CONTEXT)
        reference, stream = await store.get_attachment(sid, 'proof', context=CONTEXT)
        assert not store._sessions
        async def consume():
            return b''.join([chunk async for chunk in stream])
        assert await asyncio.create_task(consume()) == b'durable attachment'
        assert reference.size_bytes == len(b'durable attachment')
        assert not store._attachment_payloads
    finally:
        await store.close()


@pytest.mark.parametrize("replaced", [False, True])
async def test_long_checkpoint_journal_backfill_is_revision_fenced(monkeypatch, replaced):
    from sagents.v2.runtime.session.plugins.mysql.archive import MysqlSessionArchive

    source = SessionStoreCoordinator()
    handle = (await source.create_run(command("old-journal"), CONTEXT)).handle
    sid = handle.session_id
    await source.commit_run(
        run_id=handle.run_id, expected_revision=handle.run_revision,
        expected_states={RunState.QUEUED}, new_state=RunState.CANCELLED,
        drafts=(), context=CONTEXT, idempotency_key="cancel",
    )
    payload = await source.export_session_state(sid)
    head, = payload["sessions"]
    head["revision"] = 3032
    head["revision_sequences"]["3032"] = head["last_sequence"]
    payload["_mutation_count"] = 3030
    archive = MysqlSessionArchive("mysql://unused/test")
    monkeypatch.setattr(archive, "_fetch_session", AsyncMock(return_value=payload))
    cursor, connection = AsyncMock(), AsyncMock()
    cursor.fetchone.return_value = (3032, head["last_sequence"], 3032 if replaced else 2)
    connection.cursor = MagicMock()
    connection.cursor.return_value.__aenter__.return_value = cursor

    @asynccontextmanager
    async def writer():
        yield connection

    monkeypatch.setattr(archive, "_writer_connection", writer)
    assert await archive._fetch_execution_session_for_install(sid) is payload
    statements = [call.args[0].strip() for call in cursor.execute.await_args_list]
    writes = [sql for sql in statements if not sql.startswith("SELECT")]
    assert bool(writes) is not replaced
    assert all("derived_state" in sql for sql in writes)
    connection.commit.assert_awaited_once()


@pytest.mark.parametrize("archived_runs", [8, 130])
async def test_serial_execution_projection_keeps_only_live_work_and_preserves_archive(archived_runs, monkeypatch):
    from sagents.v2.runtime.session.plugins._shared.archive_history_index import execution_snapshot
    from sagents.v2.runtime.session.plugins.mysql.redis import _RedisMysqlSessionState

    source = SessionStoreCoordinator()
    sid = None
    for number in range(archived_runs):
        request = command(f"archived-{number}").model_copy(update={"session_id": sid})
        handle = (await source.create_run(request, CONTEXT)).handle
        sid = handle.session_id
        await source.commit_run(
            run_id=handle.run_id, expected_revision=handle.run_revision,
            expected_states={RunState.QUEUED}, new_state=RunState.CANCELLED,
            drafts=(EventDraft(type="run.cancelled", data=RunEventData(state="cancelled")),),
            context=CONTEXT, idempotency_key="cancel",
        )
    active = (await source.create_run(command("live").model_copy(update={"session_id": sid}), CONTEXT)).handle
    complete = await source.export_session_state(sid)
    state = _RedisMysqlSessionState("mysql://unused/test", redis_url="redis://unused/0")
    compact = state._compact_state(complete)
    original = json.dumps(compact)
    archive = state._archive
    cursor = AsyncMock()
    indexed_runs = AsyncMock()
    monkeypatch.setattr(archive, "_insert_batches", indexed_runs)
    if archived_runs == 8:
        monkeypatch.delenv("SAGE_V2_REDIS_ARCHIVE_BASE_REFERENCES", raising=False)
        await archive._write_execution_snapshot(cursor, sid, compact)
        indexed_runs.assert_not_awaited()
    monkeypatch.setenv("SAGE_V2_REDIS_ARCHIVE_BASE_REFERENCES", "1")
    await archive._write_execution_snapshot(cursor, sid, compact)
    indexed_runs.assert_awaited_once()
    projection = json.loads(cursor.execute.await_args.args[1][-1])
    assert json.dumps(compact) == original
    assert projection is not None
    assert [row["run_id"] for row in projection["runs"]] == [active.run_id]
    assert [row["run_id"] for row in projection["start_idempotency"]] == [active.run_id]
    assert projection["command_results"] == []
    head, = projection["sessions"]
    assert len(head["revision_sequences"]) == 2
    projection["_archived_serial_prefix"] = head["revision"]
    projection["run_events"] = {active.run_id: complete["run_events"][active.run_id]}
    state._install_session_locked(projection)
    assert set(state._runs) == {active.run_id}
    assert state._sessions[sid].last_sequence == head["last_sequence"]
    assert state._run_snapshot(state._runs[active.run_id]) == await source.get_run(active.run_id)
    compact["runs"][0]["concurrency_mode"] = "snapshot_isolated"
    assert execution_snapshot(compact, long_journal=True) is None
