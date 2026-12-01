"""Structured memory beside the official database in the host memory root."""
import asyncio
import sqlite3
import os
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from sagents.v2.memory.plugins.managed_sqlite.store import ManagedMemoryStore


@dataclass(frozen=True)
class SQLiteResult:
    rows: list
    affected: int


DATABASE_FILENAME = "semantic-memory.sqlite3"


def database_path(root):
    return Path(root).expanduser().resolve() / DATABASE_FILENAME


def prepare_managed_schema(root):
    """Publish a complete new database atomically, without replacing a winner."""
    path = database_path(root)
    if path.exists() or path.is_symlink():
        raise FileExistsError(path)
    descriptor, temporary = tempfile.mkstemp(prefix=".semantic-memory-", suffix=".sqlite3", dir=path.parent)
    os.close(descriptor)
    try:
        with closing(sqlite3.connect(temporary)) as db:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE managed_schema (version INTEGER PRIMARY KEY CHECK(version=1));
                INSERT INTO managed_schema VALUES(1);
                CREATE TABLE managed_admissions (
                    actor_key TEXT NOT NULL, intent_key TEXT NOT NULL, request_hash TEXT NOT NULL, marker TEXT NOT NULL,
                    PRIMARY KEY(actor_key,intent_key)
                );
                CREATE TABLE managed_deletions (
                    namespace TEXT NOT NULL, deletion_token TEXT PRIMARY KEY, session_key TEXT NOT NULL, session TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending','rollback'))
                );
                CREATE INDEX managed_deletions_pending ON managed_deletions(namespace,deletion_token);
                CREATE INDEX managed_deletions_session ON managed_deletions(session_key);
                CREATE TABLE managed_scopes (scope_key TEXT PRIMARY KEY, revision INTEGER NOT NULL, generation INTEGER NOT NULL);
                CREATE TABLE managed_records (
                    scope_key TEXT NOT NULL, memory_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    payload TEXT NOT NULL, search_text TEXT NOT NULL, status TEXT NOT NULL, expires_at TEXT,
                    PRIMARY KEY(scope_key, memory_id)
                );
                CREATE INDEX managed_profile ON managed_records(scope_key,status,
                    (json_extract(payload,'$.kind')='preference') DESC,json_extract(payload,'$.updated_at') DESC,memory_id);
                CREATE VIRTUAL TABLE managed_fts USING fts5(search_text, tokenize='unicode61');
                CREATE TRIGGER managed_records_insert AFTER INSERT ON managed_records BEGIN
                    INSERT INTO managed_fts(rowid, search_text) VALUES(new.rowid,new.search_text);
                END;
                CREATE TRIGGER managed_records_delete AFTER DELETE ON managed_records BEGIN
                    DELETE FROM managed_fts WHERE rowid=old.rowid;
                END;
                CREATE TRIGGER managed_records_update AFTER UPDATE OF search_text ON managed_records
                WHEN old.search_text IS NOT new.search_text BEGIN
                    UPDATE managed_fts SET search_text=new.search_text WHERE rowid=new.rowid;
                END;
                CREATE TABLE managed_receipts (
                    scope_key TEXT NOT NULL, intent_key TEXT NOT NULL, payload_hash TEXT NOT NULL, receipt TEXT NOT NULL,
                    PRIMARY KEY(scope_key,intent_key)
                );
                CREATE TABLE managed_barriers (scope_key TEXT NOT NULL, source_key TEXT NOT NULL, PRIMARY KEY(scope_key,source_key));
                CREATE TABLE managed_staged (
                    scope_key TEXT NOT NULL, scope_json TEXT NOT NULL, run_id TEXT NOT NULL, source TEXT NOT NULL, intent_key TEXT NOT NULL, payload_hash TEXT NOT NULL,
                    mutation TEXT, scope_revision INTEGER NOT NULL, generation INTEGER NOT NULL, state TEXT NOT NULL,
                    PRIMARY KEY(scope_key,intent_key)
                );
                CREATE UNIQUE INDEX managed_staged_memory ON managed_staged(scope_key,run_id,json_extract(mutation,'$.memory_id')) WHERE state='pending';
                CREATE TABLE managed_tasks (
                    scope_key TEXT NOT NULL, scope_json TEXT NOT NULL, root_scope_key TEXT NOT NULL,
                    source_key TEXT NOT NULL, origin_key TEXT NOT NULL, root_authority_key TEXT NOT NULL,
                    session_barrier_key TEXT NOT NULL,root_barrier_key TEXT NOT NULL,source TEXT NOT NULL,
                    state TEXT NOT NULL, owner TEXT NOT NULL DEFAULT '', token INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0, lease_until REAL NOT NULL DEFAULT 0,
                    available_at REAL NOT NULL DEFAULT 0, generation INTEGER NOT NULL,
                    PRIMARY KEY(scope_key,source_key)
                );
                CREATE INDEX managed_tasks_ready ON managed_tasks(scope_key,state,available_at,lease_until);
                CREATE INDEX managed_tasks_roots ON managed_tasks(root_scope_key,state);
                COMMIT;
                """)
        os.link(temporary, path)
    finally:
        Path(temporary).unlink()


class ManagedSQLiteClient:
    conflict_errors = (sqlite3.IntegrityError,)

    def __init__(self, path):
        self.path = Path(path).absolute()
        if not self.path.is_file() or self.path.is_symlink():
            raise RuntimeError("managed memory database must be a regular file")
        with self.connect() as db:
            try:
                if db.execute("SELECT version FROM managed_schema").fetchall() != [(1,)]:
                    raise ValueError("unsupported managed schema version")
                required = {
                    "managed_schema", "managed_admissions", "managed_deletions", "managed_deletions_pending", "managed_deletions_session", "managed_scopes", "managed_records", "managed_fts", "managed_profile",
                    "managed_records_insert", "managed_records_update", "managed_records_delete",
                    "managed_receipts", "managed_barriers", "managed_staged", "managed_staged_memory", "managed_tasks", "managed_tasks_ready", "managed_tasks_roots",
                }
                existing = {row[0] for row in db.execute("SELECT name FROM sqlite_schema")}
                if not required <= existing:
                    raise ValueError("incomplete managed schema")
                db.execute("SELECT payload FROM managed_records LIMIT 0")
                db.execute("SELECT source,root_authority_key,session_barrier_key,root_barrier_key FROM managed_tasks LIMIT 0")
                db.execute("SELECT source,scope_json FROM managed_staged LIMIT 0")
                db.execute("SELECT actor_key,intent_key,request_hash,marker FROM managed_admissions LIMIT 0")
                db.execute("SELECT namespace,deletion_token,session_key,session,state FROM managed_deletions LIMIT 0")
                db.execute("SELECT rowid FROM managed_fts LIMIT 0")
            except (sqlite3.Error, ValueError) as exc:
                raise RuntimeError("invalid managed memory schema version 1") from exc

    def connect(self):
        return sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=10)

    async def execute(self, sql, args=(), *, rows=False):
        return (await self.transaction((sql, args, rows)))[0]

    async def transaction(self, *statements):
        def run():
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                results = []
                for sql, args, rows in statements:
                    cursor = db.execute(sql, args)
                    results.append(SQLiteResult(cursor.fetchall() if rows else [], cursor.rowcount))
                return results
        return await asyncio.to_thread(run)

    async def close(self):
        pass  # Connections are scoped to operations, never retained by workers.


class ManagedSQLiteMemoryProvider(ManagedMemoryStore):
    plugin_id = "sage.memory.managed-sqlite"
    name = "Managed SQLite memory"
    description = "Dedicated structured memory with CAS, FTS and fenced durable learning tasks."

    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()
        self.path = self.root / DATABASE_FILENAME
        self.root.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            try:
                prepare_managed_schema(self.root)
            except FileExistsError:
                pass  # Another process atomically published the complete database.
        super().__init__(ManagedSQLiteClient(self.path))
