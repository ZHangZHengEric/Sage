import sqlite3
from datetime import timedelta

import pytest

from sagents.v2.contracts.common import utc_now
from sagents.v2.memory.contracts import MemoryQuery, MemoryScope
from sagents.v2.memory.engine import ManagedMemoryRecord, MemoryConflict, MemoryMutation, MemorySource
from sagents.v2.memory.plugins.managed_sqlite import ManagedSQLiteMemoryProvider, prepare_managed_schema


def test_managed_database_shares_official_memory_root_with_a_separate_filename(tmp_path):
    from sagents.v2.memory.plugins.filesystem_bm25 import FilesystemBm25MemoryProvider
    official = FilesystemBm25MemoryProvider(tmp_path)
    original = official.database_path.read_bytes()
    managed = ManagedSQLiteMemoryProvider(tmp_path)
    assert managed.root == official.root
    assert managed.path == official.database_path.with_name("semantic-memory.sqlite3")
    assert managed.path != official.database_path
    assert official.database_path.read_bytes() == original
    with pytest.raises(FileExistsError):
        prepare_managed_schema(tmp_path)


def test_selected_provider_creates_missing_root_and_complete_database(tmp_path):
    import stat
    root = tmp_path / "runtime" / "memory"
    selected = ManagedSQLiteMemoryProvider(root)
    assert selected.path.is_file()
    assert stat.S_IMODE(selected.path.stat().st_mode) == 0o600
    with sqlite3.connect(selected.path) as db:
        assert db.execute("SELECT version FROM managed_schema").fetchall() == [(1,)]


