"""Bounded Run-local FTS index. Workspace contents only arrive through the sandbox."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import PurePosixPath

from sagents.v2.concurrency import bounded_to_thread
from sagents.v2.runtime.execution.sandbox import FileOperation
from sagents.v2.tokenization import tokenize_bm25
from sagents.v2.tool.official.runtime import sandbox_denials_not_applied


async def scan_workspace(runtime, path, invocation, *, max_entries, excluded_dirs):
    path = runtime.virtual_path(path)
    intent = runtime._intent(invocation, FileOperation.LIST.value, path=path)
    with sandbox_denials_not_applied():
        return await runtime.sandbox.filesystem.scan_paths(
            path, intent=intent, grant=runtime._grant(intent),
            max_entries=max_entries, excluded_dirs=excluded_dirs,
        )

TEXT_SUFFIXES = frozenset({
    ".md", ".txt", ".rst", ".log", ".py", ".js", ".jsx", ".ts", ".tsx", ".json",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".sql", ".html", ".css", ".scss",
    ".go", ".rs", ".java", ".kt", ".c", ".h", ".cpp", ".hpp", ".sh", ".bash",
    ".zsh", ".xml", ".csv", ".tsv", ".vue", ".svelte", ".rb", ".php", ".swift",
})
TEXT_NAMES = frozenset({"readme", "dockerfile", "makefile", "license"})
EXCLUDED_DIRS = ("node_modules", "__pycache__", "venv", "dist", "build", "vendor", "coverage")


def chunks(text):
    """Keep line provenance, including files with a single very long line."""
    if not text:
        yield 1, 1, ""
        return
    parts, size, start = [], 0, 1
    end = 1
    for line_number, line in enumerate(text.splitlines(), 1):
        for offset in range(0, max(1, len(line)), 2000):
            part = line[offset:offset + 2000]
            if parts and (size + len(part) + 1 > 2000 or line_number - start >= 40):
                yield start, end, "\n".join(parts)
                parts, size = [], 0
            if not parts:
                start = line_number
            parts.append(part)
            size += len(part) + 1
            end = line_number
    if parts:
        yield start, end, "\n".join(parts)


class WorkspaceIndex:
    def __init__(self, runtime, config):
        self.runtime = runtime
        self.config = config
        self._indexed: tuple[dict[str, str], set[str]] = ({}, set())
        self._database: sqlite3.Connection | None = None
        self._row_ids: dict[str, list[int]] = {}
        self._lock = asyncio.Lock()
        self._database_lock = asyncio.Lock()
        self._closed = False

    async def search(self, query, limit, invocation):
        async with self._lock:
            if self._closed:
                raise RuntimeError("workspace memory index is closed")
            root = self.runtime.virtual_path(None)
            # Check READ even for warm caches; LIST alone cannot disclose content.
            try:
                await self.runtime.stat(root, invocation)
            except FileNotFoundError:
                # Some virtual filesystems have no directory entry for an empty
                # workspace. The signed READ check still precedes metadata scan.
                pass
            entries = await scan_workspace(
                self.runtime, root, invocation, max_entries=self.config.max_entries,
                excluded_dirs=EXCLUDED_DIRS,
            )
            selected, skipped, total = {}, 0, 0
            for entry in entries:
                path = PurePosixPath(entry.path)
                if path.suffix.lower() not in TEXT_SUFFIXES and path.name.lower() not in TEXT_NAMES:
                    continue
                if entry.size > self.config.max_file_bytes:
                    skipped += 1
                    continue
                total += entry.size
                selected[entry.path] = entry
                if len(selected) > self.config.max_files or total > self.config.max_total_bytes:
                    raise OverflowError("workspace memory exceeds max_files or max_total_bytes")

            previous_versions, previous_binary = self._indexed
            versions, updates, binary = {}, {}, set()
            for path, entry in selected.items():
                version = entry.version
                versions[path] = version
                if previous_versions.get(path) == version:
                    if path in previous_binary:
                        binary.add(path)
                    continue
                raw = await self.runtime.read_bytes(path, invocation)
                if len(raw) != entry.size:
                    raise ValueError("workspace file changed during search; retry the search")
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    text = None
                if text is None or "\x00" in text:
                    binary.add(path)
                    updates[path] = None
                else:
                    updates[path] = text

            hits = await bounded_to_thread(
                "memory-io", lambda: self._search(query, limit, versions, updates, binary),
                lock=self._database_lock,
            )
            return hits, {"indexed_files": len(selected) - len(binary),
                          "skipped_files": skipped + len(binary)}

    def _search(self, query, limit, versions, updates, binary):
        if self._database is None:
            self._database = sqlite3.connect(":memory:", check_same_thread=False)
            self._database.execute("""
                CREATE VIRTUAL TABLE chunks USING fts5(
                    path UNINDEXED, start_line UNINDEXED, end_line UNINDEXED,
                    content UNINDEXED, tokens, tokenize='unicode61'
                )
            """)
        database = self._database
        row_ids = dict(self._row_ids)
        removed = row_ids.keys() - versions.keys()
        with database:
            for path in (*removed, *updates):
                database.executemany("DELETE FROM chunks WHERE rowid = ?",
                                     ((row_id,) for row_id in row_ids.pop(path, ())))
            for path, text in updates.items():
                if text is None:
                    continue
                row_ids[path] = []
                for start, end, content in chunks(text):
                    tokens = " ".join(tokenize_bm25(path + "\n" + content))
                    cursor = database.execute("INSERT INTO chunks VALUES (?, ?, ?, ?, ?)",
                                              (path, start, end, content, tokens))
                    row_ids[path].append(cursor.lastrowid)
        self._row_ids = row_ids
        # Publish with the committed transaction even if its async caller was
        # cancelled. The next worker reconciles against the actual indexed rows.
        self._indexed = versions, binary
        tokens = tuple(dict.fromkeys(tokenize_bm25(query)))
        if not tokens:
            return []
        match = " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)
        rows = database.execute("""
            SELECT path, start_line, end_line, content, -bm25(chunks) AS score
            FROM chunks WHERE chunks MATCH ? ORDER BY bm25(chunks), path, start_line
        """, (match,))
        hits, seen, maximum = [], set(), None
        for path, start, end, content, score in rows:
            if path in seen:
                continue
            seen.add(path)
            maximum = maximum or score or 1.0
            hits.append({"memory_type": "workspace", "path": path,
                         "start_line": start, "end_line": end, "content": content,
                         "score": score / maximum, "reason": "bm25"})
            if len(hits) == limit:
                break
        rows.close()
        return hits

    async def close(self):
        async with self._lock:
            self._closed = True
            await bounded_to_thread("memory-io", self._close, lock=self._database_lock)
            self._indexed = {}, set()
            self._row_ids.clear()

    def _close(self):
        if self._database is not None:
            self._database.close()
            self._database = None
