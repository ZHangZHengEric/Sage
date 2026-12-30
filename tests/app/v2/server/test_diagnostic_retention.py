"""Retention progress and independent SQL writers at the batch boundary."""

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from app.v2.server.database import Database
from app.v2.server.observability.diagnostics import DatabaseDiagnostics
from app.v2.server.observability.evidence_storage import EvidenceExportTooLarge, EvidenceReadBudget, EvidenceStorage
from app.v2.server.observability.orm import expiry, models
from tests.app.v2.server.test_default_sql_storage import database as database


def test_export_rejects_compressible_parts_before_decoding_over_budget(tmp_path):
    storage = EvidenceStorage(tmp_path)
    key = ("session", "run", "request")
    part = {"text": "x" * 4096}
    record = storage.pack(key, {"request": part, "response": part})
    digest = record["_parts"]["request"]
    assert storage.path(key, digest).stat().st_size < 128
    budget = EvidenceReadBudget(6200)
    with pytest.raises(EvidenceExportTooLarge):
        storage.unpack(key, record, budget=budget)
    assert 0 < budget.remaining < 4096


@pytest.fixture
async def retention_case(database, tmp_path):
    session, run = uuid4().hex, uuid4().hex
    now = datetime.now(timezone.utc).timestamp()
    sink = DatabaseDiagnostics(database, tmp_path / "evidence")
    sink._maintenance.cancel()
    await asyncio.gather(sink._maintenance, return_exceptions=True)
    sink.max_storage_bytes = 0

    async def seed(active=100, terminal=("completed", "failed"), *, tied=False):
        rows, deadlines = [], []
        statuses = [(f"active-{i:03}", "started") for i in range(active)]
        statuses += [(f"terminal-{i:03}", status) for i, status in enumerate(terminal)]
        for request_id, status in statuses:
            record = {
                "session_id": session, "run_id": run, "request_id": request_id,
                "status": status, "started_at": datetime.fromtimestamp(now - 60, timezone.utc).isoformat(),
                "request": {"message": request_id * 100},
            }
            compact = await asyncio.to_thread(sink.storage.pack, (session, run, request_id), record)
            rows.append({"session_id": session, "run_id": run, "request_id": request_id,
                         "payload": json.dumps(compact)})
            deadlines.append({"session_id": session, "run_id": run, "request_id": request_id,
                              "expires_at": now + (86400 if status == "started" or tied else 172800),
                              "summary_expires_at": now + 30 * 86400})
        async with database.transaction() as db:
            if rows:
                await db.execute(models.insert(), rows)
                await db.execute(expiry.insert(), deadlines)

    async def records():
        return {r["request_id"]: r for r in (await sink.export_evidence(session, {run}))["models"]}

    try:
        yield SimpleNamespace(sink=sink, seed=seed, records=records, now=now, session=session, run=run)
    finally:
        await sink.close()
        async with database.transaction() as db:
            await db.execute(delete(models).where(models.c.session_id == session))
            await db.execute(delete(expiry).where(expiry.c.session_id == session))


def assert_active_preserved(records, count):
    active = [r for name, r in records.items() if name.startswith("active-")]
    assert len(active) == count
    assert all(r["status"] == "started" and r.get("request") and not r.get("evidence_expired") for r in active)


@pytest.mark.parametrize("active_count", [0, 99, 100, 101, 250])
async def test_active_records_do_not_block_later_terminal_eviction(retention_case, active_count):
    case = retention_case
    await case.seed(active=active_count)
    assert await case.sink.prune(now=case.now) == 2
    assert await case.sink.prune(now=case.now) == 0
    records = await case.records()
    assert_active_preserved(records, active_count)
    for name in ("terminal-000", "terminal-001"):
        assert records[name]["evidence_expired_reason"] == "storage_budget"


