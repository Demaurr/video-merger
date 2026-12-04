from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import shlex
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Sequence, TextIO

from video_merger import __version__
from video_merger.batch import BatchJob, BatchQueue, JobEvent, JobState
from video_merger.events import JsonEvents
from video_merger.engine import _output_layout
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
from video_merger.models import (
    ColorAdjustment,
    Ducking,
    ENCODING_PRESETS,
    HwAccel,
    Segment,
    TEXT_POSITIONS,
    TextStyle,
    TitleCard,
    Transition,
    TransitionKind,
    VideoCodec,
    WATERMARK_POSITIONS,
    Watermark,
)
from video_merger.schedule_plan import (
    SchedulePlan,
    load_schedule_plan,
    plan_from_clips,
    save_schedule_plan,
)
from video_merger.scheduler import validate_schedule

_PROFILE_DIRECTORY = Path("config")

# Bump when the profile layout changes in a way older readers cannot handle,
# and add the upgrade step to _PROFILE_MIGRATIONS. Profiles written before
# versioning existed have no "schema_version" and are treated as version 0.
PROFILE_SCHEMA_VERSION = 1


def _migrate_profile_v0(data: dict[str, object]) -> dict[str, object]:
    """Unversioned profiles: only the old split_order name needs renaming."""
    if "split_order" in data and "input_order" not in data:
        data["input_order"] = data.pop("split_order")
    return data


_PROFILE_MIGRATIONS = {0: _migrate_profile_v0}

_BACKGROUND_AUDIO_DESTS = (
    "audio_start",
    "audio_volume",
    "audio_fade_in",
    "audio_fade_out",
    "audio_delay",
)


def _upgrade_profile(
    data: dict[str, object],
    path: Path,
) -> dict[str, object]:
    version = data.pop("schema_version", 0)
    if type(version) is not int or version < 0:
        raise MergeError(f"Profile '{path}' has an invalid schema_version.")
    if version > PROFILE_SCHEMA_VERSION:
        raise MergeError(
            f"Profile '{path}' uses schema version {version}, but this version of "
            f"video-merger only understands up to {PROFILE_SCHEMA_VERSION}. "
            "Update video-merger to use it."
        )
    while version < PROFILE_SCHEMA_VERSION:
        data = _PROFILE_MIGRATIONS[version](data)
        version += 1
    return data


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


class _GridAction(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: tuple[int, int],
        option_string: str | None = None,
    ) -> None:
        del parser, option_string
        setattr(namespace, self.dest, values)
        setattr(namespace, "split_screen", True)


class _SplitPositionAction(argparse._AppendAction):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: tuple[Path, int, int],
        option_string: str | None = None,
    ) -> None:
        del parser, option_string
        positions = list(getattr(namespace, self.dest, None) or [])
        positions.append(values)
        setattr(namespace, self.dest, positions)
        setattr(namespace, "split_screen", True)


class _InputOrderAction(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: tuple[int, ...],
        option_string: str | None = None,
    ) -> None:
        del parser, option_string
        setattr(namespace, self.dest, values)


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


def _grid(value: str) -> tuple[int, int]:
    dimensions = value.lower().split("x")
    if len(dimensions) != 2:
        raise argparse.ArgumentTypeError(
            "grid must use the format COLUMNSxROWS, for example 2x2"
        )
    try:
        columns, rows = (int(dimension) for dimension in dimensions)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "grid columns and rows must be positive integers"
        ) from exc
    if columns < 1 or rows < 1:
        raise argparse.ArgumentTypeError(
            "grid columns and rows must be positive integers"
        )
    return columns, rows


def _split_gap(value: str) -> int:
    try:
        gap = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "grid gap must be a nonnegative even number of pixels"
        ) from exc
    if gap < 0 or gap % 2:
        raise argparse.ArgumentTypeError(
            "grid gap must be a nonnegative even number of pixels"
        )
    return gap


def _split_position(value: str) -> tuple[Path, int, int]:
    path_text, separator, coordinates = value.rpartition("=")
    row_text, coordinate_separator, column_text = coordinates.partition(",")
    if (
        not separator
        or not path_text
        or not coordinate_separator
        or not row_text
        or not column_text
        or "," in column_text
    ):
        raise argparse.ArgumentTypeError(
            "use VIDEO=ROW,COLUMN with one-based positive coordinates, "
            "for example clip.mp4=1,2"
        )
    try:
        row, column = int(row_text), int(column_text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "split-screen row and column must be positive integers"
        ) from exc
    if row < 1 or column < 1:
        raise argparse.ArgumentTypeError(
            "split-screen row and column must be positive integers"
        )
    return Path(path_text), row, column


def _input_order(value: str) -> tuple[int, ...]:
    try:
        order = tuple(int(item) for item in value.split(","))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "video order must be a comma-separated list of positive input numbers"
        ) from exc
    if not order or any(index < 1 for index in order):
        raise argparse.ArgumentTypeError(
            "video order must contain positive one-based input numbers"
        )
    if len(set(order)) != len(order):
        raise argparse.ArgumentTypeError("video order cannot contain duplicates")
    return order


def _pip_position(value: str) -> tuple[int, int]:
    parts = value.split(",")
    if len(parts) != 2:
        raise argparse.ArgumentTypeError(
            "picture-in-picture position must use X,Y pixel coordinates"
        )
    try:
        x, y = (int(part) for part in parts)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "picture-in-picture position must use integer pixel coordinates"
        ) from exc
    if x < 0 or y < 0 or x % 2 or y % 2:
        raise argparse.ArgumentTypeError(
            "picture-in-picture coordinates must be nonnegative even pixel values"
        )
    return x, y


def _pip_size(value: str) -> tuple[int, int]:
    try:
        return _resolution(value)
    except argparse.ArgumentTypeError as exc:
        raise argparse.ArgumentTypeError(
            "picture-in-picture size must use positive even WIDTHxHEIGHT values"
        ) from exc


def _pip_margin(value: str) -> int:
    try:
        margin = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "picture-in-picture margin must be a nonnegative even number of pixels"
        ) from exc
    if margin < 0 or margin % 2:
        raise argparse.ArgumentTypeError(
            "picture-in-picture margin must be a nonnegative even number of pixels"
        )
    return margin


def _pip_opacity(value: str) -> float:
    try:
        opacity = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("opacity must be a number from 0 to 1") from exc
    if not math.isfinite(opacity) or not 0 <= opacity <= 1:
        raise argparse.ArgumentTypeError("opacity must be a number from 0 to 1")
    return opacity


def _color_component(name: str, value: str) -> float:
    bounds = {
        "brightness": (-1.0, 1.0),
        "contrast": (0.0, 3.0),
        "saturation": (0.0, 3.0),
        "gamma": (0.1, 10.0),
        "hue": (-180.0, 180.0),
    }
    low, high = bounds[name]
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{name} must be a number") from exc
    if not math.isfinite(number) or not low <= number <= high:
        raise argparse.ArgumentTypeError(
            f"{name} must be between {low:g} and {high:g}"
        )
    return number


def _color_component_parser(name: str):
    def parse(value: str) -> float:
        return _color_component(name, value)

    return parse