def test_concurrent_first_open_publishes_only_a_complete_database(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from sagents.v2.memory.plugins import managed_sqlite
    barrier = threading.Barrier(2)
    original_link = managed_sqlite.os.link
    def publish(*args, **kwargs):
        barrier.wait(timeout=5)
        return original_link(*args, **kwargs)
    monkeypatch.setattr(managed_sqlite.os,"link",publish)
    with ThreadPoolExecutor(max_workers=2) as workers:
        stores = list(workers.map(ManagedSQLiteMemoryProvider, [tmp_path, tmp_path]))
    assert stores[0].path == stores[1].path
    assert {path.name for path in tmp_path.iterdir()} == {"semantic-memory.sqlite3"}


def test_schema_creation_failure_leaves_no_incomplete_database(tmp_path, monkeypatch):
    from sagents.v2.memory.plugins import managed_sqlite
    connect = sqlite3.connect
    class BrokenSchema(sqlite3.Connection):
        def executescript(self, script):
            raise sqlite3.OperationalError("injected schema failure")
    monkeypatch.setattr(managed_sqlite.sqlite3, "connect", lambda path: connect(path, factory=BrokenSchema))
    with pytest.raises(sqlite3.OperationalError, match="injected schema failure"):
        ManagedSQLiteMemoryProvider(tmp_path)
    assert not list(tmp_path.iterdir())


SCOPE = MemoryScope(tenant_id="tenant", principal_id="user", agent_id="agent", workspace_id="work")
SOURCE = MemorySource(session_id="session", run_id="run", publication_id="published",session_token="test-session-v1")


@pytest.fixture
def store(tmp_path):
    return ManagedSQLiteMemoryProvider(tmp_path)


def mutation(content="用户偏好中文回答", **values):
    now = utc_now()
    return MemoryMutation(operation="remember", memory_id="fact", record=ManagedMemoryRecord(
        memory_id="fact", scope=SCOPE, content=content, kind="preference", sources=(SOURCE,),
        created_at=now, updated_at=now, **values))


async def test_atomic_cas_isolation_idempotency_and_forget(store):
    receipt = await store.apply_mutations(SCOPE, (mutation(),), expected_scope_revision=0, idempotency_key="one")
    assert receipt.scope_revision == 1
    assert await store.apply_mutations(SCOPE, (mutation(),), expected_scope_revision=0, idempotency_key="one") == receipt
    with pytest.raises(MemoryConflict):
        await store.apply_mutations(SCOPE, (mutation("other"),), expected_scope_revision=1, idempotency_key="one")
    assert await store.get("fact", scope=SCOPE.model_copy(update={"principal_id": "other"})) is None
    assert (await store.recall(MemoryQuery(scope=SCOPE, text="中文")))[0].record.memory_id == "fact"
    with pytest.raises(MemoryConflict):
        await store.apply_mutations(SCOPE, (mutation("overwrite"),), expected_scope_revision=0, idempotency_key="two")
    await store.apply_mutations(SCOPE, (MemoryMutation(operation="forget", memory_id="fact", expected_revision=1),),
                                expected_scope_revision=1, idempotency_key="forget")
    assert await store.get("fact", scope=SCOPE) is None
    assert not await store.recall(MemoryQuery(scope=SCOPE, text="中文"))
    assert not await store.profile_records(SCOPE, limit=10)


async def test_expiry_batch_rollback_and_missing_schema(store, tmp_path):
    bad = MemoryMutation(operation="forget", memory_id="missing", expected_revision=1)
    with pytest.raises(MemoryConflict):
        await store.apply_mutations(SCOPE, (mutation(), bad), expected_scope_revision=0, idempotency_key="batch")
    assert await store.scope_version(SCOPE) == (0, 0)
    await store.apply_mutations(SCOPE, (mutation(expires_at=utc_now() - timedelta(seconds=1)),),
                                expected_scope_revision=0, idempotency_key="expired")
    assert await store.get("fact", scope=SCOPE) is None
    root = tmp_path / "invalid"
    root.mkdir()
    path = root / "semantic-memory.sqlite3"
    with sqlite3.connect(path) as database:
        database.execute("CREATE TABLE unrelated(value TEXT)")
    original = path.read_bytes()
    with pytest.raises(RuntimeError, match="schema"):
        ManagedSQLiteMemoryProvider(root)
    assert path.read_bytes() == original


async def test_claim_fencing_and_forget_generation(store):
    await store.enqueue(SCOPE, SOURCE)
    first = await store.claim(SCOPE, "first", lease_seconds=60)
    assert first is not None
    assert await store.claim(SCOPE, "second", lease_seconds=60) is None
    await store.apply_mutations(SCOPE, (mutation(),), expected_scope_revision=0, idempotency_key="one")
    await store.apply_mutations(SCOPE, (MemoryMutation(operation="forget", memory_id="fact", expected_revision=1),),
                                expected_scope_revision=1, idempotency_key="forget")
    with pytest.raises(MemoryConflict):
        await store.apply_mutations(SCOPE, (mutation(),), expected_scope_revision=2, idempotency_key="learn", claim=first)
    assert await store.get("fact", scope=SCOPE) is None
    # Reclaim an expired task using a second real database connection.
    other = ManagedSQLiteMemoryProvider(store.root)
    next_source = SOURCE.model_copy(update={"run_id": "next"})
    await store.enqueue(SCOPE, next_source)
    old = await store.claim(SCOPE, "old", lease_seconds=60)
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE managed_tasks SET lease_until=0 WHERE source_key=?", (next_source.key,))
    new = await other.claim(SCOPE, "new", lease_seconds=60)
    assert new.token > old.token
    with pytest.raises(MemoryConflict):
        await store.renew(old, lease_seconds=60)
    await other.apply_mutations(SCOPE, (), expected_scope_revision=2, idempotency_key="empty", claim=new)
    assert await store.claim(SCOPE, "third", lease_seconds=60) is None


async def test_snapshot_staging_is_private_and_replay_safe(store):
    await store.stage(SCOPE, SOURCE, mutation(), idempotency_key="tool")
    assert await store.get("fact", scope=SCOPE) is None
    await store.publish_staged(SCOPE, SOURCE)
    await store.publish_staged(SCOPE, SOURCE)
    assert (await store.get("fact", scope=SCOPE)).content == "用户偏好中文回答"
