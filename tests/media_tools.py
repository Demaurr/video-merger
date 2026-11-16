"""Synthetic media and measurement helpers for engine-level integration tests.

Clips carry a white flash and an audio beep at the same instants (the first
0.1 s of every second), so audio/video synchronisation can be measured from
the rendered output alone.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=True, **kwargs)


def make_clip(
    path: Path,
    seconds: float,
    *,
    size: str = "160x90",
    fps: int = 30,
    freq: int = 880,
    audio: bool = True,
    period: float = 1.0,
    background: str = "black",
) -> Path:
    """A clip whose picture flashes white and whose audio beeps every ``period`` s."""
    video = (
        f"color=c={background}:s={size}:r={fps},"
        f"drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='lt(mod(t,{period}),0.1)'"
    )
    cmd = ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", video]
    if audio:
        cmd += [
            "-f", "lavfi", "-i",
            f"aevalsrc='0.7*sin(2*PI*{freq}*t)*lt(mod(t,{period}),0.1)':s=44100:c=mono",
        ]
    cmd += ["-t", f"{seconds}", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if audio:
        cmd += ["-c:a", "aac", "-b:a", "128k"]
    cmd.append(str(path))
    run(cmd)
    return path


def probe(path: Path) -> dict:
    out = run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)])
    return json.loads(out.stdout)


def stream_durations(path: Path) -> tuple[float | None, float | None]:
    video = audio = None
    for stream in probe(path)["streams"]:
        value = stream.get("duration")
        if stream["codec_type"] == "video":
            video = float(value) if value else None
        elif stream["codec_type"] == "audio":
            audio = float(value) if value else None
    return video, audio


def _onsets(samples: list[tuple[float, float]], threshold: float) -> list[float]:
    onsets, high = [], False
    for time, level in samples:
        if level >= threshold and not high:
            onsets.append(time)
        high = level >= threshold
    return onsets


def flash_onsets(path: Path, crop: str | None = None) -> list[float]:
    """Times at which the picture (or a ``w:h:x:y`` crop of it) turns bright."""
    chain = f"crop={crop}," if crop else ""
    proc = run([
        "ffmpeg", "-v", "error", "-i", str(path), "-an", "-vf",
        f"{chain}signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-",
        "-f", "null", "-",
    ])
    samples, time = [], 0.0
    for line in proc.stdout.splitlines():
        if "pts_time:" in line:
            time = float(line.split("pts_time:")[1])
        elif "YAVG=" in line:
            samples.append((time, float(line.split("=")[1])))
    return _onsets(samples, 128.0)


def beep_onsets(path: Path, freq: int | None = None, threshold_db: float = -30.0) -> list[float]:
    """Times at which the audio (optionally only around ``freq`` Hz) gets loud."""
    band = f"bandpass=f={freq}:width_type=h:w=80," if freq else ""
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-af",
         f"{band}asetnsamples=n=441:p=0,astats=metadata=1:reset=1,"
         "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
         "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )
    samples, time = [], 0.0
    for line in proc.stdout.splitlines():
        if "pts_time:" in line:
            time = float(line.split("pts_time:")[1])
        elif "RMS_level=" in line:
            value = line.split("=")[1]
            samples.append((time, -120.0 if value in ("-inf", "nan") else float(value)))
    return _onsets(samples, threshold_db)


def max_sync_error(flashes: list[float], beeps: list[float]) -> float:
    """Largest distance from a flash to its nearest beep (seconds)."""
    if not flashes or not beeps:
        return float("inf")
    return max(min(abs(b - f) for b in beeps) for f in flashes)
