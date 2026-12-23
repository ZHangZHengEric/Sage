"""Advance sparse execution heads without replaying historical Runs under a write lock."""
import asyncio
import time

from sagents.v2.contracts.run_state import TERMINAL_RUN_STATES
from sagents.v2.runtime.observability.logs import get_logger
from .._shared import archive_history_index as history
from .._shared.aggregate import SessionJournalReplay, _decode_json

LOGGER = get_logger(__name__)
_PAGE_BYTES = 4 * 1024**2


def page_ranges(sizes):
    """Keep an indivisible large row alone, even when followed by tiny rows."""
    start = None
    size = 0
    for revision, length in sizes:
        if start is not None and size + length > _PAGE_BYTES:
            yield start, revision - 1
            start = None
            size = 0
        if start is None:
            start = revision
        size += length
    if start is not None:
        yield start, revision


class SerialSegments:
    _segment_pending: dict[str, None] | None = None

    async def _segment_source(self, cursor, sid, *, lock=False):
        await cursor.execute(
            "SELECT s.revision,s.last_sequence,s.created_at,"
            "IF(JSON_LENGTH(d.value,'$.runs')=1,JSON_REMOVE(d.value,'$.checkpoints','$.command_results'),d.value) "
            f"FROM {self._table('sessions')} s "
            f"JOIN {self._table('derived_state')} d ON d.session_id=s.session_id "
            f"WHERE s.session_id=%s AND d.namespace=%s AND d.{self.key_column}=%s"
            + (" FOR UPDATE" if lock else ""),
            (sid, history.EXECUTION_NAMESPACE, history.EXECUTION_KEY),
        )
        return await cursor.fetchone()

    async def _read_segment(self, cursor, sid, source):
        current, last, _, encoded = source
        base = await asyncio.to_thread(_decode_json, encoded)
        if base["sessions"][0]["session_id"] != sid or len(base["runs"]) > 1:
            return None
        # Older snapshots can bisect a serial Run. Its checkpoints and
        # receipts stay in the canonical journal and never enter the terminal
        # execution view. This path must never rewrite even one mutation.
        inherited = bool(base["runs"])
        admitted, checkpoints = set(), set()
        if inherited:
            run, = base["runs"]
            if (run["concurrency_mode"] != "serial" or run["state"] in TERMINAL_RUN_STATES
                    or run["session_id"] != sid or base["sessions"][0].get("active_serial_run_id") != run["run_id"]):
                return None
            admitted.add(run["run_id"])
        replay = await asyncio.to_thread(SessionJournalReplay, base)

        def apply(rows):
            for revision, raw in rows:
                delta = _decode_json(raw)
                if inherited and delta["upserts"].get("runs"):
                    return False
                if not self._new_serial_rows(delta, admitted, checkpoints):
                    return False
                replay.apply_rows(((revision, delta),))
                head = delta["upserts"]["sessions"][0]
                if head.get("active_serial_run_id") or not admitted:
                    continue
                state = replay.finish(revision, last if revision == current else replay.last_sequence)
                compact = self._compact_state(state)
                execution = history.execution_snapshot(compact, long_journal=True)
                if execution is not None and not execution["runs"]:
                    return compact
            return None

        async for rows in self._journal_pages(cursor, sid, replay, current, inherited=inherited):
            result = await asyncio.to_thread(apply, rows)
            del rows
            if result is not None:
                return result
        return None

    async def _journal_pages(self, cursor, sid, replay, current, *, inherited=False):
        if not inherited and current - replay.revision <= 32:
            async for rows in super()._journal_pages(cursor, sid, replay, current):
                yield rows
            return
        mutation = "mutation"
        if inherited:
            mutation = (
                "JSON_REMOVE(mutation,'$.upserts.checkpoints','$.patches.checkpoints','$.deletes.checkpoints',"
                "'$.upserts.command_results','$.patches.command_results','$.deletes.command_results')"
            )
        while replay.revision < current:
            await cursor.execute(
                f"SELECT revision,JSON_STORAGE_SIZE(mutation) FROM {self._table('session_mutations')} "
                "WHERE session_id=%s AND revision>%s AND revision<=%s ORDER BY revision LIMIT 128",
                (sid, replay.revision, current),
            )
            sizes = list(await cursor.fetchall())
            if not sizes:
                return
            for start, end in page_ranges(sizes):
                await cursor.execute(
                    f"SELECT revision,{mutation} FROM {self._table('session_mutations')} "
                    "WHERE session_id=%s AND revision BETWEEN %s AND %s ORDER BY revision",
                    (sid, start, end),
                )
                rows = await cursor.fetchall()
                if not rows:
                    return
                yield rows
                del rows

    async def advance_serial_segment(self, sid):
        """Publish one closed segment. A stale planner may never rewrite a newer journal."""
        await self._ensure_ready()
        async with self._reader_connection() as connection:
            await self._begin_snapshot(connection)
            async with connection.cursor() as cursor:
                source = await self._segment_source(cursor, sid)
                if not source:
                    return 0
                compact = await self._read_segment(cursor, sid, source)
        if not compact:
            return 0
        base = await asyncio.to_thread(_decode_json, source[3])
        start = base["sessions"][0]["revision"]
        end = compact["sessions"][0]["revision"]
        async with self.session_guard(sid):
            async with self._writer_connection() as connection:
                try:
                    async with connection.cursor() as cursor:
                        if await self._segment_source(cursor, sid, lock=True) != source:
                            await connection.rollback()
                            return 0
                        if not await self._publish_segment(
                            cursor, sid, start, end, compact, projection_only=bool(base["runs"]),
                        ):
                            await connection.rollback()
                            return 0
                    await connection.commit()
                except BaseException as exc:
                    await self._rollback_archive_write(connection, exc)
                    raise
        return end

    async def _segment_candidates(self, after):
        # Limit the driving table before joining. No table-wide JSON scan.
        await self._ensure_ready()
        async with self._reader_connection() as connection, connection.cursor() as cursor:
            await cursor.execute(
                f"SELECT s.session_id, s.revision > CAST(d.value->>'$.sessions[0].revision' AS UNSIGNED) "
                f"FROM (SELECT session_id,revision FROM {self._table('sessions')} WHERE session_id>%s "
                f"ORDER BY session_id LIMIT 128) s LEFT JOIN {self._table('derived_state')} d "
                f"ON d.session_id=s.session_id AND d.namespace=%s AND d.{self.key_column}=%s "
                "ORDER BY s.session_id", (after, history.EXECUTION_NAMESPACE, history.EXECUTION_KEY),
            )
            return await cursor.fetchall()

    def _schedule_segment(self, sid):
        if self._segment_pending is not None and len(self._segment_pending) < 512:
            self._segment_pending[sid] = None
            self._segment_wake.set()

    async def maintain_segments(self):
        """One planner per store. Lost hints are recovered by a rolling keyset scan."""
        self._segment_pending = {}
        self._segment_wake = asyncio.Event()
        after = ""
        scan_at = time.monotonic() + 5
        while True:
            try:
                if time.monotonic() >= scan_at:
                    rows = await self._segment_candidates(after)
                    for sid, stale in rows:
                        if stale:
                            self._schedule_segment(sid)
                    after = rows[-1][0] if len(rows) == 128 else ""
                    scan_at = time.monotonic() + (5 if after else 300)
                if not self._segment_pending:
                    self._segment_wake.clear()
                    try:
                        await asyncio.wait_for(self._segment_wake.wait(), max(0, scan_at - time.monotonic()))
                    except TimeoutError:
                        pass
                    continue
                sid = next(iter(self._segment_pending))
                del self._segment_pending[sid]
                started = time.monotonic()
                revision = await self.advance_serial_segment(sid)
                if revision:
                    LOGGER.info(
                        "session.mysql.segment_compacted", "Advanced archived serial history",
                        session_id=sid, revision=revision, duration_ms=round((time.monotonic() - started) * 1000),
                    )
                    self._schedule_segment(sid)
                await asyncio.sleep(0.1)
            except Exception as exc:
                if (task := asyncio.current_task()) is not None and task.cancelling():
                    raise asyncio.CancelledError from exc
                LOGGER.warning("session.mysql.segment_retry", "Deferred Session history compaction",
                               attributes={"error_type": type(exc).__name__})
                await asyncio.sleep(5)
