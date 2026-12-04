"""Convert between GUI settings and the CLI's ``config/NAME.json`` profiles.

Qt-free so it can be tested without a display.
"""

from __future__ import annotations

import contextlib
import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from video_merger.cli import (
    _PROFILE_DIRECTORY,
    _load_profile,
    _save_profile,
    build_parser,
)
from video_merger.encoding import DEFAULT_CRF
from video_merger.gui.options import (
    COLOR_FIELDS,
    DEFAULT_FILE_SETTINGS,
    DEFAULT_STATE,
    DUCK_LEVELS,
    SIZE_GOALS,
    SMOOTH_CUT_SECONDS,
)
from video_merger.gui.job import CutClip
from video_merger.models import MergeError
from video_merger.schedule_plan import plan_from_clips


@dataclass
class Session:
    inputs: list[Path]
    state: dict[str, Any]
    file_settings: dict[str, dict[str, str]]
    cuts: list[CutClip] = field(default_factory=list)


def list_cli_profiles() -> list[str]:
    if not _PROFILE_DIRECTORY.is_dir():
        return []
    return sorted(p.stem for p in _PROFILE_DIRECTORY.glob("*.json"))


def build_cli_argv(
    inputs: Sequence[Path],
    state: Mapping[str, Any],
    file_settings: Mapping[str, Mapping[str, Any]],
    cuts: Sequence[CutClip] | None = None,
    cut_mode: bool = False,
) -> list[str]:
    """The command-line arguments equivalent to the GUI settings."""
    s = {**DEFAULT_STATE, **state}
    argv: list[str] = []

    def text(key: str) -> str:
        return str(s.get(key, "")).strip()

    def opt(flag: str, value: Any) -> None:
        if value not in ("", None):
            argv.extend([flag, str(value)])

    def num(flag: str, key: str, default: float) -> None:
        value = text(key)
        if value and float(value) != default:
            argv.extend([flag, value])

    mode = "cuts" if cut_mode else text("mode")
    paths = [Path(p) for p in inputs]
    # An imported plan fixes the schedule; the CLI rejects schedule options
    # (interval, speed, strategy, order, trims, weights) given next to one.
    planned = mode == "interleave" and bool(text("import_plan"))
    scheduled = mode == "interleave" and not planned
    if mode == "pip":
        main, overlay = text("pip_main"), text("pip_overlay")
        if main and overlay:
            paths = [Path(main), Path(overlay)]
        argv.append("--pip")
    elif mode == "split":
        argv.append("--split")
    if mode == "cuts":
        for clip in cuts or ():
            argv.extend([
                "--clip",
                f"{clip.path}={_fmt(clip.start)}:{_fmt(clip.end)}@{_fmt(clip.speed)}",
            ])
        paths = []

    if scheduled:
        num("-i", "interval", 2.0)
        if text("strategy") != "round-robin":
            opt("--strategy", text("strategy"))
    if scheduled or mode == "split":
        opt("--order", text("input_order"))
    if mode == "split":
        opt("--grid", text("split_grid"))
        num("--gap", "split_gap", 0.0)
    if mode == "pip":
        opt("--pip-position", text("pip_position"))
        opt("--pip-size", text("pip_size"))
        opt("--pip-margin", text("pip_margin"))
        num("--pip-opacity", "pip_opacity", 1.0)
        opt("--pip-border", text("pip_border"))
        opt("--pip-border-width", text("pip_border_width"))

    if mode != "cuts" and not planned:
        num("--speed", "speed", 1.0)
    for name in COLOR_FIELDS:
        num(f"--{name}", name, {"contrast": 1.0, "saturation": 1.0, "gamma": 1.0}.get(name, 0.0))

    # Only videos that take part in the merge may carry per-video options: the
    # CLI rejects one for a file that is not an input.
    used = {
        str(Path(p))
        for p in ([clip.path for clip in cuts or ()] if mode == "cuts" else paths)
    }
    for path, values in file_settings.items():
        if str(Path(path)) not in used:
            continue
        if mode != "cuts" and not planned:
            opt("--file-speed", f"{path}={values['speed']}" if values.get("speed") else "")
        if scheduled:
            opt("--file-interval", f"{path}={values['interval']}" if values.get("interval") else "")
            if text("strategy") == "weighted":
                opt("--weight", f"{path}={values['weight']}" if values.get("weight") else "")
            for part in filter(None, (v.strip() for v in str(values.get("trim", "")).split(";"))):
                opt("--trim", f"{path}={part}")
        if mode == "split" and values.get("position"):
            opt("--position", f"{path}={values['position']}")
        if str(values.get("caption", "")).strip():
            opt("--caption", f"{path}={str(values['caption']).strip()}")
        colors = [
            f"{name}:{values[f'color_{name}']}"
            for name in COLOR_FIELDS
            if values.get(f"color_{name}")
        ]
        if colors:
            opt("--file-color", f"{path}={','.join(colors)}")

    if text("no_audio") in ("True", "true") or s.get("no_audio") is True:
        argv.append("--no-audio")
    opt("--audio-from", text("audio_track"))
    opt("--audio-from-video", text("audio_from_video"))
    if text("audio_track") or text("audio_from_video"):
        opt("--audio-mode", text("audio_mode"))
    num("--volume", "audio_volume", 1.0)
    if text("audio_track") or text("audio_from_video"):
        num("--audio-volume", "background_audio_volume", 1.0)
        num("--audio-start", "audio_start", 0.0)
        num("--audio-fade-in", "audio_fade_in", 0.0)
        num("--audio-fade-out", "audio_fade_out", 0.0)
        num("--audio-delay", "audio_delay", 0.0)
    num("--fade-in", "fade_in", 0.0)
    num("--fade-out", "fade_out", 0.0)

    opt("-o", text("output"))
    if s.get("overwrite") is True:
        argv.append("--overwrite")
    if s.get("preview") is True:
        argv.append("--preview")
    opt("--resolution", text("resolution"))
    if text("fit") != "pad":
        opt("--fit", text("fit"))
    opt("--preset", text("encoder_preset"))
    opt("--bitrate", text("bitrate"))
    _encoding_flags(text, opt, argv)
    _look_flags(text, opt, argv, s, mode, any(
        str(v.get("caption", "")).strip() for v in file_settings.values()))
    _sound_flags(text, opt, argv, s)
    opt("--metadata-title", text("metadata_title"))
    opt("--log-file", text("log_file"))
    if text("ffmpeg") != "ffmpeg":
        opt("--ffmpeg", text("ffmpeg"))
    if text("ffprobe") != "ffprobe":
        opt("--ffprobe", text("ffprobe"))
    if mode == "interleave":
        opt("--import-plan", text("import_plan"))
    if mode in ("interleave", "cuts"):
        opt("--export-plan", text("export_plan"))
    return [*argv, *(str(p) for p in paths)]


