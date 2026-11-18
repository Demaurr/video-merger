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


# ---- helpers for the advanced-feature tests ---------------------------------
def make_color_clip(
    path: Path,
    seconds: float,
    color: str,
    *,
    size: str = "160x90",
    tone: int | None = None,
    volume: float = 0.5,
    silent_audio: bool = False,
    noise: int = 0,
) -> Path:
    """A solid-colour clip, optionally with a continuous tone (or silent audio).

    ``noise`` adds random grain so the encoder cannot compress it to nothing,
    which bit-rate and file-size tests need.
    """
    video = f"color=c={color}:s={size}:r=30"
    if noise:
        video += f",noise=alls={noise}:allf=t+u"
    cmd = ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", video]
    if tone is not None:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency={tone}:sample_rate=44100"]
    elif silent_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono"]
    cmd += ["-t", f"{seconds}"]
    if tone is not None:
        cmd += ["-af", f"volume={volume}"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if tone is not None or silent_audio:
        cmd += ["-c:a", "aac", "-b:a", "128k"]
    cmd.append(str(path))
    run(cmd)
    return path


def frame_rgb(path: Path, at: float) -> tuple[int, int, bytes]:
    """Width, height and raw RGB24 bytes of the frame at ``at`` seconds."""
    info = next(s for s in probe(path)["streams"] if s["codec_type"] == "video")
    width, height = info["width"], info["height"]
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{at}", "-i", str(path), "-frames:v", "1",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True,
    )
    return width, height, proc.stdout


def pixel(frame: tuple[int, int, bytes], x: int, y: int) -> tuple[int, int, int]:
    width, _height, data = frame
    offset = (y * width + x) * 3
    return data[offset], data[offset + 1], data[offset + 2]


def frames_differ(a: tuple[int, int, bytes], b: tuple[int, int, bytes], tolerance: int = 24) -> int:
    """How many pixels differ by more than ``tolerance`` in any channel."""
    return sum(
        1
        for i in range(0, min(len(a[2]), len(b[2])), 3)
        if max(abs(a[2][i + k] - b[2][i + k]) for k in range(3)) > tolerance
    )


def loudness_of(path: Path, start: float, duration: float) -> float:
    """Integrated loudness (LUFS) of a slice of ``path``."""
    from video_merger.media import measure_loudness

    slice_path = path.with_name(f"{path.stem}_slice_{start}_{duration}.wav")
    run(["ffmpeg", "-loglevel", "error", "-y", "-ss", f"{start}", "-t", f"{duration}",
         "-i", str(path), "-vn", str(slice_path)])
    value = measure_loudness(slice_path)
    return -120.0 if value is None else value


def band_level(path: Path, start: float, duration: float, freq: int) -> float:
    """Mean level (dB) of the ``freq`` Hz band in a slice of ``path``."""
    proc = subprocess.run(
        ["ffmpeg", "-v", "info", "-ss", f"{start}", "-t", f"{duration}", "-i", str(path),
         "-vn", "-af", f"bandpass=f={freq}:width_type=h:w=40,volumedetect", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )
    for line in proc.stderr.splitlines():
        if "mean_volume:" in line:
            return float(line.split("mean_volume:")[1].split()[0])
    return -120.0
