"""Read workspace files and build temporary downloads without following symlinks."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import os
import hashlib
import json
from urllib.parse import quote
from pathlib import Path, PurePosixPath
import stat
from tempfile import SpooledTemporaryFile
from zipfile import ZipFile, ZIP_DEFLATED

MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 20000


def relative_path(value: str) -> PurePosixPath:
    # UI tree entries remain relative. Also accept paths returned by Server
    # tools; resolve the mount alias only within the already authorized root.
    if value == "/workspace":
        value = ""
    elif value.startswith("/workspace/"):
        value = value[len("/workspace/"):]
    path = PurePosixPath(value or ".")
    if path.is_absolute() or ".." in path.parts or "\\" in value or "\0" in value:
        raise ValueError("invalid workspace path")
    return path


@contextmanager
def open_entry(root: Path, path: PurePosixPath, *, exact_prefix_parts: int = 0,
               directory_only: bool = False):
    """Open each component relative to its parent fd; reject symlink swaps."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for index, part in enumerate(path.parts):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if directory_only or index < len(path.parts) - 1:
                flags |= os.O_DIRECTORY
            child = os.open(part, flags, dir_fd=fd)
            if index < exact_prefix_parts:
                try:
                    opened = os.fstat(child)
                    with os.scandir(fd) as entries:
                        # Case-insensitive filesystems may resolve a different
                        # tenant's spelling. Verify the name and opened inode.
                        if not any(
                            entry.name == part
                            and os.path.samestat(entry.stat(follow_symlinks=False), opened)
                            for entry in entries
                        ):
                            raise FileNotFoundError("workspace identity not found")
                except BaseException:
                    os.close(child)
                    raise
            os.close(fd)
            fd = child
        if not (stat.S_ISDIR(os.fstat(fd).st_mode) or stat.S_ISREG(os.fstat(fd).st_mode)):
            raise ValueError("unsupported file type")
        yield fd
    finally:
        os.close(fd)


def list_directory(root: Path, value: str) -> list[dict]:
    path = relative_path(value)
    with open_entry(root, path) as fd:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise NotADirectoryError(value)
        items = []
        with os.scandir(fd) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    continue
                items.append({
                    "name": entry.name, "path": (path / entry.name).as_posix(),
                    "is_directory": stat.S_ISDIR(info.st_mode), "size": info.st_size,
                    "modified_at": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(),
                })
                if len(items) > MAX_ARCHIVE_ENTRIES:
                    raise OverflowError("too many files in directory")
        return sorted(items, key=lambda item: (not item["is_directory"], item["name"].casefold()))


class ArchiveBytesExceeded(OverflowError):
    """The sum of included regular file sizes exceeds the archive budget."""


class ArchiveEntriesExceeded(OverflowError):
    """The file and directory count exceeds the archive budget."""


def check_archive_limits(entries: int, size: int, max_entries: int, max_bytes: int):
    if entries > max_entries:
        raise ArchiveEntriesExceeded("too many workspace entries")
    if size > max_bytes:
        raise ArchiveBytesExceeded("workspace exceeds byte limit")


class SnapshotChangedError(ValueError):
    """The workspace changed while a download was being assembled."""


def workspace_version(root: Path, value: str, *, max_bytes: int = MAX_ARCHIVE_BYTES,
                      max_entries: int = MAX_ARCHIVE_ENTRIES,
                      exclude_root_entry: str | None = None) -> dict:
    """Hash bounded actual file contents without compression or a temporary ZIP.

    A second metadata walk fences replacements and writes occurring after a file
    was hashed. Timestamps are consistency checks, never content identity.
    """
    path = relative_path(value)
    signatures, contents = {}, {}
    total = [0, 0]
    scanned = [0]

    def signature(info):
        return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                info.st_mtime_ns, info.st_ctime_ns)

    def scan(fd, prefix, hashing, excluded=None):
        opened = os.fstat(fd)
        scanned[0] += 1
        if scanned[0] > max_entries:
            raise ArchiveEntriesExceeded("too many workspace entries")
        result = {prefix: signature(opened)}
        if stat.S_ISDIR(opened.st_mode):
            if hashing:
                total[0] += 1
                if total[0] > max_entries:
                    raise ArchiveEntriesExceeded("too many workspace entries")
            for name in sorted(os.listdir(fd)):
                if name == excluded:
                    continue
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                    continue
                child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                try:
                    result.update(scan(child, prefix + "/" + name, hashing))
                finally:
                    os.close(child)
        elif hashing:
            total[0] += 1
            total[1] += opened.st_size
            check_archive_limits(total[0], total[1], max_entries, max_bytes)
            digest = hashlib.sha256()
            remaining = opened.st_size
            with os.fdopen(os.dup(fd), "rb") as source:
                while remaining:
                    chunk = source.read(min(remaining, 1 << 20))
                    if not chunk:
                        break
                    digest.update(chunk)
                    remaining -= len(chunk)
            if remaining:
                raise SnapshotChangedError("file changed while inspecting workspace")
            contents[prefix.lstrip("/")] = digest.digest()
        if signature(os.fstat(fd)) != signature(opened):
            raise SnapshotChangedError("workspace changed while inspecting contents")
        return result

    with open_entry(root, path) as fd:
        signatures = scan(fd, "", True, exclude_root_entry)
        scanned[0] = 0
        if scan(fd, "", False, exclude_root_entry) != signatures:
            raise SnapshotChangedError("workspace changed while inspecting contents")
    digest = hashlib.sha256()
    for name, content in sorted(contents.items()):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(content)
    return {"version": digest.hexdigest(), "files": len(contents), "bytes": total[1]}


