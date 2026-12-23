"""Local decoder for request-bound Responses video IDs. No model-supplied paths."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import tempfile
import wave
from contextlib import asynccontextmanager, suppress
from fractions import Fraction
from pathlib import Path

from sagents.v2.concurrency import auxiliary_capacity
from sagents.v2.model.plugins._shared.image_limits import json_bytes
from sagents.v2.runtime.artifact.workspace_video import (
    WorkspaceVideo,
    WorkspaceVideoChanged,
)

# Restrict probing as well as decoding. Do not load playlists or external resources.
_INPUT = (
    "-format_whitelist",
    "mov,matroska,webm,avi,mpeg,mpegts,flv,asf",
    "-max_alloc",
    "134217728",
)
MAX_AUDIO_SECONDS = 1200
DEFAULT_MAX_FRAMES = 450
DEFAULT_FRAME_BYTES = 16 * 1024 * 1024


class _TooLarge(ValueError):
    pass


class _ReadLimit(ValueError):
    """Only model-safe, actionable messages. Never include paths or decoder errors."""


async def _run(*args: str, limit: int, source=None) -> bytes:
    if source is not None:
        source.seek(0)
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=source if source is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={
            k: os.environ[k]
            for k in ("PATH", "SystemRoot", "SYSTEMROOT", "TEMP", "TMP")
            if k in os.environ
        },
    )
    try:
        assert proc.stdout is not None
        async with asyncio.timeout(90):
            data = bytearray()
            while chunk := await proc.stdout.read(65536):
                data.extend(chunk)
                if len(data) > limit:
                    raise _TooLarge("Decoder output too large")
            if await proc.wait() or not data:
                raise ValueError("Cannot decode the requested video")
            return bytes(data)
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.communicate()


def _number(value) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Invalid video time or rate")
    return float(value)


def _pixels(value, minimum=1) -> int:
    if type(value) is not int or not minimum <= value <= 16384:
        raise ValueError("Invalid video dimensions")
    return value


async def _metadata(path: str, source=None) -> dict:
    raw = await _run(
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "fd" if source is not None else "file",
        *_INPUT,
        "-show_entries",
        "format=duration:stream=codec_type,width,height,avg_frame_rate,r_frame_rate,duration:stream_side_data=rotation",
        "-of",
        "json",
        path,
        limit=128 * 1024,
        source=source,
    )
    info = json.loads(raw)
    streams = info["streams"]
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    width, height = _pixels(video["width"]), _pixels(video["height"])
    if any(s.get("rotation", 0) % 180 for s in video.get("side_data_list", [])):
        width, height = height, width
    rate = video.get("avg_frame_rate")
    if not rate or rate in ("0/0", "0/1"):
        rate = video["r_frame_rate"]
    fps = float(Fraction(rate))
    duration = _number(
        float(info.get("format", {}).get("duration") or video["duration"])
    )
    if not (0 < fps <= 1000 and duration > 0):
        raise ValueError("Invalid stream metadata")
    return {
        "width": width,
        "height": height,
        "source_fps": fps,
        "duration_seconds": duration,
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
    }


def _data_url(mime, data):
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


async def _frames(command, spec, meta, start, end, source, max_frames, frame_bytes):
    fps = _number(spec["fps"])
    if not 0 < fps <= 120 or (end - start) * fps > max_frames:
        raise _ReadLimit(
            f"At most {max_frames} frames per read. Use a positive fps no higher than "
            f"{min(120, max_frames / (end - start)):.6g} for this interval, or shorten it."
        )
    count = math.ceil((end - start) * fps)
    # Output -t rounds to the sampled time base and can discard the last sample.
    filters = [
        f"trim=duration={end - start}",
        f"fps=fps={fps}:start_time=0:round=up:eof_action=pass",
    ]
    width, height = meta["width"], meta["height"]
    if (crop := spec.get("crop")) is not None:
        x, y = _pixels(crop["x"], 0), _pixels(crop["y"], 0)
        w, h = _pixels(crop["width"]), _pixels(crop["height"])
        if x + w > width or y + h > height:
            raise ValueError("Invalid crop")
        filters.append(f"crop={w}:{h}:{x}:{y}:exact=1")
        width, height = w, h
    if (size := spec.get("size")) is not None:
        width, height = _pixels(size["width"]), _pixels(size["height"])
        filters.append(f"scale={width}:{height}")
    if width * height > 8294400 or width * height * count > 150_000_000:
        raise _ReadLimit(
            "Pixel budget exceeded. Use smaller frames.size or a lower fps."
        )
    # Keep the requested sampling and dimensions intact. Control JPEG quality
    # independently of the provider's temporal compression hint.
    raw_limit = frame_bytes * 3 // 4
    for quality in (3, 12, 23):
        if raw_limit <= 0:
            break
        try:
            raw = await _run(
                *command,
                "-map",
                "0:v:0",
                "-an",
                "-vf",
                ",".join(filters),
                "-frames:v",
                str(count),
                "-c:v",
                "mjpeg",
                "-q:v",
                str(quality),
                "-threads",
                "1",
                "-f",
                "image2pipe",
                "pipe:1",
                limit=raw_limit,
                source=source,
            )
        except _TooLarge:
            continue
        frames = _parse_jpegs(raw, start, end, fps)
        if frames and json_bytes(frames) <= frame_bytes:
            return frames
    raise _ReadLimit(
        f"Frames exceed the {frame_bytes}-byte budget. Reduce frames.size or fps, or request a shorter interval."
    )


def _parse_jpegs(raw, start, end, fps):
    parts = raw.split(b"\xff\xd9")
    if parts[-1] or any(not p.startswith(b"\xff\xd8") for p in parts[:-1]):
        raise ValueError("Invalid frame")
    return [
        {
            "timestamp_seconds": start + i / fps,
            "image_url": _data_url("image/jpeg", part + b"\xff\xd9"),
        }
        for i, part in enumerate(parts[:-1])
        if start + i / fps < end
    ]


async def _audio(command, start, duration, source):
    # Edited tracks can have overlapping timestamps at joins. -t alone limits
    # timestamps, while the provider checks the number of decoded samples.
    # Align at 24 kHz before capping samples so we keep the end of the clip.
    rate = 24000
    # Subtracting nonzero timestamps can put an exact sample boundary just
    # below an integer. Allow one end-timestamp ULP before flooring the cap.
    sample_limit = int((duration + math.ulp(start + duration)) * rate)
    command = (
        *command,
        "-t",
        str(duration),
        "-map",
        "0:a:0",
        "-vn",
        "-ac",
        "1",
        "-af",
        (
            f"aresample={rate}:async=1:first_pts=0:min_hard_comp=0.001,"
            f"atrim=end_sample={sample_limit}"
        ),
    )
    if duration > 30:
        # A long WAV would exceed the audio data URL limit. Encode AAC in
        # a seekable M4A container so the duration excludes encoder padding.
        with tempfile.TemporaryDirectory(prefix="sage-audio-") as folder:
            path = Path(folder) / "clip.m4a"
            await _run(
                *command,
                "-c:a",
                "aac",
                "-b:a",
                "32000",
                "-fs",
                "16000000",
                str(path),
                "-progress",
                "pipe:1",
                limit=1024 * 1024,
                source=source,
            )
            if not 0 < path.stat().st_size < 16_000_000:
                raise _ReadLimit(
                    "Audio exceeds the byte budget. Request a shorter interval."
                )
            data = await asyncio.to_thread(path.read_bytes)
            return {"start_seconds": start, "audio_url": _data_url("audio/mp4", data)}

    pcm = await _run(
        *command,
        "-f",
        "s16le",
        "pipe:1",
        limit=2 * 1024 * 1024,
        source=source,
    )
    if len(pcm) < 600:
        raise ValueError("Audio is shorter than 12.5 ms")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "NONE"))
        wav.writeframes(pcm)
    return {"start_seconds": start, "audio_url": _data_url("audio/wav", buf.getvalue())}


class LocalVideo:
    def __init__(
        self,
        data: bytes | WorkspaceVideo,
        *,
        max_frames=DEFAULT_MAX_FRAMES,
        frame_bytes=DEFAULT_FRAME_BYTES,
        max_audio_seconds=MAX_AUDIO_SECONDS,
    ):
        self.data = data
        self.metadata = None
        self.max_frames = max_frames
        self.frame_bytes = frame_bytes
        self.max_audio_seconds = max_audio_seconds

    @asynccontextmanager
    async def _source(self):
        if isinstance(self.data, WorkspaceVideo):
            with self.data.open() as stream:
                yield "fd:", stream
        else:
            with tempfile.TemporaryDirectory(prefix="sage-video-") as folder:
                path = Path(folder) / "media"
                await asyncio.to_thread(path.write_bytes, self.data)
                yield str(path), None

    async def read(
        self, call: dict, *, budget: int = DEFAULT_FRAME_BYTES
    ) -> dict | str:
        try:
            async with (
                auxiliary_capacity("model-media"),
                self._source() as (path, source),
            ):
                if self.metadata is None:
                    self.metadata = await _metadata(path, source)
                if call["type"] == "video_metadata_call":
                    return self.metadata
                return await self._segment(path, call, self.metadata, source, budget)
        except WorkspaceVideoChanged:
            return "The workspace video changed. Attach it again before reading."
        except _ReadLimit as exc:
            return str(exc)
        except (
            ValueError,
            TypeError,
            KeyError,
            ArithmeticError,
            OSError,
            AttributeError,
        ):
            # A model can ask for a smaller read. Never return decoder logs or paths.
            return "Could not read this media. Request a shorter valid interval or smaller frames."

    async def _segment(self, path, call, meta, source, budget):
        start = _number(call["start_seconds"])
        end = min(_number(call["end_seconds"]), meta["duration_seconds"])
        modes = call["modalities"]
        if (
            not 0 <= start < end
            or not isinstance(modes, list)
            or not modes
            or not set(modes) <= {"frames", "audio"}
        ):
            raise ValueError("Invalid read")
        if (
            "audio" in modes
            and meta["has_audio"]
            and end - start > self.max_audio_seconds
        ):
            raise _ReadLimit(
                f"Audio is limited to {self.max_audio_seconds} seconds per read. Split the soundtrack or request frames only."
            )
        command = (
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-protocol_whitelist",
            "fd" if source is not None else "file",
            *_INPUT,
            "-ss",
            str(start),
            "-i",
            path,
        )
        result = {}
        if "audio" in modes and meta["has_audio"]:
            result["audio"] = await _audio(command, start, end - start, source)
            budget -= len(result["audio"]["audio_url"]) + 80
        if "frames" in modes:
            result["frames"] = await _frames(
                command,
                call["frames"],
                meta,
                start,
                end,
                source,
                self.max_frames,
                min(self.frame_bytes, budget),
            )
        return result or "This video has no audio track."
