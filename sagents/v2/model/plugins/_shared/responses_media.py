"""Request-scoped media for Responses. Never persist temporary Files API IDs."""

from __future__ import annotations

import base64
import logging
import re
import shutil
from contextlib import suppress
from typing import Any

from anyio import move_on_after

from sagents.v2.concurrency import bounded_to_thread
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.model.contracts import ModelCapabilities
from sagents.v2.model.plugins._shared.image_limits import json_bytes
from sagents.v2.model.plugins._shared.media import (
    MediaKind,
    accepts_media,
    omitted_media_text,
)
from sagents.v2.model.plugins._shared.responses_video import (
    DEFAULT_FRAME_BYTES,
    DEFAULT_MAX_FRAMES,
    MAX_AUDIO_SECONDS,
    LocalVideo,
)
from sagents.v2.model.plugins._shared.wire import wire_value
from sagents.v2.runtime.artifact.media import MAX_INLINE_MEDIA_BYTES
from sagents.v2.runtime.artifact.workspace_video import PREFIX, resolve_workspace_video

_SEPARATE_AUDIO = "The requested soundtrack is supplied as a separate audio input."
_VIDEO_ITEMS = {
    "video_metadata_call",
    "video_metadata_call_output",
    "video_read_call",
    "video_read_call_output",
}
_LOG = logging.getLogger(__name__)


def _invalid_media(message: str) -> SageV2Error:
    return SageV2Error(
        RuntimeErrorInfo(
            code="model.invalid_media",
            category=ErrorCategory.VALIDATION,
            message=message,
            safe_to_resume=True,
        )
    )


