from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path
from typing import Sequence, TextIO

from video_merger.merge import (
    AudioMode,
    MergeError,
    MergeOptions,
    ProgressCallback,
    VideoMerger,
)


def _positive_interval(value: str) -> float:
    try:
        interval = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("interval must be a number") from exc
    if not math.isfinite(interval) or interval <= 0:
        raise argparse.ArgumentTypeError("interval must be greater than zero")
    return interval


def _audio_volume(value: str) -> float:
    try:
        volume = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("volume must be a number") from exc
    if not math.isfinite(volume) or not 0 <= volume <= 2:
        raise argparse.ArgumentTypeError("volume must be between 0 and 2")
    return volume


def _nonnegative_duration(value: str) -> float:
    try:
        duration = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("fade duration must be a number") from exc
    if not math.isfinite(duration) or duration < 0:
        raise argparse.ArgumentTypeError(
            "fade duration must be greater than or equal to zero"
        )
    return duration


def _file_interval(value: str) -> tuple[Path, float]:
    path_text, separator, interval_text = value.rpartition("=")
    if not separator or not path_text or not interval_text:
        raise argparse.ArgumentTypeError(
            "use the format VIDEO=SECONDS, for example clip.mp4=1.5"
        )
    try:
        interval = _positive_interval(interval_text)
    except argparse.ArgumentTypeError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid interval for '{path_text}': {exc}"
        ) from exc
    return Path(path_text), interval


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="video-merger",
        description="Interleave fixed-duration sections from multiple videos.",
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        type=Path,
        metavar="VIDEO",
        help="input video files, in the order they should be interleaved",
    )
    parser.add_argument(
        "-i",
        "--interval",
        type=_positive_interval,
        default=2.0,
        help="default section duration in seconds (default: 2)",
    )
    parser.add_argument(
        "--file-interval",
        action="append",
        type=_file_interval,
        default=[],
        metavar="VIDEO=SECONDS",
        help="override the section duration for an input file (repeatable)",
    )
    audio_source = parser.add_mutually_exclusive_group()
    audio_source.add_argument(
        "--audio-from",
        type=Path,
        metavar="FILE",
        dest="audio_track",
        help="loop audio from this audio or video file over the merged video",
    )
    audio_source.add_argument(
        "--audio-from-video",
        type=Path,
        metavar="VIDEO",
        dest="audio_from_video",
        help="loop audio from this video input over the full merged video",
    )
    audio_source.add_argument(
        "--no-audio",
        action="store_true",
        help="create a video with no audio stream",
    )
    parser.add_argument(
        "--volume",
        type=_audio_volume,
        default=1.0,
        metavar="LEVEL",
        help="audio volume multiplier from 0 to 2 (default: 1)",
    )
    parser.add_argument(
        "--fade-in",
        type=_nonnegative_duration,
        default=0.0,
        metavar="SECONDS",
        help="fade video and audio in over this many seconds (default: disabled)",
    )
    parser.add_argument(
        "--fade-out",
        type=_nonnegative_duration,
        default=0.0,
        metavar="SECONDS",
        help="fade video and audio out over this many seconds (default: disabled)",
    )
    parser.add_argument(
        "--audio-mode",
        choices=[mode.value for mode in AudioMode],
        default=AudioMode.REPLACE.value,
        help="replace clip audio or mix with it (default: replace)",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("merged.mp4"),
        help="output video path (default: merged.mp4)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="replace the output if it already exists",
    )
    parser.add_argument("--ffmpeg", default="ffmpeg", help="FFmpeg executable")
    parser.add_argument("--ffprobe", default="ffprobe", help="ffprobe executable")
    return parser


def _format_time(seconds: float) -> str:
    total_seconds = round(seconds)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds_part = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds_part:02d}"
    return f"{minutes:02d}:{seconds_part:02d}"


def _progress_reporter(stream: TextIO = sys.stderr) -> ProgressCallback:
    def report(current: float, total: float, speed: str) -> None:
        percent = min(100, current / total * 100)
        speed_text = f" | speed {speed}" if speed else ""
        print(
            f"\rProgress: {percent:5.1f}% "
            f"({_format_time(current)} / {_format_time(total)}){speed_text}",
            end="",
            file=stream,
            flush=True,
        )
        if current >= total:
            print(file=stream, flush=True)

    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if len(args.inputs) < 2:
        parser.error("provide at least two input videos")
    file_intervals: dict[Path, float] = {}
    for path, interval in args.file_interval:
        resolved_path = path.expanduser().resolve()
        if resolved_path in file_intervals:
            parser.error(f"interval specified more than once for '{path}'")
        file_intervals[resolved_path] = interval
    try:
        print(
            f"Preparing to merge {len(args.inputs)} videos...",
            file=sys.stderr,
            flush=True,
        )
        VideoMerger(
            MergeOptions(
                default_interval=args.interval,
                file_intervals=file_intervals,
                audio_track=args.audio_track,
                audio_from_video=args.audio_from_video,
                audio_mode=AudioMode(args.audio_mode),
                audio_volume=args.volume,
                no_audio=args.no_audio,
                fade_in=args.fade_in,
                fade_out=args.fade_out,
                overwrite=args.overwrite,
                ffmpeg=args.ffmpeg,
                ffprobe=args.ffprobe,
            )
        ).merge(
            args.inputs,
            args.output,
            progress_callback=_progress_reporter(),
        )
    except MergeError as exc:
        print(file=sys.stderr)
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 1
    print(f"Created {args.output}")
    return 0
