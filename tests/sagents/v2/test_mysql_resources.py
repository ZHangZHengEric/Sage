"""Exercise the same transitions on real MySQL, with or without Redis."""

import asyncio
import os
from tempfile import TemporaryFile
import uuid

import pytest

from sagents.v2.contracts.commands import InputItem, StartRun
from sagents.v2.contracts.items import TextBlock
from sagents.v2.contracts.principals import (
    ActorRef,
    PrincipalType,
    RequestContext,
    TraceContext,
)
from sagents.v2.contracts.run_state import RunState
from sagents.v2.runtime.session.plugins.mysql import MysqlSessionStore
from sagents.v2.runtime.session.plugins.mysql.distributed_archive import (
    DistributedMysqlSessionArchive,
)
from sagents.v2.runtime.session.plugins.mysql.redis import RedisMysqlSessionStore
from sagents.v2.runtime.session.plugins.mysql.resource_codec import (
    pieces,
    unpack,
    key_for,
)
from sagents.v2.runtime.session.plugins.mysql.resource_staging import ScratchRows
from sagents.v2.runtime.session.plugins.mysql.resource_upgrade import upgrade
from sagents.v2.runtime.session.plugins.mysql.state import _SCHEMA_TABLES


def test_chunk_integrity_and_identity():
    value = {"body": os.urandom(700000).hex()}
    parts = [r[3:4] + r[7:] for r in pieces("s", "checkpoints", ("key",), value, 1)]
    assert len(parts) > 1 and max(len(r[-1]) for r in parts) <= 256 * 1024
    assert unpack(key_for(("key",)), parts) == (("key",), value)
    for bad in (parts[1:], parts[:-1], parts[::-1], parts + parts):
        with pytest.raises(ValueError):
            unpack(key_for(("key",)), bad)
    with pytest.raises(ValueError):
        unpack(key_for(("other",)), parts)


def test_scratch_preserves_order_and_patch_reads():
    with TemporaryFile() as file:
        rows = ScratchRows(file)
        rows[1] = {"a": "中文"}
        rows[2] = {}
        rows[1] = {**rows[1], "b": False}
        assert list(rows.values()) == [{"a": "中文", "b": False}, {}]
        del rows[1]
        assert list(rows) == [2]


