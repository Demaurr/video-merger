from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Mapping, Sequence


MAX_SEGMENTS = 10_000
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


class MergeError(Exception):
    """Raised when videos cannot be merged."""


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
