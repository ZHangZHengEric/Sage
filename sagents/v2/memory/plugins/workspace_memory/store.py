"""One SQLite WAL per authorized workspace. Only the maintenance worker writes."""

from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3

from sagents.v2.tokenization import tokenize_bm25
from .documents import chunks


def prepare(path, raw):
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return []
    if "\x00" in text:
        return []
    return [(path, start, end, content, " ".join(tokenize_bm25(path + "\n" + content)))
            for start, end, content in chunks(text)]


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def write(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def initialize(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS state (epoch INTEGER, status TEXT);
                INSERT INTO state SELECT 0, 'building' WHERE NOT EXISTS (SELECT 1 FROM state);
                CREATE TABLE IF NOT EXISTS files (
                    job INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE,
                    version TEXT, size INTEGER, status TEXT, first_row INTEGER, last_row INTEGER
                );
                CREATE INDEX IF NOT EXISTS queue ON files(status, job);
                CREATE TABLE IF NOT EXISTS totals (
                    status TEXT PRIMARY KEY, n INTEGER NOT NULL, bytes INTEGER NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS counted AFTER INSERT ON files BEGIN
                    INSERT INTO totals VALUES(new.status,1,new.size)
                    ON CONFLICT(status) DO UPDATE SET n=n+1, bytes=bytes+new.size;
                END;
                CREATE TRIGGER IF NOT EXISTS removed AFTER DELETE ON files BEGIN
                    UPDATE totals SET n=n-1,bytes=bytes-old.size WHERE status=old.status;
                END;
                CREATE TRIGGER IF NOT EXISTS reclassified AFTER UPDATE OF status ON files BEGIN
                    UPDATE totals SET n=n-1,bytes=bytes-old.size WHERE status=old.status;
                    INSERT INTO totals VALUES(new.status,1,new.size)
                    ON CONFLICT(status) DO UPDATE SET n=n+1, bytes=bytes+new.size;
                END;
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
                    path UNINDEXED, start_line UNINDEXED, end_line UNINDEXED,
                    content UNINDEXED, tokens, tokenize='unicode61'
                );
                COMMIT;
            """)

    def snapshot(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT epoch,status FROM state").fetchone()

    def plan(self, epoch, changes, config, *, full):
        """CAS against the snapshot taken BEFORE metadata I/O, including deletions."""
        with self.write() as db:
            if db.execute("SELECT epoch FROM state").fetchone()[0] != epoch:
                return False
            if full:
                for path, in db.execute("SELECT path FROM files"):
                    changes.setdefault(path, None)
            else:
                # A directory removal or move may arrive without child events.
                # Range lookup uses the unique path index, including literal %/_.
                for prefix, entry in list(changes.items()):
                    if entry is None:
                        for path, in db.execute("SELECT path FROM files WHERE path>=? AND path<?",
                                                (prefix + "/", prefix + "0")):
                            changes.setdefault(path, None)
            for path, entry in changes.items():
                old = db.execute("SELECT version, first_row, last_row, status FROM files WHERE path=?", (path,)).fetchone()
                if old is not None:
                    if entry and entry.version == old[0] and old[3] != "retry":
                        continue
                    if old[1] is not None:
                        db.execute("DELETE FROM chunks WHERE rowid BETWEEN ? AND ?", old[1:3])
                    db.execute("DELETE FROM files WHERE path=?", (path,))
                if entry:
                    status = "large" if entry.size > config.max_file_bytes else "pending"
                    db.execute("INSERT INTO files(path,version,size,status) VALUES(?,?,?,?)",
                               (path, entry.version, entry.size, status))
            count, size = db.execute("SELECT total(n),total(bytes) FROM totals WHERE status!='large'").fetchone()
            if count > config.max_files or size > config.max_total_bytes:
                raise OverflowError("workspace memory exceeds max_files or max_total_bytes")
            db.execute("UPDATE state SET epoch=epoch+1, status='ready'")
            return True

    def overflow(self, epoch):
        with self.write() as db:
            db.execute("UPDATE state SET status='over_quota', epoch=epoch+1 WHERE epoch=?", (epoch,))

    def pending(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("""SELECT job,path,version,size FROM files
                                 WHERE status='pending' ORDER BY job DESC LIMIT 24""").fetchall()

    def publish(self, batch):
        with self.write() as db:
            for job, rows in batch:
                # AUTOINCREMENT never reuses a deleted job, even across restarts
                # or when a file is restored with the same opaque version.
                if not db.execute("SELECT 1 FROM files WHERE job=? AND status='pending'", (job,)).fetchone():
                    continue
                if rows is None:
                    db.execute("UPDATE files SET status='retry' WHERE job=?", (job,))
                elif rows:
                    db.executemany("INSERT INTO chunks VALUES(?,?,?,?,?)", rows)
                    last = db.execute("SELECT last_insert_rowid()").fetchone()[0]
                    db.execute("UPDATE files SET status='indexed', first_row=?, last_row=? WHERE job=?",
                               (last - len(rows) + 1, last, job))
                else:
                    db.execute("UPDATE files SET status='binary' WHERE job=?", (job,))

    def search(self, query, limit):
        empty = {"indexed_files": 0, "skipped_files": 0, "status": "building"}
        try:
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=0.01)) as db:
                db.execute("BEGIN")
                status = db.execute("SELECT status FROM state").fetchone()[0]
                if status != "ready":
                    return [], {**empty, "status": status}
                counts = dict(db.execute("SELECT status,n FROM totals"))
                scan = {"indexed_files": counts.get("indexed", 0),
                        "skipped_files": counts.get("binary", 0) + counts.get("large", 0) + counts.get("retry", 0),
                        "status": "building" if counts.get("pending") else "ready"}
                tokens = dict.fromkeys(tokenize_bm25(query))
                if not tokens:
                    return [], scan
                match = " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)
                rows = db.execute("""
                    SELECT path,start_line,end_line,content,-rank FROM chunks
                    WHERE chunks MATCH ? ORDER BY rank
                """, (match,))
                hits, seen, maximum = [], set(), None
                for path, start, end, content, score in rows:
                    if path in seen:
                        continue
                    seen.add(path)
                    maximum = maximum or score or 1.0
                    version, size = db.execute("SELECT version,size FROM files WHERE path=?", (path,)).fetchone()
                    hits.append(({"memory_type": "workspace", "path": path,
                                  "start_line": start, "end_line": end, "content": content,
                                  "score": score / maximum, "reason": "bm25"}, version, size))
                    if len(hits) >= limit:
                        break
                return hits, scan
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc) or "unable to open" in str(exc) or "locked" in str(exc):
                return [], empty
            raise