async def exercise(dsn, redis_url, mode):
    prefix = "testres" + uuid.uuid4().hex[:12]
    archive = DistributedMysqlSessionArchive(dsn, table_prefix=prefix)
    context = RequestContext(
        actor=ActorRef(
            principal_type=PrincipalType.USER, principal_id="test", tenant_id="org"
        ),
        trace=TraceContext(correlation_id="test-migration"),
    )

    def open_store():
        if redis_url:
            return RedisMysqlSessionStore(
                dsn,
                table_prefix=prefix,
                key_prefix=prefix,
                redis_url=redis_url,
                archive_interval_seconds=3600,
            )
        return MysqlSessionStore(dsn, table_prefix=prefix)

    value = open_store()

    async def flush():
        if redis_url:
            await value.archive_pending()

    async def transition(rid, state, key):
        current = await value.get_run(rid)
        await value.commit_run(
            run_id=rid,
            expected_revision=current.revision,
            expected_states={current.state},
            new_state=state,
            drafts=(),
            context=context,
            idempotency_key=key,
        )

    try:
        cmd = StartRun(
            agent_id="agent_test",
            input=(InputItem(role="user", content=(TextBlock(text="hello"),)),),
            resolved_spec_hash="sha256:spec",
            idempotency_key=prefix,
        )
        created = await value.create_run(cmd, context)
        sid, rid = created.handle.session_id, created.handle.run_id
        await transition(rid, RunState.RUNNING, "running")
        await transition(rid, RunState.CANCELLED, "cancel")
        await flush()
        result = await archive._query_get_run_result(rid, context=context)
        assert result is not None
        if mode == "legacy":
            assert (await upgrade(archive, sid))["mode"] == "shadow"
        if mode == "legacy":
            # A missing chunk must block retirement even if the head matches.
            async with archive._writer_connection() as c, c.cursor() as cur:
                await cur.execute(
                    f"DELETE FROM {archive._table('session_resources')} WHERE kind='commands'"
                )
                await c.commit()
            try:
                await upgrade(archive, sid, promote=True)
            except ValueError as error:
                assert "Incomplete resource" in str(error)
            else:
                raise AssertionError("Promoted a damaged shadow")
            assert await archive._query_get_start_command(rid) == cmd
            assert (await upgrade(archive, sid))["mode"] == "shadow"
            original = archive._clear_legacy_execution

            async def fail_after_delete(cursor, sid):
                await original(cursor, sid)
                raise RuntimeError("simulated migration failure")

            archive._clear_legacy_execution = fail_after_delete
            try:
                await upgrade(archive, sid, promote=True)
            except RuntimeError as error:
                assert str(error) == "simulated migration failure"
            else:
                raise AssertionError("Failed promotion did not roll back")
            finally:
                archive._clear_legacy_execution = original
            assert await archive._query_get_run_result(rid, context=context) == result
        if mode != "primary":
            assert (await upgrade(archive, sid, promote=True))["mode"] == "primary"
        assert await archive._query_get_run_result(rid, context=context) == result
        assert (await upgrade(archive, sid, promote=True))["mode"] == "primary"
        actor = context.actor.model_copy(update={"principal_id": "other"})
        from sagents.v2.contracts.errors import SageV2Error

        try:
            await archive._query_get_run(
                rid, context=context.model_copy(update={"actor": actor})
            )
        except SageV2Error as e:
            assert e.info.code == "session.actor_not_authorized"
        else:
            raise AssertionError("cross-owner resource access")
        assert len(await archive._query_resource_runs(sid)) == 1
        await value.close()
        value = open_store()
        assert (await value.create_run(cmd, context)).duplicate
        assert len(await value.list_session_runs(sid)) == 1
        second = await value.create_run(
            cmd.model_copy(update={"session_id": sid, "idempotency_key": "next"}),
            context,
        )
        await transition(second.handle.run_id, RunState.CANCELLED, "end")
        await flush()
        await value.close()
        value = open_store()
        assert len(await value.list_session_runs(sid)) == 2
        assert (
            await archive._query_get_run(second.handle.run_id)
        ).state == RunState.CANCELLED
        assert await archive._query_get_run_result(rid, context=context) == result
        assert len((await archive._fetch_session(sid))["runs"]) == 2
        assert len(await archive.authorized_run_metadata_page([sid], context)) == 2
        async with archive._reader_connection() as c, c.cursor() as cur:
            await cur.execute(
                f"SELECT COUNT(*) FROM {archive._table('session_mutations')}"
            )
            assert await cur.fetchone() == (0,)
    finally:
        await value.close()
        async with archive._writer_connection() as c, c.cursor() as cur:
            for table in reversed(_SCHEMA_TABLES):
                await cur.execute(f"DROP TABLE IF EXISTS {archive._table(table)}")
        await archive.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["legacy", "shadow", "primary"])
@pytest.mark.parametrize("redis", [False, True])
async def test_mysql_resource_upgrade(monkeypatch, mode, redis):
    dsn = os.getenv("SAGE_V2_TEST_MYSQL_DSN")
    url = os.getenv("SAGE_V2_TEST_REDIS_URL") if redis else None
    if not dsn or redis and not url:
        pytest.skip("dedicated MySQL/Redis test services required")
    monkeypatch.setenv("SAGE_V2_MYSQL_RESOURCE_MODE", mode)
    monkeypatch.setenv("SAGE_V2_REDIS_ARCHIVE_BASE_REFERENCES", "1")
    await asyncio.wait_for(exercise(dsn, url, mode), 60)