def _encoding_flags(text, opt, argv: list[str]) -> None:
    codec = text("codec") or "h264"
    if codec != "h264":
        opt("--codec", codec)
    if text("hw_accel") not in ("", "none"):
        opt("--hw", text("hw_accel"))
    goal, rate_controlled = text("size_goal") or "balanced", bool(text("bitrate"))
    if not rate_controlled:
        if goal == "target" and text("target_size"):
            opt("--target-size", f"{text('target_size')}MB")
            rate_controlled = True
        elif text("crf"):
            opt("--crf", text("crf"))
        elif goal in SIZE_GOALS and SIZE_GOALS[goal]:
            opt("--crf", max(0, min(63, DEFAULT_CRF[_codec(codec)] + SIZE_GOALS[goal])))
    else:
        rate_controlled = True
    if rate_controlled and text("two_pass") in ("on", "off"):
        argv.append("--two-pass" if text("two_pass") == "on" else "--no-two-pass")
    opt("--threads", text("threads"))


def _codec(name: str):
    from video_merger.models import VideoCodec

    return VideoCodec(name)


def _look_flags(text, opt, argv: list[str], s, mode: str, has_file_captions: bool) -> None:
    if text("transition") and mode in ("interleave", "cuts"):
        opt("--transition", text("transition"))
        if text("transition_duration") not in ("", "0.5") and float(text("transition_duration")) != 0.5:
            opt("--transition-duration", text("transition_duration"))
    if text("title"):
        opt("--title", text("title"))
        if text("title_duration") and float(text("title_duration")) != 3.0:
            opt("--title-duration", text("title_duration"))
        if text("title_position") not in ("", "center"):
            opt("--title-position", text("title_position"))
        if text("title_size") and int(float(text("title_size"))) != 64:
            opt("--title-size", int(float(text("title_size"))))
    if s.get("captions") is True:
        argv.append("--captions")
    if s.get("captions") is True or has_file_captions:
        if text("caption_position") not in ("", "bottom"):
            opt("--caption-position", text("caption_position"))
        if text("caption_size") and int(float(text("caption_size"))) != 36:
            opt("--caption-size", int(float(text("caption_size"))))
    if text("title") or s.get("captions") is True or has_file_captions:
        if text("text_color") not in ("", "white"):
            opt("--text-color", text("text_color"))
        if s.get("text_box") is False:
            argv.append("--no-text-box")
        opt("--font", text("font"))
    if text("watermark"):
        opt("--watermark", text("watermark"))
        if text("watermark_position") not in ("", "bottom-right"):
            opt("--watermark-position", text("watermark_position"))
        for flag, key, default in (("--watermark-size", "watermark_size", 15.0),
                                   ("--watermark-opacity", "watermark_opacity", 100.0)):
            if text(key) and float(text(key)) != default:
                opt(flag, _fmt(float(text(key)) / 100))
        if text("watermark_margin") and int(float(text("watermark_margin"))) != 16:
            opt("--watermark-margin", int(float(text("watermark_margin"))))


