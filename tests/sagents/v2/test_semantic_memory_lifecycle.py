import pytest
from sagents.v2.memory.engine import MemoryConflict
from sagents.v2.memory.plugins.semantic.engine import SemanticMemoryEngine
from tests.sagents.v2.test_managed_memory_sqlite import SCOPE, SOURCE
from tests.sagents.v2.test_managed_memory_sqlite import store as store


async def test_explicit_operations_replay_and_profile_invalidation(store):
    engine = SemanticMemoryEngine(store)
    first = await engine.remember(SCOPE, "使用中文", kind="preference", idempotency_key="one", source=SOURCE)
    assert first == await engine.remember(SCOPE, "使用中文", kind="preference", idempotency_key="one", source=SOURCE)
    memory_id = first.memory_ids[0]
    profile = await engine.profile(SCOPE)
    assert "使用中文" in profile["content"]
    second = await engine.revise(SCOPE, memory_id, 1, "使用英文", idempotency_key="two", source=SOURCE)
    assert second == await engine.revise(SCOPE, memory_id, 1, "使用英文", idempotency_key="two", source=SOURCE)
    with pytest.raises(MemoryConflict):
        await engine.revise(SCOPE, memory_id, 1, "覆盖", idempotency_key="three", source=SOURCE)
    forgotten = await engine.forget(SCOPE, memory_id, 2, idempotency_key="forget", source=SOURCE)
    assert forgotten == await engine.forget(SCOPE, memory_id, 2, idempotency_key="forget", source=SOURCE)
    assert (await engine.profile(SCOPE))["content"] == ""


async def test_snapshot_and_disabled_learning(store):
    engine = SemanticMemoryEngine(store)
    result = await engine.remember(SCOPE, "待审核", idempotency_key="one", source=SOURCE, pending=True)
    assert result.status == "pending_publication"
    assert await engine.get(SCOPE, result.memory_ids[0]) is None
    await engine.on_committed(SCOPE, SOURCE)
    await engine.on_committed(SCOPE, SOURCE)
    assert (await engine.get(SCOPE, result.memory_ids[0])).content == "待审核"
    assert engine.worker is None
