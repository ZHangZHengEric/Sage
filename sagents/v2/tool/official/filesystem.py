"""Decorator-backed V2 workspace file and code-search tools."""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Literal, cast

from sagents.v2.contracts.errors import (
    ErrorCategory,
    RuntimeErrorInfo,
    SageV2Error,
    exception_diagnostic_message,
)
from sagents.v2.contracts.items import JsonBlock
from sagents.v2.contracts.principals import RequestContext
from sagents.v2.tool import (
    ReconcileResult,
    ReconcileState,
    SideEffectLevel,
    ToolCall,
    ToolExecutionResult,
    ToolInvocation,
    tool,
)
from sagents.v2.tool.official.runtime import OfficialToolRuntime
from sagents.v2.package.strict_yaml import load_unique_yaml


_FILE_UPDATE_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "file_path": {"type": "string"},
        "operations": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "update_mode": {
                        "type": "string",
                        "enum": ["search_replace", "line_range"],
                    },
                    "search_pattern": {"type": "string"},
                    "replacement": {"type": "string"},
                    "replace_all": {"type": "boolean", "default": False},
                    "start_line": {
                        "type": "integer",
                        "minimum": 1,
                        "description": (
                            "Inclusive 1-based start line; same numbers as file_read"
                        ),
                    },
                    "end_line": {
                        "type": "integer",
                        "minimum": 1,
                        "description": (
                            "Inclusive 1-based end line; same numbers as file_read"
                        ),
                    },
                },
                "required": ["update_mode", "replacement"],
                "additionalProperties": False,
            },
        },
        "session_id": {"type": ["string", "null"], "default": None},
    },
    "required": ["file_path", "operations"],
    "additionalProperties": False,
}


def _apply_one_line_range(
    content: str, operation: dict[str, Any], index: int
) -> tuple[str, int]:
    start = operation.get("start_line")
    end = operation.get("end_line")
    replacement = operation.get("replacement")
    if (
        not isinstance(start, int)
        or not isinstance(end, int)
        or start < 1
        or end < start
    ):
        raise ValueError(f"operation {index}: invalid 1-based inclusive line range")
    assert isinstance(replacement, str)
    lines = content.splitlines(keepends=True)
    if end > len(lines):
        raise ValueError(f"operation {index}: line range is outside file")
    start_index = start - 1
    segment = "".join(lines[start_index:end])
    if replacement and not replacement.endswith(("\n", "\r")):
        if segment.endswith("\r\n"):
            replacement += "\r\n"
        elif segment.endswith(("\n", "\r")):
            replacement += segment[-1]
    lines[start_index:end] = [replacement]
    return "".join(lines), int(segment != replacement)


def _apply_one_search_replace(
    content: str, operation: dict[str, Any], index: int
) -> tuple[str, int]:
    pattern = operation.get("search_pattern")
    replacement = operation.get("replacement")
    if not isinstance(pattern, str) or not pattern:
        raise ValueError(f"operation {index}: search_pattern is required")
    assert isinstance(replacement, str)
    replace_all = bool(operation.get("replace_all", False))
    literal_count = content.count(pattern)
    if literal_count:
        if literal_count > 1 and not replace_all:
            raise ValueError(
                f"operation {index}: search_pattern matched multiple times"
            )
        count = literal_count if replace_all else 1
        return content.replace(pattern, replacement, -1 if replace_all else 1), count
    regex = re.compile(pattern, re.MULTILINE)
    matches = list(regex.finditer(content))
    if not matches:
        raise ValueError(f"operation {index}: search_pattern was not found")
    if len(matches) > 1 and not replace_all:
        raise ValueError(f"operation {index}: search_pattern matched multiple times")
    updated, count = regex.subn(replacement, content, count=0 if replace_all else 1)
    return updated, count


