"""Default long-term memory retrieval and index upgrade."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from sagents.v2.contracts.common import utc_now
from sagents.v2.memory.contracts import MemoryQuery, MemoryRecord, MemoryScope
from sagents.v2.memory.plugins import filesystem_bm25
from sagents.v2.memory.plugins.filesystem_bm25 import FilesystemBm25MemoryProvider

SCOPE = MemoryScope(principal_id="user")
EXAMPLES = [
    "今天开会的会议室是301。", "工单编号ABC123已处理", "工单编号ABC987正在排查",
    "中台版本v2.3.1发布说明", "中台版本v2.3.10发布说明", "已处理TKT-4399，中文周报",
    "用户希望工作周报使用中文撰写",
]


async def check_matches(store):
    async def matches(text):
        hits = await store.recall(MemoryQuery(scope=SCOPE, text=text))
        return {EXAMPLES.index(hit.record.content) for hit in hits}

    for query, expected in [
        ("今天天气", set()), ("工单编号ABC123", {1}), ("abc123", {1}), ("ABC987", {2}),
        ("工单编号ABC777", set()), ("301", {0}), ("会议室", {0}), ("中台版本v2.3.1", {3}),
        ("TKT-4399", {5}), ("中文 周报", {5, 6}), ("周报", {5, 6}), ("... ", set()),
    ]:
        assert await matches(query) == expected, query


def conversation(index, text):
    now = utc_now()
    return MemoryRecord(memory_id=str(index), scope=SCOPE, content=text, kind="conversation.user",
                        metadata={"channel": "web"}, created_at=now, updated_at=now)


@pytest.mark.asyncio
async def test_default_bm25_uses_shared_search_rules(tmp_path):
    provider = FilesystemBm25MemoryProvider(tmp_path)
    for index, text in enumerate(EXAMPLES):
        await provider.remember(conversation(index, text))
    await check_matches(provider)
    assert not await provider.recall(MemoryQuery(scope=SCOPE, text="ABC123 ABC987"))
    assert not await provider.recall(MemoryQuery(scope=SCOPE, text="ABC123", kinds=("fact",)))
    assert not await provider.recall(MemoryQuery(scope=SCOPE, text="ABC123", metadata={"channel": "im"}))
    hits = await provider.recall(MemoryQuery(scope=SCOPE, text="ＡＢＣ１２３", metadata={"channel": "web"}))
    assert [hit.record.content for hit in hits] == [EXAMPLES[1]]


@pytest.mark.asyncio
async def test_default_index_upgrade_is_atomic_and_only_runs_once(tmp_path, monkeypatch):
    original = FilesystemBm25MemoryProvider(tmp_path)
    record = conversation(1, EXAMPLES[1])
    await original.remember(record)
    old_text = "工 单 编 号 abc 已 处 理"
    with closing(sqlite3.connect(original.database_path)) as db, db:
        db.execute("UPDATE memory_records SET search_text=?", (old_text,))
        db.execute("UPDATE memory_fts SET search_text=?", (old_text,))
        db.execute("UPDATE memory_meta SET value='1' WHERE key='schema_version'")

    with monkeypatch.context() as patch:
        def interrupt(_):
            raise RuntimeError("interrupted rebuild")
        patch.setattr(filesystem_bm25, "search_text", interrupt)
        with pytest.raises(RuntimeError, match="interrupted rebuild"):
            FilesystemBm25MemoryProvider(tmp_path)
    with closing(sqlite3.connect(original.database_path)) as db:
        assert db.execute("SELECT value FROM memory_meta WHERE key='schema_version'").fetchone() == ("1",)
        assert db.execute("SELECT search_text FROM memory_fts").fetchall() == [(old_text,)]

    calls = []
    search_text = filesystem_bm25.search_text

    def count(saved):
        calls.append(saved.memory_id)
        return search_text(saved)

    monkeypatch.setattr(filesystem_bm25, "search_text", count)
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(FilesystemBm25MemoryProvider, [tmp_path, tmp_path]))
    reopened = FilesystemBm25MemoryProvider(tmp_path)
    assert calls == ["1"]
    assert await reopened.get("1", scope=SCOPE) == record
    hits = await reopened.recall(MemoryQuery(scope=SCOPE, text="ABC123"))
    assert [hit.record for hit in hits] == [record]
    with closing(sqlite3.connect(original.database_path)) as db:
        assert db.execute("SELECT search_text FROM memory_records").fetchall() == db.execute(
            "SELECT search_text FROM memory_fts").fetchall()


@pytest.mark.asyncio
async def test_natural_questions_and_exact_identifiers(tmp_path):
    provider = FilesystemBm25MemoryProvider(tmp_path)
    for i in range(100):
        await provider.remember(conversation(i, f"工单BK-{1300+i}退款审核进度"))

    async def ids(query):
        hits = await provider.recall(MemoryQuery(scope=SCOPE, text=query, limit=5))
        return [hit.record.memory_id for hit in hits]

    assert await ids("工单ＢＫ－１３０１退款") == ["1"]
    assert await ids("BK-130") == []
    assert await ids("工单BK-1401退款") == []
    assert await ids("查一下退款审核的最新进度")
    assert await ids("退")