@pytest.mark.parametrize("terminal_count", [100, 101, 205])
async def test_terminal_eviction_makes_progress_across_batches(retention_case, terminal_count):
    case = retention_case
    await case.seed(terminal=["completed", "failed"] * (terminal_count // 2) + ["completed"] * (terminal_count % 2), tied=True)
    remaining = terminal_count
    while remaining:
        expected = min(100, remaining)
        assert await case.sink.prune(now=case.now) == expected
        remaining -= expected
    assert await case.sink.prune(now=case.now) == 0
    records = await case.records()
    assert_active_preserved(records, 100)
    assert sum(bool(r.get("evidence_expired")) for r in records.values()) == terminal_count


@pytest.mark.parametrize("active_count", [0, 100])
async def test_only_active_records_can_remain_over_budget_without_expiring(retention_case, active_count):
    case = retention_case
    await case.seed(active=active_count, terminal=())
    assert await case.sink.prune(now=case.now) == 0
    assert await case.sink.prune(now=case.now) == 0
    assert_active_preserved(await case.records(), active_count)


async def test_active_prefix_does_not_cause_eviction_within_budget(retention_case):
    case = retention_case
    await case.seed()
    case.sink.max_storage_bytes = 1 << 30
    assert await case.sink.prune(now=case.now) == 0
    records = await case.records()
    assert_active_preserved(records, 100)
    assert all(r.get("request") and not r.get("evidence_expired") for r in records.values())


async def test_due_active_records_expire_at_exact_deadline_without_budget_pressure(database, retention_case):
    case = retention_case
    await case.seed(terminal=())
    case.sink.max_storage_bytes = 1 << 30
    async with database.transaction() as db:
        await db.execute(expiry.update().where(expiry.c.session_id == case.session,
                                               expiry.c.request_id == "active-000").values(expires_at=case.now))
    assert await case.sink.prune(now=case.now) == 1
    records = await case.records()
    assert records.pop("active-000")["evidence_expired_reason"] == "retention"
    assert_active_preserved(records, 99)


async def test_independent_maintainers_skip_active_prefix_and_share_budget(database, retention_case):
    case = retention_case
    await case.seed(tied=True)
    other_database = Database(database._settings)
    await other_database.start()
    other = DatabaseDiagnostics(other_database, case.sink.storage.root)
    other._maintenance.cancel()
    await asyncio.gather(other._maintenance, return_exceptions=True)
    try:
        async with database.session() as db:
            payloads = list(await db.scalars(select(models.c.payload).where(models.c.session_id == case.session)))
        usage = case.sink._file_usage(payloads)
        first_terminal = str(case.sink.storage.directory((case.session, case.run, "terminal-000")))
        budget = sum(usage.values()) - usage[first_terminal]
        case.sink.max_storage_bytes = other.max_storage_bytes = budget
        assert sum(await asyncio.gather(case.sink.prune(now=case.now), other.prune(now=case.now))) == 1
        assert sum(await asyncio.gather(case.sink.prune(now=case.now), other.prune(now=case.now))) == 0
        records = await case.records()
        assert_active_preserved(records, 100)
        assert records["terminal-000"]["evidence_expired_reason"] == "storage_budget"
        assert records["terminal-001"]["request"] and not records["terminal-001"].get("evidence_expired")
    finally:
        await other.close()
        await other_database.stop()


async def test_completion_writer_and_retention_both_make_progress(database, retention_case):
    case = retention_case
    await case.seed(terminal=("completed",))
    other_database = Database(database._settings)
    await other_database.start()
    other = DatabaseDiagnostics(other_database, case.sink.storage.root)
    other._maintenance.cancel()
    await asyncio.gather(other._maintenance, return_exceptions=True)
    try:
        async def complete():
            await other.complete_model_request(
                session_id=case.session,
                request=SimpleNamespace(run_id=case.run, request_id="active-000", metadata={}),
                response=SimpleNamespace(model_dump=lambda **_: {"text": "completed concurrently"}),
            )
            assert await other._flush()
        first, _ = await asyncio.gather(case.sink.prune(now=case.now), complete())
        assert first + await case.sink.prune(now=case.now) == 2
        records = await case.records()
        completed = records.pop("active-000")
        assert completed["status"] == "completed"
        assert completed["evidence_expired_reason"] == "storage_budget"
        assert_active_preserved(records, 99)
    finally:
        await other.close()
        await other_database.stop()


async def test_locked_active_prefix_does_not_block_terminal_eviction(database, retention_case):
    if database._engine.dialect.name not in {"mysql", "postgresql"}:
        pytest.skip("Requires SQL row locks; SQLite locks writes at the database level")
    case = retention_case
    await case.seed()
    other_database = Database(database._settings)
    await other_database.start()
    other = DatabaseDiagnostics(other_database, case.sink.storage.root)
    other._maintenance.cancel()
    await asyncio.gather(other._maintenance, return_exceptions=True)
    other.max_storage_bytes = 0
    try:
        # Model writers may hold these row locks. Maintenance must select and
        # reclaim the later terminal records while the locks are still held.
        async with database.transaction() as writer:
            # Point locks model independent writers. InnoDB can lock terminal
            # records too when a LIKE predicate scans the entire session range.
            for index in range(100):
                await writer.execute(select(models.c.request_id).where(
                    models.c.session_id == case.session,
                    models.c.run_id == case.run,
                    models.c.request_id == f"active-{index:03}",
                ).with_for_update())
            assert await asyncio.wait_for(other.prune(now=case.now), 5) == 2
        assert_active_preserved(await case.records(), 100)
    finally:
        await other.close()
        await other_database.stop()


async def test_under_budget_prune_skips_payload_sweep_and_detects_other_writers(retention_case, monkeypatch):
    case = retention_case
    await case.seed(active=1, terminal=())
    case.sink.max_storage_bytes = 1 << 30

    def reject_full_read(*args):
        raise AssertionError("within-budget cleanup scanned diagnostic payloads")

    with monkeypatch.context() as patch:
        patch.setattr(case.sink, "_file_usage", reject_full_read)
        assert await case.sink.prune(now=case.now) == 0
    # Another process published a new immutable part under a new directory.
    await case.seed(active=0, terminal=("failed",))
    case.sink.max_storage_bytes = 0
    assert await case.sink.prune(now=case.now) == 1
    assert_active_preserved(await case.records(), 1)


async def test_incremental_gc_collects_old_empty_staging_file(retention_case):
    import os
    case = retention_case
    directory = case.sink.storage.directory(("abandoned", "run", "request"))
    directory.mkdir(parents=True)
    staged = directory / ".pending-empty"
    staged.touch()
    os.utime(staged, (case.now - 7200,) * 2)
    await case.sink.prune(now=case.now)
    assert not staged.exists()


@pytest.mark.parametrize("event,days", [
    ("tool.call.completed", 1), ("tool.call.failed", 7), ("tool.call.interrupted", 7),
])
async def test_tool_payload_retention_without_model_request(database, retention_case, event, days):
    from app.v2.server.observability.orm import logs
    from sagents.v2.runtime.observability.contracts import LogLevel, LogRecord

    case = retention_case
    record = LogRecord(
        level=LogLevel.INFO, event=event, message="tool", component="test",
        timestamp=datetime.fromtimestamp(case.now, timezone.utc),
        session_id=case.session, run_id=case.run, tool_call_id="call",
        attributes={"tool_name": "read", "operation_id": "op", "arguments": {"path": "file"},
                    "execution_result": {"tool_call_id": "call", "output": "content"}},
    )
    case.sink.write(record)
    before = await case.sink.export_evidence(case.session, {case.run})
    assert before["tools"][0]["result_available"]
    deadline = case.now + days * 86400
    await case.sink.prune(now=deadline - 1)
    async with database.session() as db:
        row = (await db.execute(select(logs).where(logs.c.session_id == case.session))).one()
        assert row.tool_expires_at == deadline
        assert "content" in row.payload
    await case.sink.prune(now=deadline)
    after = await case.sink.export_evidence(case.session, {case.run})
    assert after["logs"][0]["attributes"] == {
        "tool_name": "read", "operation_id": "op", "evidence_expired": True,
    }
    assert not after["tools"][0]["result_available"]
    assert after["tools"][0]["outcome"] == event.split(".")[-1]
    await case.sink.prune(now=case.now + 30 * 86400)
    assert not (await case.sink.export_evidence(case.session, {case.run}))["logs"]


async def test_legacy_tool_log_read_and_backfill(database, retention_case):
    from app.v2.server.observability.orm import logs

    case = retention_case
    record = {"event": "tool.call.completed", "timestamp": case.now - 2 * 86400,
              "attributes": {"arguments": "private", "execution_result": "large", "tool_name": "read"}}
    async with database.transaction() as db:
        await db.execute(logs.insert(), [
            {"session_id": case.session, "run_id": case.run, "payload": json.dumps(dict(record, event=event))}
            for event in ("tool.call.completed", "other")
        ])
    evidence = await case.sink.export_evidence(case.session, {case.run})
    assert evidence["logs"][0]["attributes"]["evidence_expired"]
    assert evidence["logs"][1]["attributes"] == record["attributes"]
    await case.sink.prune(now=case.now)
    async with database.transaction() as db:
        rows = (await db.execute(select(logs).where(logs.c.session_id == case.session).order_by(logs.c.id))).all()
        assert "private" not in rows[0].payload and "large" not in rows[0].payload
        assert rows[0].tool_expires_at == case.now + 28 * 86400
        assert rows[1].tool_expires_at == 0
        assert json.loads(rows[1].payload)["attributes"] == record["attributes"]
        await db.execute(delete(logs).where(logs.c.session_id == case.session))


async def test_tool_retention_upgrades_existing_log_table_twice(tmp_path):
    from sqlalchemy import inspect, text
    from app.v2.server.database import DatabaseSettings
    from app.v2.server.database.schema import create_host_schema

    db = Database(DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/legacy.db"))
    await db.start()
    try:
        async with db.transaction() as session:
            await session.execute(text(
                "CREATE TABLE diagnostic_logs (id INTEGER PRIMARY KEY, session_id TEXT, run_id TEXT, payload TEXT)"
            ))
            await session.execute(text("INSERT INTO diagnostic_logs VALUES (1,'s','r','{}')"))
        await create_host_schema(db)
        await create_host_schema(db)
        async with db.session() as session:
            assert (await session.execute(text("SELECT payload,tool_expires_at FROM diagnostic_logs"))).one() == ("{}", None)
            connection = await session.connection()
            indexes = await connection.run_sync(lambda conn: inspect(conn).get_indexes("diagnostic_logs"))
            assert any(index["column_names"] == ["tool_expires_at"] for index in indexes)
    finally:
        await db.stop()


async def test_tool_retention_drains_legacy_batches(database, retention_case):
    from app.v2.server.observability.orm import logs

    case = retention_case
    payload = json.dumps({"event": "tool.call.failed", "timestamp": case.now - 31 * 86400,
                          "attributes": {"arguments": "old"}})
    async with database.transaction() as db:
        await db.execute(logs.insert(), [
            {"session_id": case.session, "run_id": case.run, "payload": payload} for _ in range(257)
        ])
    assert await case.sink.prune(now=case.now) == 256
    assert await case.sink.prune(now=case.now) == 1
    assert await case.sink.prune(now=case.now) == 0
    assert not (await case.sink.export_evidence(case.session, {case.run}))["logs"]
