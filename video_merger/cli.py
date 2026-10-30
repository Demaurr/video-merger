from __future__ import annotations

import argparse
import math
import os
import shutil
import sys
from pathlib import Path
from typing import Sequence, TextIO

from video_merger.media import MediaError, VideoInfo, probe_audio, probe_video
from video_merger.merge import (
    AudioMode,
    MergeError,
    MergeOptions,
    ProgressCallback,
    VideoMerger,
    build_schedule,
    _preview_output_path,
)


class _InfoAction(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Path | None,
        option_string: str | None = None,
    ) -> None:
        del parser, option_string
        setattr(namespace, self.dest, values)
        setattr(namespace, "info_requested", True)


def _positive_interval(value: str) -> float:
    try:
        interval = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("interval must be a number") from exc
    if not math.isfinite(interval) or interval <= 0:
        raise argparse.ArgumentTypeError("interval must be greater than zero")
    return interval


def _positive_speed(value: str) -> float:
    try:
        speed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("speed must be a number") from exc
    if not math.isfinite(speed) or speed <= 0:
        raise argparse.ArgumentTypeError("speed must be finite and greater than zero")
    return speed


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


def _nonnegative_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("value must be a number") from exc
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError(
            "value must be finite and greater than or equal to zero"
        )
    return seconds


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


def _file_speed(value: str) -> tuple[Path, float]:
    path_text, separator, speed_text = value.rpartition("=")
    if not separator or not path_text or not speed_text:
        raise argparse.ArgumentTypeError(
            "use the format VIDEO=RATE, for example clip.mp4=1.5"
        )
    try:
        speed = _positive_speed(speed_text)
    except argparse.ArgumentTypeError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid speed for '{path_text}': {exc}"
        ) from exc
    return Path(path_text), speed