def _apply_update_operations(
    content: str, operations: list[dict[str, Any]]
) -> tuple[str, list[dict[str, Any]], int]:
    """Apply updates like v1: all line_range ops use original-file line
    numbers and run from the bottom of the file upward, then search_replace
    ops run in list order.
    """
    line_range_ops: list[tuple[int, dict[str, Any]]] = []
    search_ops: list[tuple[int, dict[str, Any]]] = []
    for index, operation in enumerate(operations):
        replacement = operation.get("replacement")
        if not isinstance(replacement, str):
            raise ValueError(f"operation {index}: replacement must be a string")
        mode = operation.get("update_mode")
        if mode == "line_range":
            line_range_ops.append((index, operation))
        elif mode == "search_replace":
            search_ops.append((index, operation))
        else:
            raise ValueError(
                f"operation {index}: update_mode must be search_replace or line_range"
            )

    previous_end = 0
    for index, operation in sorted(
        line_range_ops,
        key=lambda item: (
            cast(int, item[1]["start_line"]) if type(item[1].get("start_line")) is int else 0
        ),
    ):
        start, end = operation.get("start_line"), operation.get("end_line")
        if type(start) is not int or type(end) is not int or start < 1 or end < start:
            raise ValueError(f"operation {index}: invalid 1-based inclusive line range")
        if start <= previous_end:
            raise ValueError(
                f"operation {index}: overlapping line ranges are ambiguous"
            )
        previous_end = end

    summaries: dict[int, dict[str, Any]] = {}
    for index, operation in sorted(
        line_range_ops,
        key=lambda item: (
            -item[1]["start_line"]
            if isinstance(item[1].get("start_line"), int)
            else -1,
            -item[1]["end_line"] if isinstance(item[1].get("end_line"), int) else -1,
        ),
    ):
        content, count = _apply_one_line_range(content, operation, index)
        summaries[index] = {
            "index": index,
            "mode": "line_range",
            "replacements": count,
        }

    for index, operation in search_ops:
        content, count = _apply_one_search_replace(content, operation, index)
        summaries[index] = {
            "index": index,
            "mode": "search_replace",
            "replacements": count,
        }

    if not summaries:
        raise ValueError("operations must contain at least one update")
    ordered = [summaries[index] for index in sorted(summaries)]
    return content, ordered, sum(item["replacements"] for item in ordered)


def _known_not_applied(exc: Exception) -> SageV2Error:
    if isinstance(exc, SageV2Error):
        info = exc.info.model_copy(
            update={
                "safe_to_resume": (
                    exc.info.safe_to_resume
                    if exc.info.category == ErrorCategory.RESOURCE_LOST else True
                ),
                "metadata": {
                    **exc.info.metadata,
                    "side_effect_state": "not_applied",
                },
            }
        )
    else:
        info = RuntimeErrorInfo(
            code="tool.file_update_not_applied",
            category=ErrorCategory.VALIDATION,
            message=exception_diagnostic_message(exc),
            safe_to_resume=True,
            metadata={"side_effect_state": "not_applied"},
        )
    return SageV2Error(info)


def _outcome_unknown(exc: SageV2Error) -> SageV2Error:
    return SageV2Error(
        exc.info.model_copy(
            update={
                "safe_to_resume": False,
                "metadata": {**exc.info.metadata, "side_effect_state": "unknown"},
            }
        )
    )