def prepare_download(root: Path, value: str, *, archive_name: str = "workspace",
                     max_bytes: int = MAX_ARCHIVE_BYTES, max_entries: int = MAX_ARCHIVE_ENTRIES,
                     exclude_root_entry: str | None = None, file_only: bool = False,
                     exact_prefix_parts: int = 0):
    path = relative_path(value)
    output = SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
    try:
        with open_entry(root, path, exact_prefix_parts=exact_prefix_parts) as fd:
            opened = os.fstat(fd)
            if file_only and (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1):
                raise ValueError("workspace path must name a regular file")
            if stat.S_ISREG(opened.st_mode):
                if opened.st_size > max_bytes:
                    raise ArchiveBytesExceeded("file is too large to download")
                with os.fdopen(os.dup(fd), "rb") as source:
                    remaining = opened.st_size
                    while remaining:
                        chunk = source.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            break
                        output.write(chunk)
                        remaining -= len(chunk)
                after = os.fstat(fd)
                if (remaining or opened.st_size != after.st_size
                        or opened.st_mtime_ns != after.st_mtime_ns
                        or opened.st_ctime_ns != after.st_ctime_ns):
                    raise SnapshotChangedError("file changed while creating workspace snapshot")
                filename = path.name
            else:
                filename = f"{path.name or archive_name}.zip"
                total = [0, 0]
                with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
                    _archive_directory(fd, archive, path.name or archive_name, total,
                                       max_bytes=max_bytes, max_entries=max_entries,
                                       exclude_entry=exclude_root_entry)
        output.seek(0)
        return output, filename
    except BaseException:
        output.close()
        raise


def _archive_directory(fd: int, archive: ZipFile, prefix: str, total: list[int],
                       *, max_bytes: int = MAX_ARCHIVE_BYTES,
                       max_entries: int = MAX_ARCHIVE_ENTRIES,
                       exclude_entry: str | None = None):
    total[0] += 1
    if total[0] > max_entries:
        raise ArchiveEntriesExceeded("too many workspace entries")
    archive.writestr(f"{prefix}/", b"")
    with os.scandir(fd) as entries:
        for entry in entries:
            if entry.name == exclude_entry:
                continue
            info = entry.stat(follow_symlinks=False)
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                continue
            child = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            try:
                opened = os.fstat(child)
                name = f"{prefix}/{entry.name}"
                if stat.S_ISDIR(opened.st_mode):
                    _archive_directory(child, archive, name, total,
                                       max_bytes=max_bytes, max_entries=max_entries)
                elif stat.S_ISREG(opened.st_mode):
                    total[0] += 1
                    total[1] += opened.st_size
                    check_archive_limits(total[0], total[1], max_entries, max_bytes)
                    with os.fdopen(os.dup(child), "rb") as source, archive.open(name, "w") as target:
                        # Reject files changed during this snapshot; the caller
                        # may retry after the Agent finishes writing.
                        remaining = opened.st_size
                        while remaining:
                            chunk = source.read(min(remaining, 1024 * 1024))
                            if not chunk:
                                break
                            target.write(chunk)
                            remaining -= len(chunk)
                    after = os.fstat(child)
                    if (remaining or opened.st_size != after.st_size
                            or opened.st_mtime_ns != after.st_mtime_ns
                            or opened.st_ctime_ns != after.st_ctime_ns):
                        raise SnapshotChangedError("file changed while creating workspace snapshot")
            finally:
                os.close(child)