def _file_color(value: str) -> tuple[Path, dict[str, float]]:
    path_text, separator, settings = value.rpartition("=")
    if not separator or not path_text or not settings:
        raise argparse.ArgumentTypeError(
            "use VIDEO=adjustment:value,..., for example "
            "clip.mp4=brightness:0.1,contrast:1.2"
        )
    adjustments: dict[str, float] = {}
    for item in settings.split(","):
        name, value_separator, number = item.partition(":")
        if (
            not value_separator
            or name not in {"brightness", "contrast", "saturation", "gamma", "hue"}
            or not number
            or name in adjustments
        ):
            raise argparse.ArgumentTypeError(
                f"invalid or repeated per-video color adjustment '{item}'"
            )
        try:
            adjustments[name] = _color_component(name, number)
        except argparse.ArgumentTypeError as exc:
            raise argparse.ArgumentTypeError(
                f"invalid {name} for '{path_text}': {exc}"
            ) from exc
    return Path(path_text), adjustments


def _audio_volume(value: str) -> float:
    try:
        volume = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("volume must be a number") from exc
    if not math.isfinite(volume) or not 0 <= volume <= 2:
        raise argparse.ArgumentTypeError("volume must be between 0 and 2")
    return volume


def _bitrate(value: str) -> str:
    if re.fullmatch(
        r"(?:[1-9]\d*(?:\.\d+)?|0?\.\d+)[kKmMgG]?",
        value,
    ) is None:
        raise argparse.ArgumentTypeError(
            "bitrate must be a positive number optionally followed by k, M, or G "
            "(for example 5M)"
        )
    return value


def _size_mb(value: str) -> float:
    match = re.fullmatch(r"(\d+(?:\.\d+)?|\.\d+)\s*([kKmMgG][bB]?)?", str(value).strip())
    if match is None:
        raise argparse.ArgumentTypeError(
            "size must be a number optionally followed by KB, MB, or GB (for example 25MB)"
        )
    number = float(match[1])
    unit = (match[2] or "M")[0].upper()
    size = number * {"K": 1 / 1024, "M": 1, "G": 1024}[unit]
    if size <= 0:
        raise argparse.ArgumentTypeError("size must be greater than zero")
    return size


def _crf(value: str) -> int:
    try:
        crf = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("CRF must be a whole number") from exc
    if not 0 <= crf <= 63:
        raise argparse.ArgumentTypeError("CRF must be between 0 and 63")
    return crf


def _thread_count(value: str) -> int:
    try:
        count = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a whole number") from exc
    if not 1 <= count <= 256:
        raise argparse.ArgumentTypeError("must be between 1 and 256")
    return count


def _worker_count(value: str) -> int:
    try:
        count = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a whole number") from exc
    if not 1 <= count <= 64:
        raise argparse.ArgumentTypeError("must be between 1 and 64")
    return count


def _lufs(value: str) -> float:
    try:
        target = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("loudness must be a number of LUFS") from exc
    if not math.isfinite(target) or not -70 <= target <= -5:
        raise argparse.ArgumentTypeError("loudness must be between -70 and -5 LUFS")
    return target