def _update_operations_are_applied(
    content: str, operations: list[dict[str, Any]]
) -> bool:
    """Return concrete evidence that every requested update is visible."""

    if not operations:
        return False
    lines = content.splitlines()
    line_ops = [
        op
        for op in operations
        if isinstance(op, dict) and op.get("update_mode") == "line_range"
    ]
    offsets: dict[int, int] = {}
    if line_ops:
        if len(line_ops) != len(operations):
            return False
        shift = 0
        previous_end = 0
        for op in sorted(
            line_ops,
            key=lambda op: (
                cast(int, op["start_line"]) if type(op.get("start_line")) is int else 0
            ),
        ):
            start, end, replacement = (
                op.get("start_line"),
                op.get("end_line"),
                op.get("replacement"),
            )
            if (
                type(start) is not int
                or type(end) is not int
                or start <= previous_end
                or end < start
                or not isinstance(replacement, str)
                or not replacement
            ):
                return False
            offsets[start] = start - 1 + shift
            shift += len(replacement.splitlines()) - (end - start + 1)
            previous_end = end
    for operation in operations:
        if not isinstance(operation, dict):
            return False
        replacement = operation.get("replacement")
        if not isinstance(replacement, str):
            return False
        mode = operation.get("update_mode")
        if mode == "search_replace":
            pattern = operation.get("search_pattern")
            if not isinstance(pattern, str) or not pattern:
                return False
            # An empty replacement is evidenced by the original pattern being
            # absent. For non-empty replacements, seeing the requested text is
            # the strongest restart-safe evidence available without replaying.
            if replacement:
                if replacement not in content:
                    return False
            else:
                if pattern in content:
                    return False
                try:
                    if re.search(pattern, content, re.MULTILINE):
                        return False
                except re.error:
                    return False
        elif mode == "line_range":
            start = operation.get("start_line")
            if not isinstance(start, int) or start < 1:
                return False
            replacement_lines = replacement.splitlines()
            if not replacement_lines:
                return False
            start_index = offsets[start]
            if (
                lines[start_index : start_index + len(replacement_lines)]
                != replacement_lines
            ):
                return False
        else:
            return False
    return True


def _unresolved_file_update(call: ToolCall, message: str) -> ReconcileResult:
    # Missing evidence is not proof that a write never happened (deletions,
    # intervening edits, unavailable workspace, or mixed update operations).
    return ReconcileResult(
        operation_id=call.operation_id,
        state=ReconcileState.UNKNOWN,
        error=RuntimeErrorInfo(
            code="tool.file_update_unknown",
            category=ErrorCategory.VALIDATION,
            message=message,
            safe_to_resume=False,
            metadata={"side_effect_state": "unknown", "reconciled": True},
        ),
    )


