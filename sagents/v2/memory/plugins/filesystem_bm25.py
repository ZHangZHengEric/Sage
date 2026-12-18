"""Durable, incrementally indexed BM25 Memory provider.

The public plugin id remains ``filesystem-bm25`` for compatibility, but the
provider stores records and its FTS5 index in SQLite. Each remember/forget
operation updates only the affected record instead of rebuilding a Python
BM25 corpus on every recall.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
import sqlite3
from pathlib import Path

from sagents.v2.concurrency import bounded_to_thread

from sagents.v2.memory.contracts import (
    MemoryCapabilities,
    MemoryDeleteResult,
    MemoryHit,
    MemoryQuery,
    MemoryRecord,
    MemoryScope,
    MemoryWriteResult,
)

from sagents.v2.memory.indexing import scope_key, search_text, workspace_delete_filter
from sagents.v2.memory.retrieval import terms


class FilesystemBm25MemoryProvider:
    """Store scoped records in SQLite and recall them with FTS5 BM25."""

    plugin_id = "sage.memory.filesystem-bm25"
    name = "Filesystem BM25 Memory"
    description = (
        "Durable scoped Memory records with incremental SQLite FTS5 BM25 recall."
    )
    api_version = "2"
    _SCHEMA_VERSION = "2"
    _LEGACY_MIGRATION_KEY = "legacy_json_migration_v1"

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.database_path = self.root / "memory.sqlite3"
        self._lock = asyncio.Lock()
        self._initialize_database()

    async def capabilities(self) -> MemoryCapabilities:
        return MemoryCapabilities(
            durable=True,
            supports_filtering=True,
            supports_delete=True,
        )

    async def recall(self, query: MemoryQuery) -> tuple[MemoryHit, ...]:
        query_tokens = tuple(dict.fromkeys(terms(query.text)))[:128]
        if not query_tokens:
            return ()
        rows = await bounded_to_thread(
            "memory-io", lambda: self._search(query, query_tokens), lock=self._lock
        )
        if not rows:
            return ()

        maximum = max((relevance for _, relevance in rows), default=1.0) or 1.0
        return tuple(
            MemoryHit(
                record=record,
                score=max(0.0, min(1.0, relevance / maximum)),
                reason="bm25",
            )
            for record, relevance in rows[: query.limit]
        )

    async def remember(self, record: MemoryRecord) -> MemoryWriteResult:
        created = await bounded_to_thread(
            "memory-io", lambda: self._upsert(record), lock=self._lock
        )
        return MemoryWriteResult(memory_id=record.memory_id, created=created)

    async def forget(self, memory_id: str, *, scope: MemoryScope) -> MemoryDeleteResult:
        deleted = await bounded_to_thread(
            "memory-io", lambda: self._delete(memory_id, scope), lock=self._lock
        )
        return MemoryDeleteResult(memory_id=memory_id, deleted=deleted)

    async def get(self, memory_id: str, *, scope: MemoryScope) -> MemoryRecord | None:
        return await bounded_to_thread(
            "memory-io", lambda: self._get(memory_id, scope), lock=self._lock
        )

    async def forget_workspace(self, tenant_id, principal_id, workspace_id, *, private_scopes=()):
        where, params = workspace_delete_filter(tenant_id, principal_id, workspace_id, private_scopes)

        def delete():
            with closing(self._connect()) as connection, connection:
                connection.execute(
                    "DELETE FROM memory_fts WHERE (scope_key, memory_id) IN "
                    f"(SELECT scope_key, memory_id FROM memory_records WHERE {where})", params,
                )
                connection.execute(f"DELETE FROM memory_records WHERE {where}", params)

        await bounded_to_thread("memory-io", delete, lock=self._lock)

    async def health(self) -> dict[str, object]:
        record_count = await bounded_to_thread(
            "memory-io", self._record_count, lock=self._lock
        )
        return {
            "status": "ok",
            "provider": "filesystem-bm25",
            "storage": "sqlite-fts5",
            "root": str(self.root),
            "database": str(self.database_path),
            "records": record_count,
            "writable": os.access(self.root, os.W_OK),
        }

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def _initialize_database(self) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute("PRAGMA journal_mode = WAL")
            # Serialize version checks across processes and include FTS DDL in
            # the transaction, so interrupted upgrades retain the entire old index.
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS memory_meta "
                "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_records (
                    scope_key TEXT NOT NULL,
                    memory_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    search_text TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (scope_key, memory_id)
                )
                """
            )
            row = connection.execute(
                "SELECT value FROM memory_meta WHERE key = 'schema_version'"
            ).fetchone()
            if row is not None and row["value"] == self._SCHEMA_VERSION and connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_fts'"
            ).fetchone():
                self._migrate_legacy_json(connection)
                return
            connection.execute("DROP TABLE IF EXISTS memory_fts")
            connection.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts
                USING fts5(
                    scope_key UNINDEXED,
                    memory_id UNINDEXED,
                    search_text,
                    tokenize='unicode61'
                )
                """
            )
            # Old tokens lost digits in mixed Chinese/Latin text. Re-tokenize
            # from durable payloads in bounded pages without rewriting them.
            after = 0
            while rows := connection.execute(
                "SELECT rowid, payload_json FROM memory_records WHERE rowid > ? ORDER BY rowid LIMIT 256",
                (after,),
            ).fetchall():
                connection.executemany(
                    "UPDATE memory_records SET search_text=? WHERE rowid=?",
                    ((self._indexed_text(MemoryRecord.model_validate_json(payload)), rowid)
                     for rowid, payload in rows),
                )
                after = rows[-1]["rowid"]
            connection.execute(
                "INSERT INTO memory_fts(scope_key, memory_id, search_text) "
                "SELECT scope_key, memory_id, search_text FROM memory_records"
            )
            connection.execute(
                "INSERT OR REPLACE INTO memory_meta(key, value) "
                "VALUES ('schema_version', ?)",
                (self._SCHEMA_VERSION,),
            )
            self._migrate_legacy_json(connection)

    @staticmethod
    def _indexed_text(record: MemoryRecord) -> str:
        return " ".join(terms(search_text(record), index=True))

    def _migrate_legacy_json(self, connection: sqlite3.Connection) -> None:
        migrated = connection.execute(
            "SELECT value FROM memory_meta WHERE key = ?",
            (self._LEGACY_MIGRATION_KEY,),
        ).fetchone()
        if migrated is not None:
            return

        legacy_root = self.root / "scopes"
        if legacy_root.exists():
            for path in sorted(legacy_root.glob("*/*.json")):
                try:
                    record = MemoryRecord.model_validate_json(path.read_text("utf-8"))
                except (OSError, ValueError):
                    # A damaged legacy record must not make the whole provider
                    # unavailable. It remains on disk for manual recovery.
                    continue
                self._upsert_with_connection(connection, record)
        connection.execute(
            "INSERT INTO memory_meta(key, value) VALUES (?, 'complete')",
            (self._LEGACY_MIGRATION_KEY,),
        )

    def _upsert(self, record: MemoryRecord) -> bool:
        with closing(self._connect()) as connection, connection:
            return self._upsert_with_connection(connection, record)

    def _upsert_with_connection(
        self, connection: sqlite3.Connection, record: MemoryRecord
    ) -> bool:
        owner = scope_key(record.scope)
        exists = connection.execute(
            "SELECT payload_json FROM memory_records "
            "WHERE scope_key = ? AND memory_id = ?",
            (owner, record.memory_id),
        ).fetchone()
        if exists is not None:
            previous = MemoryRecord.model_validate_json(exists["payload_json"])
            record = record.model_copy(update={"created_at": previous.created_at})
        payload_json = record.model_dump_json()
        metadata_json = json.dumps(
            record.metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        indexed_text = self._indexed_text(record)
        connection.execute(
            """
            INSERT INTO memory_records(
                scope_key, memory_id, kind, metadata_json, payload_json,
                search_text, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope_key, memory_id) DO UPDATE SET
                kind = excluded.kind,
                metadata_json = excluded.metadata_json,
                payload_json = excluded.payload_json,
                search_text = excluded.search_text,
                created_at = excluded.created_at,
                updated_at = excluded.updated_at
            """,
            (
                owner,
                record.memory_id,
                record.kind,
                metadata_json,
                payload_json,
                indexed_text,
                record.created_at.isoformat(),
                record.updated_at.isoformat(),
            ),
        )
        connection.execute(
            "DELETE FROM memory_fts WHERE scope_key = ? AND memory_id = ?",
            (owner, record.memory_id),
        )
        connection.execute(
            "INSERT INTO memory_fts(scope_key, memory_id, search_text) VALUES (?, ?, ?)",
            (owner, record.memory_id, indexed_text),
        )
        return exists is None

    def _delete(self, memory_id: str, scope: MemoryScope) -> bool:
        owner = scope_key(scope)
        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                "DELETE FROM memory_records WHERE scope_key = ? AND memory_id = ?",
                (owner, memory_id),
            )
            connection.execute(
                "DELETE FROM memory_fts WHERE scope_key = ? AND memory_id = ?",
                (owner, memory_id),
            )
            return cursor.rowcount > 0

    def _get(self, memory_id: str, scope: MemoryScope) -> MemoryRecord | None:
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                "SELECT payload_json FROM memory_records "
                "WHERE scope_key = ? AND memory_id = ?",
                (scope_key(scope), memory_id),
            ).fetchone()
        return (
            MemoryRecord.model_validate_json(row["payload_json"])
            if row is not None
            else None
        )

    def _search(
        self, query: MemoryQuery, query_tokens: tuple[str, ...]
    ) -> list[tuple[MemoryRecord, float]]:
        identifiers = [word for word in query_tokens if word.startswith("0x")]
        joiner = " AND " if identifiers else " OR "
        match_query = joiner.join(f'"{word}"' for word in identifiers or query_tokens)
        # One common bigram can be accidental. Longer questions need only
        # two distinct hits, so conversational phrasing does not dilute recall.
        require_pair = len(query_tokens) >= 3 and all(
            "\u3400" <= word[0] <= "\u9fff" for word in query_tokens
        )
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(
                """
                SELECT records.payload_json, records.search_text, bm25(memory_fts) AS raw_score
                FROM memory_fts
                JOIN memory_records AS records
                  ON records.scope_key = memory_fts.scope_key
                 AND records.memory_id = memory_fts.memory_id
                WHERE memory_fts MATCH ? AND memory_fts.scope_key = ?
                ORDER BY raw_score ASC, records.updated_at DESC, records.memory_id
                """,
                (match_query, scope_key(query.scope)),
            )

            matches: list[tuple[MemoryRecord, float]] = []
            allowed_kinds = set(query.kinds)
            for row in rows:
                if require_pair and len(set(row["search_text"].split()).intersection(query_tokens)) < 2:
                    continue
                record = MemoryRecord.model_validate_json(row["payload_json"])
                if allowed_kinds and record.kind not in allowed_kinds:
                    continue
                if query.metadata and not all(
                    record.metadata.get(key) == value
                    for key, value in query.metadata.items()
                ):
                    continue
                # SQLite FTS5 returns better BM25 matches as more-negative values.
                matches.append((record, max(0.0, -float(row["raw_score"]))))
                if len(matches) >= query.limit:
                    break
        return matches

    def _record_count(self) -> int:
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM memory_records"
            ).fetchone()
        return int(row["count"] if row is not None else 0)
