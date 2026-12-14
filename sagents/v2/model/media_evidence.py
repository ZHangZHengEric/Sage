"""Bounded media receipts for history and completion checks, independent of the wire format."""

from __future__ import annotations

import json
import re

_FIELDS = frozenset(
    {
        "clip",
        "duration_seconds",
        "requested_start_seconds",
        "requested_end_seconds",
        "frame_count",
        "first_frame_seconds",
        "last_frame_seconds",
        "fps",
        "width",
        "height",
        "audio_start_seconds",
        "audio_end_seconds",
    }
)


def media_evidence(metadata: dict) -> dict:
    """Only persist measured values and bounded public assistant notes, never raw payloads."""
    result = {}
    rows = metadata.get("video_reads")
    if isinstance(rows, list):
        clean = [
            {
                k: v
                for k, v in row.items()
                if k in _FIELDS and type(v) in (int, float) and 0 <= v <= 2**53 - 1
            }
            for row in rows[:32]
            if isinstance(row, dict)
        ]
        if any(clean):
            result["video_reads"] = [row for row in clean if row]
    audio = metadata.get("audio_inputs")
    if type(audio) is int and 0 < audio <= 1024:
        result["audio_inputs"] = audio
    if result:
        notes = metadata.get("media_observations")
        if (
            isinstance(notes, str)
            and notes.strip()
            and not re.search(
                r"(?i)data:|;base64,|sage-workspace-video:|[A-Za-z0-9+/]{128}", notes
            )
        ):
            result["media_observations"] = notes[:1600]
    return result


def media_history_text(metadata: dict) -> str:
    evidence = media_evidence(metadata)
    if not evidence:
        return ""
    notes = evidence.pop("media_observations", "")
    return (
        "Media delivered on this earlier turn (clip numbers local to that turn). "
        "Keep prior observations within their recorded coverage. A later turn need not "
        "repeat these reads merely because the original bytes are not replayed. "
        + json.dumps(evidence)
        + (
            "\nIntermediate observations (also see the associated reply): " + notes
            if notes
            else ""
        )
    )
