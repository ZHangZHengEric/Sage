"""Compact, judge-only receipts. Never send raw tool arguments or output."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sagents.v2.contracts.items import JsonBlock, TextBlock
from sagents.v2.model import ModelMessage

_BASE_CHARS = 2_400
_MAX_CHARS = 6_000
_SUCCESS = {
    "ok",
    "success",
    "succeeded",
    "completed",
    "passed",
    "done",
    "call_succeeded",
}
_IDS = ("task_id", "item_id", "run_id", "agent_id")
_DELEGATION = {"sys_delegate_task", "sys_team_delegate_task"}
_SHELL = {"execute_shell_command", "await_shell"}
# Built-in attachment tools may read several files from a single object.
_ATTACHMENT_TOOLS = {"analyze_audio", "analyze_image", "analyze_video"}
_PATH_KEYS = (
    "video_path",
    "audio_path",
    "image_path",
    "artifact",
    "output_path",
    "file_path",
    "resource_path",
    "path",
)


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _payload(message: ModelMessage) -> dict[str, Any]:
    for block in message.content:
        if isinstance(block, JsonBlock) and isinstance(block.value, dict):
            return block.value
    for block in message.content:
        if isinstance(block, TextBlock) and block.text.lstrip().startswith("{"):
            try:
                value = json.loads(block.text)
            except (ValueError, RecursionError):
                continue
            if isinstance(value, dict):
                return value
    return {}


def _identifier(value: Any) -> str:
    if isinstance(value, (str, int)):
        text = str(value)
        if 0 < len(text) <= 96 and all(c.isalnum() or c in "_.:-" for c in text):
            return text
    return ""


def _has_output(message: ModelMessage) -> bool:
    for block in message.content:
        if isinstance(block, TextBlock):
            if block.text.strip() not in {"", "{}", "[]", "null"}:
                return True
        elif isinstance(block, JsonBlock):
            if block.value not in (None, "", {}, []):
                return True
        else:
            return True
    return False


def _status(data: dict, metadata: dict, *, has_output: bool) -> str:
    if (
        metadata.get("tool_result_received") is False
        or metadata.get("execution_outcome") == "unknown"
        or metadata.get("mcp_result_truncated")
    ):
        return "unknown"
    validation = _mapping(data.get("validation"))
    if (
        metadata.get("runtime_tool_status") in {"failed", "declined", "cancelled"}
        or metadata.get("autonomous_error_recovery")
        or metadata.get("is_error")
        or data.get("error")
        or data.get("isError") is True
        or data.get("ok") is False
        or data.get("success") is False
        or data.get("passed") is False
        or data.get("validation_passed") is False
        or _identifier(validation.get("status")).lower() in {"failed", "invalid"}
        or data.get("exit_code") not in (None, 0)
        or validation.get("passed") is False
    ):
        return "failed"
    status = _identifier(data.get("status") or data.get("outcome") or data.get("state"))
    if status:
        return status.lower()
    if (
        data.get("success") is True
        or data.get("ok") is True
        or data.get("passed") is True
        or data.get("exit_code") == 0
    ):
        return "success"
    # Receipt of an output proves the call ran, not that a business check passed.
    if has_output and metadata.get("runtime_tool_status") == "completed":
        return "call_succeeded"
    return "unknown"


def _filename(path: Any) -> str:
    if (
        not isinstance(path, str)
        or len(path) > 4096
        or path.startswith("data:")
        or any(marker in path for marker in ("://", "?", "#", "\r", "\n"))
    ):
        return ""
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    if not name or len(name) > 120 or not (name[0].isalnum() or name[0] == "_"):
        return ""
    return name if all(c.isalnum() or c in "_. ()-" for c in name) else ""


EvidenceExtractor = Callable[[str, str, Mapping[str, Any]], Mapping[str, Any]]


def _measurements(values: Any) -> dict:
    """Only bounded scalar facts can cross the host boundary."""
    result = {}
    if not isinstance(values, Mapping):
        return result
    for key, value in values.items():
        if len(result) >= 16:
            break
        if not isinstance(key, str) or not _identifier(key):
            continue
        if (
            type(value) is bool
            or (type(value) in (int, float) and abs(value) <= 2**53)
            or isinstance(value, str)
            and _identifier(value)
        ):
            result[key] = value
    return result


def _verification(data: dict) -> dict:
    facts = {}
    validation = _mapping(data.get("validation"))
    for key in ("status", "validator"):
        if value := _identifier(validation.get(key)):
            facts[key] = value
    for source in (data, validation):
        for key in ("passed", "validation_passed", "file_exists"):
            if type(source.get(key)) is bool:
                facts[key] = source[key]
        for key in ("size_bytes", "passed_count", "failed_count"):
            value = source.get(key)
            if type(value) in (int, float) and 0 <= value <= 2**53:
                facts[key] = value
    if facts.get("status", "").lower() in {"skipped", "not_run"}:
        facts.pop("passed", None)
    return facts


def _receipt(
    name: str,
    args: dict,
    data: dict,
    metadata: dict,
    extractor: EvidenceExtractor | None = None,
    *,
    has_output: bool = False,
) -> dict:
    row: dict[str, Any] = {
        "tool": name,
        "status": _status(data, metadata, has_output=has_output),
    }
    # Historical payloads may contain positive claims without a runtime receipt.
    confirmed = (
        metadata.get("runtime_tool_status") == "completed"
        and row["status"] != "unknown"
    )
    if not confirmed and row["status"] in _SUCCESS:
        row["claimed_status"] = row["status"]
        row["status"] = "unverified"
    nested = _mapping(data.get("data"))
    for key in _IDS:
        if value := _identifier(data.get(key) or nested.get(key) or args.get(key)):
            row[key] = value
    if code := _identifier(
        _mapping(data.get("error")).get("code") or data.get("error_code")
    ):
        row["error_code"] = code
    if type(data.get("exit_code")) is int:
        row["exit_code"] = data["exit_code"]
    path = next(
        (
            source[key].replace("\\", "/")
            for source in (nested, data, args)
            for key in _PATH_KEYS
            if _filename(source.get(key))
        ),
        "",
    )
    extra = extractor(name, path, data) if extractor else {}
    if observed := _measurements(extra.get("observed")):
        row["observed"] = observed
    facts = _verification(data)
    for key, value in _measurements(extra.get("verification")).items():
        if key not in {"passed", "validation_passed", "status", "validator"}:
            facts.setdefault(key, value)
    if facts:
        row["verification" if confirmed else "claimed_verification"] = facts
    if path:
        row["file"] = _filename(path)
    for key in ("run_id", "item_id"):
        if value := _identifier(extra.get(key)):
            row.setdefault(key, value)
    return row


def _encode(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@dataclass(eq=False)
class _Group:
    header: dict[str, Any]
    extra: dict[str, Any]
    details: list[dict]
    priority: int

    def detail_priority(self, detail: dict) -> int:
        if self.priority and ("verification" in detail or "observed" in detail):
            return 1
        return self.priority

    def header_priority(self) -> int:
        return min(
            (self.detail_priority(d) for d in self.details), default=self.priority
        )


def _pack(groups: list[_Group], limit: int) -> str:
    """Reserve one complete JSON line per outcome before adding any targets."""
    # Each line pays for one newline, including the last, which is not emitted.
    remaining = limit + 1
    ranked = sorted(groups, key=_Group.header_priority)
    sizes = [len(_encode(group.header)) + 1 for group in ranked]
    overflow = sum(sizes) > remaining
    omitted = {"omitted_groups": 0, "omitted_records": 0}
    reserved_detail = 0
    if overflow:
        # When even bare headers cannot all fit, prioritize critical groups.
        # Reserve exact space for the omission marker and a recent failure.
        marker = {
            "omitted_groups": len(groups),
            "omitted_records": sum(group.header["count"] for group in groups),
        }
        remaining -= len(_encode(marker)) + 1
        first = ranked[0]
        if first.priority == 0 and first.details:
            cost = len(_encode({"targets": [first.details[0]]})) - 1
            if cost <= limit // 4:
                reserved_detail = cost
                remaining -= (
                    cost + len(_encode({"omitted_details": len(first.details)})) - 1
                )
                first.header["omitted_details"] = len(first.details)

    kept = []
    for group, size in zip(ranked, sizes, strict=True):
        if size > remaining:
            omitted["omitted_groups"] += 1
            omitted["omitted_records"] += group.header["count"]
            continue
        remaining -= size
        kept.append(group)

    # Include coverage counts and sequence history where space permits.
    for group in kept:
        extra = group.extra
        if group.details and "omitted_details" not in group.header:
            extra = {"omitted_details": len(group.details), **extra}
        for key, value in extra.items():
            cost = len(_encode({key: value})) - 1
            if cost <= remaining:
                group.header[key] = value
                remaining -= cost

    # Rank individual targets. A single validation must not promote every
    # file read in the same group. Break ties round-robin, newest first.
    remaining += reserved_detail
    candidates = sorted(
        (group.detail_priority(detail), index, position)
        for position, group in enumerate(kept)
        if "omitted_details" in group.header
        for index, detail in enumerate(group.details)
    )
    selected: dict[_Group, list[int]] = {}
    for _, index, position in candidates:
        group = kept[position]
        detail = group.details[index]
        cost = len(_encode(detail)) + (1 if group in selected else len(',"targets":[]'))
        if cost <= remaining:
            remaining -= cost
            selected.setdefault(group, []).append(index)

    # Preserve the established presentation order independently of allocation.
    visible = set(kept)
    lines = []
    for group in groups:
        if group not in visible:
            continue
        if indices := selected.get(group):
            group.header["targets"] = [group.details[i] for i in sorted(indices)]
            missing = group.header.pop("omitted_details") - len(indices)
            if missing:
                group.header["omitted_details"] = missing
        lines.append(_encode(group.header))
    if overflow:
        lines.append(_encode(omitted))
    return "\n".join(lines)


def _summarize(rows: list[dict], effects: Mapping[str, str] | None = None) -> str:
    effects = effects or {}
    # Run/item IDs and display filenames cannot identify a version or a retry.
    # Only collapse transient shell polls for the same completed job.
    finished_jobs: set[str] = set()
    groups: dict[tuple[str, str], list[dict]] = {}
    # Groups are priority-sorted, so preserve the ledger order independently.
    recent_sequences: dict[tuple[str, str], list[int]] = {}
    outcomes: dict[str, set[str]] = {}
    for index in range(len(rows) - 1, -1, -1):
        row = rows[index]
        name, status = row["tool"], row["status"]
        operation = "shell" if name in _SHELL else name
        if name in _SHELL and (job := row.get("task_id")):
            if status in {"pending", "running", "in_progress"} and job in finished_jobs:
                continue
            if status in {
                "completed",
                "success",
                "succeeded",
                "failed",
                "cancelled",
                "done",
            }:
                finished_jobs.add(job)
        groups.setdefault((name, status), []).append(row)
        outcomes.setdefault(operation, set()).add(status)
        sequences = recent_sequences.setdefault((name, status), [])
        if len(sequences) < 8:
            sequences.append(index + 1)

    def presentation_order(pair):
        name, status = pair
        if status not in _SUCCESS and status != "unknown":
            return 0
        if status == "unknown":
            return 4
        if name in _ATTACHMENT_TOOLS:
            return 1
        if any("verification" in r or "observed" in r for r in groups[pair]):
            return 2
        return 3

    summaries = []
    for name, status in sorted(groups, key=presentation_order):
        entries = groups[name, status]
        group: dict[str, Any] = {"tool": name, "status": status, "count": len(entries)}
        sequences = recent_sequences[name, status]
        group["last_result_seq"] = sequences[0]
        extra = {}
        operation = "shell" if name in _SHELL else name
        if len(sequences) > 1 and len(outcomes[operation]) > 1:
            extra["recent_result_seqs"] = sequences
        items = {r["item_id"] for r in entries if "item_id" in r}
        if items:
            extra["distinct_items"] = len(items)
        details = []
        for row in entries:
            detail = {k: v for k, v in row.items() if k not in {"tool", "status"}}
            if name in _SHELL and status in _SUCCESS:
                detail.pop("task_id", None)
                if detail.get("exit_code") == 0:
                    detail.pop("exit_code")
            if detail:
                details.append(detail)
        if name in _SHELL and status in _SUCCESS:
            extra["exit_only_count"] = len(entries) - len(details)

        effect = effects.get(name)
        if status not in _SUCCESS:
            rank = 0
        elif name in _DELEGATION or effect in {"write", "reversible", "irreversible"}:
            rank = 2
        elif effect in {"read", "none"} or name in _ATTACHMENT_TOOLS:
            rank = 4
        else:
            rank = 3  # Pre-existing receipts without a declared effect.
        summaries.append(_Group(group, extra, details, rank))

    identities = sum(bool(r.get("item_id") or r.get("file")) for r in rows)
    return _pack(summaries, min(_MAX_CHARS, _BASE_CHARS + max(0, identities - 1) * 96))


def tool_evidence(
    messages: tuple[ModelMessage, ...], *, extractor: EvidenceExtractor | None = None
) -> str:
    calls = {}
    effects = {}
    rows = []
    for message in messages:
        for call in message.tool_calls:
            calls[call.tool_call_id] = call
        if message.role != "tool":
            continue
        call = calls.pop(message.tool_call_id, None)
        name, args = (call.name, call.arguments) if call else ("unknown", {})
        effect = message.metadata.get("runtime_side_effect_level")
        if isinstance(effect, str):
            effects[name] = effect
        data = _payload(message)
        if name == "todo_write" and isinstance(data.get("tasks"), list):
            continue  # The authoritative plan has its own section.
        if name in _DELEGATION and isinstance(data.get("results"), list):
            children = [child for child in data["results"] if isinstance(child, dict)]
            if children:
                rows.extend(
                    _receipt(name, {}, child, message.metadata, extractor)
                    for child in children
                )
                continue
        rows.append(
            _receipt(
                name,
                args,
                data,
                message.metadata,
                extractor,
                has_output=_has_output(message),
            )
        )
    rows.extend(
        _receipt(call.name, call.arguments, {}, {}, extractor)
        for call in calls.values()
    )

    return _summarize(rows, effects)
