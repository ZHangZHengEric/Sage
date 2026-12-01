"""Only conditional deletion forces a reload after ambiguous SQL acknowledgement."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sagents.v2.contracts.errors import NotFoundError
from sagents.v2.contracts.run_state import RunState
from sagents.v2.runtime.session.plugins.mysql import MysqlSessionStore
from sagents.v2.runtime.session.plugins.postgres import PostgresSessionStore
from sagents.v2.runtime.session.state import SessionStoreCoordinator
from tests.sagents.v2.test_sql_session_store_contract import command, CONTEXT


@pytest.mark.parametrize("backend", [MysqlSessionStore, PostgresSessionStore])
@pytest.mark.parametrize("conditional", [False, True])
async def test_sql_delete_reload_is_limited_to_conditional_deletion(backend, conditional):
    source = SessionStoreCoordinator()
    handle = (await source.create_run(command(), CONTEXT)).handle
    await source.commit_run(run_id=handle.run_id, expected_revision=handle.run_revision,
        expected_states={RunState.QUEUED}, new_state=RunState.CANCELLED,
        drafts=(), context=CONTEXT, idempotency_key="cancel")
    dsn = "mysql://unused/test" if backend is MysqlSessionStore else "postgresql://unused/test"
    store = backend(dsn)
    state = store._coordinator
    state._install_session_locked(source._dump_state_locked())
    state._ensure_ready = AsyncMock()
    state._ensure_descendants_loaded = AsyncMock()
    cursor = SimpleNamespace(execute=AsyncMock(), fetchall=AsyncMock(return_value=[]))

    @asynccontextmanager
    async def open_cursor():
        yield cursor

    connection = SimpleNamespace(cursor=open_cursor, commit=AsyncMock(side_effect=OSError("ack lost")),
                                 rollback=AsyncMock())

    @asynccontextmanager
    async def writer():
        yield connection

    state._writer_connection = writer
    try:
        session = await store.get_session(handle.session_id)
        options = {"context": CONTEXT, "expected_sessions": (session,)} if conditional else {}
        with pytest.raises(OSError, match="ack lost"):
            await store.delete_session(handle.session_id, **options)
        assert state._stale_session_ids == ({handle.session_id} if conditional else set())
        connection.rollback.assert_awaited_once()
        if conditional:
            state._fetch_complete_session = AsyncMock(return_value=None)
            with pytest.raises(NotFoundError):
                await store.get_session(handle.session_id)
            state._fetch_complete_session.assert_awaited_once()
    finally:
        await store.close()
