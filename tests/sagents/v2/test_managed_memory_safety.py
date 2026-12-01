"""Regression cases for durable memory boundaries, using isolated real SQLite."""

import asyncio
import sqlite3
import time
from datetime import timedelta, timezone

import pytest

from sagents.v2.contracts.common import utc_now
from sagents.v2.memory.contracts import MemoryQuery, MemoryScope
from sagents.v2.memory.engine import (
    LearningClaim,
    ManagedMemoryRecord,
    MemoryConflict,
    MemoryMutation,
    MemorySource,
)
from sagents.v2.memory.plugins.managed_sqlite import (
    ManagedSQLiteMemoryProvider,
)


SCOPE = MemoryScope(tenant_id="tenant", principal_id="user", agent_id="agent", workspace_id="work")
SOURCE = MemorySource(session_id="session", run_id="run", publication_id="published",session_token="test-session-v1")


@pytest.fixture
def store(tmp_path):
    return ManagedSQLiteMemoryProvider(tmp_path)


def remember(source=SOURCE, *, memory_id="fact", expires_at=None):
    now = utc_now()
    return MemoryMutation(
        operation="remember",
        memory_id=memory_id,
        record=ManagedMemoryRecord(
            memory_id=memory_id,
            scope=SCOPE,
            content="用户偏好中文回答",
            kind="preference",
            sources=(source,),
            created_at=now,
            updated_at=now,
            expires_at=expires_at,
        ),
    )


async def forget_fact(store):
    await store.apply_mutations(
        SCOPE,
        (MemoryMutation(operation="forget", memory_id="fact", expected_revision=1),),
        expected_scope_revision=1,
        idempotency_key="forget",
    )


async def test_forgotten_publication_stays_suppressed_after_algorithm_upgrade(store):
    await store.apply_mutations(SCOPE, (remember(),), expected_scope_revision=0, idempotency_key="remember")
    await forget_fact(store)
    upgraded = SOURCE.model_copy(update={"algorithm_version": "semantic-v2"})
    await store.enqueue(SCOPE, upgraded)
    assert await store.claim(SCOPE, "worker", lease_seconds=60) is None
    assert await store.get("fact", scope=SCOPE) is None
    assert not await store.recall(MemoryQuery(scope=SCOPE, text="中文"))
    assert not await store.profile_records(SCOPE, limit=10)


async def test_forget_invalidates_old_worker_without_losing_unrelated_source(store):
    await store.apply_mutations(SCOPE, (remember(),), expected_scope_revision=0, idempotency_key="remember")
    unrelated = SOURCE.model_copy(update={"run_id": "unrelated"})
    await store.enqueue(SCOPE, unrelated)
    stale = await store.claim(SCOPE, "old-worker", lease_seconds=60)
    assert stale is not None
    await forget_fact(store)
    await store.enqueue(SCOPE, unrelated)
    second_connection = ManagedSQLiteMemoryProvider(store.root)
    current = await second_connection.claim(SCOPE, "new-worker", lease_seconds=60)
    assert current is not None
    assert current.source == unrelated
    assert current.token > stale.token
    assert current.generation > stale.generation
    with pytest.raises(MemoryConflict):
        await store.apply_mutations(
            SCOPE, (remember(unrelated, memory_id="other"),),
            expected_scope_revision=2, idempotency_key="stale-write", claim=stale,
        )
    await second_connection.apply_mutations(
        SCOPE, (remember(unrelated, memory_id="other"),),
        expected_scope_revision=2, idempotency_key="current-write", claim=current,
    )
    assert await store.get("fact", scope=SCOPE) is None
    assert (await store.get("other", scope=SCOPE)).sources == (unrelated,)


async def test_claim_must_remain_valid_when_delayed_transaction_actually_starts(store, monkeypatch):
    await store.enqueue(SCOPE, SOURCE)
    claim = await store.claim(SCOPE, "worker", lease_seconds=0.1)
    assert claim is not None
    ready, release = asyncio.Event(), asyncio.Event()
    original_transaction = store.database.transaction

    async def delayed_transaction(*statements):
        # Pause only the final commit batch, after the store has built its guards.
        if any(sql.startswith("INSERT INTO managed_receipts") for sql, _, _ in statements):
            ready.set()
            await release.wait()
        return await original_transaction(*statements)

    monkeypatch.setattr(store.database, "transaction", delayed_transaction)
    commit = asyncio.create_task(store.apply_mutations(
        SCOPE, (remember(),), expected_scope_revision=0, idempotency_key="delayed-write", claim=claim,
    ))
    await asyncio.wait_for(ready.wait(), timeout=2)
    # Wait for this actual lease deadline, rather than an arbitrary sync sleep.
    await asyncio.sleep(max(0, claim.lease_until - time.time()) + 0.02)
    release.set()
    with pytest.raises(MemoryConflict):
        await commit
    assert await store.scope_version(SCOPE) == (0, 0)
    assert await store.get("fact", scope=SCOPE) is None