class FileSystemTools:
    """Real workspace operations; every public method is a V2 Tool."""

    def __init__(self, runtime: OfficialToolRuntime) -> None:
        self.runtime = runtime
        self._patch_lock = asyncio.Lock()

    async def _yaml_validation(
        self, file_path: str, invocation: ToolInvocation, content: str | None = None
    ) -> dict[str, Any]:
        if PurePosixPath(file_path).suffix.lower() not in {".yaml", ".yml"}:
            return {"status": "skipped", "passed": True, "validator": None}
        try:
            if content is None:
                content = await self.runtime.read_text(file_path, invocation)
            load_unique_yaml(content)
        except Exception as exc:
            # The write has already succeeded. A diagnostic failure must never
            # masquerade as a failed write or encourage replay of an append.
            return {
                "status": "error",
                "passed": False,
                "validator": "yaml",
                "message": str(exc),
            }
        return {"status": "passed", "passed": True, "validator": "yaml"}

    @tool(
        description=(
            "Read text file within a 1-based inclusive line range. "
            "Displayed line numbers match start_line/end_line and file_update."
        ),
        side_effect_level=SideEffectLevel.READ,
    )
    async def file_read(
        self,
        file_path: str,
        invocation: ToolInvocation,
        start_line: int = 1,
        end_line: int | None = 400,
        include_line_numbers: bool = True,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        del session_id
        if start_line < 1 or (end_line is not None and end_line < 1):
            raise ValueError(
                "start_line and end_line are 1-based inclusive; the first line is 1"
            )
        if end_line is not None and end_line < start_line:
            raise ValueError("start_line cannot be greater than end_line")
        content = await self.runtime.read_text(file_path, invocation)
        lines = content.splitlines()
        start_index = start_line - 1
        end_exclusive = len(lines) if end_line is None else min(len(lines), end_line)
        selected = lines[start_index:end_exclusive]
        if include_line_numbers:
            rendered = "\n".join(
                f"{index:>6}\t{line}"
                for index, line in enumerate(selected, start=start_line)
            )
        else:
            rendered = "\n".join(selected)
        return {
            "status": "success",
            "file_path": file_path,
            "content": rendered,
            "start_line": start_line,
            "end_line": end_exclusive,
            "total_lines": len(lines),
        }

    @tool(
        description="Write text to a file.",
        side_effect_level=SideEffectLevel.WRITE,
        requires_approval=True,
    )
    async def file_write(
        self,
        file_path: str,
        content: str,
        invocation: ToolInvocation,
        mode: Literal["overwrite", "append"] = "overwrite",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        del session_id
        await self.runtime.write_text(
            file_path, content, invocation, append=mode == "append"
        )
        return {
            "status": "success",
            "message": f"Wrote {len(content)} characters",
            "file_path": file_path,
            "mode": mode,
            "validation": await self._yaml_validation(
                file_path, invocation, content if mode == "overwrite" else None
            ),
        }

    @tool(
        description=(
            "Update one text file with search_replace or 1-based inclusive "
            "line_range operations. Line numbers match file_read. Multiple "
            "line_range ops use original-file line numbers and are applied "
            "from the bottom of the file upward."
        ),
        input_schema=_FILE_UPDATE_INPUT_SCHEMA,
        side_effect_level=SideEffectLevel.WRITE,
        supports_reconciliation=True,
        requires_approval=True,
    )
    async def file_update(
        self,
        file_path: str,
        invocation: ToolInvocation,
        operations: list[dict[str, Any]] | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        del session_id
        try:
            original = await self.runtime.read_text(file_path, invocation)
            content, summaries, replacements = _apply_update_operations(
                original, operations or []
            )
        except SageV2Error as exc:
            raise _known_not_applied(exc) from exc
        except Exception as exc:
            raise _known_not_applied(exc) from exc
        if content != original:
            await self.runtime.write_text(file_path, content, invocation)
        else:
            replacements = 0
        return {
            "status": "success",
            "file_path": file_path,
            "operations": summaries,
            "replacements": replacements,
            "validation": await self._yaml_validation(file_path, invocation, content),
        }

    async def reconcile_file_update(
        self, call: ToolCall, context: RequestContext
    ) -> ReconcileResult:
        """Verify an interrupted update from the current workspace contents."""

        invocation = ToolInvocation(call, context)
        file_path = call.arguments.get("file_path")
        operations = call.arguments.get("operations")
        if not isinstance(file_path, str) or not isinstance(operations, list):
            return _unresolved_file_update(
                call, "file update arguments are unavailable"
            )
        try:
            content = await self.runtime.read_text(file_path, invocation)
            applied = _update_operations_are_applied(content, operations)
        except Exception as exc:
            return _unresolved_file_update(call, str(exc))
        if not applied:
            return _unresolved_file_update(
                call,
                "current file contents cannot establish whether the update was applied",
            )
        result = ToolExecutionResult(
            tool_call_id=call.tool_call_id,
            operation_id=call.operation_id,
            content=(
                JsonBlock(
                    value={
                        "status": "success",
                        "file_path": file_path,
                        "reconciled": True,
                    }
                ),
            ),
            metadata={"reconciled_from_workspace": True},
        )
        return ReconcileResult(
            operation_id=call.operation_id,
            state=ReconcileState.SUCCEEDED,
            result=result,
        )

    async def _read_if_exists(
        self, path: str, invocation: ToolInvocation
    ) -> bytes | None:
        if not await self.runtime.exists(path, invocation):
            return None
        return await self.runtime.read_bytes(path, invocation)

    async def _require_unchanged(
        self, path: str, expected: bytes | None, invocation: ToolInvocation
    ) -> None:
        # Reading again also refreshes the version the local sandbox compares on
        # write. That is safe only because the content is compared here.
        if await self._read_if_exists(path, invocation) != expected:
            raise _known_not_applied(
                ValueError(
                    f"{path} changed after the patch was checked. Read it again and "
                    "reapply the edit."
                )
            )

    async def _plan_patch(
        self, operations: list[dict[str, Any]], invocation: ToolInvocation
    ) -> tuple[dict[str, bytes | None], dict[str, bytes | None], dict[str, str]]:
        """Return every touched file before and after the patch, and the moves.

        None is an absent file. A move maps its source to where its text ends up.
        """

        before: dict[str, bytes | None] = {}
        after: dict[str, bytes | None] = {}
        moved: dict[str, str] = {}
        for operation in operations:
            name = operation["path"]
            source = self.runtime.virtual_path(name)
            target = self.runtime.virtual_path(operation.get("move_to") or name)
            for path in (source, target):
                if path not in before:
                    before[path] = after[path] = await self._read_if_exists(
                        path, invocation
                    )
            current = after[source]
            if operation["action"] == "add":
                if current is not None:
                    raise FileExistsError(name)
                after[source] = operation["content"].encode()
                continue
            if current is None:
                raise FileNotFoundError(name)
            after[source] = None
            if operation["action"] == "update":
                updated = _apply_hunks(
                    current.decode("utf-8"), operation["hunks"], name
                )
                after[target] = updated.encode()
                if target != source:
                    for origin, holder in moved.items():
                        if holder == source:
                            moved[origin] = target
                    moved[source] = target
        for source, target in moved.items():
            if target.startswith(f"{source}/"):
                # The source would have to go before its text is written.
                raise ValueError(
                    f"{source} cannot be moved into a directory of its own name. "
                    "Move it to another path first."
                )
        return before, after, moved

    async def _commit_patch(
        self,
        before: dict[str, bytes | None],
        after: dict[str, bytes | None],
        moved: dict[str, str],
        invocation: ToolInvocation,
    ) -> None:
        """Write the planned files, or restore the ones already changed."""

        changed = [path for path in after if after[path] != before[path]]
        # A file the patch leaves as it is counts too: it can be the destination
        # of a move whose source is deleted below.
        for path, content in before.items():
            await self._require_unchanged(path, content, invocation)
        # Deletions go last, so a failed write leaves no deleted file to recreate.
        # The exception is a file that makes way for a directory of the same name.
        steps = sorted(
            changed,
            key=lambda path: (
                after[path] is None
                and not any(other.startswith(f"{path}/") for other in changed)
            ),
        )
        written: list[str] = []
        started: str | None = None
        try:
            for path in steps:
                content = after[path]
                if content is None and path in moved:
                    # The moved text must be in place before its source goes away.
                    target = moved[path]
                    held = after[target] if target in written else before[target]
                    await self._require_unchanged(target, held, invocation)
                await self._require_unchanged(path, before[path], invocation)
                started = path
                if content is None:
                    await self.runtime.delete_file(path, invocation)
                else:
                    await self.runtime.write_bytes(
                        path, content, invocation, overwrite=before[path] is not None
                    )
                written.append(path)
                started = None
        except BaseException as exc:
            if isinstance(exc, FileExistsError) or (
                isinstance(exc, SageV2Error)
                and exc.info.metadata.get("side_effect_state") == "not_applied"
            ):
                started = None  # Refused, so this file was not changed.
            if started is None and not written:
                raise
            # Undo only what this patch is known to have done. A write that failed may
            # have changed its file or not, and the content does not prove which, so
            # that file stays as it is. A failed delete can be undone when the file is
            # gone: creating it again overwrites nothing.
            undo = [*reversed(written)]
            if started is not None and after[started] is None:
                undo.insert(0, started)
            # Files come back before new ones go, so moved text always has a place.
            undo.sort(key=lambda path: before[path] is None)
            kept: set[str] = set()
            try:
                for path in undo:
                    if path in kept:
                        continue
                    content = before[path]
                    current = await self._read_if_exists(path, invocation)
                    if current != after[path]:
                        # Someone else's edit. If it took the place of a moved file,
                        # the destination is the only copy left of the moved text.
                        if path in moved and current != content:
                            kept.add(moved[path])
                    elif content is not None:
                        await self.runtime.write_bytes(
                            path, content, invocation, overwrite=current is not None
                        )
                    else:
                        await self.runtime.delete_file(path, invocation)
            except SageV2Error as rollback_exc:
                raise _outcome_unknown(rollback_exc) from exc
            # Bytes are restored, but modes and created parent directories are not
            # verified, so no not_applied receipt on this path.
            if isinstance(exc, SageV2Error):
                raise _outcome_unknown(exc) from exc
            raise

    @tool(
        description="Apply a structured multi-file patch inside the workspace.",
        side_effect_level=SideEffectLevel.WRITE,
        requires_approval=True,
    )
    async def apply_patch(
        self,
        patch: str,
        invocation: ToolInvocation,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        del session_id
        operations = _parse_patch(patch)
        async with self._patch_lock:
            try:
                # Work out every file in memory first: a refusal here happens
                # before any write, so the workspace (modes, parent directories,
                # concurrent edits) is untouched by us.
                before, after, moved = await self._plan_patch(operations, invocation)
            except Exception as exc:
                raise _known_not_applied(exc) from exc
            await self._commit_patch(before, after, moved, invocation)
        changes = [
            {
                "action": operation["action"],
                "path": operation["path"],
                "move_to": operation.get("move_to"),
            }
            for operation in operations
        ]
        return {
            "status": "success",
            "success": True,
            "files_changed": len(changes),
            "patch_sha256": hashlib.sha256(patch.encode()).hexdigest(),
            "changes": changes,
        }


class CodeSearchTools:
    def __init__(self, runtime: OfficialToolRuntime) -> None:
        self.runtime = runtime

    @tool(
        description="Search file content with a regular expression.",
        side_effect_level=SideEffectLevel.READ,
    )
    async def grep(
        self,
        pattern: str,
        invocation: ToolInvocation,
        path: str | None = None,
        glob: str | None = None,
        type: str | None = None,
        output_mode: Literal["content", "files_with_matches", "count"] = "content",
        case_insensitive: bool = False,
        multiline: bool = False,
        before_lines: int | None = None,
        after_lines: int | None = None,
        context_lines: int | None = None,
        head_limit: int = 200,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        del session_id, type
        flags = re.IGNORECASE if case_insensitive else 0
        flags |= re.DOTALL if multiline else 0
        regex = re.compile(pattern, flags)
        before = context_lines if context_lines is not None else before_lines or 0
        after = context_lines if context_lines is not None else after_lines or 0
        matches: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        root_stat = await self.runtime.stat(path or ".", invocation, hash_content=False)
        scan_truncated = False
        if root_stat.is_directory:
            files, scan_truncated = await self.runtime.glob_paths(path, glob or "*", None, invocation)
        else:
            files = [root_stat.path] if root_stat.is_file and (not glob or fnmatch.fnmatch(".", glob)) else []
        for file_path in files:
            try:
                text = await self.runtime.read_text(file_path, invocation)
            except (UnicodeDecodeError, OSError):
                continue
            if multiline:
                found = list(regex.finditer(text))
                if found:
                    counts[file_path] = len(found)
                    for match in found[: max(0, head_limit - len(matches))]:
                        matches.append(
                            {
                                "path": file_path,
                                "text": match.group(0),
                            }
                        )
            else:
                lines = text.splitlines()
                indexes = [
                    index for index, line in enumerate(lines) if regex.search(line)
                ]
                if indexes:
                    counts[file_path] = len(indexes)
                for index in indexes[: max(0, head_limit - len(matches))]:
                    start = max(0, index - before)
                    end = min(len(lines), index + after + 1)
                    matches.append(
                        {
                            "path": file_path,
                            "line": index + 1,
                            "text": "\n".join(lines[start:end]),
                        }
                    )
            if len(matches) >= head_limit:
                break
        result: dict[str, Any]
        if output_mode == "files_with_matches":
            result = {"files": sorted(counts)[:head_limit]}
        elif output_mode == "count":
            result = {"counts": dict(list(sorted(counts.items()))[:head_limit])}
        else:
            return {"matches": matches, "truncated": scan_truncated or len(matches) >= head_limit}
        return {**result, "truncated": True} if scan_truncated else result

    @tool(
        description="Find files matching a glob.",
        side_effect_level=SideEffectLevel.READ,
    )
    async def glob(
        self,
        pattern: str,
        invocation: ToolInvocation,
        path: str | None = None,
        head_limit: int = 200,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        del session_id
        files, truncated = await self.runtime.glob_paths(path, pattern, max(0, head_limit), invocation)
        return {"files": files, "truncated": truncated}

    @tool(
        description="List a workspace directory tree.",
        side_effect_level=SideEffectLevel.READ,
    )
    async def list_dir(
        self,
        invocation: ToolInvocation,
        path: str | None = None,
        depth: int = 2,
        max_items_per_dir: int = 50,
        include_hidden: bool = False,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        del session_id
        candidates, truncated = await self.runtime.list_directory(
            path, invocation, depth=max(0, depth), include_hidden=include_hidden,
            max_items_per_dir=max(0, max_items_per_dir),
        )
        entries = [
            {
                "path": candidate.path,
                "type": "directory" if candidate.is_directory else "file",
                "size": candidate.size if candidate.is_file else None,
            }
            for candidate in candidates
        ]
        return {"entries": entries, "truncated": True} if truncated else {"entries": entries}


def _validate_patch_path(raw_path: str) -> str:
    path = PurePosixPath(raw_path)
    if not raw_path or path.is_absolute() or ".." in path.parts:
        raise ValueError("patch paths must be workspace-relative")
    return raw_path


class PatchHunkError(ValueError):
    """A hunk that cannot be placed; the message tells the model what to change."""


@dataclass
class _PatchHunk:
    anchors: list[str] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    header: str = ""
    end_of_file: bool = False


# "@@ -10,4 +10,5 @@ heading" and "@@ ... @@" carry positions, not a file line.
_UNIFIED_HUNK_HEADER = re.compile(r"@@ .*@@(?: |$)")


def _parse_patch(patch: str) -> list[dict[str, Any]]:
    lines = patch.splitlines()
    if (
        not lines
        or lines[0].strip() != "*** Begin Patch"
        or lines[-1].strip() != "*** End Patch"
    ):
        raise ValueError("patch must be wrapped in Begin Patch and End Patch")
    operations: list[dict[str, Any]] = []
    index = 1
    while index < len(lines) - 1:
        header = lines[index]
        if header.startswith("*** Add File: "):
            operation = {"action": "add", "path": header[14:].strip()}
            index += 1
            content: list[str] = []
            while index < len(lines) - 1 and not lines[index].startswith("*** "):
                if not lines[index].startswith("+"):
                    raise ValueError("Add File content lines must start with '+'")
                content.append(lines[index][1:])
                index += 1
            operation["content"] = "\n".join(content) + "\n"
        elif header.startswith("*** Delete File: "):
            operation = {"action": "delete", "path": header[17:].strip()}
            index += 1
        elif header.startswith("*** Update File: "):
            operation = {"action": "update", "path": header[17:].strip(), "hunks": []}
            index += 1
            if index < len(lines) - 1 and lines[index].startswith("*** Move to: "):
                operation["move_to"] = lines[index][13:].strip()
                index += 1
            current = _PatchHunk()
            while index < len(lines) - 1 and not lines[index].startswith(
                ("*** Add File: ", "*** Delete File: ", "*** Update File: ")
            ):
                line = lines[index]
                if line.startswith("@@"):
                    if current.lines:
                        operation["hunks"].append(current)
                        current = _PatchHunk()
                    anchor = line[2:].strip()
                    if anchor:
                        current.header = line.strip()
                        if not _UNIFIED_HUNK_HEADER.match(line):
                            current.anchors.append(anchor)
                elif line == "*** End of File":
                    current.end_of_file = True
                else:
                    current.lines.append(line)
                index += 1
            if current.lines:
                operation["hunks"].append(current)
        else:
            raise ValueError(f"invalid patch header: {header}")
        _validate_patch_path(operation["path"])
        if "move_to" in operation:
            _validate_patch_path(operation["move_to"])
        operations.append(operation)
    return operations


def _anchor_start(texts: list[str], hunk: _PatchHunk, label: str) -> int:
    start = 0
    for anchor in hunk.anchors:
        found = next(
            (i for i in range(start, len(texts)) if texts[i].strip() == anchor), None
        )
        if found is None:
            raise PatchHunkError(
                f"{label}: the line '@@ {anchor}' was not found. After '@@', copy one "
                "whole line of the file that comes before the change, or use a bare "
                "'@@'."
            )
        start = found + 1
    return start


def _locate_hunk(
    texts: list[str], hunk: _PatchHunk, old: list[str], cursor: int, label: str
) -> int:
    """Return the only line where the hunk fits, or explain what is unclear."""

    start = _anchor_start(texts, hunk, label)
    # The hunk may repeat its anchor as the first context line. Earlier hunks
    # have already used the lines before the cursor.
    start = max(start - 1, cursor)

    last = len(texts) - len(old)
    if hunk.end_of_file and last >= start and texts[last:] == old:
        return last
    matches = [
        i
        for i in range(start, last + 1)
        if texts[i] == old[0] and texts[i : i + len(old)] == old
    ]
    if not matches:
        raise PatchHunkError(
            f"{label}: patch hunk context was not found"
            + (f" from line {start + 1} on" if start else "")
            + ". Read the file again and copy its lines exactly; hunks must follow "
            "the order of the file."
        )
    if len(matches) > 1:
        shown = ", ".join(str(i + 1) for i in matches[:5])
        raise PatchHunkError(
            f"{label}: patch hunk context matches {len(matches)} places (lines "
            f"{shown}{', ...' if len(matches) > 5 else ''}). Add unchanged lines "
            "around the change until it matches only one"
            + ("." if hunk.anchors else ", or name an earlier line with '@@ <line>'.")
        )
    return matches[0]


def _apply_hunks(original: str, hunks: list[_PatchHunk], path: str) -> str:
    texts = original.splitlines()
    lines = original.splitlines(keepends=True)
    endings = [line[len(text) :] for line, text in zip(lines, texts)]
    newline = max(("\n", "\r\n", "\r"), key=endings.count)
    unterminated = bool(endings) and not endings[-1]
    if unterminated:
        lines[-1] += newline

    updated: list[str] = []
    appended: list[str] = []
    cursor = 0
    for number, hunk in enumerate(hunks, start=1):
        old = [line[1:] for line in hunk.lines if line.startswith((" ", "-"))]
        if not old:
            if hunk.header:
                # Without context lines the header cannot say where the text
                # goes (it used to be ignored, so additions landed in the
                # wrong class); a bare '@@' keeps the append behaviour.
                _anchor_start(texts, hunk, f"{path}, hunk {number}")
                raise PatchHunkError(
                    f"{path}, hunk {number}: additions under '{hunk.header}' "
                    "need an unchanged context line to say where they go. Include "
                    "the neighbouring line(s) with a leading space, or use a bare "
                    "'@@' to append at the end of the file."
                )
            appended.extend(
                line[1:] + newline for line in hunk.lines if line.startswith("+")
            )
            continue
        start = _locate_hunk(texts, hunk, old, cursor, f"{path}, hunk {number}")
        updated.extend(lines[cursor:start])
        cursor = start
        for line in hunk.lines:
            if line.startswith("+"):
                updated.append(line[1:] + newline)
            elif line.startswith((" ", "-")):
                if line.startswith(" "):
                    updated.append(lines[cursor])
                cursor += 1
    updated.extend(lines[cursor:])
    updated.extend(appended)
    if unterminated and updated:
        updated[-1] = updated[-1].splitlines()[0]
    return "".join(updated)
