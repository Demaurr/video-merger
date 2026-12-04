from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Mapping, Sequence


MAX_SEGMENTS = 10_000
# Sections shorter than this are float rounding residue, not real footage: at
# 30 fps they hold no frame, and FFmpeg's nanosecond timestamps would round
# them to a zero duration, which it treats as "no limit".
MIN_SECTION_SECONDS = 1e-6
ProgressCallback = Callable[[float, float, str], None]
TrimRange = tuple[float, float]


class AudioMode(str, Enum):
    MIX = "mix"
    REPLACE = "replace"


class InterleaveStrategy(str, Enum):
    ROUND_ROBIN = "round-robin"
    RANDOM = "random"
    WEIGHTED = "weighted"
    SEQUENTIAL = "sequential"


class FitMode(str, Enum):
    PAD = "pad"
    CROP = "crop"
    STRETCH = "stretch"


ENCODING_PRESETS = (
    "ultrafast",
    "superfast",
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow",
    "slower",
    "veryslow",
    "placebo",
)


@dataclass(frozen=True, slots=True)
class ColorAdjustment:
    brightness: float = 0.0
    contrast: float = 1.0
    saturation: float = 1.0
    gamma: float = 1.0
    hue: float = 0.0


class VideoCodec(str, Enum):
    H264 = "h264"
    H265 = "h265"
    AV1 = "av1"
    VP9 = "vp9"


class HwAccel(str, Enum):
    """Hardware encoder family. ``AUTO`` picks the first one that really works."""

    NONE = "none"
    AUTO = "auto"
    NVENC = "nvenc"
    QSV = "qsv"
    AMF = "amf"
    VIDEOTOOLBOX = "videotoolbox"


class TransitionKind(str, Enum):
    CROSSFADE = "crossfade"
    DIP_TO_BLACK = "dip-to-black"
    DIP_TO_WHITE = "dip-to-white"
    WIPE_LEFT = "wipe-left"
    WIPE_RIGHT = "wipe-right"
    SLIDE_LEFT = "slide-left"
    SLIDE_RIGHT = "slide-right"


TEXT_POSITIONS = (
    "top-left",
    "top",
    "top-right",
    "center",
    "bottom-left",
    "bottom",
    "bottom-right",
)
WATERMARK_POSITIONS = (
    "top-left",
    "top-right",
    "bottom-left",
    "bottom-right",
    "center",
)
# A chain of cross-fades holds every section's frames in memory at once, so
# it is capped; raise the interval to use transitions on longer timelines.
MAX_TRANSITION_SEGMENTS = 300
_COLOR_PATTERN = (
    r"(?:[A-Za-z]+|#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?"
    r"|0x[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?)(?:@(?:\d+\.?\d*|\.\d+))?"
)


class MergeError(Exception):
    """Raised when videos cannot be merged."""


class MergeCancelled(MergeError):
    """Raised when a merge is stopped through its ``cancel_event``."""


@dataclass(frozen=True, slots=True)
class Segment:
    source_index: int
    start: float
    duration: float
    speed: float = 1.0

    def __post_init__(self) -> None:
        _validate_speed(self.speed, "Segment speed")

    @property
    def output_duration(self) -> float:
        return self.duration / self.speed


@dataclass(frozen=True, slots=True)
class Transition:
    """A blend played over the overlap between two consecutive sections."""

    kind: TransitionKind = TransitionKind.CROSSFADE
    duration: float = 0.5

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "kind", TransitionKind(self.kind))
        except (TypeError, ValueError) as exc:
            choices = ", ".join(kind.value for kind in TransitionKind)
            raise MergeError(f"Transition must be one of: {choices}.") from exc
        if (
            not isinstance(self.duration, (int, float))
            or isinstance(self.duration, bool)
            or not math.isfinite(self.duration)
            or not 0 < self.duration <= 10
        ):
            raise MergeError("Transition duration must be above 0 and at most 10 seconds.")


@dataclass(frozen=True, slots=True)
class TextStyle:
    font_size: int = 36
    color: str = "white"
    position: str = "bottom"
    font_file: Path | None = None
    box: bool = True
    box_color: str = "black@0.5"
    margin: int = 20

    def __post_init__(self) -> None:
        if (
            not isinstance(self.font_size, int)
            or isinstance(self.font_size, bool)
            or not 8 <= self.font_size <= 400
        ):
            raise MergeError("Font size must be a whole number from 8 to 400.")
        for label, value in (("Text color", self.color), ("Text box color", self.box_color)):
            if not isinstance(value, str) or re.fullmatch(_COLOR_PATTERN, value) is None:
                raise MergeError(
                    f"{label} must be a color name or hex value, optionally with @opacity."
                )
        if self.position not in TEXT_POSITIONS:
            raise MergeError(f"Text position must be one of: {', '.join(TEXT_POSITIONS)}.")
        if (
            not isinstance(self.margin, int)
            or isinstance(self.margin, bool)
            or not 0 <= self.margin <= 1000
        ):
            raise MergeError("Text margin must be a whole number of pixels.")
        if self.font_file is not None:
            object.__setattr__(self, "font_file", Path(self.font_file).expanduser())


