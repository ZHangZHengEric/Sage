"""SQLite FTS5 derived index for Session history retrieval."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from contextlib import closing
from itertools import chain
import os
import sqlite3
from pathlib import Path
from weakref import finalize

from sagents.v2.concurrency import bounded_to_thread
from sagents.v2.runtime.observability.timing import measure_framework_phase

from sagents.v2.session_memory.contracts import (
    SessionMemoryCapabilities,
    SessionMemoryHit,
    SessionMemoryQuery,
    SessionMemoryRecord,
)

from sagents.v2.tokenization import tokenize_bm25


class SqliteBm25SessionMemoryProvider:
    plugin_id = "sage.session-memory.sqlite-bm25"
    name = "SQLite BM25 Session Memory provider"
    description = "Durable per-session BM25 index over canonical Session history."
    api_version = "2"
    text_content_only = True
    _tokenize = staticmethod(tokenize_bm25)

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.database_path = self.root / "session-memory.sqlite3"
        self._lock = asyncio.Lock()
        self._terminal_batch = None
        self._writer = None
        self._flushes = set()
        self._closing = False
        self._initialize()

    async def capabilities(self) -> SessionMemoryCapabilities:
        return SessionMemoryCapabilities(durable=True, incremental_index=True)

    async def sync(self, records: tuple[SessionMemoryRecord, ...]) -> None:
        if not records:
            return
        await bounded_to_thread(
            "memory-io", lambda: self._sync(records), lock=self._lock
        )

    async def sync_stream(self, records: Iterable[SessionMemoryRecord]) -> None:
        """Consume the records lazily in the same SQLite transaction."""
        def write():
            pending = iter(records)
            first = next(pending, None)
            if first is not None:
                self._sync(chain((first,), pending))

        await bounded_to_thread("memory-io", write, lock=self._lock)

    async def recall(self, query: SessionMemoryQuery) -> tuple[SessionMemoryHit, ...]:
        return await self._recall(query)

    async def recall_with_history_ids(
        self, query: SessionMemoryQuery, history_ids: Iterable[str],
    ) -> tuple[SessionMemoryHit, ...]:
        return await self._recall(query, history_ids)

    async def _recall(
        self, query: SessionMemoryQuery, history_ids: Iterable[str] | None = None, *, prefix=None, call=None,
    ) -> tuple[SessionMemoryHit, ...]:
        tokens = self._tokenize(query.text)
        if not tokens:
            return ()
        rows = await bounded_to_thread(
            "memory-io", lambda: self._search(query, tokens, history_ids, prefix=prefix, call=call), lock=self._lock
        )
        if not rows:
            return ()
        maximum = max(score for _, score in rows) or 1.0
        return tuple(
            SessionMemoryHit(
                record=record,
                score=max(0.0, min(1.0, score / maximum)),
            )
            for record, score in rows[: query.limit]
        )

    async def forget_session(self, session_id: str) -> None:
        await bounded_to_thread(
            "memory-io", lambda: self._forget_session(session_id), lock=self._lock
        )

    async def close(self):
        self._closing = True
        if self._flushes:
            await asyncio.gather(*tuple(self._flushes), return_exceptions=True)

        def close_writer():
            if self._writer is not None:
                self._close_writer()
                self._writer = None

        await self.index_io(close_writer)

    async def health(self) -> dict[str, object]:
        return {
            "status": "ok",
            "provider": "sqlite-bm25-session-memory",
            "database": str(self.database_path),
            "writable": os.access(self.root, os.W_OK),
        }

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute("PRAGMA journal_mode = WAL")
            # Old FTS rowids were assigned independently. Rebuild this derived
            # index atomically from the text records, retaining published cursors.
            connection.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(session_memory_text_records)")}
            upgrade = bool(columns) and "fts_id" not in columns
            if upgrade:
                connection.execute("ALTER TABLE session_memory_text_records RENAME TO old_text_records")
                connection.execute("DROP TABLE IF EXISTS session_memory_text_fts")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS session_memory_text_records (
                    fts_id INTEGER PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    record_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    search_text TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    UNIQUE(session_id, record_id)
                )
                """
            )
            connection.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS session_memory_text_fts
                USING fts5(
                    session_id UNINDEXED,
                    record_id UNINDEXED,
                    search_text,
                    tokenize='unicode61'
                )
                """
            )

            if upgrade:
                connection.execute("""
                    INSERT INTO session_memory_text_records(session_id, record_id, payload_json, search_text, position)
                    SELECT session_id, record_id, payload_json, search_text, position FROM old_text_records
                """)
                connection.execute("""
                    INSERT INTO session_memory_text_fts(rowid, session_id, record_id, search_text)
                    SELECT fts_id, session_id, record_id, search_text FROM session_memory_text_records
                """)
                connection.execute("DROP TABLE old_text_records")
            connection.commit()
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS session_memory_progress (
                    session_id TEXT PRIMARY KEY, created TEXT NOT NULL, epoch TEXT NOT NULL,
                    through_seq INTEGER NOT NULL, message_count INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS session_memory_boundaries (
                    session_id TEXT NOT NULL, through_seq INTEGER NOT NULL, message_count INTEGER NOT NULL,
                    PRIMARY KEY(session_id, through_seq)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS session_memory_members (
                    session_id TEXT NOT NULL, position INTEGER NOT NULL, identity TEXT NOT NULL, record_id TEXT,
                    PRIMARY KEY(session_id, position), UNIQUE(session_id, record_id)
                ) WITHOUT ROWID;
            """)

    async def index_io(self, operation):
        return await bounded_to_thread("memory-io", operation, lock=self._lock)

    def progress(self, sid, created, through):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO session_memory_progress VALUES (?, ?, hex(randomblob(16)), 0, 0)",
                       (sid, created))
            row = db.execute("SELECT epoch, through_seq, message_count FROM session_memory_progress "
                             "WHERE session_id=? AND created=?", (sid, created)).fetchone()
            if not row:
                return None
            epoch, seq, count = row
            if seq > through:
                if not through:
                    return epoch, 0, 0
                earlier = db.execute("SELECT message_count FROM session_memory_boundaries "
                                     "WHERE session_id=? AND through_seq=?", (sid, through)).fetchone()
                return (epoch, through, earlier[0]) if earlier else None
            return epoch, seq, count

    def append_page(self, sid, progress, start, identities, records, *, publish=None):
        # Unpublished pages are invisible to prefix queries. A retry overwrites
        # them from the last complete boundary. Fence other processes and deletion.
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT epoch, through_seq, message_count FROM session_memory_progress "
                             "WHERE session_id=?", (sid,)).fetchone()
            if not row or tuple(row) != progress:
                return False
            return self._append(db, sid, start, identities, records, publish)

    async def index_terminal(self, sid, created, base, end, project):
        # Share one WAL commit across a small burst of simultaneous completions.
        # Each session still has its own cursor and a failed projection only
        # rolls back that session's writes.
        if self._closing:
            raise RuntimeError("Session memory provider is closing")
        if self._terminal_batch is None:
            batch = []
            task = asyncio.create_task(self._flush_terminals(batch))
            self._flushes.add(task)
            task.add_done_callback(self._flushes.discard)
            self._terminal_batch = batch, task
        batch, task = self._terminal_batch
        index = len(batch)
        batch.append((sid, created, base, end, project))
        if len(batch) >= 4:
            self._terminal_batch = None
        result = (await asyncio.shield(task))[index]
        if isinstance(result, Exception):
            raise result
        return result

    async def _flush_terminals(self, batch):
        try:
            await asyncio.sleep(0.05)
        finally:
            if self._terminal_batch is not None and self._terminal_batch[0] is batch:
                self._terminal_batch = None
        return await self.index_io(lambda: self._write_terminals(batch))

    def _write_terminals(self, batch):
        results = []
        # index_io serializes access, including cancelled observers. Reusing
        # one writer avoids forcing a last-connection WAL checkpoint after
        # every Run. Keep SQLite's durability and auto-checkpoint settings.
        if self._writer is None:
            self._writer = sqlite3.connect(self.database_path, timeout=30, check_same_thread=False)
            self._writer.row_factory = sqlite3.Row
            self._close_writer = finalize(self, self._writer.close)
        with self._writer as db:
            db.execute("BEGIN IMMEDIATE")
            for entry in batch:
                db.execute("SAVEPOINT terminal")
                try:
                    results.append(self.append_terminal(db, *entry))
                except Exception as exc:
                    db.execute("ROLLBACK TO terminal")
                    results.append(exc)
                db.execute("RELEASE terminal")
        return results

    def append_terminal(self, db, sid, created, base, end, project):
        row = db.execute("SELECT through_seq, message_count FROM session_memory_progress "
                         "WHERE session_id=? AND created=?", (sid, created)).fetchone()
        if not row or row[0] < base:
            return False
        if row[0] != base:
            return row[0] >= end
        count = row[1]
        identities, records = project(count)
        return self._append(db, sid, count, identities, records, end)

    def _append(self, db, sid, start, identities, records, publish):
        # Concurrent workers may stage the same immutable prefix at different
        # speeds. A retry must never delete pages another worker is publishing.
        # Rows beyond message_count stay hidden until the cursor advances.
        ids = {r.position: r.record_id for r in records}
        db.executemany("INSERT INTO session_memory_members VALUES (?, ?, ?, ?) "
                       "ON CONFLICT(session_id, position) DO UPDATE SET "
                       "identity=excluded.identity, record_id=excluded.record_id",
                       ((sid, i, identity, ids.get(i)) for i, identity in enumerate(identities, start)))
        self._write_records(db, records)
        if publish is not None:
            end = start + len(identities)
            db.execute("INSERT INTO session_memory_boundaries VALUES (?, ?, ?)", (sid, publish, end))
            db.execute("UPDATE session_memory_progress SET through_seq=?, message_count=? WHERE session_id=?",
                       (publish, end, sid))
        return True

    def matches_suffix(self, sid, start, identities):
        if start < 0:
            return False
        with closing(self._connect()) as db:
            rows = db.execute("SELECT identity FROM session_memory_members WHERE session_id=? "
                              "AND position>=? AND position<? ORDER BY position",
                              (sid, start, start + len(identities)))
            return tuple(row[0] for row in rows) == identities

    def prefix_members(self, sid, prefix, candidates):
        epoch, stop = prefix
        with closing(self._connect()) as db:
            return frozenset(identity for identity in candidates if db.execute(
                "SELECT 1 FROM session_memory_members m JOIN session_memory_progress p "
                "ON m.session_id=p.session_id WHERE m.session_id=? AND p.epoch=? "
                "AND m.position<? AND m.position<p.message_count AND m.record_id=?",
                (sid, epoch, stop, identity),
            ).fetchone())

    async def recall_prefix(self, query, prefix, call):
        return await self._recall(query, prefix=prefix, call=call)

    def _sync(self, records: Iterable[SessionMemoryRecord]) -> None:
        with closing(self._connect()) as connection:
            with measure_framework_phase("session_memory_sqlite_begin"):
                connection.execute("BEGIN IMMEDIATE")
            with measure_framework_phase("session_memory_sqlite_write"):
                self._write_records(connection, records)
            with measure_framework_phase("session_memory_sqlite_commit"):
                connection.commit()

    def _write_records(self, connection, records):
        # The caller owns a write transaction, including the rowid lookup.
        for record in records:
            key = (record.session_id, record.record_id)
            payload = record.model_dump_json()
            current = connection.execute(
                "SELECT fts_id, payload_json, search_text FROM session_memory_text_records "
                "WHERE session_id = ? AND record_id = ?", key,
            ).fetchone()
            if current is not None and current["payload_json"] == payload:
                continue
            search_text = " ".join(self._tokenize(record.content))
            if current is None:
                fts_id = connection.execute(
                    "INSERT INTO session_memory_text_records "
                    "(session_id, record_id, payload_json, search_text, position) VALUES (?, ?, ?, ?, ?)",
                    (*key, payload, search_text, record.position),
                ).lastrowid
            else:
                fts_id = current["fts_id"]
                connection.execute(
                    "UPDATE session_memory_text_records SET payload_json = ?, search_text = ?, "
                    "position = ? WHERE fts_id = ?",
                    (payload, search_text, record.position, fts_id),
                )
                if current["search_text"] == search_text:
                    continue
            connection.execute(
                "INSERT OR REPLACE INTO session_memory_text_fts "
                "(rowid, session_id, record_id, search_text) VALUES (?, ?, ?, ?)",
                (fts_id, *key, search_text),
            )

    def _search(
        self, query: SessionMemoryQuery, tokens: list[str], history_ids: Iterable[str] | None = None, *, prefix=None, call=None,
    ) -> list[tuple[SessionMemoryRecord, float]]:
        match_query = " OR ".join(f'"{token}"' for token in tokens)
        with closing(self._connect()) as connection, connection:
            if history_ids is not None:
                connection.execute("PRAGMA temp_store=FILE")
            # Temporary tables avoid SQLite's bind-parameter limit for long
            # histories. Filter before LIMIT and before decoding record JSON.
            predicates = []
            params = [match_query, query.session_id]
            if prefix is not None:
                epoch, stop = prefix
                predicates.append("""AND (EXISTS (
                    SELECT 1 FROM session_memory_members m JOIN session_memory_progress p
                    ON p.session_id=m.session_id
                    WHERE m.session_id=records.session_id AND m.record_id=records.record_id
                      AND p.epoch=? AND m.position<? AND m.position<p.message_count
                ) OR records.record_id IN (SELECT record_id FROM included_records))""")
                params.extend((epoch, stop))
                if call is not None:
                    predicates.append("""AND NOT EXISTS (
                        SELECT 1 FROM json_each(records.payload_json, '$.source.tool_call_ids')
                        WHERE value=?)""")
                    params.append(call)
            for name, values, negate in (
                ("included_records", chain(query.included_record_ids, history_ids)
                 if history_ids is not None else query.included_record_ids, False),
                ("excluded_records", query.excluded_record_ids, True),
            ):
                included = prefix is not None and name == "included_records"
                if not values and not included:
                    continue
                connection.execute(
                    f"CREATE TEMP TABLE {name}(record_id TEXT PRIMARY KEY)"
                )
                connection.executemany(
                    f"INSERT OR IGNORE INTO {name} VALUES (?)",
                    ((value,) for value in values),
                )
                if included:
                    continue
                operator = "NOT IN" if negate else "IN"
                predicates.append(
                    f"AND records.record_id {operator} (SELECT record_id FROM {name})"
                )
            rows = connection.execute(
                """
                SELECT records.payload_json, bm25(session_memory_text_fts) AS raw_score
                FROM session_memory_text_fts
                JOIN session_memory_text_records AS records
                  ON records.session_id = session_memory_text_fts.session_id
                 AND records.record_id = session_memory_text_fts.record_id
                WHERE session_memory_text_fts MATCH ?
                  AND session_memory_text_fts.session_id = ?
                """
                + " ".join(predicates)
                + """
                ORDER BY raw_score ASC, records.position DESC
                LIMIT ?
                """,
                (*params, query.limit),
            ).fetchall()
        return [
            (
                SessionMemoryRecord.model_validate_json(row["payload_json"]),
                max(0.0, -float(row["raw_score"])),
            )
            for row in rows
        ]

    def _forget_session(self, session_id: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute("""
                DELETE FROM session_memory_text_fts WHERE rowid IN (
                    SELECT fts_id FROM session_memory_text_records WHERE session_id = ?
                )
            """, (session_id,))
            for table in (
                "session_memory_progress", "session_memory_boundaries", "session_memory_members",
                "session_memory_text_records",
                "session_memory_records", "session_memory_fts",
            ):
                if connection.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (table,),
                ).fetchone():
                    connection.execute(f"DELETE FROM {table} WHERE session_id = ?", (session_id,))