def _fraction(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if not math.isfinite(number) or not 0 < number <= 1:
        raise argparse.ArgumentTypeError("must be above 0 and at most 1")
    return number


def _positive_number(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return number


def _text_size(value: str) -> int:
    try:
        size = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("font size must be a whole number") from exc
    if not 8 <= size <= 400:
        raise argparse.ArgumentTypeError("font size must be between 8 and 400")
    return size


def _pixels(value: str) -> int:
    try:
        pixels = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a whole number of pixels") from exc
    if not 0 <= pixels <= 1000:
        raise argparse.ArgumentTypeError("must be between 0 and 1000 pixels")
    return pixels


def _file_caption(value: str) -> tuple[Path, str]:
    # The text may contain "=" (so may a path, rarely): split after the file
    # extension when there is one, otherwise at the first "=".
    match = re.fullmatch(r"(.+?\.[A-Za-z0-9]{1,5})=(.+)", value, re.S)
    if match is not None:
        path_text, text = match[1], match[2]
    else:
        path_text, separator, text = value.partition("=")
        if not separator:
            raise argparse.ArgumentTypeError("expected VIDEO=TEXT")
    if not path_text or not text.strip():
        raise argparse.ArgumentTypeError("expected VIDEO=TEXT")
    return Path(path_text), text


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


def _clip(value: str) -> tuple[Path, float, float, float]:
    path_text, separator, rest = value.rpartition("=")
    range_text, _, speed_text = rest.partition("@")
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
            "use the format VIDEO=START:END[@SPEED], for example clip.mp4=10:23"
        )
    try:
        start, end = float(start_text), float(end_text)
        speed = float(speed_text) if speed_text else 1.0
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "clip start, end, and speed must be numbers"
        ) from exc
    if (
        not all(math.isfinite(number) for number in (start, end, speed))
        or start < 0
        or end <= start
        or speed <= 0
    ):
        raise argparse.ArgumentTypeError(
            "clip times must be finite, with start >= 0, end > start, and speed > 0"
        )
    return Path(path_text), start, end, speed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="video-merger",
        description="Interleave fixed-duration sections from multiple videos.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "inputs",
        nargs="*",
        type=Path,
        metavar="VIDEO",
        help="input video files, in the order they should be interleaved",
    )
    parser.add_argument(
        "--profile",
        metavar="NAME",
        help="load settings from config/NAME.json",
    )
    parser.add_argument(
        "--save-profile",
        metavar="NAME",
        help="save the effective settings to config/NAME.json and exit",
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
    parser.add_argument(
        "--clip",
        action="append",
        type=_clip,
        default=[],
        metavar="VIDEO=START:END[@SPEED]",
        help=(
            "add one section to an ordered cut list (repeatable); the merged "
            "video plays the clips exactly in the order given, so a 10-23 s "
            "section of one video can be placed between sections of another"
        ),
    )
    parser.add_argument(
        "--split",
        action=argparse.BooleanOptionalAction,
        default=False,
        dest="split_screen",
        help="show all input videos simultaneously in a split-screen layout",
    )
    parser.add_argument(
        "--grid",
        action=_GridAction,
        type=_grid,
        metavar="COLUMNSxROWS",
        dest="split_grid",
        help="set split-screen grid dimensions (also enables split-screen mode)",
    )
    parser.add_argument(
        "--gap",
        type=_split_gap,
        default=0,
        metavar="PIXELS",
        dest="split_gap",
        help="even pixel spacing between split-screen tiles (default: 0)",
    )
    parser.add_argument(
        "--position",
        action=_SplitPositionAction,
        type=_split_position,
        default=[],
        metavar="VIDEO=ROW,COLUMN",
        dest="split_positions",
        help=(
            "place a video at a one-based grid row and column (repeatable); "
            "unassigned videos fill remaining cells in input order"
        ),
    )
    parser.add_argument(
        "--pip",
        action=argparse.BooleanOptionalAction,
        default=False,
        dest="pip_mode",
        help="overlay the second input video over the first (picture-in-picture)",
    )
    parser.add_argument(
        "--pip-position",
        type=_pip_position,
        default=None,
        metavar="X,Y",
        help="set picture-in-picture overlay position in output pixels",
    )
    parser.add_argument(
        "--pip-size",
        type=_pip_size,
        default=None,
        metavar="WIDTHxHEIGHT",
        help="set the maximum picture-in-picture dimensions while preserving aspect ratio",
    )
    parser.add_argument(
        "--pip-margin",
        type=_pip_margin,
        default=None,
        metavar="PIXELS",
        help="set the bottom/right margin (default: proportional to overlay size)",
    )
    parser.add_argument(
        "--pip-opacity",
        type=_pip_opacity,
        default=1.0,
        metavar="LEVEL",
        help="set picture-in-picture opacity from 0 to 1 (default: 1)",
    )
    parser.add_argument(
        "--pip-border",
        default=None,
        metavar="COLOR",
        help="draw a border around the picture-in-picture overlay",
    )
    parser.add_argument(
        "--pip-border-width",
        type=int,
        default=None,
        metavar="PIXELS",
        help="picture-in-picture border width in positive even pixels (default: proportional to overlay size)",
    )
    parser.add_argument(
        "--brightness",
        type=_color_component_parser("brightness"),
        default=0.0,
        metavar="VALUE",
        help="global brightness adjustment from -1 to 1 (default: 0)",
    )
    parser.add_argument(
        "--contrast",
        type=_color_component_parser("contrast"),
        default=1.0,
        metavar="VALUE",
        help="global contrast multiplier from 0 to 3 (default: 1)",
    )
    parser.add_argument(
        "--saturation",
        type=_color_component_parser("saturation"),
        default=1.0,
        metavar="VALUE",
        help="global saturation multiplier from 0 to 3 (default: 1)",
    )
    parser.add_argument(
        "--gamma",
        type=_color_component_parser("gamma"),
        default=1.0,
        metavar="VALUE",
        help="global gamma from 0.1 to 10 (default: 1)",
    )
    parser.add_argument(
        "--hue",
        type=_color_component_parser("hue"),
        default=0.0,
        metavar="DEGREES",
        help="global hue rotation from -180 to 180 degrees (default: 0)",
    )
    parser.add_argument(
        "--file-color",
        action="append",
        type=_file_color,
        default=[],
        metavar="VIDEO=KEY:VALUE,...",
        help="override color values for a video (repeatable)",
    )
    parser.add_argument(
        "--order",
        action=_InputOrderAction,
        type=_input_order,
        default=None,
        metavar="NUMBERS",
        dest="input_order",
        help=(
            "set input processing or split-screen placement order using one-based "
            "input numbers (for example 2,3,1); explicit --position values take "
            "precedence"
        ),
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
        default=False,
        help="create a video with no audio stream",
    )
    audio_source.add_argument(
        "--with-audio",
        action="store_false",
        dest="no_audio",
        default=False,
        help="enable audio, overriding a profile's no-audio setting",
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
        action=argparse.BooleanOptionalAction,
        default=False,
        help="replace the output if it already exists",
    )
    parser.add_argument(
        "--preview",
        action=argparse.BooleanOptionalAction,
        default=False,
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
        "--preset",
        choices=ENCODING_PRESETS,
        default=None,
        dest="encoder_preset",
        help="H.264 encoding speed/efficiency preset (default: veryfast; preview: ultrafast)",
    )
    parser.add_argument(
        "--bitrate",
        type=_bitrate,
        default=None,
        metavar="RATE",
        help="target video bitrate, such as 5M (replaces the default CRF quality setting)",
    )
    parser.add_argument(
        "--metadata-title",
        default=None,
        metavar="TITLE",
        help="set the output video's title metadata",
    )
    encoding = parser.add_argument_group("encoding")
    encoding.add_argument(
        "--codec",
        choices=[codec.value for codec in VideoCodec],
        default=VideoCodec.H264.value,
        help="video codec (default: h264)",
    )
    encoding.add_argument(
        "--hw",
        choices=[accel.value for accel in HwAccel],
        default=HwAccel.NONE.value,
        dest="hw_accel",
        help="hardware encoder: auto detects what works and falls back to the "
        "CPU; or name one of nvenc, qsv, amf, videotoolbox (default: none)",
    )
    encoding.add_argument(
        "--crf",
        type=_crf,
        default=None,
        metavar="N",
        help="constant quality, lower is better (defaults: h264 20, h265 24, "
        "av1 30, vp9 31)",
    )
    encoding.add_argument(
        "--target-size",
        type=_size_mb,
        default=None,
        dest="target_size_mb",
        metavar="SIZE",
        help="aim for this file size, such as 25MB; uses two-pass when the encoder can",
    )
    encoding.add_argument(
        "--two-pass",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="two-pass encoding for --bitrate or --target-size (default: on when possible)",
    )
    encoding.add_argument(
        "--threads",
        type=_thread_count,
        default=None,
        metavar="N",
        help="limit the encoder's CPU threads",
    )
    look = parser.add_argument_group("transitions, text and logo")
    look.add_argument(
        "--transition",
        choices=[kind.value for kind in TransitionKind],
        default=None,
        help="blend between sections instead of cutting",
    )
    look.add_argument(
        "--transition-duration",
        type=_positive_number,
        default=0.5,
        metavar="SECONDS",
        help="length of each transition (default: 0.5; shortened for short sections)",
    )
    look.add_argument("--title", default=None, metavar="TEXT", help="title text over the start")
    look.add_argument(
        "--title-duration", type=_positive_number, default=3.0, metavar="SECONDS",
        help="how long the title stays (default: 3)",
    )
    look.add_argument(
        "--title-position", choices=TEXT_POSITIONS, default="center",
        help="title position (default: center)",
    )
    look.add_argument("--title-size", type=_text_size, default=64, help="title font size (default: 64)")
    look.add_argument(
        "--captions",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="label each section with its source file name",
    )
    look.add_argument(
        "--caption",
        action="append",
        type=_file_caption,
        default=[],
        dest="file_caption",
        metavar="VIDEO=TEXT",
        help="custom caption for one input (repeatable); overrides the file name",
    )
    look.add_argument(
        "--caption-position", choices=TEXT_POSITIONS, default="bottom",
        help="caption position (default: bottom)",
    )
    look.add_argument("--caption-size", type=_text_size, default=36, help="caption font size (default: 36)")
    look.add_argument("--font", type=Path, default=None, metavar="FILE", help="font file for titles and captions")
    look.add_argument("--text-color", default="white", metavar="COLOR", help="text color (default: white)")
    look.add_argument(
        "--text-box",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="draw a translucent box behind text (default: on)",
    )
    look.add_argument("--watermark", type=Path, default=None, metavar="IMAGE", help="logo image laid over the output")
    look.add_argument(
        "--watermark-position", choices=WATERMARK_POSITIONS, default="bottom-right",
        help="logo position (default: bottom-right)",
    )
    look.add_argument(
        "--watermark-size", type=_fraction, default=0.15, metavar="FRACTION",
        help="logo width as a fraction of the output width (default: 0.15)",
    )
    look.add_argument(
        "--watermark-opacity", type=_fraction, default=1.0, metavar="FRACTION",
        help="logo opacity from 0 to 1 (default: 1)",
    )
    look.add_argument(
        "--watermark-margin", type=_pixels, default=16, metavar="PIXELS",
        help="distance from the edge (default: 16)",
    )
    sound = parser.add_argument_group("loudness")
    sound.add_argument(
        "--normalize",
        nargs="?",
        const=-16.0,
        default=None,
        type=_lufs,
        dest="loudness_target",
        metavar="LUFS",
        help="bring every clip to the same loudness (EBU R128; default -16 LUFS)",
    )
    sound.add_argument(
        "--duck",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="lower the soundtrack under clip audio (implies --audio-mode mix)",
    )
    sound.add_argument("--duck-threshold", type=_fraction, default=0.03, metavar="LEVEL", help="clip level that triggers ducking, 0-1 (default: 0.03)")
    sound.add_argument("--duck-ratio", type=_positive_number, default=8.0, metavar="RATIO", help="how hard to duck (default: 8)")
    sound.add_argument("--duck-attack", type=_positive_number, default=20.0, metavar="MS", help="how fast the soundtrack drops (default: 20)")
    sound.add_argument("--duck-release", type=_positive_number, default=400.0, metavar="MS", help="how fast it recovers (default: 400)")
    sound.add_argument(
        "--audio-crossfade",
        type=_nonnegative_duration,
        default=0.0,
        metavar="SECONDS",
        help="short fade at every section boundary to remove clicks (default: off)",
    )
    parser.add_argument(
        "--progress-json",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="write progress as one JSON object per line on standard output "
        "(for scripts and other programs); human messages stay on standard error",
    )
    batch = parser.add_argument_group("batch")
    batch.add_argument(
        "--batch",
        type=Path,
        default=None,
        metavar="FILE",
        help="run many merges from a job file (a .json manifest, or one command line per line); "
        "other options given here apply to every job",
    )
    batch.add_argument("--batch-workers", type=_worker_count, default=1, metavar="N", help="jobs to run in parallel (default: 1)")
    batch.add_argument("--batch-retries", type=int, default=0, metavar="N", help="extra attempts for a failed job (default: 0)")
    batch.add_argument(
        "--stop-on-error",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="skip the remaining jobs after one fails",
    )
    batch.add_argument("--batch-report", type=Path, default=None, metavar="FILE", help="write the results as JSON")
    parser.add_argument(
        "--log-file",
        type=Path,
        metavar="FILE",
        help="append processing information and FFmpeg errors to this file",
    )
    parser.add_argument("--ffmpeg", default="ffmpeg", help="FFmpeg executable")
    parser.add_argument("--ffprobe", default="ffprobe", help="ffprobe executable")
    return parser


def _profile_file(name: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name):
        raise MergeError(
            "Profile names must start with a letter or number and contain only "
            "letters, numbers, underscores, or hyphens."
        )
    return _PROFILE_DIRECTORY / f"{name}.json"


def _profile_value(action: argparse.Action, value: object, dest: str) -> object:
    if value is None:
        if isinstance(action, argparse._AppendAction) or dest in {
            "inputs",
            "no_audio",
            "overwrite",
            "preview",
        }:
            raise MergeError(f"Profile setting '{dest}' cannot be null.")
        return None
    if isinstance(action, argparse._AppendAction):
        if not isinstance(value, list):
            raise MergeError(f"Profile setting '{dest}' must be a list.")
        return [_profile_action_value(action, item, dest) for item in value]
    if dest == "inputs":
        if not isinstance(value, list):
            raise MergeError("Profile setting 'inputs' must be a list.")
        return [_profile_action_value(action, item, dest) for item in value]
    if isinstance(
        action,
        (
            argparse._StoreTrueAction,
            argparse._StoreFalseAction,
            argparse.BooleanOptionalAction,
        ),
    ):
        if not isinstance(value, bool):
            raise MergeError(f"Profile setting '{dest}' must be a boolean.")
        return value
    return _profile_action_value(action, value, dest)


def _profile_action_value(
    action: argparse.Action,
    value: object,
    dest: str,
) -> object:
    if action.type is not None:
        try:
            if dest in {"resolution", "split_grid", "pip_size"} and isinstance(
                value, list
            ):
                if len(value) != 2:
                    raise ValueError(
                        f"{dest} must contain exactly two dimensions"
                    )
                value = f"{value[0]}x{value[1]}"
            elif dest == "pip_position" and isinstance(value, list):
                if len(value) != 2:
                    raise ValueError("pip_position must contain exactly two coordinates")
                value = f"{value[0]},{value[1]}"
            elif dest in {"input_order", "split_order"} and isinstance(
                value, list
            ):
                value = ",".join(str(item) for item in value)
            value = action.type(value)
        except (argparse.ArgumentTypeError, TypeError, ValueError) as exc:
            raise MergeError(f"Invalid profile setting '{dest}': {exc}") from exc
    if action.choices is not None and value not in action.choices:
        choices = ", ".join(str(choice) for choice in action.choices)
        raise MergeError(
            f"Invalid profile setting '{dest}': choose from {choices}."
        )
    return value


def _load_profile(parser: argparse.ArgumentParser, name: str) -> dict[str, object]:
    path = _profile_file(name)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise MergeError(f"Could not parse profile '{path}': {exc.msg}.") from exc
    except UnicodeDecodeError as exc:
        raise MergeError(f"Profile is not valid UTF-8: '{path}'.") from exc
    if not isinstance(data, dict):
        raise MergeError(f"Profile must contain a JSON object: '{path}'.")
    data = _upgrade_profile(data, path)

    actions = {
        action.dest: action
        for action in parser._actions
        if action.dest not in {"help", "version", "profile", "save_profile", "info"}
    }
    defaults: dict[str, object] = {}
    for dest, value in data.items():
        if dest == "split_order":
            dest = "input_order"
        action = actions.get(dest)
        if action is None or dest == "info_requested":
            raise MergeError(f"Unknown profile setting '{dest}' in '{path}'.")
        defaults[dest] = _profile_value(action, value, dest)
    return defaults


def _option_was_supplied(
    argv: Sequence[str],
    action: argparse.Action,
) -> bool:
    return any(
        argument == option or argument.startswith(f"{option}=")
        for argument in argv
        for option in action.option_strings
    )


def _apply_cli_profile_overrides(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    argv: Sequence[str],
    profile_defaults: dict[str, object],
    builtin_defaults: dict[str, object],
) -> None:
    """Let options typed on the command line win over a loaded profile.

    ``builtin_defaults`` are the parser's own defaults, captured before the
    profile replaced them: ``parser.set_defaults`` rewrites ``action.default``,
    so that attribute holds the profile's value by the time this runs.
    """
    for dest, default in profile_defaults.items():
        action = next(
            (candidate for candidate in parser._actions if candidate.dest == dest),
            None,
        )
        if (
            action is not None
            and isinstance(action, argparse._AppendAction)
            and _option_was_supplied(argv, action)
        ):
            values = getattr(args, dest)
            setattr(args, dest, values[len(default) :])

    for group in parser._mutually_exclusive_groups:
        supplied = [
            action
            for action in group._group_actions
            if _option_was_supplied(argv, action)
        ]
        if not supplied:
            continue
        selected_dest = supplied[-1].dest
        for action in group._group_actions:
            if action.dest != selected_dest:
                setattr(args, action.dest, builtin_defaults[action.dest])

    # A profile's background-track settings only make sense with its audio
    # source, so --no-audio on the command line drops the ones not typed here.
    if args.no_audio and "--no-audio" in argv:
        for dest in _BACKGROUND_AUDIO_DESTS:
            action = next(
                candidate for candidate in parser._actions if candidate.dest == dest
            )
            if not _option_was_supplied(argv, action):
                setattr(args, dest, builtin_defaults[dest])


def _serialized_profile_value(dest: str, value: object) -> object:
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Path):
        return str(value)
    if dest == "resolution" and isinstance(value, tuple):
        return f"{value[0]}x{value[1]}"
    if dest == "split_grid" and isinstance(value, tuple):
        return f"{value[0]}x{value[1]}"
    if dest == "pip_size" and isinstance(value, tuple):
        return f"{value[0]}x{value[1]}"
    if dest == "pip_position" and isinstance(value, tuple):
        return f"{value[0]},{value[1]}"
    if dest == "input_order" and isinstance(value, tuple):
        return list(value)
    if dest == "split_positions":
        return [
            f"{path}={row},{column}"
            for path, row, column in value
        ]
    if dest == "inputs" and isinstance(value, list):
        return [str(item) for item in value]
    if dest == "clip":
        return [
            f"{path}={start}:{end}@{speed}" for path, start, end, speed in value
        ]
    if dest in {"file_interval", "file_speed", "weight", "trim"}:
        serialized = []
        for path, setting in value:
            if dest == "trim":
                start, end = setting
                serialized.append(f"{path}={start}:{end}")
            else:
                serialized.append(f"{path}={setting}")
        return serialized
    if dest == "file_caption":
        return [f"{path}={text}" for path, text in value]
    if dest == "file_color":
        return [
            f"{path}="
            + ",".join(
                f"{name}:{number:g}"
                for name, number in values.items()
            )
            for path, values in value
        ]
    if isinstance(value, list):
        return [
            _serialized_profile_value(dest, item)
            for item in value
        ]
    raise MergeError(f"Cannot save profile setting '{dest}'.")