def _validate_text(text: object, label: str) -> str:
    if (
        not isinstance(text, str)
        or not text.strip()
        or any(ord(char) < 32 for char in text)
    ):
        raise MergeError(f"{label} must be non-empty single-line text.")
    return text


@dataclass(frozen=True, slots=True)
class TitleCard:
    """Text shown over the first seconds of the output."""

    text: str
    duration: float = 3.0
    style: TextStyle = field(
        default_factory=lambda: TextStyle(font_size=64, position="center")
    )

    def __post_init__(self) -> None:
        _validate_text(self.text, "Title text")
        _validate_fade(self.duration, "Title duration")
        if self.duration == 0:
            raise MergeError("Title duration must be greater than zero.")
        if not isinstance(self.style, TextStyle):
            raise MergeError("Title style must be a TextStyle.")


@dataclass(frozen=True, slots=True)
class Watermark:
    """A logo laid over the whole output."""

    path: Path
    position: str = "bottom-right"
    width: float = 0.15  # fraction of the output width
    opacity: float = 1.0
    margin: int = 16

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", Path(self.path).expanduser().resolve())
        if self.position not in WATERMARK_POSITIONS:
            raise MergeError(
                f"Watermark position must be one of: {', '.join(WATERMARK_POSITIONS)}."
            )
        for label, value in (
            ("Watermark width", self.width),
            ("Watermark opacity", self.opacity),
        ):
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(value)
                or not 0 < value <= 1
            ):
                raise MergeError(f"{label} must be above 0 and at most 1.")
        if (
            not isinstance(self.margin, int)
            or isinstance(self.margin, bool)
            or not 0 <= self.margin <= 1000
        ):
            raise MergeError("Watermark margin must be a whole number of pixels.")


@dataclass(frozen=True, slots=True)
class Ducking:
    """Lowers the soundtrack while the clips' own audio is loud."""

    threshold: float = 0.03  # linear level of the clip audio that triggers ducking
    ratio: float = 8.0
    attack_ms: float = 20.0
    release_ms: float = 400.0

    def __post_init__(self) -> None:
        for label, value, low, high in (
            ("Ducking threshold", self.threshold, 0.001, 1.0),
            ("Ducking ratio", self.ratio, 1.0, 20.0),
            ("Ducking attack", self.attack_ms, 0.01, 2000.0),
            ("Ducking release", self.release_ms, 0.01, 9000.0),
        ):
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(value)
                or not low <= value <= high
            ):
                raise MergeError(f"{label} must be between {low:g} and {high:g}.")


