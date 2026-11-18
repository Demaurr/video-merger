"""Small FFmpeg jobs front ends keep needing, so they do not have to run FFmpeg.

Each function validates its input, runs FFmpeg through the shared
:mod:`video_merger.process` helper (no console window on Windows, timeouts,
UTF-8 output) and either returns the result or raises :class:`MediaError`.
Outputs are written to a temporary file next to the target and moved into
place only on success, so a failure never leaves a half-written file.
"""

from __future__ import annotations

import math
import os
import tempfile
from pathlib import Path

from video_merger.process import MediaError, run_ffmpeg
from video_merger.schedule_plan import _publish_file

__all__ = ["extract_frame", "gif_to_mp4", "save_frame", "trim_section"]

FRAME_TIMEOUT_SECONDS = 30.0


def _time(value: float, label: str) -> float:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
        or value < 0
    ):
        raise MediaError(f"{label} must be a finite number of seconds, zero or more.")
    return float(value)


def _source(path: Path | str) -> Path:
    source = Path(path).expanduser()
    if not source.is_file():
        raise MediaError(f"Input file does not exist: '{source}'.")
    return source


def _prepare_output(source: Path, output: Path | str, overwrite: bool) -> Path:
    target = Path(output).expanduser().resolve()
    if os.path.normcase(str(target)) == os.path.normcase(str(source.resolve())):
        raise MediaError("The output path must be different from the input path.")
    if not target.suffix:
        raise MediaError("The output path must include a file extension.")
    if not target.parent.is_dir():
        raise MediaError(f"Output directory does not exist: '{target.parent}'.")
    if target.exists() and not overwrite:
        raise MediaError(f"Output already exists: '{target}'. Pass overwrite=True to replace it.")
    return target


def _run_to_file(command_head: list[str], command_tail: list[str], target: Path,
                 overwrite: bool, timeout: float | None, what: str) -> Path:
    """Run FFmpeg into a temporary sibling of ``target`` and publish it on success."""
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.stem}.", suffix=f".partial{target.suffix}", dir=target.parent
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        result = run_ffmpeg([*command_head, *command_tail, str(temporary)], timeout=timeout)
        if result.returncode:
            detail = (result.stderr or "").strip().splitlines()
            raise MediaError(f"{what} failed: {detail[-1] if detail else 'FFmpeg returned an error.'}")
        if not temporary.is_file() or temporary.stat().st_size == 0:
            raise MediaError(f"{what} failed: FFmpeg wrote no output.")
        try:
            _publish_file(temporary, target, overwrite=overwrite)
        except OSError as exc:
            raise MediaError(f"Could not create output '{target}': {exc}") from exc
        return target
    finally:
        temporary.unlink(missing_ok=True)


def extract_frame(
    source: Path | str,
    at: float = 0.0,
    *,
    max_width: int | None = None,
    ffmpeg: str = "ffmpeg",
    timeout: float = FRAME_TIMEOUT_SECONDS,
) -> bytes:
    """One video frame as PNG bytes, taken ``at`` seconds in.

    ``max_width`` shrinks wide frames (never enlarges), keeping the aspect ratio.
    """
    video = _source(source)
    moment = _time(at, "The frame time")
    if max_width is not None and (
        not isinstance(max_width, int) or isinstance(max_width, bool) or max_width < 2
    ):
        raise MediaError("The maximum width must be a whole number of at least 2 pixels.")
    command = [
        ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
        "-ss", f"{moment:.3f}", "-i", str(video), "-frames:v", "1",
    ]
    if max_width is not None:
        command += ["-vf", f"scale='min({max_width},iw)':-2"]
    command += ["-f", "image2pipe", "-vcodec", "png", "pipe:1"]
    result = run_ffmpeg(command, timeout=timeout, text=False)
    if result.returncode or not result.stdout:
        raise MediaError(f"No frame could be read from '{video.name}' at {moment:g} seconds.")
    return result.stdout


def save_frame(
    source: Path | str,
    output: Path | str,
    at: float = 0.0,
    *,
    max_width: int | None = None,
    overwrite: bool = False,
    ffmpeg: str = "ffmpeg",
    timeout: float = FRAME_TIMEOUT_SECONDS,
) -> Path:
    """Write one frame to a ``.png`` file and return its path."""
    video = _source(source)
    target = _prepare_output(video, output, overwrite)
    if target.suffix.lower() != ".png":
        raise MediaError("A saved frame must use a .png file name.")
    data = extract_frame(video, at, max_width=max_width, ffmpeg=ffmpeg, timeout=timeout)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.stem}.", suffix=".partial.png", dir=target.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        _publish_file(temporary, target, overwrite=overwrite)
    except OSError as exc:
        raise MediaError(f"Could not create output '{target}': {exc}") from exc
    finally:
        temporary.unlink(missing_ok=True)
    return target


def trim_section(
    source: Path | str,
    output: Path | str,
    start: float,
    end: float,
    *,
    accurate: bool = True,
    overwrite: bool = False,
    ffmpeg: str = "ffmpeg",
    timeout: float | None = None,
) -> Path:
    """Cut ``start``..``end`` (seconds) out of a video into its own file.

    ``accurate=True`` re-encodes (H.264/AAC) so the cut is frame exact.
    ``accurate=False`` copies the streams without re-encoding: near
    instant and lossless, but the cut snaps to the nearest keyframe, so the
    start can be a little early.
    """
    video = _source(source)
    begin, finish = _time(start, "The start time"), _time(end, "The end time")
    if finish <= begin:
        raise MediaError("The end time must be after the start time.")
    target = _prepare_output(video, output, overwrite)
    head = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
            "-ss", f"{begin:.3f}", "-i", str(video), "-t", f"{finish - begin:.3f}",
            "-map", "0:v:0?", "-map", "0:a:0?"]
    if accurate:
        tail = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k"]
    else:
        tail = ["-c", "copy", "-avoid_negative_ts", "make_zero"]
    if target.suffix.lower() in {".mp4", ".m4v", ".mov"}:
        tail += ["-movflags", "+faststart"]
    return _run_to_file(head, tail, target, overwrite, timeout, "Trimming")


def gif_to_mp4(
    source: Path | str,
    output: Path | str,
    *,
    overwrite: bool = False,
    crf: int = 20,
    ffmpeg: str = "ffmpeg",
    timeout: float | None = None,
) -> Path:
    """Convert an animated GIF to an H.264 MP4 that plays everywhere.

    GIFs may have odd dimensions, which H.264 cannot encode, so the picture is
    trimmed by at most one pixel to an even size.
    """
    gif = _source(source)
    target = _prepare_output(gif, output, overwrite)
    if not isinstance(crf, int) or isinstance(crf, bool) or not 0 <= crf <= 51:
        raise MediaError("CRF must be a whole number from 0 to 51.")
    head = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-i", str(gif)]
    tail = ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p", "-c:v", "libx264",
            "-preset", "veryfast", "-crf", str(crf), "-an", "-movflags", "+faststart"]
    return _run_to_file(head, tail, target, overwrite, timeout, "Converting the GIF")
