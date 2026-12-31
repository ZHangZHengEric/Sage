"""Persistent, revision-bound sizes and bounds for complete archived turns."""

from sagents.v2.contracts.run_state import SessionConcurrencyMode, TERMINAL_RUN_STATES


NAMESPACE = "sage.session.history-window.v2"
CONTEXT_EVENTS = ("continuation.decided", "run.cancelled", "run.failed")
KEY = "turns"
RECENT_KEY = "recent"
_RECENT_TURN_COUNT = 64
EXECUTION_NAMESPACE = "sage.session.execution-head.v2"
EXECUTION_KEY = "head"


def from_snapshot(payload):
    head = payload["sessions"][0]
    index = {
        "revision": head["revision"],
        "serial": all(row["concurrency_mode"] == SessionConcurrencyMode.SERIAL
                      for row in payload["runs"]),
        "turns": {},
    }
    return index


def add_event(index, event, size):
    data = event["data"]
    is_item = data["kind"] == "item" and data["operation"] in {"completed", "snapshot"}
    if not is_item and event["type"] not in CONTEXT_EVENTS:
        return
    sequence = event.get("session_sequence")
    if sequence is None:
        return
    developer = is_item and ((data.get("item") or {}).get("data") or {}).get("role") == "developer"
    run_id = event["run_id"]
    turn = index["turns"].setdefault(run_id, [sequence, sequence, 0, False])
    turn[0] = min(turn[0], sequence)
    turn[1] = max(turn[1], sequence)
    turn[2] += size
    turn[3] = turn[3] or developer


def advance(index, revision, delta, facts, removed):
    for row in delta["upserts"].get("runs", ()):
        if row["concurrency_mode"] != SessionConcurrencyMode.SERIAL:
            index["serial"] = False
    for run_id in removed:
        index["turns"].pop(run_id, None)
    for event, size in facts:
        add_event(index, event, size)
    index["revision"] = revision


def groups_at(index, through_sequence):
    if not index or not index["serial"]:
        return None
    groups = []
    for run_id, (first, last, size, developer) in index["turns"].items():
        if first <= through_sequence < last:
            # A saved historical cutoff can bisect a Run that later grew.
            return None
        if last <= through_sequence:
            groups.append((run_id, first, last, size, developer))
    return sorted(groups, key=lambda row: row[1], reverse=True)

def execution_snapshot(compact, *, long_journal=False):
    """Reduce a serial SQL snapshot to the rows needed to resume active work."""
    head, = compact["sessions"]
    if head.get("owner") is None or (not long_journal and head["last_sequence"] < 512) or any(
        row["concurrency_mode"] != SessionConcurrencyMode.SERIAL for row in compact["runs"]
    ):
        return None
    # Keep pending work and relationships that still require a terminal Run.
    if any(compact.get(key) for key in (
        "session_commit_proposals", "session_commit_command_results",
        "interaction_resolutions", "interactions", "suspensions",
    )) or any(not row.get("compute_released") for row in compact.get("execution_resources", ())):
        return None
    runs = [row for row in compact["runs"] if row["state"] not in TERMINAL_RUN_STATES]
    if len(runs) == len(compact["runs"]):
        return None
    active = {row["run_id"] for row in runs}
    positions = head["revision_sequences"]
    boundaries = {key: positions[key] for key in ("0", str(head["revision"])) if key in positions}
    execution = {
        **compact,
        "sessions": [{**head, "revision_sequences": boundaries}],
        "runs": runs,
    }
    for key in ("start_idempotency", "command_results", "checkpoints",
                "execution_resources", "execution_resource_command_results"):
        execution[key] = [row for row in compact.get(key, ()) if row["run_id"] in active]
    for key in ("fork_base_events", "steer_inbox"):
        execution[key] = {rid: value for rid, value in compact.get(key, {}).items() if rid in active}
    return execution

def recent_index(index):
    """A complete suffix is sufficient only if the request stops within it."""
    if not index.get("serial"):
        return None
    turns = index["turns"]
    if len(turns) <= _RECENT_TURN_COUNT and not index.get("suffix_only"):
        return None
    ordered = sorted(turns.items(), key=lambda pair: pair[1][0], reverse=True)
    previous = None
    for _, (first, last, _, developer) in ordered:
        if developer or (previous is not None and last >= previous):
            return None
        previous = first
    return {**index, "turns": dict(ordered[:_RECENT_TURN_COUNT]), "suffix_only": True}

def can_extend_recent(index, prepared, revision):
    """Only an append-only serial suffix may reuse a truncated window."""
    if not index or not index.get("serial") or not index.get("suffix_only"):
        return False
    known = set(index["turns"])
    for number, _, delta, _, _, removed, facts in prepared:
        if number <= revision:
            continue
        if removed or delta["deletes"].get("runs"):
            return False
        for row in delta["upserts"].get("runs", ()):
            if row["concurrency_mode"] != SessionConcurrencyMode.SERIAL or row["accepted_session_revision"] != number:
                return False
            known.add(row["run_id"])
        for event, _ in facts:
            if event["run_id"] not in known:
                return False
            item = event["data"].get("item") or {}
            if (item.get("data") or {}).get("role") == "developer":
                return False
    return True