@dataclass(frozen=True, slots=True)
class MergeOptions:
    default_interval: float = 2.0
    file_intervals: Mapping[Path, float] = field(default_factory=dict)
    audio_track: Path | None = None
    audio_from_video: Path | None = None
    audio_mode: AudioMode = AudioMode.REPLACE
    audio_volume: float = 1.0
    fade_in: float = 0.0
    fade_out: float = 0.0
    no_audio: bool = False
    overwrite: bool = False
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    file_trims: Mapping[
        Path,
        TrimRange | Sequence[TrimRange],
    ] = field(default_factory=dict)
    background_audio_volume: float = 1.0
    audio_start: float = 0.0
    audio_fade_in: float = 0.0
    audio_fade_out: float = 0.0
    audio_delay: float = 0.0
    preview: bool = False
    default_speed: float = 1.0
    file_speeds: Mapping[Path, float] = field(default_factory=dict)
    strategy: InterleaveStrategy = InterleaveStrategy.ROUND_ROBIN
    file_weights: Mapping[Path, float] = field(default_factory=dict)
    resolution: tuple[int, int] | None = None
    fit_mode: FitMode = FitMode.PAD
    split_screen: bool = False
    split_grid: tuple[int, int] | None = None
    split_gap: int = 0
    split_positions: Mapping[Path, tuple[int, int]] = field(default_factory=dict)
    input_order: tuple[int, ...] | None = None
    encoder_preset: str | None = None
    bitrate: str | None = None
    metadata_title: str | None = None
    pip_mode: bool = False
    pip_position: tuple[int, int] | None = None
    pip_size: tuple[int, int] | None = None
    pip_margin: int | None = None
    pip_opacity: float = 1.0
    pip_border_color: str | None = None
    pip_border_width: int | None = None
    color_adjustment: ColorAdjustment = field(default_factory=ColorAdjustment)
    file_color_adjustments: Mapping[Path, Mapping[str, float]] = field(
        default_factory=dict
    )
    codec: VideoCodec = VideoCodec.H264
    hw_accel: HwAccel = HwAccel.NONE
    crf: int | None = None
    target_size_mb: float | None = None
    two_pass: bool | None = None
    threads: int | None = None
    transition: Transition | None = None
    audio_crossfade: float = 0.0
    title: TitleCard | None = None
    captions: bool = False
    file_captions: Mapping[Path, str] = field(default_factory=dict)
    caption_style: TextStyle = field(default_factory=TextStyle)
    watermark: Watermark | None = None
    loudness_target: float | None = None
    ducking: Ducking | None = None

    def __post_init__(self) -> None:
        _validate_interval(self.default_interval, "The default interval")
        _validate_speed(self.default_speed, "The default speed")
        if self.resolution is not None:
            object.__setattr__(self, "resolution", _validate_resolution(self.resolution))
        try:
            fit_mode = FitMode(self.fit_mode)
        except (TypeError, ValueError) as exc:
            valid_modes = ", ".join(mode.value for mode in FitMode)
            raise MergeError(f"Fit mode must be one of: {valid_modes}.") from exc
        object.__setattr__(self, "fit_mode", fit_mode)
        if self.encoder_preset is not None and self.encoder_preset not in ENCODING_PRESETS:
            choices = ", ".join(ENCODING_PRESETS)
            raise MergeError(f"Encoding preset must be one of: {choices}.")
        if self.bitrate is not None and (
            not isinstance(self.bitrate, str)
            or re.fullmatch(
                r"(?:[1-9]\d*(?:\.\d+)?|0?\.\d+)[kKmMgG]?",
                self.bitrate,
            )
            is None
        ):
            raise MergeError(
                "Bitrate must be a positive number optionally followed by "
                "k, M, or G (for example 5M)."
            )
        if self.metadata_title is not None and (
            not isinstance(self.metadata_title, str) or "\0" in self.metadata_title
        ):
            raise MergeError("Metadata title must be text without null characters.")
        if self.pip_mode and self.split_screen:
            raise MergeError(
                "Picture-in-picture mode cannot be combined with split-screen."
            )
        if self.pip_mode and self.input_order is not None:
            raise MergeError(
                "Input order cannot be used with picture-in-picture mode; "
                "the first input is the background and the second is the overlay."
            )
        if not self.pip_mode and (
            self.pip_position is not None
            or self.pip_size is not None
            or self.pip_margin is not None
            or self.pip_opacity != 1.0
            or self.pip_border_color is not None
            or self.pip_border_width is not None
        ):
            raise MergeError(
                "Picture-in-picture options require picture-in-picture mode."
            )
        if self.pip_position is not None and (
            not isinstance(self.pip_position, (tuple, list))
            or len(self.pip_position) != 2
            or any(
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < 0
                or value % 2
                for value in self.pip_position
            )
        ):
            raise MergeError(
                "Picture-in-picture position must use nonnegative even pixel coordinates."
            )
        if self.pip_position is not None:
            object.__setattr__(self, "pip_position", tuple(self.pip_position))
        if self.pip_size is not None and (
            not isinstance(self.pip_size, (tuple, list))
            or len(self.pip_size) != 2
            or any(
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < 2
                or value % 2
                for value in self.pip_size
            )
        ):
            raise MergeError(
                "Picture-in-picture size must use positive even pixel dimensions."
            )
        if self.pip_size is not None:
            object.__setattr__(self, "pip_size", tuple(self.pip_size))
        if self.pip_margin is not None and (
            not isinstance(self.pip_margin, int)
            or isinstance(self.pip_margin, bool)
            or self.pip_margin < 0
            or self.pip_margin % 2
        ):
            raise MergeError(
                "Picture-in-picture margin must be a nonnegative even pixel value."
            )
        if (
            not isinstance(self.pip_opacity, (int, float))
            or isinstance(self.pip_opacity, bool)
            or not math.isfinite(self.pip_opacity)
            or not 0 <= self.pip_opacity <= 1
        ):
            raise MergeError("Picture-in-picture opacity must be between 0 and 1.")
        if self.pip_border_color is not None and re.fullmatch(
            r"(?:[A-Za-z]+|#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?)",
            self.pip_border_color,
        ) is None:
            raise MergeError(
                "Picture-in-picture border color must be a color name or hex value."
            )
        if self.pip_border_width is not None and (
            not isinstance(self.pip_border_width, int)
            or isinstance(self.pip_border_width, bool)
            or self.pip_border_width < 1
            or self.pip_border_width % 2
        ):
            raise MergeError(
                "Picture-in-picture border width must be a positive even pixel value."
            )
        if not isinstance(self.color_adjustment, ColorAdjustment):
            raise MergeError("Global color adjustment must be a ColorAdjustment.")
        _validate_color_adjustment(self.color_adjustment)
        normalized_colors: dict[Path, Mapping[str, float]] = {}
        for path, values in self.file_color_adjustments.items():
            resolved_path = Path(path).expanduser().resolve()
            if resolved_path in normalized_colors:
                raise MergeError(
                    f"Per-video color adjustments were specified more than once for '{path}'."
                )
            normalized_values: dict[str, float] = {}
            for name, value in values.items():
                if name not in {"brightness", "contrast", "saturation", "gamma", "hue"}:
                    raise MergeError(f"Unknown color adjustment '{name}'.")
                _validate_color_value(name, value)
                normalized_values[name] = float(value)
            normalized_colors[resolved_path] = MappingProxyType(normalized_values)
        object.__setattr__(
            self,
            "file_color_adjustments",
            MappingProxyType(normalized_colors),
        )
        if self.split_grid is not None:
            if (
                not isinstance(self.split_grid, (tuple, list))
                or len(self.split_grid) != 2
                or any(
                    not isinstance(value, int)
                    or isinstance(value, bool)
                    or value <= 0
                    for value in self.split_grid
                )
            ):
                raise MergeError(
                    "Split grid must contain positive integer columns and rows."
                )
            object.__setattr__(self, "split_grid", tuple(self.split_grid))
        if (
            not isinstance(self.split_gap, int)
            or isinstance(self.split_gap, bool)
            or self.split_gap < 0
            or self.split_gap % 2
        ):
            raise MergeError("Split-screen gap must be a nonnegative even pixel value.")
        if self.split_gap and not self.split_screen:
            raise MergeError("Split-screen gap requires split-screen mode.")
        normalized_positions: dict[Path, tuple[int, int]] = {}
        for path, position in self.split_positions.items():
            resolved_path = Path(path).expanduser().resolve()
            if (
                not isinstance(position, (tuple, list))
                or len(position) != 2
                or any(
                    not isinstance(value, int)
                    or isinstance(value, bool)
                    or value < 1
                    for value in position
                )
            ):
                raise MergeError(
                    f"Split-screen position for '{path}' must use positive "
                    "one-based row and column values."
                )
            if resolved_path in normalized_positions:
                raise MergeError(
                    f"A split-screen position was specified more than once "
                    f"for '{path}'."
                )
            normalized_positions[resolved_path] = tuple(position)
        if normalized_positions and not self.split_screen:
            raise MergeError("Split-screen positions require split-screen mode.")
        object.__setattr__(
            self,
            "split_positions",
            MappingProxyType(normalized_positions),
        )
        if self.input_order is not None:
            if (
                not isinstance(self.input_order, (tuple, list))
                or not self.input_order
                or any(
                    not isinstance(value, int)
                    or isinstance(value, bool)
                    or value < 1
                    for value in self.input_order
                )
            ):
                raise MergeError(
                    "Input order must contain positive one-based input numbers."
                )
            if len(set(self.input_order)) != len(self.input_order):
                raise MergeError("Input order cannot contain duplicates.")
            object.__setattr__(self, "input_order", tuple(self.input_order))
        try:
            strategy = InterleaveStrategy(self.strategy)
        except (TypeError, ValueError) as exc:
            valid_strategies = ", ".join(item.value for item in InterleaveStrategy)
            raise MergeError(
                f"Strategy must be one of: {valid_strategies}."
            ) from exc
        object.__setattr__(self, "strategy", strategy)
        normalized: dict[Path, float] = {}
        for path, interval in self.file_intervals.items():
            resolved_path = Path(path).expanduser().resolve()
            _validate_interval(interval, f"The interval for '{path}'")
            if resolved_path in normalized:
                raise MergeError(
                    f"An interval was specified more than once for '{path}'."
                )
            normalized[resolved_path] = interval
        object.__setattr__(self, "file_intervals", MappingProxyType(normalized))
        normalized_speeds: dict[Path, float] = {}
        for path, speed in self.file_speeds.items():
            resolved_path = Path(path).expanduser().resolve()
            _validate_speed(speed, f"The speed for '{path}'")
            if resolved_path in normalized_speeds:
                raise MergeError(
                    f"A speed was specified more than once for '{path}'."
                )
            normalized_speeds[resolved_path] = speed
        object.__setattr__(self, "file_speeds", MappingProxyType(normalized_speeds))
        normalized_weights: dict[Path, float] = {}
        for path, weight in self.file_weights.items():
            resolved_path = Path(path).expanduser().resolve()
            _validate_weight(weight, f"The weight for '{path}'")
            if resolved_path in normalized_weights:
                raise MergeError(f"A weight was specified more than once for '{path}'.")
            normalized_weights[resolved_path] = weight
        if normalized_weights and strategy is not InterleaveStrategy.WEIGHTED:
            raise MergeError("Per-video weights require the weighted strategy.")
        object.__setattr__(self, "file_weights", MappingProxyType(normalized_weights))
        normalized_trims: dict[Path, tuple[TrimRange, ...]] = {}
        for path, selection in self.file_trims.items():
            resolved_path = Path(path).expanduser().resolve()
            ranges = _normalize_trim_ranges(selection, f"The trim for '{path}'")
            if resolved_path in normalized_trims:
                raise MergeError(f"A trim was specified more than once for '{path}'.")
            normalized_trims[resolved_path] = tuple(ranges)
        object.__setattr__(self, "file_trims", MappingProxyType(normalized_trims))
        if self.audio_track is not None and self.audio_from_video is not None:
            raise MergeError(
                "Choose either an external audio track or an input video audio source."
            )
        if self.audio_track is not None:
            object.__setattr__(
                self,
                "audio_track",
                Path(self.audio_track).expanduser().resolve(),
            )
        if self.audio_from_video is not None:
            object.__setattr__(
                self,
                "audio_from_video",
                Path(self.audio_from_video).expanduser().resolve(),
            )
        try:
            audio_mode = AudioMode(self.audio_mode)
        except (TypeError, ValueError) as exc:
            raise MergeError(
                f"Audio mode must be '{AudioMode.MIX.value}' or "
                f"'{AudioMode.REPLACE.value}'."
            ) from exc
        object.__setattr__(self, "audio_mode", audio_mode)
        if not isinstance(self.audio_volume, (int, float)) or isinstance(
            self.audio_volume, bool
        ):
            raise MergeError("Audio volume must be a multiplier between 0 and 2.")
        try:
            valid_volume = (
                math.isfinite(self.audio_volume) and 0 <= self.audio_volume <= 2
            )
        except OverflowError:
            valid_volume = False
        if not valid_volume:
            raise MergeError("Audio volume must be a multiplier between 0 and 2.")
        _validate_audio_volume(self.background_audio_volume)
        _validate_fade(self.fade_in, "Fade-in duration")
        _validate_fade(self.fade_out, "Fade-out duration")
        _validate_fade(self.audio_start, "Audio start offset")
        _validate_fade(self.audio_fade_in, "Audio fade-in duration")
        _validate_fade(self.audio_fade_out, "Audio fade-out duration")
        _validate_fade(self.audio_delay, "Audio delay")
        if self.no_audio and (
            self.audio_track is not None or self.audio_from_video is not None
        ):
            raise MergeError("Audio sources cannot be used together with no-audio mode.")
        if (
            self.audio_track is None
            and self.audio_from_video is None
            and (
                self.background_audio_volume != 1
                or self.audio_start != 0
                or self.audio_fade_in != 0
                or self.audio_fade_out != 0
                or self.audio_delay != 0
            )
        ):
            raise MergeError("Background audio options require an audio source.")
        self._validate_advanced()

    def _validate_advanced(self) -> None:
        def enum_of(enum_type, value, label):
            try:
                return enum_type(value)
            except (TypeError, ValueError) as exc:
                choices = ", ".join(item.value for item in enum_type)
                raise MergeError(f"{label} must be one of: {choices}.") from exc

        object.__setattr__(self, "codec", enum_of(VideoCodec, self.codec, "Codec"))
        object.__setattr__(
            self, "hw_accel", enum_of(HwAccel, self.hw_accel, "Hardware acceleration")
        )
        if self.crf is not None and (
            not isinstance(self.crf, int)
            or isinstance(self.crf, bool)
            or not 0 <= self.crf <= 63
        ):
            raise MergeError("CRF must be a whole number from 0 to 63.")
        if self.target_size_mb is not None:
            if (
                not isinstance(self.target_size_mb, (int, float))
                or isinstance(self.target_size_mb, bool)
                or not math.isfinite(self.target_size_mb)
                or self.target_size_mb <= 0
            ):
                raise MergeError("Target file size must be a number of megabytes above zero.")
            if self.bitrate is not None:
                raise MergeError("Target file size cannot be combined with a bitrate.")
        if self.crf is not None and (
            self.bitrate is not None or self.target_size_mb is not None
        ):
            raise MergeError("CRF cannot be combined with a bitrate or target file size.")
        if self.two_pass is not None and not isinstance(self.two_pass, bool):
            raise MergeError("Two-pass must be true or false.")
        if self.two_pass and self.bitrate is None and self.target_size_mb is None:
            raise MergeError("Two-pass encoding needs a bitrate or a target file size.")
        if self.threads is not None and (
            not isinstance(self.threads, int)
            or isinstance(self.threads, bool)
            or not 1 <= self.threads <= 256
        ):
            raise MergeError("Thread count must be a whole number from 1 to 256.")
        if self.transition is not None:
            if not isinstance(self.transition, Transition):
                raise MergeError("Transition must be a Transition.")
            if self.split_screen or self.pip_mode:
                raise MergeError(
                    "Transitions apply to interleaved sections, not split-screen "
                    "or picture-in-picture."
                )
        _validate_fade(self.audio_crossfade, "Audio crossfade")
        if self.audio_crossfade > 5:
            raise MergeError("Audio crossfade must be at most 5 seconds.")
        if self.audio_crossfade and (self.split_screen or self.pip_mode):
            raise MergeError(
                "Audio crossfade applies to interleaved sections, not split-screen "
                "or picture-in-picture."
            )
        if self.audio_crossfade and self.transition is not None:
            raise MergeError(
                "Audio crossfade is built into transitions; use one or the other."
            )
        if self.title is not None and not isinstance(self.title, TitleCard):
            raise MergeError("Title must be a TitleCard.")
        if not isinstance(self.captions, bool):
            raise MergeError("Captions must be true or false.")
        if not isinstance(self.caption_style, TextStyle):
            raise MergeError("Caption style must be a TextStyle.")
        captions: dict[Path, str] = {}
        for path, text in self.file_captions.items():
            resolved = Path(path).expanduser().resolve()
            _validate_text(text, f"The caption for '{path}'")
            if resolved in captions:
                raise MergeError(f"A caption was specified more than once for '{path}'.")
            captions[resolved] = text
        object.__setattr__(self, "file_captions", MappingProxyType(captions))
        if self.watermark is not None and not isinstance(self.watermark, Watermark):
            raise MergeError("Watermark must be a Watermark.")
        if self.loudness_target is not None and (
            not isinstance(self.loudness_target, (int, float))
            or isinstance(self.loudness_target, bool)
            or not math.isfinite(self.loudness_target)
            or not -70 <= self.loudness_target <= -5
        ):
            raise MergeError("Loudness target must be between -70 and -5 LUFS.")
        if self.ducking is not None:
            if not isinstance(self.ducking, Ducking):
                raise MergeError("Ducking must be a Ducking.")
            if self.audio_track is None and self.audio_from_video is None:
                raise MergeError("Ducking requires a soundtrack (an audio source).")
            if self.audio_mode is not AudioMode.MIX:
                raise MergeError("Ducking requires audio mode 'mix'.")

    def scaled_layout(self, scale: float) -> MergeOptions:
        """These options with every pixel measurement multiplied by ``scale``.

        A preview is rendered on a smaller canvas, so the picture-in-picture
        box and the split-screen gap, which are given in full-size output
        pixels, have to shrink with it.
        """
        if scale == 1:
            return self

        def even(value: int | None, minimum: int) -> int | None:
            if value is None:
                return None
            return max(minimum, int(value * scale) // 2 * 2)

        return replace(
            self,
            pip_position=(
                None
                if self.pip_position is None
                else (even(self.pip_position[0], 0), even(self.pip_position[1], 0))
            ),
            pip_size=(
                None
                if self.pip_size is None
                else (even(self.pip_size[0], 2), even(self.pip_size[1], 2))
            ),
            pip_margin=even(self.pip_margin, 0),
            pip_border_width=even(self.pip_border_width, 2),
            split_gap=even(self.split_gap, 0),
        )

    def resolved_split_grid(
        self,
        input_count: int,
        width: int,
        height: int,
        gap: int | None = None,
    ) -> tuple[int, int]:
        if input_count < 1:
            raise MergeError("Split-screen layout requires at least one input.")
        effective_gap = self.split_gap if gap is None else gap
        if self.split_grid is not None:
            columns, rows = self.split_grid
            if columns * rows < input_count:
                raise MergeError(
                    f"Split grid {columns}x{rows} cannot fit {input_count} videos."
                )
        else:
            layouts = [
                (
                    columns,
                    math.ceil(input_count / columns),
                )
                for columns in range(1, input_count + 1)
            ]
            columns, rows = min(
                layouts,
                key=lambda layout: (
                    abs(
                        math.log(
                            width
                            * layout[1]
                            / (height * layout[0])
                        )
                    )
                    + (layout[0] * layout[1] - input_count) * 0.4,
                    layout[0] * layout[1] - input_count,
                    layout[0],
                ),
            )
            if self.split_positions:
                columns = max(
                    columns,
                    max(position[1] for position in self.split_positions.values()),
                )
                rows = max(
                    rows,
                    max(position[0] for position in self.split_positions.values()),
                )
                if columns * rows < input_count:
                    rows = math.ceil(input_count / columns)
        if (
            width - effective_gap * (columns - 1) < columns * 2
            or height - effective_gap * (rows - 1) < rows * 2
        ):
            raise MergeError(
                f"Grid {columns}x{rows} with a {effective_gap}-pixel gap is too "
                f"dense for output resolution {width}x{height}."
            )
        for path, (row, column) in self.split_positions.items():
            if row > rows or column > columns:
                raise MergeError(
                    f"Split-screen position for '{path}' ({row},{column}) is "
                    f"outside the {columns}x{rows} grid."
                )
        return columns, rows

    def resolved_input_order(self, input_count: int) -> tuple[int, ...]:
        order = self.input_order or tuple(range(1, input_count + 1))
        if len(order) != input_count or set(order) != set(
            range(1, input_count + 1)
        ):
            raise MergeError(
                "Input order must list every input number exactly once "
                f"from 1 to {input_count}."
            )
        return tuple(input_number - 1 for input_number in order)

    def resolved_color_adjustments(
        self,
        inputs: Sequence[Path],
    ) -> tuple[ColorAdjustment, ...]:
        input_paths = [Path(path).expanduser().resolve() for path in inputs]
        unknown = set(self.file_color_adjustments) - set(input_paths)
        if unknown:
            names = ", ".join(str(path) for path in sorted(unknown))
            raise MergeError(
                f"Color adjustment specified for input not provided: {names}."
            )
        return tuple(
            ColorAdjustment(
                **{
                    name: values.get(name, getattr(self.color_adjustment, name))
                    for name in (
                        "brightness",
                        "contrast",
                        "saturation",
                        "gamma",
                        "hue",
                    )
                }
            )
            for path in input_paths
            for values in (self.file_color_adjustments.get(path, {}),)
        )

    def resolved_pip_geometry(
        self,
        overlay_dimensions: tuple[int, int],
        output_dimensions: tuple[int, int],
    ) -> tuple[tuple[int, int], tuple[int, int], int]:
        source_width, source_height = overlay_dimensions
        output_width, output_height = output_dimensions
        max_width, max_height = self.pip_size or (
            max(2, (output_width // 4) // 2 * 2),
            max(2, (output_height // 4) // 2 * 2),
        )
        scale = min(max_width / source_width, max_height / source_height)
        target_width = source_width * scale
        target_height = source_height * scale

        def nearby_even_values(target: float, maximum: int) -> set[int]:
            lower = max(2, int(target) // 2 * 2)
            return {
                candidate
                for candidate in (lower - 2, lower, lower + 2, lower + 4)
                if 2 <= candidate <= maximum
            }

        pip_width, pip_height = min(
            (
                (candidate_width, candidate_height)
                for candidate_width in nearby_even_values(
                    target_width, max_width
                )
                for candidate_height in nearby_even_values(
                    target_height, max_height
                )
            ),
            key=lambda dimensions: (
                abs(
                    (dimensions[0] / dimensions[1])
                    / (source_width / source_height)
                    - 1
                ),
                -(dimensions[0] * dimensions[1]),
            ),
        )
        margin = self.pip_margin
        if margin is None:
            margin = max(2, ((min(pip_width, pip_height) + 39) // 40) * 2)
        position = self.pip_position or (
            max(0, output_width - pip_width - margin),
            max(0, output_height - pip_height - margin),
        )
        x, y = position
        if x + pip_width > output_width or y + pip_height > output_height:
            raise MergeError(
                "Picture-in-picture overlay must fit within the output dimensions."
            )
        border_width = self.pip_border_width
        if border_width is None:
            border_width = max(2, (min(pip_width, pip_height) // 50) // 2 * 2)
        return (pip_width, pip_height), position, border_width

    def resolved_split_positions(
        self,
        inputs: Sequence[Path],
        grid: tuple[int, int],
    ) -> tuple[tuple[int, int], ...]:
        columns, rows = grid
        input_paths = [Path(path).expanduser().resolve() for path in inputs]
        unknown = set(self.split_positions) - set(input_paths)
        if unknown:
            names = ", ".join(str(path) for path in sorted(unknown))
            raise MergeError(
                f"Split-screen position specified for input not provided: {names}."
            )
        order = tuple(
            input_index + 1
            for input_index in self.resolved_input_order(len(input_paths))
        )
        if any(input_paths.count(path) > 1 for path in self.split_positions):
            repeated = next(
                path for path in self.split_positions if input_paths.count(path) > 1
            )
            raise MergeError(
                f"Cannot position '{repeated}' because it appears more than once "
                "in the input list."
            )

        positions: list[tuple[int, int] | None] = [None] * len(input_paths)
        occupied: dict[tuple[int, int], Path] = {}
        for index, path in enumerate(input_paths):
            position = self.split_positions.get(path)
            if position is None:
                continue
            row, column = position
            if row > rows or column > columns:
                raise MergeError(
                    f"Split-screen position for '{path}' ({row},{column}) is "
                    f"outside the {columns}x{rows} grid."
                )
            cell = (row - 1, column - 1)
            if cell in occupied:
                raise MergeError(
                    f"Split-screen position ({row},{column}) is assigned to both "
                    f"'{occupied[cell]}' and '{path}'."
                )
            occupied[cell] = path
            positions[index] = cell

        available = (
            (row, column)
            for row in range(rows)
            for column in range(columns)
            if (row, column) not in occupied
        )
        for input_number in order:
            index = input_number - 1
            if positions[index] is None:
                try:
                    positions[index] = next(available)
                except StopIteration as exc:
                    raise MergeError(
                        f"Split grid {columns}x{rows} cannot fit "
                        f"{len(input_paths)} videos."
                    ) from exc
        return tuple(position for position in positions if position is not None)


def _validate_interval(interval: float, description: str) -> None:
    if not isinstance(interval, (int, float)) or isinstance(interval, bool):
        raise MergeError(f"{description} must be a finite number greater than zero.")
    try:
        valid = math.isfinite(interval) and interval > 0
    except OverflowError:
        valid = False
    if not valid:
        raise MergeError(f"{description} must be a finite number greater than zero.")


def _validate_speed(speed: float, description: str) -> None:
    if not isinstance(speed, (int, float)) or isinstance(speed, bool):
        raise MergeError(f"{description} must be a finite number greater than zero.")
    try:
        valid = math.isfinite(speed) and speed > 0
    except OverflowError:
        valid = False
    if not valid:
        raise MergeError(f"{description} must be a finite number greater than zero.")


def _validate_weight(weight: float, description: str) -> None:
    if not isinstance(weight, (int, float)) or isinstance(weight, bool):
        raise MergeError(f"{description} must be a finite number greater than zero.")
    try:
        valid = math.isfinite(weight) and weight > 0
    except OverflowError:
        valid = False
    if not valid:
        raise MergeError(f"{description} must be a finite number greater than zero.")


def _validate_resolution(resolution: object) -> tuple[int, int]:
    if (
        not isinstance(resolution, (tuple, list))
        or len(resolution) != 2
        or any(
            not isinstance(dimension, int)
            or isinstance(dimension, bool)
            or dimension < 2
            or dimension % 2
            for dimension in resolution
        )
    ):
        raise MergeError(
            "Resolution must contain positive even width and height values "
            "(at least 2 pixels)."
        )
    return resolution[0], resolution[1]


def _validate_color_adjustment(adjustment: ColorAdjustment) -> None:
    for name in ("brightness", "contrast", "saturation", "gamma", "hue"):
        _validate_color_value(name, getattr(adjustment, name))


def _validate_color_value(name: str, value: float) -> None:
    bounds = {
        "brightness": (-1.0, 1.0),
        "contrast": (0.0, 3.0),
        "saturation": (0.0, 3.0),
        "gamma": (0.1, 10.0),
        "hue": (-180.0, 180.0),
    }
    low, high = bounds[name]
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
        or not low <= value <= high
    ):
        raise MergeError(
            f"{name.capitalize()} must be between {low:g} and {high:g}."
        )


def _validate_fade(duration: float, description: str) -> None:
    if not isinstance(duration, (int, float)) or isinstance(duration, bool):
        raise MergeError(
            f"{description} must be a finite number greater than or equal to zero."
        )
    try:
        valid = math.isfinite(duration) and duration >= 0
    except OverflowError:
        valid = False
    if not valid:
        raise MergeError(
            f"{description} must be a finite number greater than or equal to zero."
        )


def _validate_audio_volume(volume: float) -> None:
    if not isinstance(volume, (int, float)) or isinstance(volume, bool):
        raise MergeError(
            "Background audio volume must be a multiplier between 0 and 2."
        )
    try:
        valid = math.isfinite(volume) and 0 <= volume <= 2
    except OverflowError:
        valid = False
    if not valid:
        raise MergeError(
            "Background audio volume must be a multiplier between 0 and 2."
        )


def _validate_trim(start: float, end: float, description: str) -> None:
    if any(
        not isinstance(value, (int, float)) or isinstance(value, bool)
        for value in (start, end)
    ):
        raise MergeError(
            f"{description} must use finite, nonnegative start and end times."
        )
    try:
        valid = (
            math.isfinite(start)
            and math.isfinite(end)
            and start >= 0
            and end > start
        )
    except OverflowError:
        valid = False
    if not valid:
        raise MergeError(
            f"{description} must use finite times with start >= 0 and end > start."
        )


def _normalize_trim_ranges(
    selection: TrimRange | Sequence[TrimRange],
    description: str,
) -> list[TrimRange]:
    if not isinstance(selection, (tuple, list)):
        raise MergeError(
            f"{description} must contain one or more start and end time ranges."
        )
    if len(selection) == 2 and all(
        isinstance(value, (int, float)) and not isinstance(value, bool)
        for value in selection
    ):
        ranges = [selection]
    else:
        ranges = list(selection)
    if not ranges:
        raise MergeError(f"{description} must contain at least one time range.")

    normalized: list[TrimRange] = []
    for trim in ranges:
        if not isinstance(trim, (tuple, list)) or len(trim) != 2:
            raise MergeError(
                f"{description} must contain start and end times for each range."
            )
        start, end = trim
        _validate_trim(start, end, description)
        normalized.append((start, end))
    return normalized