async def test_nonexistent_task_cannot_supply_a_successful_learning_claim(store):
    await store.enqueue(SCOPE, SOURCE)
    missing = SOURCE.model_copy(update={"run_id": "missing-run"})
    forged = LearningClaim(
        scope=SCOPE, source=missing, owner="worker", token=1, attempts=1,
        lease_until=time.time() + 60, generation=0,
    )
    with pytest.raises(MemoryConflict):
        await store.apply_mutations(
            SCOPE, (remember(missing),), expected_scope_revision=0,
            idempotency_key="missing-task-write", claim=forged,
        )
    assert await store.scope_version(SCOPE) == (0, 0)
    assert await store.get("fact", scope=SCOPE) is None


async def test_two_connections_race_for_only_one_task_and_stale_owner_cannot_commit(store):
    await store.enqueue(SCOPE, SOURCE)
    other = ManagedSQLiteMemoryProvider(store.root)
    claims = await asyncio.gather(
        store.claim(SCOPE, "first", lease_seconds=60),
        other.claim(SCOPE, "second", lease_seconds=60),
    )
    assert sum(claim is not None for claim in claims) == 1
    stale = next(claim for claim in claims if claim is not None)
    with sqlite3.connect(store.path) as database:
        database.execute("UPDATE managed_tasks SET lease_until=0 WHERE source_key=?", (SOURCE.key,))
    current = await other.claim(SCOPE, "replacement", lease_seconds=60)
    assert current is not None and current.token > stale.token
    with pytest.raises(MemoryConflict):
        await store.apply_mutations(
            SCOPE, (remember(),), expected_scope_revision=0,
            idempotency_key="stale-write", claim=stale,
        )
    await other.apply_mutations(
        SCOPE, (remember(),), expected_scope_revision=0,
        idempotency_key="current-write", claim=current,
    )
    assert (await store.get("fact", scope=SCOPE)).revision == 1


@pytest.mark.parametrize("offset_hours", [-8, 8])
async def test_expired_record_is_hidden_in_every_read_for_non_utc_offsets(store, offset_hours):
    expired = (utc_now() - timedelta(hours=1)).astimezone(timezone(timedelta(hours=offset_hours)))
    await store.apply_mutations(
        SCOPE, (remember(expires_at=expired),),
        expected_scope_revision=0, idempotency_key="expired",
    )
    assert await store.get("fact", scope=SCOPE) is None
    assert not await store.recall(MemoryQuery(scope=SCOPE, text="中文"))
    assert not await store.profile_records(SCOPE, limit=10)


@pytest.mark.parametrize("offset_hours", [-8, 8])
async def test_future_record_is_visible_in_every_read_for_non_utc_offsets(store, offset_hours):
    future = (utc_now() + timedelta(hours=1)).astimezone(timezone(timedelta(hours=offset_hours)))
    await store.apply_mutations(
        SCOPE, (remember(expires_at=future),),
        expected_scope_revision=0, idempotency_key="future",
    )
    assert await store.get("fact", scope=SCOPE) is not None
    assert await store.recall(MemoryQuery(scope=SCOPE, text="中文"))
    assert await store.profile_records(SCOPE, limit=10)


@pytest.mark.parametrize("trigger", ["managed_records_insert", "managed_records_update", "managed_records_delete"])
def test_startup_rejects_schema_with_missing_fts_trigger(store, trigger):
    with sqlite3.connect(store.path) as database:
        database.execute(f"DROP TRIGGER {trigger}")
    with pytest.raises(RuntimeError, match="schema|pre-provision"):
        ManagedSQLiteMemoryProvider(store.root)


def test_memory_expiry_requires_an_explicit_timezone():
    with pytest.raises(ValueError, match="timezone"):
        remember(expires_at=utc_now().replace(tzinfo=None))