def prepare_session_export(session_id: str, run_ids: set[str], evidence: dict | None = None):
    """Package observation evidence; the Run allowlist contains no business state."""
    from sagents.v2.runtime.observability import redact_evidence as redact

    evidence = evidence or {"models": [], "logs": [], "unavailable": True}
    raw_models = bool(evidence.get("raw_model_evidence"))
    if raw_models:
        models = evidence.get("models", [])
        evidence = redact({key: value for key, value in evidence.items() if key != "models"})
        evidence["models"] = models
    else:
        evidence = redact(evidence)
    pending_writes = bool(evidence.get("pending_writes"))
    name = quote(session_id, safe="")
    if name in {"", ".", ".."}:
        raise ValueError("invalid Session id")
    output = SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
    total = 0
    encoder = json.JSONEncoder(ensure_ascii=False, indent=2)
    chunk_size = 64 * 1024
    try:
        with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:

            def write_json(path, value):
                nonlocal total
                if len(archive.filelist) >= MAX_ARCHIVE_ENTRIES:
                    raise OverflowError("Session is too large to archive")
                buffer = bytearray()
                with archive.open(f"{name}/{path}", "w") as entry:
                    for part in encoder.iterencode(value):
                        for offset in range(0, len(part), chunk_size):
                            encoded = part[offset:offset + chunk_size].encode()
                            total += len(encoded)
                            if total > MAX_ARCHIVE_BYTES:
                                raise OverflowError("Session is too large to archive")
                            buffer.extend(encoded)
                            if len(buffer) >= chunk_size:
                                entry.write(buffer)
                                buffer.clear()
                    if buffer:
                        entry.write(buffer)

            tools = evidence.get("tools", [])
            failures = evidence.get("failures", [])
            models = sorted(evidence.get("models", []), key=lambda row: (row.get("started_at", ""), row.get("request_id", "")))
            requests_index = []
            for sequence, row in enumerate(models, 1):
                row["sequence"] = sequence
                requests_index.append({key: row.get(key) for key in (
                    "sequence", "run_id", "request_id", "step_id", "purpose", "started_at", "completed_at", "status",
                    "evidence_source", "request_format", "truncated", "evidence_expired",
                    "evidence_expired_reason", "evidence_unavailable"
                )} | {"path": "models.json", "model_index": sequence - 1})
            write_json("requests/index.json", requests_index)
            captured_ids = {row.get("request_id") for row in models}
            expected_ids = {row.get("request_id") for row in evidence.get("logs", [])
                            if row.get("event") == "model.request.started" and row.get("request_id")}
            expected_ids.update(evidence.get("model_request_ids", []))
            missing_requests = sorted(expected_ids - captured_ids)
            projected = [row["request_id"] for row in models if row.get("evidence_source") in {"trace_projection", "mixed"}]
            expired = [row["request_id"] for row in models if row.get("evidence_expired")]
            missing_streams = [row.get("request_id") for row in models if not row.get("stream", {}).get("wire_capture_available")]
            logs = evidence.get("logs", [])
            incomplete_requests = [
                row.get("request_id") for row in models
                if row.get("truncated") or row.get("request") is None
                or (row.get("status") == "completed" and row.get("response") is None)
                or row.get("status") == "started"
            ]
            partial_models = projected or missing_requests or pending_writes or incomplete_requests
            partial_logs = evidence.get("dropped_logs", 0) or evidence.get("logs_complete") is False or pending_writes or any(row.get("truncated") for row in logs)
            dropped_streams = sum(row.get("stream", {}).get("dropped_wire_events", 0) +
                                  row.get("stream", {}).get("dropped_normalized_events", 0) for row in models)
            incomplete_streams = [row.get("request_id") for row in models if row.get("stream", {}).get("complete") is False]
            availability = {
                "models": {"status":"not_captured" if not models else "partial" if partial_models else "available",
                           "trace_projected_request_ids":projected,
                           "reason":"Full diagnostic content expired under the retention or storage budget policy." if expired else "Normalized trace content is exported when dedicated diagnostics were not captured; it is not a raw provider request." if projected else None},
                "logs": {"status":"not_captured" if not logs else "partial" if partial_logs else "available",
                         "reason":None if logs else "No full diagnostic log records were captured for this Session; timing spans are not full logs."},
                "raw_model_streams": {"status":"not_captured" if not models or len(missing_streams) == len(models) else "partial" if missing_streams or dropped_streams or incomplete_streams or pending_writes else "available",
                                      "reason":"SDK wire events cannot be reconstructed from model responses or timing records." if missing_streams or not models else None},
                "failures": {"status":"available" if failures else "none_observed",
                             "reason":None if failures else "No tool failures were observed in the exported evidence."},
            }
            write_json("models.json", models)
            write_json("logs.json", evidence.get("logs", []))
            if "traces" in evidence:
                write_json("traces.json", evidence["traces"])
            write_json("tools.json", tools)
            write_json("failures.json", failures)
            write_json(
                "manifest.json",
                {
                    "format_version": "sage.session-diagnostic-bundle/v3",
                    "session_id": session_id,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "redacted": not raw_models,
                    "model_evidence_redacted_on_export": not raw_models,
                    "diagnostic_source": evidence.get("source", "local"),
                    "capture_modes": evidence.get("capture_modes", ["unknown"]),
                    "evidence_availability": availability,
                    "external_traces_truncated": evidence.get("truncated", False),
                    "raw_model_streams_available": evidence.get("raw_model_streams_available", any(
                        row.get("stream", {}).get("wire_capture_available") for row in models
                    )),
                    "restorable_backup": False,
                    "diagnostic_storage_available": not evidence.get(
                        "unavailable", False
                    ),
                    "run_ids": sorted(run_ids),
                    "model_records": len(models),
                    "expired_model_request_ids": expired,
                    "model_request_ids_missing": missing_requests,
                    "model_request_coverage": "external_traces_only" if "traces" in evidence else ("incomplete" if not models or partial_models or evidence.get("dropped_logs", 0) or evidence.get("unavailable") else "matched_captured_start_logs"),
                    "unfinished_model_request_ids": [row.get("request_id") for row in models if row.get("status") == "started"],
                    "stream_evidence_missing_for_requests": [row.get("request_id") for row in models if not row.get("stream", {}).get("wire_capture_available")],
                    "stream_evidence_incomplete_for_requests": incomplete_streams,
                    "diagnostic_evidence_gaps": evidence.get("evidence_gaps", []),
                    "raw_capture_statistics": evidence.get("raw_capture_statistics", {}),
                    "trace_export_statistics": evidence.get("trace_export_statistics", {}),
                    "stream_events_dropped": sum(row.get("stream", {}).get("dropped_wire_events", 0) + row.get("stream", {}).get("dropped_normalized_events", 0) for row in models),
                    "log_records": len(evidence.get("logs", [])),
                    "tool_records": len(tools),
                    "tool_results_available": evidence.get("tool_results_available", False),
                    "tool_results_missing": [
                        {"run_id": row["run_id"], "tool_call_id": row["tool_call_id"]}
                        for row in tools if not row.get("result_available")
                    ],
                    "tool_failures": len(failures),
                    "tool_failures_without_stack_trace": [
                        {"run_id": row["run_id"], "tool_call_id": row["tool_call_id"]}
                        for row in failures if not row["stack_trace_available"]
                    ],
                    "truncated_model_records": sum(
                        bool(row.get("truncated")) for row in evidence.get("models", [])
                    ),
                    "truncated_log_records": sum(
                        bool(row.get("truncated")) for row in evidence.get("logs", [])
                    ),
                    "dropped_logs": evidence.get("dropped_logs", 0),
                    "logs_complete": evidence.get("logs_complete"),
                    "expected_log_records": evidence.get("expected_log_records"),
                    "diagnostic_writes_pending": pending_writes,
                    "capture_failures_since_start": evidence.get(
                        "capture_failures_since_start", 0
                    ),
                    "models_missing_for_runs": sorted(
                        run_ids
                        - {row.get("run_id") for row in evidence.get("models", [])}
                    ),
                    "logs_missing_for_runs": sorted(
                        run_ids
                        - {row.get("run_id") for row in evidence.get("logs", [])}
                    ),
                    "limitations": [
                        "Historical evidence not captured before diagnostics were enabled is unavailable.",
                        "Model responses are normalized; stream.wire_events contains SDK-decoded provider events when capture is available, not HTTP bytes. requests/index.json references attempts by zero-based index in models.json.",
                        "Only logs with an exact Session and Run association are included.",
                        "Model evidence is exported as stored and may contain credentials; legacy records may already have been redacted."
                        if raw_models else "Credential fields and recognizable inline secrets are redacted.",
                        "Observation delivery is asynchronous and best effort; missing records are not reconstructed from business state.",
                    ],
                },
            )
        output.seek(0)
        return output, f"{name}-diagnostics.zip"
    except BaseException:
        output.close()
        raise