def _file_trim(value: str) -> tuple[Path, tuple[float, float]]:
    path_text, separator, range_text = value.rpartition("=")
    start_text, range_separator, end_text = range_text.partition(":")
    if (
        not separator
        or not path_text
        or not range_separator
        or not start_text
        or not end_text
        or ":" in end_text
    ):
        raise argparse.ArgumentTypeError(
            "use the format VIDEO=START:END, for example clip.mp4=10:40"
        )
    try:
        start, end = float(start_text), float(end_text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "trim start and end times must be numbers"
        ) from exc
    if (
        not math.isfinite(start)
        or not math.isfinite(end)
        or start < 0
        or end <= start
    ):
        raise argparse.ArgumentTypeError(
            "trim times must be finite, with start >= 0 and end > start"
        )
    return Path(path_text), (start, end)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="video-merger",
        description="Interleave fixed-duration sections from multiple videos.",
    )
    parser.add_argument(
        "inputs",
        nargs="*",
        type=Path,
        metavar="VIDEO",
        help="input video files, in the order they should be interleaved",
    )
    parser.add_argument(
        "--info",
        nargs="?",
        action=_InfoAction,
        default=None,
        type=Path,
        metavar="VIDEO",
        help=(
            "show metadata for VIDEO, or append without a value to display the "
            "merge plan without merging"
        ),
    )
    parser.set_defaults(info_requested=False)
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
    parser.add_argument(
        "--speed",
        type=_positive_speed,
        default=1.0,
        metavar="RATE",
        help="playback speed for all inputs unless overridden (default: 1x)",
    )
    parser.add_argument(
        "--file-speed",
        action="append",
        type=_file_speed,
        default=[],
        metavar="VIDEO=RATE",
        help="override playback speed for an input file (repeatable)",
    )
    parser.add_argument(
        "--trim",
        action="append",
        type=_file_trim,
        default=[],
        metavar="VIDEO=START:END",
        help="include only the selected time range from an input video (repeatable)",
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
        "--audio-start",
        type=_nonnegative_seconds,
        default=None,
        metavar="SECONDS",
        help="start the background track at this source offset",
    )
    parser.add_argument(
        "--audio-volume",
        type=_audio_volume,
        default=None,
        metavar="LEVEL",
        help="background track volume multiplier from 0 to 2 (default: 1)",
    )
    parser.add_argument(
        "--audio-fade-in",
        type=_nonnegative_duration,
        default=None,
        metavar="SECONDS",
        help="fade the background track in over this many seconds",
    )
    parser.add_argument(
        "--audio-fade-out",
        type=_nonnegative_duration,
        default=None,
        metavar="SECONDS",
        help="fade the background track out over this many seconds",
    )
    parser.add_argument(
        "--audio-delay",
        type=_nonnegative_seconds,
        default=None,
        metavar="SECONDS",
        help="delay the background track by this many seconds",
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
    parser.add_argument(
        "--preview",
        action="store_true",
        help="create a lower-resolution preview file instead of the full output",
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


def _format_duration(seconds: float) -> str:
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds_part = divmod(remainder, 60)
    if hours:
        return f"{int(hours)}:{int(minutes):02d}:{seconds_part:06.3f}"
    return f"{int(minutes):02d}:{seconds_part:06.3f}"


def _format_video_info(info: VideoInfo) -> str:
    file_size = (
        f"{info.file_size_bytes / 1_000_000:.2f} MB "
        f"({info.file_size_bytes:,} bytes)"
    )
    bitrate = (
        f"{info.bitrate / 1_000_000:.2f} Mbps ({info.bitrate:,} bit/s)"
        if info.bitrate is not None
        else "Unknown"
    )
    return "\n".join(
        [
            f"File: {info.path}",
            f"Duration: {_format_duration(info.duration)}",
            f"Resolution: {info.width}x{info.height}",
            f"FPS: {info.fps:.3f}" if info.fps is not None else "FPS: Unknown",
            f"Video codec: {info.video_codec}",
            f"Audio codec: {info.audio_codec or 'None'}",
            f"File size: {file_size}",
            f"Bitrate: {bitrate}",
        ]
    )


def _merge_options(
    args: argparse.Namespace,
    file_intervals: dict[Path, float],
    file_trims: dict[Path, list[tuple[float, float]]],
    file_speeds: dict[Path, float],
) -> MergeOptions:
    return MergeOptions(
        default_interval=args.interval,
        file_intervals=file_intervals,
        file_trims=file_trims,
        default_speed=args.speed,
        file_speeds=file_speeds,
        audio_track=args.audio_track,
        audio_from_video=args.audio_from_video,
        audio_mode=AudioMode(args.audio_mode),
        audio_volume=args.volume,
        background_audio_volume=(
            args.audio_volume if args.audio_volume is not None else 1.0
        ),
        audio_start=args.audio_start or 0.0,
        audio_fade_in=(
            args.audio_fade_in if args.audio_fade_in is not None else 0.0
        ),
        audio_fade_out=(
            args.audio_fade_out if args.audio_fade_out is not None else 0.0
        ),
        audio_delay=args.audio_delay or 0.0,
        preview=args.preview,
        no_audio=args.no_audio,
        fade_in=args.fade_in,
        fade_out=args.fade_out,
        overwrite=args.overwrite,
        ffmpeg=args.ffmpeg,
        ffprobe=args.ffprobe,
    )


def _format_merge_info(
    args: argparse.Namespace,
    options: MergeOptions,
    file_intervals: dict[Path, float],
    file_trims: dict[Path, list[tuple[float, float]]],
    file_speeds: dict[Path, float],
) -> str:
    inputs = [Path(path).expanduser().resolve() for path in args.inputs]
    if len(inputs) < 2:
        raise MergeError("Provide at least two input videos to inspect a merge.")

    input_paths = set(inputs)
    unmatched_intervals = set(file_intervals) - input_paths
    if unmatched_intervals:
        unmatched = ", ".join(str(path) for path in sorted(unmatched_intervals))
        raise MergeError(f"Interval specified for input not provided: {unmatched}.")
    unmatched_trims = set(file_trims) - input_paths
    if unmatched_trims:
        unmatched = ", ".join(str(path) for path in sorted(unmatched_trims))
        raise MergeError(f"Trim specified for input not provided: {unmatched}.")
    unmatched_speeds = set(file_speeds) - input_paths
    if unmatched_speeds:
        unmatched = ", ".join(str(path) for path in sorted(unmatched_speeds))
        raise MergeError(f"Speed specified for input not provided: {unmatched}.")

    try:
        videos = [probe_video(path, options.ffprobe) for path in inputs]
    except MediaError as exc:
        raise MergeError(str(exc)) from exc

    intervals = [
        options.file_intervals.get(path, options.default_interval) for path in inputs
    ]
    trims = [options.file_trims.get(path) for path in inputs]
    speeds = [
        options.file_speeds.get(path, options.default_speed) for path in inputs
    ]
    segments = build_schedule(videos, intervals, trims, speeds)
    total_duration = sum(segment.output_duration for segment in segments)

    audio_source = options.audio_track or options.audio_from_video
    if audio_source is not None:
        if not audio_source.is_file():
            raise MergeError(
                f"Audio track does not exist or is not a file: '{audio_source}'."
            )
        if (
            options.audio_from_video is not None
            and options.audio_from_video not in input_paths
        ):
            raise MergeError(
                "Audio source video must also be listed as an input: "
                f"'{options.audio_from_video}'."
            )
        try:
            probe_audio(audio_source, options.ffprobe)
        except MediaError as exc:
            raise MergeError(str(exc)) from exc

    output = Path(args.output).expanduser().resolve()
    if options.preview:
        output = _preview_output_path(output)
    if any(
        os.path.normcase(str(path)) == os.path.normcase(str(output))
        for path in inputs
    ):
        raise MergeError("The output path must be different from every input path.")
    if not output.suffix:
        raise MergeError("The output path must include a file extension.")
    if not output.parent.is_dir():
        raise MergeError(f"Output directory does not exist: '{output.parent}'.")
    if output.exists() and not options.overwrite:
        raise MergeError(
            f"Output already exists: '{output}'. Use --overwrite to replace it."
        )
    if shutil.which(options.ffmpeg) is None:
        raise MergeError(f"FFmpeg executable not found: '{options.ffmpeg}'.")

    lines = ["Merge plan (no output will be created):"]
    for index, (info, interval, trim, speed) in enumerate(
        zip(videos, intervals, trims, speeds),
        start=1,
    ):
        lines.extend(
            [
                "",
                f"Input {index}:",
                _format_video_info(info),
                f"Section interval: {interval:g} seconds",
                f"Playback speed: {speed:g}x",
                (
                    (
                        f"Included range: {trim[0][0]:g} to {trim[0][1]:g} seconds"
                        if len(trim) == 1
                        else "Included ranges: "
                        + "; ".join(
                            f"{start:g} to {end:g} seconds"
                            for start, end in trim
                        )
                    )
                    if trim is not None
                    else f"Included range: full video (0 to {info.duration:g} seconds)"
                ),
            ]
        )
    first_video = videos[0]
    output_width, output_height = first_video.width, first_video.height
    if options.preview:
        scale = min(1.0, 480 / max(output_width, output_height))
        output_width = max(
            2,
            int(output_width * scale) - int(output_width * scale) % 2,
        )
        output_height = max(
            2,
            int(output_height * scale) - int(output_height * scale) % 2,
        )
    lines.extend(
        [
            "",
            "Merge settings:",
            f"Sections: {len(segments)}",
            f"Expected duration: {_format_duration(total_duration)}",
            f"Output resolution: {output_width}x{output_height}",
            f"Audio: {'disabled' if options.no_audio else options.audio_mode.value}",
            f"Audio source: {audio_source if audio_source else 'input clip audio'}",
            f"Background audio start: {options.audio_start:g} seconds",
            f"Background audio volume: {options.background_audio_volume:g}",
            f"Background audio delay: {options.audio_delay:g} seconds",
            f"Background audio fade-in: {options.audio_fade_in:g} seconds",
            f"Background audio fade-out: {options.audio_fade_out:g} seconds",
            f"Master audio volume: {options.audio_volume:g}",
            f"Final fade-in: {options.fade_in:g} seconds",
            f"Final fade-out: {options.fade_out:g} seconds",
            f"Render mode: {'preview' if options.preview else 'full'}",
            f"Output file: {output}",
            f"Overwrite existing output: {'yes' if options.overwrite else 'no'}",
        ]
    )
    return "\n".join(lines)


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
    if args.info_requested and args.info is not None:
        if args.inputs:
            parser.error("--info cannot be combined with merge input arguments")
        try:
            print(_format_video_info(probe_video(args.info.expanduser(), args.ffprobe)))
        except MediaError as exc:
            print(f"{parser.prog}: {exc}", file=sys.stderr)
            return 1
        return 0
    if len(args.inputs) < 2:
        parser.error("provide at least two input videos")
    if any(
        value is not None
        for value in (
            args.audio_start,
            args.audio_volume,
            args.audio_fade_in,
            args.audio_fade_out,
            args.audio_delay,
        )
    ) and args.audio_track is None and args.audio_from_video is None:
        parser.error(
            "background audio options require --audio-from or --audio-from-video"
        )
    file_intervals: dict[Path, float] = {}
    for path, interval in args.file_interval:
        resolved_path = path.expanduser().resolve()
        if resolved_path in file_intervals:
            parser.error(f"interval specified more than once for '{path}'")
        file_intervals[resolved_path] = interval
    file_trims: dict[Path, list[tuple[float, float]]] = {}
    for path, trim in args.trim:
        resolved_path = path.expanduser().resolve()
        file_trims.setdefault(resolved_path, []).append(trim)
    try:
        file_speeds: dict[Path, float] = {}
        for path, speed in args.file_speed:
            resolved_path = path.expanduser().resolve()
            if resolved_path in file_speeds:
                parser.error(f"speed specified more than once for '{path}'")
            file_speeds[resolved_path] = speed
        options = _merge_options(args, file_intervals, file_trims, file_speeds)
        if args.info_requested:
            print(
                _format_merge_info(
                    args,
                    options,
                    file_intervals,
                    file_trims,
                    file_speeds,
                )
            )
            return 0
        print(
            f"Preparing to merge {len(args.inputs)} videos...",
            file=sys.stderr,
            flush=True,
        )
        VideoMerger(options).merge(
            args.inputs,
            args.output,
            progress_callback=_progress_reporter(),
        )
    except MergeError as exc:
        print(file=sys.stderr)
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 1
    output = _preview_output_path(args.output) if args.preview else args.output
    print(f"Created {output}")
    return 0
