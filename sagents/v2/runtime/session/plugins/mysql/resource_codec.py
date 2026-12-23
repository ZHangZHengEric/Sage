"""Canonical, independently checksummed MySQL Session resources."""

import hashlib
import json
import zlib

from sagents.v2.contracts.run_state import TERMINAL_RUN_STATES
from sagents.v2.runtime.session.aggregate import _IDENTITIES
from .._shared.aggregate import _COMPACT_LISTS, _COMPACT_MAPS, _json

CHUNK = 256 * 1024
COMMAND_FIELDS = ("start_command", "request_context")
FORMAT = "sage.mysql.resources/v1"


def identity(kind, row):
    return tuple(row.get(field) for field in _IDENTITIES[kind])


def key_for(keys):
    return hashlib.sha256(_json(keys).encode()).hexdigest()


def envelope(head):
    # Legacy readers must reject the marker, never install an empty session.
    return _json({"resource_format": FORMAT, "sessions": [thin_head(head)]})


def thin_head(head):
    current = str(head["revision"])
    return {**head, "revision_sequences": {"0": 0, current: head["last_sequence"]}}


def split_row(kind, keys, value):
    if kind == "runs":
        yield "commands", keys, {k: value[k] for k in COMMAND_FIELDS if k in value}
        value = {k: v for k, v in value.items() if k not in COMMAND_FIELDS}
    elif kind == "sessions":
        for revision, sequence in value["revision_sequences"].items():
            yield "positions", (revision,), sequence
        value = thin_head(value)
    yield kind, keys, value


def resources(compact):
    for kind in _COMPACT_LISTS:
        for row in compact.get(kind, ()):
            yield from split_row(kind, identity(kind, row), row)
    for kind in _COMPACT_MAPS:
        for rid, value in compact.get(kind, {}).items():
            yield kind, (rid,), value


def flags(kind, value):
    if kind == "runs":
        if value["concurrency_mode"] != "serial":
            return "full"
        return "closed" if value["state"] in TERMINAL_RUN_STATES else "active"
    if kind == "execution_resources" and not value["compute_released"]:
        return "full"
    if kind in (
        "session_commit_proposals",
        "session_commit_command_results",
        "interaction_resolutions",
        "interactions",
        "suspensions",
    ):
        return "full"
    return ""


def pieces(sid, kind, keys, value, ordinal):
    raw = json.dumps(
        [keys, value],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    checksum = hashlib.sha256(raw).hexdigest()
    packed = zlib.compress(raw, 1)
    rid = value.get("run_id") if isinstance(value, dict) else None
    if kind in ("commands", *_COMPACT_MAPS):
        rid = keys[0]
    token = key_for(keys)
    for i in range(0, len(packed), CHUNK):
        yield (
            sid,
            kind,
            token,
            i // CHUNK,
            ordinal,
            rid,
            flags(kind, value),
            checksum,
            packed[i : i + CHUNK],
        )


def unpack(token, parts):
    data = zlib.decompressobj()
    raw = bytearray()
    checksum = None
    for i, (part, digest, body) in enumerate(parts):
        if part != i or (checksum and digest != checksum):
            raise ValueError("Session resource segment gap")
        checksum = digest
        raw.extend(data.decompress(body))
    if not data.eof or data.unused_data or hashlib.sha256(raw).hexdigest() != checksum:
        raise ValueError("Session resource checksum mismatch")
    keys, value = json.loads(raw)
    if key_for(keys) != token:
        raise ValueError("Session resource key mismatch")
    return tuple(keys), value