def _sound_flags(text, opt, argv: list[str], s) -> None:
    if s.get("no_audio") is True:
        return
    if s.get("normalize") is True:
        opt("--normalize", text("loudness_target") or "-16")
    if s.get("smooth_cuts") is True and not text("transition"):
        opt("--audio-crossfade", _fmt(SMOOTH_CUT_SECONDS))
    if s.get("duck") is True and (text("audio_track") or text("audio_from_video")):
        argv.append("--duck")
        opt("--duck-ratio", _fmt(DUCK_LEVELS.get(text("duck_level") or "normal", 8.0)))


def save_cli_profile(
    name: str,
    inputs: Sequence[Path],
    state: Mapping[str, Any],
    file_settings: Mapping[str, Mapping[str, Any]],
    cuts: Sequence[CutClip] | None = None,
    cut_mode: bool = False,
) -> Path:
    """Write ``config/NAME.json`` so ``video-merger --profile NAME`` reproduces the GUI."""
    argv = build_cli_argv(inputs, state, file_settings, cuts, cut_mode)
    parser = build_parser()
    errors = io.StringIO()
    try:
        with contextlib.redirect_stderr(errors):
            args = parser.parse_args(argv)
    except SystemExit as exc:
        detail = errors.getvalue().strip().splitlines()
        raise MergeError(detail[-1] if detail else "These settings can't be saved as a profile.") from exc
    try:
        return _save_profile(args, name)
    except (OSError, ValueError) as exc:
        raise MergeError(f"Could not save profile '{name}': {exc}") from exc


def _fmt(value: float) -> str:
    """Shortest text that reads back as the same number ('2', '0.5', '1234.5678')."""
    return f"{value:.12g}"


