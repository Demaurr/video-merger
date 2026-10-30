from __future__ import annotations

import argparse
import logging
import math
import os
import shutil
import sys
from pathlib import Path
from typing import Sequence, TextIO

from video_merger.media import MediaError, VideoInfo, probe_audio, probe_video
from video_merger.merge import (
    AudioMode,
    FitMode,
    InterleaveStrategy,
    MergeError,
    MergeOptions,
    ProgressCallback,
    VideoMerger,
    build_schedule,
    _preview_output_path,
    _validate_resolution,
)
from video_merger.models import Segment
from video_merger.schedule_plan import (
    SchedulePlan,
    load_schedule_plan,
    save_schedule_plan,
)
from video_merger.scheduler import validate_schedule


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


def _positive_weight(value: str) -> float:
    try:
        weight = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("weight must be a number") from exc
    if not math.isfinite(weight) or weight <= 0:
        raise argparse.ArgumentTypeError(
            "weight must be finite and greater than zero"
        )
    return weight


def _resolution(value: str) -> tuple[int, int]:
    dimensions = value.lower().split("x")
    if len(dimensions) != 2:
        raise argparse.ArgumentTypeError(
            "resolution must use the format WIDTHxHEIGHT, for example 1920x1080"
        )
    try:
        resolution = tuple(int(dimension) for dimension in dimensions)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "resolution width and height must be integers"
        ) from exc
    try:
        return _validate_resolution(resolution)
    except MergeError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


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


def _file_weight(value: str) -> tuple[Path, float]:
    path_text, separator, weight_text = value.rpartition("=")
    if not separator or not path_text or not weight_text:
        raise argparse.ArgumentTypeError(
            "use the format VIDEO=WEIGHT, for example clip.mp4=2"
        )
    try:
        weight = _positive_weight(weight_text)
    except argparse.ArgumentTypeError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid weight for '{path_text}': {exc}"
        ) from exc
    return Path(path_text), weight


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
        "--export-plan",
        type=Path,
        metavar="FILE",
        help="save the generated section schedule to a JSON file while merging",
    )
    parser.add_argument(
        "--import-plan",
        type=Path,
        metavar="FILE",
        help="recreate the exact section schedule from a JSON plan",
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
        "--strategy",
        choices=[strategy.value for strategy in InterleaveStrategy],
        default=InterleaveStrategy.ROUND_ROBIN.value,
        help="section ordering strategy (default: round-robin)",
    )
    parser.add_argument(
        "--weight",
        action="append",
        type=_file_weight,
        default=[],
        metavar="VIDEO=WEIGHT",
        help="relative selection weight for an input (weighted strategy only)",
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
    parser.add_argument(
        "--resolution",
        type=_resolution,
        metavar="WIDTHxHEIGHT",
        help="set output dimensions (both dimensions must be even)",
    )
    parser.add_argument(
        "--fit",
        choices=[mode.value for mode in FitMode],
        default=FitMode.PAD.value,
        help="fit videos by padding, cropping, or stretching (default: pad)",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        metavar="FILE",
        help="append processing information and FFmpeg errors to this file",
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
    file_weights: dict[Path, float],
) -> MergeOptions:
    return MergeOptions(
        default_interval=args.interval,
        file_intervals=file_intervals,
        file_trims=file_trims,
        default_speed=args.speed,
        file_speeds=file_speeds,
        strategy=InterleaveStrategy(args.strategy),
        file_weights=file_weights,
        resolution=args.resolution,
        fit_mode=FitMode(args.fit),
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
    file_weights: dict[Path, float],
    schedule_override: Sequence[Segment] | None = None,
    export_plan: Path | None = None,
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
    unmatched_weights = set(file_weights) - input_paths
    if unmatched_weights:
        unmatched = ", ".join(str(path) for path in sorted(unmatched_weights))
        raise MergeError(f"Weight specified for input not provided: {unmatched}.")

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
    weights = [options.file_weights.get(path, 1.0) for path in inputs]
    if schedule_override is None:
        segments = build_schedule(
            videos,
            intervals,
            trims,
            speeds,
            options.strategy,
            weights,
        )
    else:
        segments = validate_schedule(videos, schedule_override)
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
    if export_plan is not None:
        save_schedule_plan(
            export_plan,
            inputs,
            segments,
            overwrite=options.overwrite,
            output=output,
        )

    lines = [
        (
            "Merge plan (video output will not be created; "
            "schedule plan will be exported):"
            if export_plan is not None
            else "Merge plan (no output will be created):"
        )
    ]
    for index, (info, interval, trim, speed, weight) in enumerate(
        zip(videos, intervals, trims, speeds, weights),
        start=1,
    ):
        input_details = [_format_video_info(info)]
        if schedule_override is not None:
            input_details.append(
                "Sections in imported schedule: "
                f"{sum(segment.source_index == index - 1 for segment in segments)}"
            )
        else:
            input_details.extend(
                [
                    f"Section interval: {interval:g} seconds",
                    f"Playback speed: {speed:g}x",
                    f"Weight: {weight:g}",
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
                        else (
                            f"Included range: full video (0 to "
                            f"{info.duration:g} seconds)"
                        )
                    ),
                ]
            )
        lines.extend(
            [
                "",
                f"Input {index}:",
                *input_details,
            ]
        )
    first_video = videos[0]
    output_width, output_height = options.resolution or (
        first_video.width,
        first_video.height,
    )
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
            *(
                [f"Schedule source: imported plan ({args.import_plan})"]
                if args.import_plan is not None
                else [f"Interleaving strategy: {options.strategy.value}"]
            ),
            f"Sections: {len(segments)}",
            f"Expected duration: {_format_duration(total_duration)}",
            f"Output resolution: {output_width}x{output_height}",
            f"Fit mode: {options.fit_mode.value}",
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
            *(
                [f"Exported schedule: {export_plan}"]
                if export_plan is not None
                else []
            ),
        ]
    )
    return "\n".join(lines)


