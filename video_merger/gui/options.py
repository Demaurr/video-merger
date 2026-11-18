"""Settings and profile support for the desktop application."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from video_merger.encoding import DEFAULT_CRF
from video_merger.models import (
    AudioMode,
    ColorAdjustment,
    Ducking,
    FitMode,
    HwAccel,
    InterleaveStrategy,
    MergeError,
    MergeOptions,
    TextStyle,
    TitleCard,
    Transition,
    VideoCodec,
    Watermark,
)

# Friendly choices on the "Size and quality" control, as CRF offsets from each
# codec's own default (lower CRF = better picture, bigger file).
SIZE_GOALS = {"best": -4, "balanced": 0, "small": 6}
# How firmly the music gives way to the clips, as a compressor ratio.
DUCK_LEVELS = {"gentle": 3.0, "normal": 8.0, "strong": 14.0}
SMOOTH_CUT_SECONDS = 0.03
# Settings stored as true/false; everything else in the state is text.
BOOLEAN_STATE_KEYS = frozenset(
    {"no_audio", "preview", "overwrite", "captions", "text_box", "smooth_cuts", "normalize", "duck"}
)

# Version 2 added the optional "cut_mode", "cuts" and "schedule" entries. Version 1
# files have none of them and load unchanged, so both versions are accepted.
DESKTOP_PROFILE_VERSION = 2
SUPPORTED_PROFILE_VERSIONS = (1, 2)
DESKTOP_PROFILE_DIRECTORY = Path("config") / "desktop_profiles"
COLOR_FIELDS = ("brightness", "contrast", "saturation", "gamma", "hue")

DEFAULT_STATE: dict[str, Any] = {
    "mode": "interleave",
    "interval": "2",
    "speed": "1",
    "strategy": InterleaveStrategy.ROUND_ROBIN.value,
    "input_order": "",
    "resolution": "",
    "fit": FitMode.PAD.value,
    "split_grid": "",
    "split_gap": "0",
    "pip_position": "",
    "pip_size": "",
    "pip_margin": "",
    "pip_opacity": "1",
    "pip_border": "",
    "pip_border_width": "",
    "pip_main": "",
    "pip_overlay": "",
    "resolution_preset": "Auto",
    "orientation": "Source",
    "brightness": "0",
    "contrast": "1",
    "saturation": "1",
    "gamma": "1",
    "hue": "0",
    "audio_track": "",
    "audio_from_video": "",
    "audio_mode": AudioMode.REPLACE.value,
    "audio_volume": "1",
    "background_audio_volume": "1",
    "audio_start": "0",
    "audio_fade_in": "0",
    "audio_fade_out": "0",
    "audio_delay": "0",
    "fade_in": "0",
    "fade_out": "0",
    "no_audio": False,
    "output": "merged.mp4",
    "preview": False,
    "overwrite": False,
    "encoder_preset": "",
    "bitrate": "",
    "metadata_title": "",
    "log_file": "",
    # Encoding: what laypeople pick (codec, size goal) and what experts tune.
    "codec": VideoCodec.H264.value,
    "hw_accel": HwAccel.NONE.value,
    "size_goal": "balanced",
    "target_size": "",
    "crf": "",
    "two_pass": "auto",
    "threads": "",
    # Transitions, text and logo.
    "transition": "",
    "transition_duration": "0.5",
    "title": "",
    "title_duration": "3",
    "title_position": "center",
    "title_size": "64",
    "captions": False,
    "caption_position": "bottom",
    "caption_size": "36",
    "text_color": "white",
    "text_box": True,
    "font": "",
    "watermark": "",
    "watermark_position": "bottom-right",
    "watermark_size": "15",
    "watermark_opacity": "100",
    "watermark_margin": "16",
    # Sound polish.
    "normalize": False,
    "loudness_target": "-16",
    "smooth_cuts": False,
    "duck": False,
    "duck_level": "normal",
    "import_plan": "",
    "export_plan": "",
    "ffmpeg": "ffmpeg",
    "ffprobe": "ffprobe",
}

DEFAULT_FILE_SETTINGS: dict[str, str] = {
    "interval": "",
    "speed": "",
    "weight": "",
    "trim": "",
    "position": "",
    "caption": "",
    **{f"color_{name}": "" for name in COLOR_FIELDS},
}


def _text(state: Mapping[str, Any], key: str) -> str:
    value = state.get(key, DEFAULT_STATE.get(key, ""))
    return str(value).strip() if value is not None else ""


def _optional_number(
    value: str,
    label: str,
    converter: type[float] | type[int] = float,
) -> float | int | None:
    if not value:
        return None
    try:
        result = converter(value)
    except (ValueError, OverflowError) as exc:
        raise MergeError(f"{label} must be a valid number.") from exc
    return result


def _required_number(state: Mapping[str, Any], key: str) -> float:
    value = _text(state, key)
    try:
        return float(value)
    except (ValueError, OverflowError) as exc:
        label = key.replace("_", " ").capitalize()
        raise MergeError(f"{label} must be a valid number.") from exc


def _required_integer(state: Mapping[str, Any], key: str) -> int:
    value = _text(state, key)
    try:
        return int(value)
    except (ValueError, OverflowError) as exc:
        label = key.replace("_", " ").capitalize()
        raise MergeError(f"{label} must be a whole number.") from exc


def parse_time(value: str) -> float:
    text = value.strip()
    if not text:
        raise ValueError("Enter a time in seconds or HH:MM:SS.mmm format.")
    try:
        if ":" not in text:
            result = float(text)
        else:
            parts = [float(part) for part in text.split(":")]
            if len(parts) == 2:
                minutes, seconds = parts
                result = minutes * 60 + seconds
            elif len(parts) == 3:
                hours, minutes, seconds = parts
                result = hours * 3600 + minutes * 60 + seconds
            else:
                raise ValueError
    except ValueError as exc:
        raise ValueError("Use seconds or HH:MM:SS.mmm format.") from exc
    if not math.isfinite(result):
        raise ValueError("Time must be a finite number.")
    return result


def _dimensions(value: str, label: str) -> tuple[int, int] | None:
    if not value:
        return None
    match = re.fullmatch(r"\s*(\d+)\s*[xX]\s*(\d+)\s*", value)
    if match is None:
        raise MergeError(f"{label} must use WIDTHxHEIGHT format.")
    return int(match.group(1)), int(match.group(2))


def _coordinate_pair(value: str, label: str) -> tuple[int, int] | None:
    if not value:
        return None
    match = re.fullmatch(r"\s*(\d+)\s*,\s*(\d+)\s*", value)
    if match is None:
        raise MergeError(f"{label} must use X,Y format.")
    return int(match.group(1)), int(match.group(2))


def _file_settings(
    inputs: Sequence[Path],
    overrides: Mapping[str, Mapping[str, Any]],
) -> tuple[
    dict[Path, float],
    dict[Path, float],
    dict[Path, float],
    dict[Path, list[tuple[float, float]]],
    dict[Path, tuple[int, int]],
    dict[Path, dict[str, float]],
]:
    intervals: dict[Path, float] = {}
    speeds: dict[Path, float] = {}
    weights: dict[Path, float] = {}
    trims: dict[Path, list[tuple[float, float]]] = {}
    positions: dict[Path, tuple[int, int]] = {}
    colors: dict[Path, dict[str, float]] = {}
    known = {str(path): path for path in inputs}
    for raw_path, values in overrides.items():
        path = known.get(str(Path(raw_path)))
        if path is None:
            raise MergeError(f"Per-video settings refer to an unavailable input: {raw_path}")
        interval = _optional_number(str(values.get("interval", "")).strip(), "Per-video interval")
        if interval is not None:
            intervals[path] = interval
        speed = _optional_number(str(values.get("speed", "")).strip(), "Per-video speed")
        if speed is not None:
            speeds[path] = speed
        weight = _optional_number(str(values.get("weight", "")).strip(), "Per-video weight")
        if weight is not None:
            weights[path] = weight
        trim_text = str(values.get("trim", "")).strip()
        if trim_text:
            ranges: list[tuple[float, float]] = []
            for selection in trim_text.split(";"):
                match = re.fullmatch(r"\s*([^:]+)\s*:\s*([^:]+)\s*", selection)
                if match is None:
                    raise MergeError(
                        f"Trim for '{path}' must use START:END; separate ranges with semicolons."
                    )
                try:
                    ranges.append((float(match.group(1)), float(match.group(2))))
                except ValueError as exc:
                    raise MergeError(f"Trim for '{path}' must contain numeric times.") from exc
            trims[path] = ranges
        position_text = str(values.get("position", "")).strip()
        if position_text:
            position = _coordinate_pair(position_text, f"Split position for '{path}'")
            assert position is not None
            positions[path] = position
        adjustment: dict[str, float] = {}
        for name in COLOR_FIELDS:
            value = str(values.get(f"color_{name}", "")).strip()
            if not value:
                continue
            try:
                adjustment[name] = float(value)
            except (ValueError, OverflowError) as exc:
                raise MergeError(
                    f"Per-video {name} adjustment for '{path}' must be a number."
                ) from exc
        colors[path] = adjustment
        if not adjustment:
            colors.pop(path)
    return intervals, speeds, weights, trims, positions, colors


def _encoding_options(state: Mapping[str, Any]) -> dict[str, Any]:
    """Codec, hardware, quality and size settings as MergeOptions keywords."""
    try:
        codec = VideoCodec(_text(state, "codec"))
        accel = HwAccel(_text(state, "hw_accel"))
    except ValueError as exc:
        raise MergeError("Choose a listed video format and hardware option.") from exc
    bitrate = _text(state, "bitrate") or None
    goal = _text(state, "size_goal") or "balanced"
    if goal not in SIZE_GOALS and goal != "target":
        raise MergeError("Choose a listed size and quality option.")
    crf: int | None = None
    target: float | None = None
    if bitrate is None:
        if goal == "target":
            target = _optional_number(_text(state, "target_size"), "Target size", float)
            if target is None:
                raise MergeError("Enter the size to fit within, in megabytes.")
        elif _text(state, "crf"):
            crf = _optional_number(_text(state, "crf"), "CRF", int)
        elif goal != "balanced":
            crf = max(0, min(63, DEFAULT_CRF[codec] + SIZE_GOALS[goal]))
    two_pass = {"auto": None, "on": True, "off": False}.get(_text(state, "two_pass") or "auto")
    if bitrate is None and target is None:
        two_pass = None  # nothing to aim for, so the choice is moot
    return {
        "codec": codec,
        "hw_accel": accel,
        "crf": crf,
        "target_size_mb": target,
        "two_pass": two_pass,
        "threads": _optional_number(_text(state, "threads"), "Threads", int),
    }


def _text_style(state: Mapping[str, Any], prefix: str, size_default: str) -> TextStyle:
    return TextStyle(
        font_size=int(_optional_number(_text(state, f"{prefix}_size") or size_default, "Font size", int)),
        color=_text(state, "text_color") or "white",
        position=_text(state, f"{prefix}_position") or "bottom",
        font_file=Path(_text(state, "font")).expanduser() if _text(state, "font") else None,
        box=bool(state.get("text_box", True)),
    )


def _look_options(
    state: Mapping[str, Any],
    captions: Mapping[Path, str],
) -> dict[str, Any]:
    """Transition, title, caption and logo settings as MergeOptions keywords."""
    kind = _text(state, "transition")
    title_text = _text(state, "title")
    mark = _text(state, "watermark")
    percent = lambda key, label: _required_number(state, key) / 100  # noqa: E731
    return {
        "transition": Transition(kind, _required_number(state, "transition_duration")) if kind else None,
        "title": TitleCard(
            title_text,
            _required_number(state, "title_duration"),
            _text_style(state, "title", "64"),
        ) if title_text else None,
        "captions": bool(state.get("captions", False)),
        "file_captions": dict(captions),
        "caption_style": _text_style(state, "caption", "36"),
        "watermark": Watermark(
            Path(mark).expanduser(),
            _text(state, "watermark_position") or "bottom-right",
            percent("watermark_size", "Logo size"),
            percent("watermark_opacity", "Logo opacity"),
            int(_required_number(state, "watermark_margin")),
        ) if mark else None,
    }


def _sound_options(state: Mapping[str, Any]) -> dict[str, Any]:
    """Loudness, ducking and click-smoothing settings as MergeOptions keywords."""
    level = _text(state, "duck_level") or "normal"
    if level not in DUCK_LEVELS:
        raise MergeError("Choose a listed music-lowering strength.")
    return {
        "loudness_target": (
            _required_number(state, "loudness_target") if state.get("normalize") else None
        ),
        "ducking": Ducking(ratio=DUCK_LEVELS[level]) if state.get("duck") else None,
        "audio_crossfade": SMOOTH_CUT_SECONDS if state.get("smooth_cuts") else 0.0,
    }


def options_from_state(
    inputs: Sequence[Path],
    state: Mapping[str, Any],
    file_settings: Mapping[str, Mapping[str, Any]] | None = None,
) -> MergeOptions:
    paths = [Path(path).expanduser().resolve() for path in inputs]
    if len(paths) < 2:
        raise MergeError("Add at least two input videos.")
    if len(set(paths)) != len(paths):
        raise MergeError("The same input file cannot be added more than once.")
    state_values = {**DEFAULT_STATE, **state}
    mode = _text(state_values, "mode")
    if mode not in {"interleave", "split", "pip"}:
        raise MergeError("Choose interleave, split-screen, or picture-in-picture mode.")
    if _text(state_values, "audio_track") and _text(state_values, "audio_from_video"):
        raise MergeError("Choose either an external audio track or an input video's audio.")
    intervals, speeds, weights, trims, positions, file_colors = _file_settings(
        paths,
        file_settings or {},
    )
    known_inputs = {str(path): path for path in paths}
    captions = {
        known_inputs[str(Path(raw))]: str(values["caption"]).strip()
        for raw, values in (file_settings or {}).items()
        if str(Path(raw)) in known_inputs and str(values.get("caption", "")).strip()
    }
    strategy = InterleaveStrategy(_text(state_values, "strategy"))
    if weights and strategy is not InterleaveStrategy.WEIGHTED:
        raise MergeError("Per-video weights require the weighted strategy.")
    input_order_text = _text(state_values, "input_order")
    try:
        input_order = (
            tuple(int(value.strip()) for value in input_order_text.split(","))
            if input_order_text
            else None
        )
    except ValueError as exc:
        raise MergeError("Input order must be a comma-separated list of input numbers.") from exc
    if mode == "pip" and input_order is not None:
        raise MergeError("PiP uses the first input as background and second as overlay; clear input order.")
    grid = _dimensions(_text(state_values, "split_grid"), "Split grid")
    if grid is not None:
        grid = (grid[0], grid[1])
    split_positions = {
        path: (int(value[0]), int(value[1]))
        for path, value in positions.items()
    }
    if positions and mode != "split":
        raise MergeError("Per-video grid positions can only be used in split-screen mode.")
    resolution = _dimensions(_text(state_values, "resolution"), "Output resolution")
    pip_size = _dimensions(_text(state_values, "pip_size"), "PiP size")
    pip_position = _coordinate_pair(_text(state_values, "pip_position"), "PiP position")
    margin = _optional_number(_text(state_values, "pip_margin"), "PiP margin", int)
    border_width = _optional_number(
        _text(state_values, "pip_border_width"),
        "PiP border width",
        int,
    )
    color_adjustment = ColorAdjustment(
        **{
            name: _required_number(state_values, name)
            for name in COLOR_FIELDS
        }
    )
    file_color_adjustments = {
        path: values for path, values in file_colors.items() if values
    }
    if mode != "pip" and any(
        (
            pip_size is not None,
            pip_position is not None,
            margin is not None,
            _text(state_values, "pip_border") != "",
            border_width is not None,
            _required_number(state_values, "pip_opacity") != 1,
        )
    ):
        raise MergeError("PiP settings require picture-in-picture mode.")
    return MergeOptions(
        default_interval=_required_number(state_values, "interval"),
        file_intervals=intervals,
        audio_track=Path(_text(state_values, "audio_track")).expanduser()
        if _text(state_values, "audio_track")
        else None,
        audio_from_video=Path(_text(state_values, "audio_from_video")).expanduser()
        if _text(state_values, "audio_from_video")
        else None,
        audio_mode=AudioMode.MIX if state_values.get("duck") else AudioMode(_text(state_values, "audio_mode")),
        audio_volume=_required_number(state_values, "audio_volume"),
        fade_in=_required_number(state_values, "fade_in"),
        fade_out=_required_number(state_values, "fade_out"),
        no_audio=bool(state_values["no_audio"]),
        overwrite=bool(state_values["overwrite"]),
        ffmpeg=_text(state_values, "ffmpeg"),
        ffprobe=_text(state_values, "ffprobe"),
        file_trims=trims,
        background_audio_volume=_required_number(state_values, "background_audio_volume"),
        audio_start=_required_number(state_values, "audio_start"),
        audio_fade_in=_required_number(state_values, "audio_fade_in"),
        audio_fade_out=_required_number(state_values, "audio_fade_out"),
        audio_delay=_required_number(state_values, "audio_delay"),
        preview=bool(state_values["preview"]),
        default_speed=_required_number(state_values, "speed"),
        file_speeds=speeds,
        strategy=strategy,
        file_weights=weights,
        resolution=resolution,
        fit_mode=FitMode(_text(state_values, "fit")),
        split_screen=mode == "split",
        split_grid=grid if mode == "split" else None,
        split_gap=_required_integer(state_values, "split_gap"),
        split_positions=split_positions,
        input_order=input_order,
        encoder_preset=_text(state_values, "encoder_preset") or None,
        bitrate=_text(state_values, "bitrate") or None,
        metadata_title=_text(state_values, "metadata_title") or None,
        pip_mode=mode == "pip",
        pip_position=pip_position if mode == "pip" else None,
        pip_size=pip_size if mode == "pip" else None,
        pip_margin=margin if mode == "pip" else None,
        pip_opacity=_required_number(state_values, "pip_opacity"),
        pip_border_color=_text(state_values, "pip_border") or None,
        pip_border_width=border_width if mode == "pip" else None,
        color_adjustment=color_adjustment,
        file_color_adjustments=file_color_adjustments,
        **_encoding_options(state_values),
        **_look_options(state_values, captions),
        **_sound_options(state_values),
    )


# One cut-list entry: (video, start, end, speed).
CutEntry = tuple[Path, float, float, float]
# One timeline section: (source_index, start, duration, speed).
SectionEntry = tuple[int, float, float, float]


@dataclass
class DesktopSession:
    """Everything a desktop profile stores."""

    inputs: list[Path]
    state: dict[str, Any]
    file_settings: dict[str, dict[str, Any]]
    cut_mode: bool = False
    cuts: list[CutEntry] = field(default_factory=list)
    # The merge timeline as the user ordered it by hand; None when it was not edited.
    schedule: list[SectionEntry] | None = None


def save_desktop_profile(
    name: str,
    inputs: Sequence[Path],
    state: Mapping[str, Any],
    file_settings: Mapping[str, Mapping[str, Any]],
    directory: Path = DESKTOP_PROFILE_DIRECTORY,
    *,
    cut_mode: bool = False,
    cuts: Sequence[CutEntry] = (),
    schedule: Sequence[SectionEntry] | None = None,
) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name):
        raise MergeError("Profile names may contain letters, numbers, underscores, and hyphens.")
    document: dict[str, Any] = {
        "format": "video-merger-desktop-profile",
        "version": DESKTOP_PROFILE_VERSION,
        "inputs": [str(Path(path)) for path in inputs],
        "state": dict(state),
        "file_settings": {
            str(path): dict(settings) for path, settings in file_settings.items()
        },
    }
    if cuts:
        document["cut_mode"] = bool(cut_mode)
        document["cuts"] = [
            {"path": str(Path(path)), "start": start, "end": end, "speed": speed}
            for path, start, end, speed in cuts
        ]
    if schedule:
        document["schedule"] = [
            {"source_index": index, "start": start, "duration": duration, "speed": speed}
            for index, start, duration, speed in schedule
        ]
    destination = directory / f"{name}.json"
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            json.dumps(document, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    except (OSError, TypeError, ValueError) as exc:
        raise MergeError(f"Could not save desktop profile '{destination}': {exc}") from exc
    return destination


def load_desktop_profile(path: Path) -> tuple[list[Path], dict[str, Any], dict[str, dict[str, Any]]]:
    """Inputs, state and per-video settings of a profile (see load_desktop_session)."""
    session = load_desktop_session(path)
    return session.inputs, session.state, session.file_settings


def _finite(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _read_cuts(document: Mapping[str, Any]) -> tuple[bool, list[CutEntry]]:
    raw = document.get("cuts", [])
    cut_mode = document.get("cut_mode", False)
    if not isinstance(raw, list) or not isinstance(cut_mode, bool):
        raise MergeError("Desktop profile has an invalid cut list.")
    cuts: list[CutEntry] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise MergeError("Desktop profile has an invalid cut list.")
        start, end, speed = item.get("start"), item.get("end"), item.get("speed", 1.0)
        if (
            not all(_finite(value) for value in (start, end, speed))
            or start < 0
            or end <= start
            or speed <= 0
        ):
            raise MergeError("Desktop profile has a cut with invalid times or speed.")
        cuts.append((Path(item["path"]), float(start), float(end), float(speed)))
    return cut_mode and bool(cuts), cuts


def _read_schedule(document: Mapping[str, Any], input_count: int) -> list[SectionEntry] | None:
    raw = document.get("schedule")
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        raise MergeError("Desktop profile has an invalid timeline order.")
    sections: list[SectionEntry] = []
    for item in raw:
        if not isinstance(item, dict):
            raise MergeError("Desktop profile has an invalid timeline order.")
        index = item.get("source_index")
        values = (item.get("start"), item.get("duration"), item.get("speed", 1.0))
        if (
            type(index) is not int
            or not 0 <= index < input_count
            or not all(_finite(value) for value in values)
            or values[0] < 0
            or values[1] <= 0
            or values[2] <= 0
        ):
            raise MergeError("Desktop profile has a timeline section that is not valid.")
        sections.append((index, *(float(value) for value in values)))
    return sections


def load_desktop_session(path: Path) -> DesktopSession:
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MergeError(f"Could not read desktop profile '{path}': {exc}") from exc
    if (
        not isinstance(document, dict)
        or document.get("format") != "video-merger-desktop-profile"
        or type(document.get("version")) is not int
        or document.get("version") not in SUPPORTED_PROFILE_VERSIONS
    ):
        raise MergeError("This is not a supported Video Merger desktop profile.")
    inputs = document.get("inputs")
    state = document.get("state")
    file_settings = document.get("file_settings")
    if (
        not isinstance(inputs, list)
        or not all(isinstance(item, str) for item in inputs)
        or not isinstance(state, dict)
        or not isinstance(file_settings, dict)
        or any(
            not isinstance(path, str)
            or not isinstance(settings, dict)
            for path, settings in file_settings.items()
        )
    ):
        raise MergeError("Desktop profile has invalid inputs or settings.")
    unknown_state = set(state) - set(DEFAULT_STATE)
    if unknown_state:
        raise MergeError(
            f"Desktop profile contains unknown settings: {', '.join(sorted(unknown_state))}."
        )
    boolean_fields = set(BOOLEAN_STATE_KEYS)
    if any(type(state.get(key, DEFAULT_STATE[key])) is not bool for key in boolean_fields):
        raise MergeError("Desktop profile has invalid boolean settings.")
    if any(
        not isinstance(value, str)
        for key, value in state.items()
        if key not in boolean_fields
    ):
        raise MergeError("Desktop profile settings must be text or booleans.")
    for path, settings in file_settings.items():
        unknown_settings = set(settings) - set(DEFAULT_FILE_SETTINGS)
        if unknown_settings:
            raise MergeError(
                f"Desktop profile has unknown per-video settings for '{path}'."
            )
        if not all(isinstance(value, str) for value in settings.values()):
            raise MergeError("Desktop profile per-video settings must be text.")
    restored_state = {**DEFAULT_STATE, **state}
    if "resolution_preset" not in state and restored_state["resolution"]:
        restored_state["resolution_preset"] = "Custom"
    cut_mode, cuts = _read_cuts(document)
    return DesktopSession(
        [Path(item) for item in inputs],
        restored_state,
        {path: {**DEFAULT_FILE_SETTINGS, **settings} for path, settings in file_settings.items()},
        cut_mode,
        cuts,
        _read_schedule(document, len(inputs)),
    )
