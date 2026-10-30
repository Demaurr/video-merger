from __future__ import annotations

import json
import math
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class MediaError(Exception):
    """Raised when an input file cannot be used as a video."""


@dataclass(frozen=True, slots=True)
class VideoInfo:
    path: Path
    duration: float
    width: int
    height: int
    has_audio: bool


def _positive_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def probe_video(path: Path, ffprobe: str = "ffprobe") -> VideoInfo:
    command = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=codec_type,width,height,duration",
        "-of",
        "json",
        str(path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise MediaError(f"Could not run ffprobe: {exc}") from exc

    if result.returncode:
        detail = result.stderr.strip() or "ffprobe returned an error."
        raise MediaError(f"Could not read '{path}': {detail}")

    try:
        metadata = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise MediaError(f"ffprobe returned invalid metadata for '{path}'.") from exc

    if not isinstance(metadata, dict):
        raise MediaError(f"ffprobe returned invalid metadata for '{path}'.")
    streams = metadata.get("streams")
    if not isinstance(streams, list) or not all(
        isinstance(stream, dict) for stream in streams
    ):
        raise MediaError(f"No readable streams were found in '{path}'.")
    video_stream = next(
        (stream for stream in streams if stream.get("codec_type") == "video"),
        None,
    )
    if video_stream is None:
        raise MediaError(f"'{path}' does not contain a video stream.")

    format_data = metadata.get("format")
    format_duration = (
        format_data.get("duration") if isinstance(format_data, dict) else None
    )
    duration = _positive_number(video_stream.get("duration"))
    if duration is None:
        duration = _positive_number(format_duration)
    if duration is None:
        raise MediaError(f"Could not determine a finite, positive duration for '{path}'.")

    try:
        width = int(video_stream["width"])
        height = int(video_stream["height"])
    except (KeyError, TypeError, ValueError) as exc:
        raise MediaError(f"Could not determine the video dimensions for '{path}'.") from exc
    if width <= 0 or height <= 0:
        raise MediaError(f"'{path}' has invalid video dimensions ({width}x{height}).")

    return VideoInfo(
        path=path,
        duration=duration,
        width=width,
        height=height,
        has_audio=any(
            stream.get("codec_type") == "audio" for stream in streams
        ),
    )


def probe_audio(path: Path, ffprobe: str = "ffprobe") -> None:
    command = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type",
        "-of",
        "json",
        str(path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise MediaError(f"Could not run ffprobe: {exc}") from exc

    if result.returncode:
        detail = result.stderr.strip() or "ffprobe returned an error."
        raise MediaError(f"Could not read audio track '{path}': {detail}")
    try:
        metadata = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise MediaError(f"ffprobe returned invalid metadata for '{path}'.") from exc
    if not isinstance(metadata, dict):
        raise MediaError(f"ffprobe returned invalid metadata for '{path}'.")
    streams = metadata.get("streams")
    if not isinstance(streams, list) or not all(
        isinstance(stream, dict) for stream in streams
    ):
        raise MediaError(f"No readable streams were found in '{path}'.")
    if not any(stream.get("codec_type") == "audio" for stream in streams):
        raise MediaError(f"'{path}' does not contain an audio stream.")