def _progress_reporter(
    stream: TextIO = sys.stderr,
    logger: logging.Logger | None = None,
) -> ProgressCallback:
    next_log_percent = 10

    def report(current: float, total: float, speed: str) -> None:
        nonlocal next_log_percent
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
        if logger is not None and (
            percent >= next_log_percent or current >= total
        ):
            logger.info(
                "Encoding progress: %.1f%% (%s / %s)%s",
                percent,
                _format_time(current),
                _format_time(total),
                f" | speed {speed}" if speed else "",
            )
            next_log_percent = (int(percent // 10) + 1) * 10

    return report


def _configure_file_logger(
    args: argparse.Namespace,
) -> tuple[logging.Logger | None, logging.FileHandler | None]:
    if args.log_file is None:
        return None, None
    log_path = args.log_file.expanduser().resolve()
    protected_paths = [*args.inputs, args.output]
    if args.info is not None:
        protected_paths.append(args.info)
    if args.audio_track is not None:
        protected_paths.append(args.audio_track)
    if args.audio_from_video is not None:
        protected_paths.append(args.audio_from_video)
    if args.import_plan is not None:
        protected_paths.append(args.import_plan)
    if args.export_plan is not None:
        protected_paths.append(args.export_plan)
    if args.preview:
        protected_paths.append(_preview_output_path(args.output))
    for path in protected_paths:
        resolved_path = Path(path).expanduser().resolve()
        if os.path.normcase(str(log_path)) == os.path.normcase(str(resolved_path)):
            raise MergeError(
                "The log file path must be different from input and output files."
            )
    if not log_path.parent.is_dir():
        raise MergeError(f"Log file directory does not exist: '{log_path.parent}'.")
    if log_path.exists() and not log_path.is_file():
        raise MergeError(f"Log file path is not a file: '{log_path}'.")

    logger = logging.Logger("video_merger.cli_file", logging.INFO)
    logger.propagate = False
    handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    )
    logger.addHandler(handler)
    return logger, handler


def _run_main(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    logger: logging.Logger | None,
    imported_plan: SchedulePlan | None,
) -> int:
    if args.info_requested and args.info is not None:
        if args.inputs or args.import_plan is not None or args.export_plan is not None:
            if logger is not None:
                logger.error(
                    "--info VIDEO cannot be combined with merge inputs or schedule plans."
                )
            parser.error("--info cannot be combined with merge input arguments")
        try:
            info = probe_video(args.info.expanduser(), args.ffprobe)
            print(_format_video_info(info))
        except MediaError as exc:
            if logger is not None:
                logger.error("Could not inspect video '%s': %s", args.info, exc)
            print(f"{parser.prog}: {exc}", file=sys.stderr)
            return 1
        if logger is not None:
            logger.info("Inspected video: %s", args.info)
        return 0
    if imported_plan is not None:
        if args.inputs and len(args.inputs) != len(imported_plan.inputs):
            message = (
                "When overriding inputs for an imported schedule, provide exactly "
                f"{len(imported_plan.inputs)} input videos."
            )
            if logger is not None:
                logger.error("%s", message)
            parser.error(message)
        if any(
            (
                args.interval != 2.0,
                bool(args.file_interval),
                args.speed != 1.0,
                bool(args.file_speed),
                args.strategy != InterleaveStrategy.ROUND_ROBIN.value,
                bool(args.weight),
                bool(args.trim),
            )
        ):
            message = (
                "section intervals, trims, speeds, weights, and strategy are "
                "already fixed by --import-plan."
            )
            if logger is not None:
                logger.error("%s", message)
            parser.error(message)
        args.inputs = (
            args.inputs if args.inputs else list(imported_plan.inputs)
        )
    if len(args.inputs) < 2:
        if logger is not None:
            logger.error("At least two input videos are required.")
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
        if logger is not None:
            logger.error("Background audio controls require an audio source.")
        parser.error(
            "background audio options require --audio-from or --audio-from-video"
        )
    file_intervals: dict[Path, float] = {}
    for path, interval in args.file_interval:
        resolved_path = path.expanduser().resolve()
        if resolved_path in file_intervals:
            if logger is not None:
                logger.error("Interval specified more than once for '%s'.", path)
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
                if logger is not None:
                    logger.error("Speed specified more than once for '%s'.", path)
                parser.error(f"speed specified more than once for '{path}'")
            file_speeds[resolved_path] = speed
        file_weights: dict[Path, float] = {}
        for path, weight in args.weight:
            resolved_path = path.expanduser().resolve()
            if resolved_path in file_weights:
                if logger is not None:
                    logger.error("Weight specified more than once for '%s'.", path)
                parser.error(f"weight specified more than once for '{path}'")
            file_weights[resolved_path] = weight
        options = _merge_options(
            args,
            file_intervals,
            file_trims,
            file_speeds,
            file_weights,
        )
        if args.info_requested:
            report = _format_merge_info(
                args,
                options,
                file_intervals,
                file_trims,
                file_speeds,
                file_weights,
                (
                    imported_plan.segments
                    if imported_plan is not None
                    else None
                ),
                args.export_plan,
            )
            print(report)
            if logger is not None:
                logger.info("%s", report)
            return 0
        output = _preview_output_path(args.output) if args.preview else args.output
        if args.import_plan is not None and os.path.normcase(
            str(args.import_plan.expanduser().resolve())
        ) == os.path.normcase(str(output.expanduser().resolve())):
            raise MergeError(
                "The output path must be different from the imported schedule plan."
            )
        if logger is not None:
            logger.info("Starting %s merge.", "preview" if args.preview else "full")
            for input_path in args.inputs:
                logger.info("Input: %s", input_path)
            logger.info("Output: %s", output)
            if args.import_plan is not None:
                logger.info("Imported schedule: %s", args.import_plan)
            if args.export_plan is not None:
                logger.info("Exporting schedule: %s", args.export_plan)
            logger.info(
                "Settings: strategy=%s, fit=%s, resolution=%s",
                options.strategy.value,
                options.fit_mode.value,
                (
                    f"{options.resolution[0]}x{options.resolution[1]}"
                    if options.resolution
                    else "first input"
                ),
            )
        print(
            f"Preparing to merge {len(args.inputs)} videos...",
            file=sys.stderr,
            flush=True,
        )
        VideoMerger(options).merge(
            args.inputs,
            args.output,
            progress_callback=_progress_reporter(logger=logger),
            log_callback=(
                (lambda message: logger.warning("FFmpeg: %s", message))
                if logger is not None
                else None
            ),
            schedule=(
                imported_plan.segments if imported_plan is not None else None
            ),
            export_plan=args.export_plan,
        )
    except MergeError as exc:
        if logger is not None:
            logger.error("Merge failed: %s", exc)
        print(file=sys.stderr)
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 1
    output = _preview_output_path(args.output) if args.preview else args.output
    print(f"Created {output}")
    if logger is not None:
        logger.info("Created output: %s", output)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        imported_plan = (
            load_schedule_plan(args.import_plan)
            if args.import_plan is not None
            else None
        )
        if imported_plan is not None and not args.inputs:
            args.inputs = list(imported_plan.inputs)
        logger, handler = _configure_file_logger(args)
    except (MergeError, OSError) as exc:
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 1
    try:
        return _run_main(args, parser, logger, imported_plan)
    finally:
        if handler is not None and logger is not None:
            logger.removeHandler(handler)
            handler.close()