def _video_bytes(uri: str) -> bytes:
    encoded = uri.partition(",")[2]
    if len(encoded) > 4 * ((MAX_INLINE_MEDIA_BYTES + 2) // 3):
        raise _invalid_media("Video attachment exceeds the workspace attachment limit.")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise _invalid_media("Invalid Base64 video attachment.") from None
    if not 0 < len(raw) <= MAX_INLINE_MEDIA_BYTES:
        raise _invalid_media("Invalid video attachment size.")
    return raw


class ResponsesMedia:
    """Plan synchronously for diagnostics and upload only when starting a stream."""

    def __init__(
        self,
        capabilities: ModelCapabilities,
        *,
        tools_disabled: bool,
        execution: str = "server",
        run_id: str = "",
        max_frames: int = DEFAULT_MAX_FRAMES,
        frame_bytes: int = DEFAULT_FRAME_BYTES,
        retry: int = 0,
    ):
        self.execution = execution
        self.run_id = run_id
        level = (
            min(2, max(0, retry)) if type(retry) is int and execution == "client" else 0
        )
        self.separate_reads = bool(level)
        self.audio_fallback = bool(level) and accepts_media(capabilities, "audio")
        self.max_audio_seconds = (MAX_AUDIO_SECONDS, 60, 30)[level]
        self.max_frames = max(1, max_frames // (2**level))
        self.frame_bytes = max(1, frame_bytes // (2**level))
        self.audio_inputs = 0
        self.observations = ""
        self.sent_segment = False
        self.local: dict[str, LocalVideo] = {}
        self.seen: set[str] = set()
        self.video_reads: list[dict[str, float | int]] = []
        self.local_bytes = 0
        self.capabilities = capabilities
        self.tools_disabled = tools_disabled
        self.pending: dict[str, dict[str, str]] = {}
        self.uploaded: list[str] = []

    def part(self, kind: MediaKind, block: Any, *, current: bool) -> dict[str, str]:
        def notice(text: str) -> dict[str, str]:
            return {"type": "input_text", "text": text}

        if not accepts_media(self.capabilities, kind):
            return notice(omitted_media_text(kind))
        if not current:
            return notice(
                f"[Historical {kind} reference. Raw bytes are not replayed. "
                "This says nothing about whether earlier reads succeeded. Keep earlier "
                "observations. Reattach only if new inspection is needed.]"
            )
        mime = (block.mime_type or "").lower()
        workspace = (
            kind == "video"
            and self.execution == "client"
            and block.uri.startswith(PREFIX)
        )
        if not re.fullmatch(rf"{kind}/[a-z0-9.+-]+", mime) or not (
            workspace or block.uri.startswith(f"data:{mime};base64,")
        ):
            return notice(f"[Use a workspace {kind} file for Responses media input.]")
        if kind == "audio":
            self.audio_inputs += 1
            url = block.uri
            if mime == "audio/m4a":
                url = url.replace("data:audio/m4a;", "data:audio/mp4;", 1)
            return {"type": "input_audio", "audio_url": url}
        if self.tools_disabled:
            return notice("[Video omitted because video_read requires tools.]")
        if self.execution == "client":
            return self.pending.setdefault(
                block.uri,
                {
                    "type": "input_video_reference",
                    "execution": "client",
                    "video_id": f"clip_{len(self.pending) + 1}",
                },
            )
        # Repeated references in this request share one owned upload.
        return self.pending.setdefault(
            block.uri,
            {
                "type": "input_video_reference",
                "execution": "server",
                "file_id": f"<pending-upload-{len(self.pending) + 1}>",
            },
        )

    async def prepare(self, client: Any) -> None:
        if (
            self.pending
            and self.execution == "client"
            and not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe"))
        ):
            raise _invalid_media(
                "Client video reading requires ffmpeg and ffprobe on PATH."
            )
        for uri, part in self.pending.items():
            if self.execution == "client" and uri.startswith(PREFIX):
                try:
                    raw = await resolve_workspace_video(uri, self.run_id)
                except (ValueError, OSError, TypeError, SageV2Error) as exc:
                    raise _invalid_media(
                        "Video reference expired. Attach the workspace video again."
                    ) from exc
            else:
                raw = await bounded_to_thread(
                    "model-media", lambda uri=uri: _video_bytes(uri)
                )
            if self.execution == "client":
                if isinstance(raw, bytes):
                    self.local_bytes += len(raw)
                    if self.local_bytes > 32_000_000:
                        raise _invalid_media("Inline video attachment budget exceeded.")
                self.local[part["video_id"]] = LocalVideo(
                    raw,
                    max_frames=self.max_frames,
                    frame_bytes=self.frame_bytes,
                    max_audio_seconds=self.max_audio_seconds,
                )
                continue
            mime = uri[5 : uri.index(";")]
            suffix = {"quicktime": "mov", "x-flv": "flv"}.get(mime[6:], mime[6:])
            # Expiry also covers process death or a lost upload response.
            uploaded = await client.files.create(
                file=(f"video.{suffix}", raw, mime),
                purpose="user_data",
                expires_after={"anchor": "created_at", "seconds": 3600},
            )
            file_id = wire_value(uploaded, "id")
            if not isinstance(file_id, str) or not re.fullmatch(
                r"[A-Za-z0-9_-]{1,64}", file_id
            ):
                raise _invalid_media("Files API returned an invalid video ID.")
            self.uploaded.append(file_id)
            part["file_id"] = file_id

    async def cleanup(self, client: Any) -> None:
        # Cleanup must not replace the original provider error or cancel signal.
        for file_id in self.uploaded:
            with suppress(Exception):
                with move_on_after(5, shield=True):
                    result = await client.files.delete(file_id)
                    if wire_value(result, "deleted") is True:
                        continue
            _LOG.warning(
                "Could not confirm video deletion; relying on Files API expiry."
            )

    def is_video_item(self, item: Any) -> bool:
        if wire_value(item, "type") not in _VIDEO_ITEMS:
            return False
        if (
            not self.pending
            or wire_value(item, "execution") not in (None, self.execution)
            or (
                self.execution == "client"
                and wire_value(item, "type").endswith("_output")
            )
        ):
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="model.response_unsupported",
                    category=ErrorCategory.PROVIDER_PERMANENT,
                    message="Unexpected Responses video execution mode.",
                    safe_to_resume=True,
                )
            )
        return True

    async def read_round(self, idle, events) -> tuple[list[Any], Any]:
        """Buffer visible deltas until the terminal output resolves local calls."""
        previews = []
        async for event in events:
            kind = wire_value(event, "type")
            if kind in {
                "response.failed",
                "error",
                "response.incomplete",
                "response.completed",
            } or (not kind and wire_value(event, "error")):
                return previews, event
            if kind in {"response.output_item.added", "response.output_item.done"}:
                self.is_video_item(wire_value(event, "item"))
                idle.progress()
            if kind in {
                "response.output_text.delta",
                "response.refusal.delta",
                "response.reasoning_summary_text.delta",
                "response.reasoning_text.delta",
                "response.function_call_arguments.delta",
            } and wire_value(event, "delta"):
                idle.progress()
                # Ordinary function arguments come from the final complete item.
                if kind != "response.function_call_arguments.delta":
                    previews.append(event)
        return [], None

    def guidance(self, rounds: int) -> str:
        recovery = (
            "The provider failed after receiving a media segment. Request frames and audio "
            "in separate calls, one segment at a time. Use short targeted intervals. "
            "If the request budget runs out, report the exact remaining gaps. "
            if self.separate_reads
            else ""
        )
        return (
            recovery
            + f"Client video limits: {self.max_frames} frames per read, {self.frame_bytes} encoded frame bytes, "
            f"{self.max_audio_seconds} seconds of audio per read, {rounds} model requests including the final answer. "
            "For long videos start with a sparse frames-only overview. Choose fps <= frame limit / seconds. "
            "Preserve source aspect ratio. Do not upscale. Use smaller frames.size or lower fps when needed. "
            "Read soundtracks separately in intervals. "
            "Before the next read, write a short timestamped observation for the previous one. "
            "Earlier media may be replaced by these notes. Never claim coverage of unobserved details."
        )

    def remember_observations(self, output):
        # Only public text accompanying a confirmed continuation. Never copy
        # reasoning, function arguments, identifiers or arbitrary provider fields.
        if not self.sent_segment:
            return
        for item in output:
            if item.get("type") != "message" or item.get("role") != "assistant":
                continue
            for part in item.get("content") or ():
                if part.get("type") == "output_text" and isinstance(
                    part.get("text"), str
                ):
                    note = part["text"].strip()
                    if note:
                        self.observations = (
                            self.observations + "\n" + note[:400]
                        ).strip()[:1600]

    @staticmethod
    def compact_history(items: list[dict], output: list[dict]) -> list[dict]:
        """Start a fresh media window while retaining metadata and timestamped observations."""
        reads = [i for i in output if i.get("type") == "video_read_call"]
        if not reads and not any(
            i.get("type") == "video_metadata_call" for i in output
        ):
            return items
        audio = any("audio" in (c.get("modalities") or []) for c in reads)
        history = []
        calls = {}
        remove_soundtrack = False
        for item in items:
            kind = item.get("type")
            if kind == "video_read_call":
                calls[item["call_id"]] = item
                continue
            if kind == "video_read_call_output" and item.get("call_id") in calls:
                call = calls[item["call_id"]]
                data = item.get("output")
                if data == _SEPARATE_AUDIO:
                    remove_soundtrack = True
                    note = (
                        f"Earlier soundtrack delivered for {call['video_id']} at "
                        f"{call['start_seconds']}–{call['end_seconds']} seconds. Keep these observations."
                    )
                elif isinstance(data, dict):
                    note = (
                        f"Earlier read {call['video_id']} at {call.get('start_seconds')}–"
                        f"{call.get('end_seconds')} seconds: {len(data.get('frames', []))} sampled frames, "
                        f"audio {'included' if 'audio' in data else 'absent'}. "
                        "Previous media was delivered. Keep those observations and reread only for new details."
                    )
                else:
                    note = f"Earlier video read failed: {data}"
                history.append({"role": "assistant", "content": note})
                continue
            if (
                remove_soundtrack
                and item.get("role") == "user"
                and isinstance(item.get("content"), list)
                and len(item["content"]) == 2
                and item["content"][0].get("text", "").startswith(_SEPARATE_AUDIO)
                and item["content"][1].get("type") == "input_audio"
            ):
                remove_soundtrack = False
                continue
            if (
                audio
                and item.get("role") == "user"
                and isinstance(item.get("content"), list)
            ):
                item = {
                    **item,
                    "content": [
                        {
                            "type": "input_text",
                            "text": "[Standalone audio was sent earlier. Keep its observations while inspecting the soundtrack.]",
                        }
                        if part.get("type") == "input_audio"
                        else part
                        for part in item["content"]
                    ],
                }
            history.append(item)
        return history

    async def fulfill(self, output: list[dict], budget: int) -> list[dict]:
        """Only dispatch video protocol calls. Ordinary functions belong to the Agent."""
        calls = [item for item in output if self.is_video_item(item)]
        if not calls:
            return []
        if any(
            i.get("type")
            not in {"message", "reasoning", "video_read_call", "video_metadata_call"}
            for i in output
        ):
            raise _invalid_media(
                "Unexpected mixed output with parallel tool calls disabled."
            )
        if len(self.seen) + len(calls) > 32:
            raise _invalid_media("Video call budget exhausted.")
        for call in calls:
            key = call.get("call_id")
            vid = call.get("video_id")
            if (
                not isinstance(key, str)
                or not key.strip()
                or key in self.seen
                or not isinstance(vid, str)
                or vid not in self.local
                or call.get("status", "completed") != "completed"
                or (
                    call["type"] == "video_read_call"
                    and call.get("status") != "completed"
                )
            ):
                raise _invalid_media(
                    "Unknown video, duplicate call or unconfirmed video read."
                )
            self.seen.add(key)
            call["execution"] = "client"
        results = []
        has_audio = False
        sent_read = False
        soundtrack = None
        for call in calls:
            segment = call["type"] == "video_read_call"
            modes = call.get("modalities") or []
            if not isinstance(modes, list):
                data = "Invalid modalities. Request frames or audio."
            elif self.separate_reads and segment and (sent_read or len(modes) != 1):
                data = (
                    "Recovery limit: request a single frames-only or audio-only segment "
                    f"at a time. Audio may cover at most {self.max_audio_seconds} seconds."
                )
            elif has_audio and "audio" in modes:
                data = "Only one soundtrack interval per request. Ask for the next audio interval separately."
            else:
                data = await self.local[call["video_id"]].read(
                    call, budget=budget - 160
                )
            result = {
                "type": call["type"] + "_output",
                "execution": "client",
                "call_id": call["call_id"],
                "output": data,
            }
            if call["type"] == "video_read_call":
                result["status"] = "completed"
            # On recovery, routes supporting standalone audio can deliver the exact
            # requested clip as input_audio while still pairing the provider's call.
            attachment = None
            if (
                self.audio_fallback
                and isinstance(data, dict)
                and set(data) == {"audio"}
            ):
                result["output"] = _SEPARATE_AUDIO
                attachment = {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": (
                                f"{_SEPARATE_AUDIO} {call['video_id']}, requested "
                                f"{call['start_seconds']}–{call['end_seconds']} seconds."
                            ),
                        },
                        {
                            "type": "input_audio",
                            "audio_url": data["audio"]["audio_url"],
                        },
                    ],
                }
            size = json_bytes(result) + 1
            if attachment:
                size += json_bytes(attachment) + 1
            if size > budget:
                result["output"] = (
                    "Segment too large. Ask for fewer frames or a shorter interval."
                )
                size = json_bytes(result) + 1
            elif attachment:
                soundtrack = attachment
            delivered = (
                data if result["output"] == _SEPARATE_AUDIO else result["output"]
            )
            if isinstance(delivered, dict) and "audio" in delivered:
                has_audio = True
            if isinstance(delivered, dict):
                sent_read |= segment
                # Record only what survived the final byte check. Never copy
                # arbitrary model arguments, paths or encoded media to the judge.
                evidence = {"clip": int(call["video_id"].removeprefix("clip_"))}
                if call["type"] == "video_metadata_call":
                    evidence["duration_seconds"] = delivered["duration_seconds"]
                else:
                    evidence.update(
                        requested_start_seconds=call["start_seconds"],
                        requested_end_seconds=call["end_seconds"],
                    )
                    if frames := delivered.get("frames"):
                        evidence.update(
                            frame_count=len(frames),
                            first_frame_seconds=frames[0]["timestamp_seconds"],
                            last_frame_seconds=frames[-1]["timestamp_seconds"],
                            fps=call["frames"]["fps"],
                        )
                        if size_spec := call["frames"].get("size"):
                            evidence.update(
                                width=size_spec["width"], height=size_spec["height"]
                            )
                    if "audio" in delivered:
                        evidence["audio_start_seconds"] = delivered["audio"][
                            "start_seconds"
                        ]
                        meta = self.local[call["video_id"]].metadata
                        if meta:
                            evidence["audio_end_seconds"] = min(
                                call["end_seconds"], meta["duration_seconds"]
                            )
                self.video_reads.append(evidence)
            budget -= size
            results.append(result)
        if soundtrack:
            results.append(soundtrack)
        self.sent_segment = sent_read
        return results
