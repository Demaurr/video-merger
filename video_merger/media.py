from __future__ import annotations

import json
import math
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any


# Keeps ffmpeg/ffprobe from flashing a console window on Windows (0 elsewhere).
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class MediaError(Exception):
    """Raised when an input file cannot be used as a video."""


@dataclass(frozen=True, slots=True)
class VideoInfo:
    path: Path
    duration: float
    width: int
    height: int
    has_audio: bool
    fps: float | None = None
    video_codec: str = "unknown"
    audio_codec: str | None = None
    file_size_bytes: int = 0
    bitrate: int | None = None


def _positive_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _frame_rate(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        rate = float(Fraction(value))
    except (ValueError, ZeroDivisionError, OverflowError):
        return None
    return rate if math.isfinite(rate) and rate > 0 else None


def _positive_integer(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number > 0 else None


def probe_video(path: Path, ffprobe: str = "ffprobe") -> VideoInfo:
    command = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "format=duration,bit_rate:stream=codec_type,codec_name,width,height,"
        "duration,avg_frame_rate,r_frame_rate",
        "-of",
        "json",
        str(path),
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, check=False, creationflags=NO_WINDOW
        )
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

    audio_stream = next(
        (stream for stream in streams if stream.get("codec_type") == "audio"),
        None,
    )
    fps = _frame_rate(video_stream.get("avg_frame_rate")) or _frame_rate(
        video_stream.get("r_frame_rate")
    )
    try:
        file_size_bytes = path.stat().st_size
    except OSError as exc:
        raise MediaError(f"Could not read file size for '{path}': {exc}") from exc
    format_bitrate = (
        _positive_integer(format_data.get("bit_rate"))
        if isinstance(format_data, dict)
        else None
    )
    bitrate = format_bitrate or round(file_size_bytes * 8 / duration)

    return VideoInfo(
        path=path,
        duration=duration,
        width=width,
        height=height,
        has_audio=any(
            stream.get("codec_type") == "audio" for stream in streams
        ),
        fps=fps,
        video_codec=str(video_stream.get("codec_name") or "unknown"),
        audio_codec=(
            str(audio_stream.get("codec_name") or "unknown")
            if audio_stream is not None
            else None
        ),
        file_size_bytes=file_size_bytes,
        bitrate=bitrate,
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
        result = subprocess.run(
            command, capture_output=True, text=True, check=False, creationflags=NO_WINDOW
        )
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


def probe_audio_duration(path: Path, ffprobe: str = "ffprobe") -> float | None:
    """Length of an audio source in seconds, or None when it cannot be determined."""
    command = [
        ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path),
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, check=False, creationflags=NO_WINDOW
        )
        value = json.loads(result.stdout)["format"]["duration"]
        duration = float(value)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return duration if math.isfinite(duration) and duration > 0 else None