def _save_profile(
    args: argparse.Namespace,
    name: str,
) -> Path:
    path = _profile_file(name)
    excluded = {
        "info", "info_requested", "profile", "save_profile",
        "batch", "batch_workers", "batch_retries", "stop_on_error", "batch_report",
        "progress_json",
    }
    values = {
        "schema_version": PROFILE_SCHEMA_VERSION,
        **{
            dest: _serialized_profile_value(dest, value)
            for dest, value in vars(args).items()
            if dest not in excluded
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(values, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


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


def _format_color_adjustment(adjustment: ColorAdjustment) -> str:
    return (
        "Color adjustment: "
        f"brightness={adjustment.brightness:g}, "
        f"contrast={adjustment.contrast:g}, "
        f"saturation={adjustment.saturation:g}, "
        f"gamma={adjustment.gamma:g}, hue={adjustment.hue:g}"
    )


def _format_advanced_settings(options: MergeOptions) -> list[str]:
    """Report lines for the optional features; nothing for ones left at default."""
    lines: list[str] = []
    if options.codec is not VideoCodec.H264 or options.hw_accel is not HwAccel.NONE:
        lines.append(
            f"Codec: {options.codec.value}"
            + (
                f" (hardware: {options.hw_accel.value})"
                if options.hw_accel is not HwAccel.NONE
                else ""
            )
        )
    if options.two_pass is not None:
        lines.append(f"Two-pass: {'on' if options.two_pass else 'off'}")
    if options.threads is not None:
        lines.append(f"Encoder threads: {options.threads}")
    if options.transition is not None:
        lines.append(
            f"Transition: {options.transition.kind.value}, "
            f"{options.transition.duration:g} seconds"
        )
    if options.audio_crossfade:
        lines.append(f"Audio crossfade: {options.audio_crossfade:g} seconds")
    if options.title is not None:
        lines.append(f"Title: {options.title.text!r} for {options.title.duration:g} seconds")
    if options.captions or options.file_captions:
        lines.append("Captions: " + ("file names" if options.captions else "custom only"))
    if options.watermark is not None:
        lines.append(f"Watermark: {options.watermark.path}")
    if options.loudness_target is not None:
        lines.append(f"Loudness normalisation: {options.loudness_target:g} LUFS")
    if options.ducking is not None:
        lines.append("Soundtrack ducking: on")
    return lines


def _format_output_settings(
    options: MergeOptions,
    *,
    default_audio_source: str = "input clip audio",
) -> list[str]:
    preset = options.encoder_preset or (
        "ultrafast" if options.preview else "veryfast"
    )
    quality = (
        f"target bitrate {options.bitrate}"
        if options.bitrate is not None
        else f"target size {options.target_size_mb:g} MB"
        if options.target_size_mb is not None
        else f"CRF {options.crf}"
        if options.crf is not None
        else f"CRF {32 if options.preview else 20}"
    )
    audio_source = options.audio_track or options.audio_from_video
    return [
        *_format_advanced_settings(options),
        f"Encoding preset: {preset}",
        f"Video quality: {quality}",
        f"Metadata title: {options.metadata_title or 'not set'}",
        f"Audio: {'disabled' if options.no_audio else options.audio_mode.value}",
        f"Audio source: {audio_source or default_audio_source}",
        f"Master audio volume: {options.audio_volume:g}",
        f"Background audio volume: {options.background_audio_volume:g}",
        f"Background audio start: {options.audio_start:g} seconds",
        f"Background audio delay: {options.audio_delay:g} seconds",
        f"Background audio fade-in: {options.audio_fade_in:g} seconds",
        f"Background audio fade-out: {options.audio_fade_out:g} seconds",
        f"Final fade-in: {options.fade_in:g} seconds",
        f"Final fade-out: {options.fade_out:g} seconds",
        f"Render mode: {'preview' if options.preview else 'full'}",
        f"Overwrite existing output: {'yes' if options.overwrite else 'no'}",
    ]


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
        split_screen=args.split_screen,
        split_grid=args.split_grid,
        split_gap=args.split_gap,
        split_positions=_split_position_mapping(args.split_positions),
        input_order=args.input_order,
        pip_mode=args.pip_mode,
        pip_position=args.pip_position,
        pip_size=args.pip_size,
        pip_margin=args.pip_margin,
        pip_opacity=args.pip_opacity,
        pip_border_color=args.pip_border,
        pip_border_width=args.pip_border_width,
        color_adjustment=ColorAdjustment(
            brightness=args.brightness,
            contrast=args.contrast,
            saturation=args.saturation,
            gamma=args.gamma,
            hue=args.hue,
        ),
        file_color_adjustments=_file_color_mapping(args.file_color),
        encoder_preset=args.encoder_preset,
        bitrate=args.bitrate,
        metadata_title=args.metadata_title,
        codec=VideoCodec(args.codec),
        hw_accel=HwAccel(args.hw_accel),
        crf=args.crf,
        target_size_mb=args.target_size_mb,
        two_pass=args.two_pass,
        threads=args.threads,
        transition=(
            Transition(TransitionKind(args.transition), args.transition_duration)
            if args.transition
            else None
        ),
        audio_crossfade=args.audio_crossfade,
        title=(
            TitleCard(
                args.title,
                args.title_duration,
                TextStyle(
                    font_size=args.title_size,
                    color=args.text_color,
                    position=args.title_position,
                    font_file=args.font,
                    box=args.text_box,
                ),
            )
            if args.title is not None
            else None
        ),
        captions=args.captions,
        file_captions=_caption_mapping(args.file_caption),
        caption_style=TextStyle(
            font_size=args.caption_size,
            color=args.text_color,
            position=args.caption_position,
            font_file=args.font,
            box=args.text_box,
        ),
        watermark=(
            Watermark(
                args.watermark,
                args.watermark_position,
                args.watermark_size,
                args.watermark_opacity,
                args.watermark_margin,
            )
            if args.watermark is not None
            else None
        ),
        loudness_target=args.loudness_target,
        ducking=(
            Ducking(
                args.duck_threshold,
                args.duck_ratio,
                args.duck_attack,
                args.duck_release,
            )
            if args.duck
            else None
        ),
        audio_track=args.audio_track,
        audio_from_video=args.audio_from_video,
        audio_mode=AudioMode.MIX if args.duck else AudioMode(args.audio_mode),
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


def _caption_mapping(values: Sequence[tuple[Path, str]]) -> dict[Path, str]:
    captions: dict[Path, str] = {}
    for path, text in values:
        resolved = path.expanduser().resolve()
        if resolved in captions:
            raise MergeError(f"A caption was specified more than once for '{path}'.")
        captions[resolved] = text
    return captions


def _file_color_mapping(
    values: Sequence[tuple[Path, dict[str, float]]],
) -> dict[Path, dict[str, float]]:
    adjustments: dict[Path, dict[str, float]] = {}
    for path, values_by_name in values:
        resolved_path = path.expanduser().resolve()
        existing = adjustments.setdefault(resolved_path, {})
        duplicate_names = existing.keys() & values_by_name.keys()
        if duplicate_names:
            names = ", ".join(sorted(duplicate_names))
            raise MergeError(
                f"Color adjustment(s) {names} were specified more than once for '{path}'."
            )
        existing.update(values_by_name)
    return adjustments


def _split_position_mapping(
    values: Sequence[tuple[Path, int, int]],
) -> dict[Path, tuple[int, int]]:
    positions: dict[Path, tuple[int, int]] = {}
    for path, row, column in values:
        resolved_path = path.expanduser().resolve()
        if resolved_path in positions:
            raise MergeError(
                f"Split-screen position was specified more than once for '{path}'."
            )
        positions[resolved_path] = (row, column)
    return positions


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
    color_adjustments = options.resolved_color_adjustments(inputs)

    if options.pip_mode:
        if len(inputs) != 2:
            raise MergeError(
                "Picture-in-picture mode requires exactly two input videos."
            )
        speeds = [
            options.file_speeds.get(path, options.default_speed) for path in inputs
        ]
        output_width, output_height, layout = _output_layout(options, videos[0])
        (pip_width, pip_height), (pip_x, pip_y), border_width = (
            layout.resolved_pip_geometry(
                (videos[1].width, videos[1].height),
                (output_width, output_height),
            )
        )
        output = Path(args.output).expanduser().resolve()
        if options.preview:
            output = _preview_output_path(output)
        if any(
            os.path.normcase(str(path)) == os.path.normcase(str(output))
            for path in inputs
        ):
            raise MergeError("The output path must be different from every input path.")
        lines = ["Picture-in-picture merge plan (no output will be created):"]
        for index, (video, speed, adjustment, role) in enumerate(
            zip(videos, speeds, color_adjustments, ("Background", "Overlay")),
            start=1,
        ):
            lines.extend(
                [
                    "",
                    f"{role} (input {index}):",
                    _format_video_info(video),
                    f"Playback speed: {speed:g}x",
                    _format_color_adjustment(adjustment),
                ]
            )
        lines.extend(
            [
                "",
                "Merge settings:",
                f"Overlay geometry: {pip_width}x{pip_height} at {pip_x},{pip_y}",
                f"Overlay margin: {layout.pip_margin if layout.pip_margin is not None else 'aspect-based default'}",
                f"Overlay opacity: {options.pip_opacity:g}",
                f"Overlay border: {options.pip_border_color or 'none'}",
                f"Overlay border width: {border_width}px",
                f"Output resolution: {output_width}x{output_height}",
                f"Expected duration: {_format_duration(videos[0].duration / speeds[0])}",
                f"Fit mode: {options.fit_mode.value}",
                f"Output file: {output}",
                *_format_output_settings(options),
            ]
        )
        return "\n".join(lines)

    if options.split_screen:
        speeds = [
            options.file_speeds.get(path, options.default_speed) for path in inputs
        ]
        total_duration = max(
            info.duration / speed for info, speed in zip(videos, speeds)
        )
        output_width, output_height, layout = _output_layout(options, videos[0])
        audio_source = options.audio_track or options.audio_from_video
        if audio_source is not None:
            if not audio_source.is_file():
                raise MergeError(
                    f"Audio track does not exist or is not a file: '{audio_source}'."
                )
            if (
                options.audio_from_video is not None
                and options.audio_from_video not in set(inputs)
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
        columns, rows = layout.resolved_split_grid(
            len(inputs),
            output_width,
            output_height,
            layout.split_gap,
        )
        positions = layout.resolved_split_positions(inputs, (columns, rows))
        lines = [
            "Split-screen merge plan (no output will be created):",
            "",
            (
                f"Layout: {columns} columns x {rows} rows; "
                "unassigned videos fill left-to-right, then top-to-bottom; "
                f"gap {layout.split_gap}px"
            ),
        ]
        for index, (info, speed, position, adjustment) in enumerate(
            zip(videos, speeds, positions, color_adjustments)
        ):
            row, column = position
            lines.extend(
                [
                    "",
                    f"Input {index + 1} (row {row + 1}, column {column + 1}):",
                    _format_video_info(info),
                    f"Playback speed: {speed:g}x",
                    _format_color_adjustment(adjustment),
                    f"Repeat: {'yes' if info.duration / speed < total_duration else 'no'}",
                    *(
                        ["Position: explicitly selected"]
                        if inputs[index] in options.split_positions
                        else []
                    ),
                ]
            )
        lines.extend(
            [
                "",
                "Merge settings:",
                f"Expected duration: {_format_duration(total_duration)}",
                f"Output resolution: {output_width}x{output_height}",
                f"Fit mode: {options.fit_mode.value}",
                f"Output file: {output}",
                *_format_output_settings(
                    options,
                    default_audio_source=f"all input audio (mix; first input {inputs[0]})",
                ),
                *(
                    ["Ignored in split mode: section intervals, trims, weights, "
                     "interleaving strategy, and schedule plans."]
                    if (
                        args.import_plan is not None
                        or args.export_plan is not None
                        or args.trim
                        or args.weight
                        or args.file_interval
                        or args.interval != 2.0
                        or args.strategy != InterleaveStrategy.ROUND_ROBIN.value
                    )
                    else []
                ),
            ]
        )
        return "\n".join(lines)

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
            source_order=options.resolved_input_order(len(inputs)),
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
    for index, (info, interval, trim, speed, weight, adjustment) in enumerate(
        zip(videos, intervals, trims, speeds, weights, color_adjustments),
        start=1,
    ):
        input_details = [
            _format_video_info(info),
            _format_color_adjustment(adjustment),
        ]
        if schedule_override is not None:
            input_details.append(
                "Sections in resolved schedule: "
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
    output_width, output_height, _ = _output_layout(options, first_video)
    lines.extend(
        [
            "",
            "Merge settings:",
            *(
                [
                    "Schedule source: ordered cut list (--clip)"
                    if getattr(args, "clip", None)
                    else f"Schedule source: imported plan ({args.import_plan})"
                ]
                if args.import_plan is not None or getattr(args, "clip", None)
                else [f"Interleaving strategy: {options.strategy.value}"]
            ),
            "Input order: "
            + ",".join(
                str(index + 1)
                for index in options.resolved_input_order(len(inputs))
            ),
            f"Sections: {len(segments)}",
            f"Expected duration: {_format_duration(total_duration)}",
            f"Output resolution: {output_width}x{output_height}",
            f"Fit mode: {options.fit_mode.value}",
            f"Output file: {output}",
            *_format_output_settings(options),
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
    if args.import_plan is not None and not args.split_screen:
        protected_paths.append(args.import_plan)
    if args.export_plan is not None and not args.split_screen:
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
    split_mode = args.split_screen
    if args.pip_mode and split_mode:
        parser.error("--pip cannot be combined with split-screen options")
    if args.pip_mode and (args.import_plan is not None or args.export_plan is not None):
        parser.error("--pip cannot be combined with schedule plan options")
    if args.info_requested and args.info is not None:
        if args.inputs or (
            not split_mode
            and (args.import_plan is not None or args.export_plan is not None)
        ):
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
    if imported_plan is not None and not split_mode:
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
                args.input_order is not None,
            )
        ):
            message = (
                "section intervals, trims, speeds, weights, strategy, and input "
                "order are already fixed by --import-plan or --clip."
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
    if args.pip_mode and len(args.inputs) != 2:
        parser.error("--pip requires exactly two input videos")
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
    if not split_mode:
        for path, interval in args.file_interval:
            resolved_path = path.expanduser().resolve()
            if resolved_path in file_intervals:
                if logger is not None:
                    logger.error("Interval specified more than once for '%s'.", path)
                parser.error(f"interval specified more than once for '{path}'")
            file_intervals[resolved_path] = interval
    file_trims: dict[Path, list[tuple[float, float]]] = {}
    if not split_mode:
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
        if not split_mode:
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
        if args.input_order is not None:
            options.resolved_input_order(len(args.inputs))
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
                args.export_plan if not split_mode else None,
            )
            print(report)
            if logger is not None:
                logger.info("%s", report)
            return 0
        output = _preview_output_path(args.output) if args.preview else args.output
        if not split_mode and args.import_plan is not None and os.path.normcase(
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
            if args.import_plan is not None and not split_mode:
                logger.info("Imported schedule: %s", args.import_plan)
            if args.export_plan is not None and not split_mode:
                logger.info("Exporting schedule: %s", args.export_plan)
            if split_mode:
                logger.info(
                    "Settings: split-screen enabled, fit=%s, resolution=%s",
                    options.fit_mode.value,
                    (
                        f"{options.resolution[0]}x{options.resolution[1]}"
                        if options.resolution
                        else "first input"
                    ),
                )
            else:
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
        events = JsonEvents(sys.stdout) if args.progress_json else None
        if events is not None:
            events.start(inputs=[str(path) for path in args.inputs], output=str(output))

        def on_ffmpeg_message(message: str) -> None:
            if logger is not None:
                logger.warning("FFmpeg: %s", message)
            if events is not None:
                events.log(message)

        VideoMerger(options).merge(
            args.inputs,
            args.output,
            progress_callback=(
                events.progress
                if events is not None
                else _progress_reporter(logger=logger)
            ),
            log_callback=(
                on_ffmpeg_message
                if logger is not None or events is not None
                else None
            ),
            schedule=(
                imported_plan.segments if imported_plan is not None else None
            ),
            export_plan=args.export_plan if not split_mode else None,
        )
    except KeyboardInterrupt:
        # The engine has already stopped FFmpeg and removed its temporary files.
        if args.progress_json:
            JsonEvents(sys.stdout).cancelled()
        print(file=sys.stderr)
        print(f"{parser.prog}: cancelled", file=sys.stderr)
        if logger is not None:
            logger.warning("Merge cancelled by the user.")
        return 130
    except MergeError as exc:
        if logger is not None:
            logger.error("Merge failed: %s", exc)
        if args.progress_json:
            JsonEvents(sys.stdout).error(str(exc))
        print(file=sys.stderr)
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 1
    output = _preview_output_path(args.output) if args.preview else args.output
    if args.progress_json:
        events.done(output=str(output))
    else:
        print(f"Created {output}")
    if logger is not None:
        logger.info("Created output: %s", output)
    return 0


def _parse_command_line(
    parser: argparse.ArgumentParser,
    argument_values: Sequence[str],
) -> argparse.Namespace:
    """Parse ``argument_values`` with profile defaults and the fix-ups main() applies."""
    profile_parser = argparse.ArgumentParser(add_help=False)
    profile_parser.add_argument("--profile")
    profile_args, _ = profile_parser.parse_known_args(list(argument_values))
    profile_defaults = (
        _load_profile(parser, profile_args.profile)
        if profile_args.profile is not None
        else {}
    )
    builtin_defaults = {action.dest: action.default for action in parser._actions}
    parser.set_defaults(**profile_defaults)
    args = parser.parse_args(list(argument_values))
    _apply_cli_profile_overrides(
        parser, args, argument_values, profile_defaults, builtin_defaults
    )
    if "--no-pip" in argument_values and not args.pip_mode:
        args.pip_position = None
        args.pip_size = None
        args.pip_margin = None
        args.pip_opacity = 1.0
        args.pip_border = None
        args.pip_border_width = None
    if "--no-split" in argument_values and not args.split_screen:
        args.split_grid = None
        args.split_gap = 0
        args.split_positions = []
    if args.split_screen and "fit" not in profile_defaults:
        fit_action = next(
            action for action in parser._actions if action.dest == "fit"
        )
        if not _option_was_supplied(argument_values, fit_action):
            args.fit = FitMode.CROP.value
    return args


_BATCH_VALUE_OPTIONS = ("--batch", "--batch-workers", "--batch-retries", "--batch-report")
_BATCH_FLAG_OPTIONS = ("--stop-on-error", "--no-stop-on-error")


def _strip_batch_args(argv: Sequence[str]) -> list[str]:
    """``argv`` without the options that only control the batch itself."""
    kept: list[str] = []
    skip_value = False
    for argument in argv:
        if skip_value:
            skip_value = False
            continue
        if argument in _BATCH_VALUE_OPTIONS:
            skip_value = True
            continue
        if argument in _BATCH_FLAG_OPTIONS or any(
            argument.startswith(f"{option}=") for option in _BATCH_VALUE_OPTIONS
        ):
            continue
        kept.append(argument)
    return kept


def _split_command_line(line: str) -> list[str]:
    if os.name == "nt":
        # POSIX mode would eat the backslashes in Windows paths.
        return [
            token[1:-1] if len(token) > 1 and token[0] == token[-1] and token[0] in "\"'" else token
            for token in shlex.split(line, posix=False)
        ]
    return shlex.split(line)


def _read_batch_file(path: Path) -> tuple[list[list[str]], dict[str, object]]:
    """Job command lines (and manifest-level settings) from a batch file."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise MergeError(f"Could not read batch file '{path}': {exc}") from exc
    settings: dict[str, object] = {}
    jobs: list[list[str]] = []
    if path.suffix.lower() == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise MergeError(f"Could not parse batch file '{path}': {exc.msg}.") from exc
        if isinstance(data, list):
            data = {"jobs": data}
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            raise MergeError("A batch manifest needs a \"jobs\" list.")
        unknown = set(data) - {"jobs", "defaults", "workers", "retries", "stop_on_error"}
        if unknown:
            raise MergeError(f"Unknown batch manifest setting: {', '.join(sorted(unknown))}.")
        settings = {key: value for key, value in data.items() if key not in {"jobs", "defaults"}}

        def as_args(entry: object, label: str) -> list[str]:
            if isinstance(entry, dict):
                entry = entry.get("args")
            if isinstance(entry, str):
                return _split_command_line(entry)
            if isinstance(entry, list) and all(isinstance(item, str) for item in entry):
                return list(entry)
            raise MergeError(f"{label} must be a command line string or a list of strings.")

        defaults = as_args(data.get("defaults", []), "Batch defaults")
        for number, entry in enumerate(data["jobs"], 1):
            jobs.append([*defaults, *as_args(entry, f"Job {number}")])
    else:
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                jobs.append(_split_command_line(line))
    if not jobs:
        raise MergeError(f"Batch file '{path}' contains no jobs.")
    return jobs, settings


def _job_from_args(args: argparse.Namespace, parser: argparse.ArgumentParser) -> BatchJob:
    """Turn parsed command-line arguments into a queueable job."""
    split_mode = args.split_screen
    if args.clip and (args.import_plan is not None or split_mode or args.pip_mode):
        parser.error("--clip cannot be combined with --import-plan, --split, or --pip")
    if args.pip_mode and split_mode:
        parser.error("--pip cannot be combined with split-screen options")
    plan = (
        plan_from_clips(args.clip)
        if args.clip
        else load_schedule_plan(args.import_plan)
        if args.import_plan is not None and not split_mode
        else None
    )
    inputs = list(args.inputs) or (list(plan.inputs) if plan is not None else [])
    if len(inputs) < 2:
        parser.error("provide at least two input videos")
    if args.pip_mode and len(inputs) != 2:
        parser.error("--pip requires exactly two input videos")

    def keyed(pairs: Sequence[tuple[Path, object]], label: str) -> dict[Path, object]:
        result: dict[Path, object] = {}
        for path, value in pairs:
            resolved = path.expanduser().resolve()
            if resolved in result:
                raise MergeError(f"{label} specified more than once for '{path}'.")
            result[resolved] = value
        return result

    file_trims: dict[Path, list[tuple[float, float]]] = {}
    if not split_mode:
        for path, trim in args.trim:
            file_trims.setdefault(path.expanduser().resolve(), []).append(trim)
    options = _merge_options(
        args,
        {} if split_mode else keyed(args.file_interval, "Interval"),
        file_trims,
        keyed(args.file_speed, "Speed"),
        {} if split_mode else keyed(args.weight, "Weight"),
    )
    if args.input_order is not None:
        options.resolved_input_order(len(inputs))
    return BatchJob(
        inputs,
        args.output,
        options,
        schedule=plan.segments if plan is not None else None,
        export_plan=args.export_plan if not split_mode else None,
    )


def _run_batch(args: argparse.Namespace, argv: Sequence[str]) -> int:
    prog = "video-merger"
    if args.inputs:
        print(f"{prog}: list videos inside the batch file, not on the command line.", file=sys.stderr)
        return 2
    try:
        commands, manifest = _read_batch_file(args.batch.expanduser())
    except MergeError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 1
    shared = _strip_batch_args(argv)
    jobs: list[BatchJob] = []
    problems: list[str] = []
    for number, command in enumerate(commands, 1):
        parser = build_parser()

        def fail(message: str, _parser: argparse.ArgumentParser = parser) -> None:
            raise MergeError(message)

        parser.error = fail  # type: ignore[method-assign]
        try:
            job_args = _parse_command_line(parser, [*shared, *command])
            if job_args.batch is not None:
                raise MergeError("a job cannot start another batch")
            jobs.append(_job_from_args(job_args, parser))
        except (MergeError, OSError) as exc:
            problems.append(f"job {number}: {exc}")
        except SystemExit:
            problems.append(f"job {number}: invalid arguments")
    if problems:
        print(f"{prog}: the batch was not started:", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        return 2

    workers = args.batch_workers if args.batch_workers != 1 else int(manifest.get("workers", 1))
    retries = args.batch_retries or int(manifest.get("retries", 0))
    stop = args.stop_on_error or bool(manifest.get("stop_on_error", False))
    try:
        queue = BatchQueue(workers, max_attempts=retries + 1, stop_on_failure=stop, paused=True)
    except MergeError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2

    numbers = {job.id: index for index, job in enumerate(jobs, 1)}
    printed: dict[str, int] = {}
    lock = threading.Lock()
    stream = JsonEvents(sys.stdout) if args.progress_json else None

    def report_json(event: JobEvent) -> None:
        job = event.job
        if job is None or stream is None:
            return
        number, identity = numbers[job.id], {"id": job.id, "name": job.name}
        if event.kind == "started":
            stream.start(job=number, inputs=[str(p) for p in job.inputs],
                         output=str(job.actual_output), attempt=job.attempts, **identity)
        elif event.kind == "progress":
            stream.progress(job.progress, 1.0, job.speed, job=number, **identity)
        elif event.kind == "log":
            stream.log(event.message, job=number, **identity)
        elif event.kind == "retrying":
            stream.emit("retry", job=number, message=event.message, **identity)
        elif event.kind == "done":
            stream.done(job=number, output=str(job.actual_output), **identity)
        elif event.kind == "failed":
            stream.error(event.message, job=number, **identity)
        elif event.kind == "cancelled":
            stream.cancelled(job=number, **identity)

    def report(event: JobEvent) -> None:
        job = event.job
        if job is None:
            return
        report_json(event)
        tag = f"[{numbers[job.id]}/{len(jobs)}]"
        with lock:
            if event.kind == "started":
                print(f"{tag} started {job.name}", file=sys.stderr, flush=True)
            elif event.kind == "progress":
                step = int(job.progress * 10) * 10
                if step > printed.get(job.id, 0) and step < 100:
                    printed[job.id] = step
                    print(f"{tag} {job.name} {step}%", file=sys.stderr, flush=True)
            elif event.kind == "retrying":
                print(f"{tag} {job.name} failed ({event.message}); retrying", file=sys.stderr, flush=True)
            elif event.kind == "done":
                print(f"{tag} done {job.name} in {job.elapsed:.1f}s", file=sys.stderr, flush=True)
                if stream is None:
                    print(f"Created {job.actual_output}", flush=True)
            elif event.kind == "failed":
                print(f"{tag} FAILED {job.name}: {event.message}", file=sys.stderr, flush=True)
            elif event.kind == "cancelled":
                print(f"{tag} cancelled {job.name}", file=sys.stderr, flush=True)

    queue.subscribe(report)
    interrupted = False
    try:
        try:
            queue.add_many(jobs)
        except MergeError as exc:
            queue.shutdown(cancel=True)
            print(f"{prog}: {exc}", file=sys.stderr)
            return 2
        print(f"Running {len(jobs)} jobs with {workers} worker(s)...", file=sys.stderr, flush=True)
        if stream is not None:
            stream.emit("batch_start", jobs=len(jobs), workers=workers)
        queue.resume()
        try:
            while not queue.wait(0.2):
                pass
        except KeyboardInterrupt:
            interrupted = True
            print(f"\n{prog}: cancelling...", file=sys.stderr, flush=True)
            queue.shutdown(cancel=True)
    finally:
        queue.shutdown(cancel=False if not interrupted else True)

    summary = queue.summary()
    if stream is not None:
        stream.emit("batch_done", summary=summary)
    print(
        "Batch finished: "
        f"{summary['done']} done, {summary['failed']} failed, {summary['cancelled']} cancelled.",
        file=sys.stderr,
    )
    if args.batch_report is not None:
        try:
            args.batch_report.expanduser().write_text(
                json.dumps(
                    {"summary": summary, "jobs": [job.to_dict() for job in jobs]}, indent=2
                )
                + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            print(f"{prog}: could not write the report: {exc}", file=sys.stderr)
    if interrupted:
        return 130
    return 1 if summary["failed"] else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    argument_values = list(argv) if argv is not None else sys.argv[1:]
    try:
        args = _parse_command_line(parser, argument_values)
    except (MergeError, OSError) as exc:
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 1
    if args.batch is not None:
        return _run_batch(args, argument_values)
    if args.save_profile is not None:
        try:
            _merge_options(args, {}, {}, {}, {})
            path = _save_profile(args, args.save_profile)
        except (MergeError, OSError) as exc:
            print(f"{parser.prog}: {exc}", file=sys.stderr)
            return 1
        print(f"Saved profile: {path}")
        return 0
    try:
        split_mode = args.split_screen
        if args.clip and (args.import_plan is not None or split_mode or args.pip_mode):
            parser.error(
                "--clip cannot be combined with --import-plan, --split, or --pip"
            )
        imported_plan = (
            plan_from_clips(args.clip)
            if args.clip
            else load_schedule_plan(args.import_plan)
            if args.import_plan is not None and not split_mode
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
