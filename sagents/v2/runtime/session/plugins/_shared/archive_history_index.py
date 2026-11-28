"""Persistent, revision-bound sizes and bounds for complete archived turns."""

from sagents.v2.contracts.run_state import SessionConcurrencyMode


NAMESPACE = "sage.session.history-window.v1"
KEY = "turns"
EXECUTION_NAMESPACE = "sage.session.execution-head.v1"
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
    if not is_item and event["type"] not in {"continuation.decided", "run.cancelled"}:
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