def load_cli_profile(name: str) -> Session:
    """Read ``config/NAME.json`` and convert it into GUI settings."""
    parser = build_parser()
    try:
        defaults = _load_profile(parser, name)
    except OSError as exc:
        raise MergeError(f"Could not read profile '{name}': {exc}") from exc
    parser.set_defaults(**defaults)
    errors = io.StringIO()
    try:
        with contextlib.redirect_stderr(errors):
            a = parser.parse_args([])
    except SystemExit as exc:
        raise MergeError("This profile can't be loaded.") from exc

    cuts: list[CutClip] = []
    inputs = [Path(p).expanduser().resolve() for p in (a.inputs or [])]
    if a.clip:
        plan = plan_from_clips(a.clip)
        cuts = [CutClip(plan.inputs[s.source_index], s.start, s.start + s.duration, s.speed)
                for s in plan.segments]
        inputs = list(plan.inputs)

    state = dict(DEFAULT_STATE)

    def put(key: str, value: Any) -> None:
        if value is not None:
            state[key] = str(value)

    mode = "pip" if a.pip_mode else "split" if (a.split_screen or a.split_grid or a.split_positions) else "interleave"
    state["mode"] = mode
    put("interval", _fmt(a.interval))
    put("speed", _fmt(a.speed))
    put("strategy", a.strategy)
    if a.input_order:
        state["input_order"] = ",".join(str(i) for i in a.input_order)
    if a.split_grid:
        state["split_grid"] = f"{a.split_grid[0]}x{a.split_grid[1]}"
    put("split_gap", a.split_gap)
    if a.pip_position:
        state["pip_position"] = f"{a.pip_position[0]},{a.pip_position[1]}"
    if a.pip_size:
        state["pip_size"] = f"{a.pip_size[0]}x{a.pip_size[1]}"
    put("pip_margin", a.pip_margin)
    put("pip_opacity", _fmt(a.pip_opacity))
    put("pip_border", a.pip_border)
    put("pip_border_width", a.pip_border_width)
    if mode == "pip" and len(inputs) >= 2:
        state["pip_main"], state["pip_overlay"] = str(inputs[0]), str(inputs[1])
    for name in COLOR_FIELDS:
        state[name] = _fmt(getattr(a, name))
    put("audio_track", a.audio_track)
    if a.audio_from_video is not None:
        # The GUI matches this against the resolved input paths.
        state["audio_from_video"] = str(Path(a.audio_from_video).expanduser().resolve())
    put("audio_mode", a.audio_mode)
    put("audio_volume", _fmt(a.volume))
    for key, value in (("background_audio_volume", a.audio_volume), ("audio_start", a.audio_start),
                       ("audio_fade_in", a.audio_fade_in), ("audio_fade_out", a.audio_fade_out),
                       ("audio_delay", a.audio_delay)):
        if value is not None:
            state[key] = _fmt(value)
    put("fade_in", _fmt(a.fade_in))
    put("fade_out", _fmt(a.fade_out))
    state["no_audio"] = bool(a.no_audio)
    state["overwrite"] = bool(a.overwrite)
    state["preview"] = bool(a.preview)
    put("output", a.output)
    if a.resolution:
        state["resolution"] = f"{a.resolution[0]}x{a.resolution[1]}"
        state["resolution_preset"] = "Custom"
    put("fit", a.fit)
    put("encoder_preset", a.encoder_preset)
    put("bitrate", a.bitrate)
    put("codec", a.codec)
    put("hw_accel", a.hw_accel)
    if a.target_size_mb is not None:
        state["size_goal"] = "target"
        put("target_size", _fmt(a.target_size_mb))
    elif a.crf is not None:
        matched = next((name for name, offset in SIZE_GOALS.items()
                        if a.crf == DEFAULT_CRF[_codec(a.codec)] + offset), None)
        if matched is not None:
            state["size_goal"] = matched
        else:
            state["size_goal"] = "balanced"
            put("crf", a.crf)
    if a.two_pass is not None:
        state["two_pass"] = "on" if a.two_pass else "off"
    put("threads", a.threads)
    put("transition", a.transition)
    put("transition_duration", _fmt(a.transition_duration))
    if a.title is not None:
        put("title", a.title)
    put("title_duration", _fmt(a.title_duration))
    put("title_position", a.title_position)
    put("title_size", a.title_size)
    state["captions"] = bool(a.captions)
    put("caption_position", a.caption_position)
    put("caption_size", a.caption_size)
    put("text_color", a.text_color)
    state["text_box"] = bool(a.text_box)
    put("font", a.font)
    if a.watermark is not None:
        put("watermark", a.watermark)
    put("watermark_position", a.watermark_position)
    put("watermark_size", _fmt(a.watermark_size * 100))
    put("watermark_opacity", _fmt(a.watermark_opacity * 100))
    put("watermark_margin", a.watermark_margin)
    if a.loudness_target is not None:
        state["normalize"] = True
        put("loudness_target", _fmt(a.loudness_target))
    state["smooth_cuts"] = bool(a.audio_crossfade)
    if a.duck:
        state["duck"] = True
        state["duck_level"] = min(DUCK_LEVELS, key=lambda name: abs(DUCK_LEVELS[name] - a.duck_ratio))
    put("metadata_title", a.metadata_title)
    put("log_file", a.log_file)
    put("ffmpeg", a.ffmpeg)
    put("ffprobe", a.ffprobe)
    put("import_plan", a.import_plan)
    put("export_plan", a.export_plan)

    settings: dict[str, dict[str, str]] = {}

    def entry(path: Path) -> dict[str, str]:
        return settings.setdefault(str(Path(path).expanduser().resolve()), dict(DEFAULT_FILE_SETTINGS))

    for path, value in a.file_interval:
        entry(path)["interval"] = _fmt(value)
    for path, value in a.file_speed:
        entry(path)["speed"] = _fmt(value)
    for path, value in a.weight:
        entry(path)["weight"] = _fmt(value)
    for path, (start, end) in a.trim:
        item = entry(path)
        item["trim"] = (item["trim"] + ";" if item["trim"] else "") + f"{_fmt(start)}:{_fmt(end)}"
    for path, row, column in a.split_positions:
        entry(path)["position"] = f"{row},{column}"
    for path, text in a.file_caption:
        entry(path)["caption"] = text
    for path, values in a.file_color:
        for name, number in values.items():
            entry(path)[f"color_{name}"] = _fmt(number)
    for path in inputs:
        entry(path)
    return Session(inputs, state, settings, cuts)
