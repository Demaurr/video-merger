from __future__ import annotations

import math
import os
import shutil
import subprocess
import tempfile
import threading
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Mapping, Sequence

from video_merger.media import MediaError, VideoInfo, probe_audio, probe_video

MAX_SEGMENTS = 10_000
ProgressCallback = Callable[[float, float, str], None]
TrimRange = tuple[float, float]


class AudioMode(str, Enum):
    MIX = "mix"
    REPLACE = "replace"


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

    def __post_init__(self) -> None:
        _validate_interval(self.default_interval, "The default interval")
        _validate_speed(self.default_speed, "The default speed")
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


def build_schedule(
    videos: Sequence[VideoInfo],
    intervals: float | Sequence[float],
    trims: Sequence[TrimRange | Sequence[TrimRange] | None] | None = None,
    speeds: float | Sequence[float] = 1.0,
) -> list[Segment]:
    if len(videos) < 2:
        raise MergeError("Provide at least two input videos.")
    if isinstance(intervals, (int, float)):
        per_video_intervals = [intervals] * len(videos)
    else:
        per_video_intervals = list(intervals)
        if len(per_video_intervals) != len(videos):
            raise MergeError("Provide one interval for each input video.")
    for interval in per_video_intervals:
        _validate_interval(interval, "Each interval")

    if isinstance(speeds, (int, float)):
        per_video_speeds = [speeds] * len(videos)
    else:
        per_video_speeds = list(speeds)
        if len(per_video_speeds) != len(videos):
            raise MergeError("Provide one speed for each input video.")
    for speed in per_video_speeds:
        _validate_speed(speed, "Each speed")

    if trims is None:
        per_video_trims: list[list[TrimRange]] = [
            [(0.0, video.duration)] for video in videos
        ]
    else:
        if len(trims) != len(videos):
            raise MergeError("Provide one trim range for each input video.")
        per_video_trims = []
        for video, trim in zip(videos, trims):
            if trim is None:
                per_video_trims.append([(0.0, video.duration)])
                continue
            ranges = _normalize_trim_ranges(trim, "Each trim selection")
            for start, end in ranges:
                if end > video.duration:
                    raise MergeError(
                        f"Trim end time {end} exceeds the duration of '{video.path}' "
                        f"({video.duration} seconds)."
                    )
            per_video_trims.append(ranges)

    try:
        per_video_segment_counts = [
            [
                math.ceil((end - start) / interval)
                for start, end in ranges
            ]
            for ranges, interval in zip(per_video_trims, per_video_intervals)
        ]
    except OverflowError as exc:
        raise MergeError(
            f"The interval creates too many sections (maximum {MAX_SEGMENTS}); "
            "increase the interval."
        ) from exc
    segment_count = sum(sum(counts) for counts in per_video_segment_counts)
    if segment_count > MAX_SEGMENTS:
        raise MergeError(
            f"The interval creates too many sections (maximum {MAX_SEGMENTS}); "
            "increase the interval."
        )

    per_video_segments: list[list[tuple[float, float]]] = []
    for ranges, interval, counts in zip(
        per_video_trims,
        per_video_intervals,
        per_video_segment_counts,
    ):
        sections: list[tuple[float, float]] = []
        for (start, end), count in zip(ranges, counts):
            for index in range(count):
                section_start = start + index * interval
                sections.append(
                    (section_start, min(interval, end - section_start))
                )
        per_video_segments.append(sections)

    segments: list[Segment] = []
    round_count = max(len(sections) for sections in per_video_segments)
    for round_index in range(round_count):
        for source_index, (sections, speed) in enumerate(
            zip(per_video_segments, per_video_speeds)
        ):
            if round_index < len(sections):
                start, duration = sections[round_index]
                segments.append(
                    Segment(source_index, start, duration, speed=speed)
                )
    try:
        segment_output_durations = [
            segment.output_duration for segment in segments
        ]
    except OverflowError as exc:
        raise MergeError(
            "The selected speeds produce an invalid output duration."
        ) from exc
    if any(
        not math.isfinite(duration) or duration <= 0
        for duration in segment_output_durations
    ):
        raise MergeError("The selected speeds produce an invalid output duration.")
    if not math.isfinite(sum(segment_output_durations)):
        raise MergeError("The selected speeds produce an invalid output duration.")
    return segments


def _timestamp(value: float) -> str:
    return f"{value:.9f}"


def _atempo_filters(speed: float) -> str:
    factors: list[float] = []
    remaining = speed
    while remaining < 0.5:
        factors.append(0.5)
        remaining *= 2
    while remaining > 2:
        factors.append(2)
        remaining /= 2
    if remaining != 1:
        factors.append(remaining)
    return ",".join(f"atempo={factor:.12g}" for factor in factors)


def _filter_graph(
    videos: Sequence[VideoInfo],
    segments: Sequence[Segment],
    width: int,
    height: int,
    *,
    audio_track_index: int | None = None,
    audio_mode: AudioMode = AudioMode.MIX,
    total_duration: float | None = None,
    include_audio: bool = True,
    audio_volume: float = 1.0,
    fade_in: float = 0.0,
    fade_out: float = 0.0,
    background_audio_volume: float = 1.0,
    audio_start: float = 0.0,
    audio_fade_in: float = 0.0,
    audio_fade_out: float = 0.0,
    audio_delay: float = 0.0,
) -> str:
    filters: list[str] = []
    concat_inputs: list[str] = []
    for segment_index, segment in enumerate(segments):
        source = videos[segment.source_index]
        start = _timestamp(segment.start)
        duration = _timestamp(segment.duration)
        video_label = f"v{segment_index}"
        audio_label = f"a{segment_index}"
        filters.append(
            f"[{segment.source_index}:v:0]"
            f"trim=start={start}:duration={duration},"
            f"setpts=(PTS-STARTPTS)/{segment.speed:.12g},"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,"
            "setsar=1,fps=30,format=yuv420p"
            f"[{video_label}]"
        )
        if not include_audio:
            pass
        elif source.has_audio:
            audio_filters = [
                f"atrim=start={start}:duration={duration}",
                "asetpts=PTS-STARTPTS",
                "aresample=48000",
                "aformat=sample_fmts=fltp:channel_layouts=stereo",
            ]
            atempo_filters = _atempo_filters(segment.speed)
            if atempo_filters:
                audio_filters.append(atempo_filters)
            audio_filters.extend(
                [
                    "apad",
                    f"atrim=duration={_timestamp(segment.output_duration)}",
                    "asetpts=PTS-STARTPTS",
                ]
            )
            filters.append(
                f"[{segment.source_index}:a:0]{','.join(audio_filters)}"
                f"[{audio_label}]"
            )
        else:
            filters.append(
                "anullsrc=r=48000:cl=stereo,"
                f"atrim=duration={_timestamp(segment.output_duration)},"
                "asetpts=PTS-STARTPTS"
                f"[{audio_label}]"
            )
        concat_inputs.append(f"[{video_label}]")
        if include_audio:
            concat_inputs.append(f"[{audio_label}]")

    if include_audio:
        filters.append(
            f"{''.join(concat_inputs)}concat=n={len(segments)}:v=1:a=1"
            "[joinedv][basea]"
        )
    else:
        filters.append(
            f"{''.join(concat_inputs)}concat=n={len(segments)}:v=1:a=0[joinedv]"
        )

    video_label = "joinedv"
    if total_duration is None:
        total_duration = sum(segment.duration for segment in segments)
    if fade_in > 0:
        filters.append(
            f"[{video_label}]fade=t=in:st=0:d="
            f"{_timestamp(min(fade_in, total_duration))}[vfadein]"
        )
        video_label = "vfadein"
    if fade_out > 0:
        filters.append(
            f"[{video_label}]fade=t=out:st="
            f"{_timestamp(max(0, total_duration - fade_out))}:d="
            f"{_timestamp(min(fade_out, total_duration))}[vfadeout]"
        )
        video_label = "vfadeout"
    if video_label == "joinedv":
        filters.append("[joinedv]null[outv]")
    else:
        filters.append(f"[{video_label}]null[outv]")

    audio_label = "basea"
    if include_audio and audio_track_index is not None:
        available_duration = max(0, total_duration - audio_delay)
        if available_duration == 0:
            filters.append(
                "anullsrc=r=48000:cl=stereo,"
                f"atrim=duration={_timestamp(total_duration)},"
                "asetpts=PTS-STARTPTS[track]"
            )
        else:
            track_filters = [
                "aresample=48000",
                "aformat=sample_fmts=fltp:channel_layouts=stereo",
                f"atrim=start={_timestamp(audio_start)}",
                "asetpts=PTS-STARTPTS",
            ]
            if background_audio_volume != 1:
                track_filters.append(
                    f"volume={background_audio_volume}:precision=float"
                )
            if audio_fade_in > 0:
                track_filters.append(
                    f"afade=t=in:st=0:d="
                    f"{_timestamp(min(audio_fade_in, available_duration))}"
                )
            if audio_fade_out > 0:
                track_filters.append(
                    f"afade=t=out:st="
                    f"{_timestamp(max(0, available_duration - audio_fade_out))}:d="
                    f"{_timestamp(min(audio_fade_out, available_duration))}"
                )
            track_filters.append(
                f"atrim=duration={_timestamp(available_duration)}"
            )
            if audio_delay > 0:
                delay_milliseconds = audio_delay * 1000
                if not math.isfinite(delay_milliseconds):
                    raise MergeError("Audio delay is too large.")
                track_filters.append(
                    f"adelay=delays={_timestamp(delay_milliseconds)}:all=1"
                )
            filters.append(
                f"[{audio_track_index}:a:0]{','.join(track_filters)}[track]"
            )
        if audio_mode is AudioMode.MIX:
            filters.append(
                "[basea][track]amix=inputs=2:duration=first:"
                "dropout_transition=0[mixeda]"
            )
        else:
            filters.append("[basea]anullsink")
            filters.append("[track]anull[mixeda]")
        audio_label = "mixeda"
    if include_audio:
        if audio_volume != 1:
            filters.append(
                f"[{audio_label}]volume={audio_volume}:precision=float[avolume]"
            )
            audio_label = "avolume"
        if fade_in > 0:
            filters.append(
                f"[{audio_label}]afade=t=in:st=0:d="
                f"{_timestamp(min(fade_in, total_duration))}[afadein]"
            )
            audio_label = "afadein"
        if fade_out > 0:
            filters.append(
                f"[{audio_label}]afade=t=out:st="
                f"{_timestamp(max(0, total_duration - fade_out))}:d="
                f"{_timestamp(min(fade_out, total_duration))}[afadeout]"
            )
            audio_label = "afadeout"
        filters.append(f"[{audio_label}]anull[outa]")
    return ";\n".join(filters)


class VideoMerger:
    """Coordinates video validation, scheduling, and FFmpeg encoding."""

    def __init__(self, options: MergeOptions) -> None:
        self.options = options

    def merge(
        self,
        inputs: Sequence[Path],
        output: Path,
        *,
        progress_callback: ProgressCallback | None = None,
    ) -> None:
        if len(inputs) < 2:
            raise MergeError("Provide at least two input videos.")

        resolved_inputs = [Path(path).expanduser().resolve() for path in inputs]
        output = Path(output).expanduser().resolve()
        if self.options.preview:
            output = _preview_output_path(output)
        if any(_same_path(path, output) for path in resolved_inputs):
            raise MergeError("The output path must be different from every input path.")
        for path in resolved_inputs:
            if not path.is_file():
                raise MergeError(f"Input file does not exist or is not a file: '{path}'.")
        audio_track = self.options.audio_track or self.options.audio_from_video
        if self.options.no_audio and audio_track is not None:
            raise MergeError("Audio sources cannot be used together with no-audio mode.")
        if audio_track is not None and not audio_track.is_file():
            raise MergeError(f"Audio track does not exist or is not a file: '{audio_track}'.")
        if (
            self.options.audio_from_video is not None
            and self.options.audio_from_video not in resolved_inputs
        ):
            raise MergeError(
                f"Audio source video must also be listed as an input: "
                f"'{self.options.audio_from_video}'."
            )
        if not output.suffix:
            raise MergeError("The output path must include a file extension.")
        if not output.parent.is_dir():
            raise MergeError(f"Output directory does not exist: '{output.parent}'.")
        if output.exists() and not self.options.overwrite:
            raise MergeError(
                f"Output already exists: '{output}'. Use --overwrite to replace it."
            )
        if shutil.which(self.options.ffmpeg) is None:
            raise MergeError(f"FFmpeg executable not found: '{self.options.ffmpeg}'.")
        if shutil.which(self.options.ffprobe) is None:
            raise MergeError(f"ffprobe executable not found: '{self.options.ffprobe}'.")
        if audio_track is not None:
            try:
                probe_audio(audio_track, self.options.ffprobe)
            except MediaError as exc:
                raise MergeError(str(exc)) from exc

        input_paths = set(resolved_inputs)
        unmatched_paths = set(self.options.file_intervals) - input_paths
        if unmatched_paths:
            unmatched = ", ".join(str(path) for path in sorted(unmatched_paths))
            raise MergeError(f"Interval specified for input not provided: {unmatched}.")
        unmatched_trims = set(self.options.file_trims) - input_paths
        if unmatched_trims:
            unmatched = ", ".join(str(path) for path in sorted(unmatched_trims))
            raise MergeError(f"Trim specified for input not provided: {unmatched}.")
        unmatched_speeds = set(self.options.file_speeds) - input_paths
        if unmatched_speeds:
            unmatched = ", ".join(str(path) for path in sorted(unmatched_speeds))
            raise MergeError(f"Speed specified for input not provided: {unmatched}.")
        per_video_intervals = [
            self.options.file_intervals.get(path, self.options.default_interval)
            for path in resolved_inputs
        ]
        per_video_trims = [
            self.options.file_trims.get(path) for path in resolved_inputs
        ]
        per_video_speeds = [
            self.options.file_speeds.get(path, self.options.default_speed)
            for path in resolved_inputs
        ]

        try:
            videos = [
                probe_video(path, self.options.ffprobe) for path in resolved_inputs
            ]
        except MediaError as exc:
            raise MergeError(str(exc)) from exc
        segments = build_schedule(
            videos,
            per_video_intervals,
            per_video_trims,
            per_video_speeds,
        )
        total_duration = sum(segment.output_duration for segment in segments)
        width = max(2, videos[0].width - videos[0].width % 2)
        height = max(2, videos[0].height - videos[0].height % 2)
        if self.options.preview:
            scale = min(1.0, 480 / max(width, height))
            width = max(2, int(width * scale) - int(width * scale) % 2)
            height = max(2, int(height * scale) - int(height * scale) % 2)
        audio_track_index = (
            len(resolved_inputs)
            if audio_track is not None and not self.options.no_audio
            else None
        )
        include_audio = not self.options.no_audio
        filter_graph = _filter_graph(
            videos,
            segments,
            width,
            height,
            audio_track_index=audio_track_index,
            audio_mode=self.options.audio_mode,
            total_duration=total_duration,
            include_audio=include_audio,
            audio_volume=self.options.audio_volume,
            fade_in=self.options.fade_in,
            fade_out=self.options.fade_out,
            background_audio_volume=self.options.background_audio_volume,
            audio_start=self.options.audio_start,
            audio_fade_in=self.options.audio_fade_in,
            audio_fade_out=self.options.audio_fade_out,
            audio_delay=self.options.audio_delay,
        )

        temporary_output: Path | None = None
        filter_path: Path | None = None
        try:
            output_fd, temporary_name = tempfile.mkstemp(
                prefix=f".{output.stem}.",
                suffix=f".partial{output.suffix}",
                dir=output.parent,
            )
            os.close(output_fd)
            temporary_output = Path(temporary_name)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                suffix=".txt",
                prefix="video-merger-",
                dir=output.parent,
                delete=False,
            ) as filter_file:
                filter_file.write(filter_graph)
                filter_path = Path(filter_file.name)

            command = [
                self.options.ffmpeg,
                "-hide_banner",
                "-loglevel",
                "warning",
                "-y",
            ]
            for path in resolved_inputs:
                command.extend(["-i", str(path)])
            if audio_track is not None and include_audio:
                command.extend(["-stream_loop", "-1", "-i", str(audio_track)])
            command.extend(["-filter_complex_script", str(filter_path), "-map", "[outv]"])
            if include_audio:
                command.extend(["-map", "[outa]"])
            command.extend(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast" if self.options.preview else "veryfast",
                    "-crf",
                    "32" if self.options.preview else "20",
                ]
            )
            if include_audio:
                command.extend(
                    ["-c:a", "aac", "-b:a", "96k" if self.options.preview else "192k"]
                )
            if output.suffix.lower() in {
                ".mp4",
                ".m4v",
                ".mov",
                ".3gp",
                ".3g2",
                ".mj2",
            }:
                command.extend(["-movflags", "+faststart"])
            command.append(str(temporary_output))
            _run_ffmpeg(
                command,
                total_duration,
                progress_callback,
            )
            if not temporary_output.is_file() or temporary_output.stat().st_size == 0:
                raise MergeError("FFmpeg completed without creating a valid output file.")

            if self.options.overwrite:
                os.replace(temporary_output, output)
            else:
                os.link(temporary_output, output)
                temporary_output.unlink()
        except OSError as exc:
            raise MergeError(f"Could not create output '{output}': {exc}") from exc
        finally:
            if filter_path is not None:
                filter_path.unlink(missing_ok=True)
            if temporary_output is not None:
                temporary_output.unlink(missing_ok=True)


def _same_path(first: Path, second: Path) -> bool:
    return os.path.normcase(str(first.resolve())) == os.path.normcase(
        str(second.resolve())
    )


def _preview_output_path(output: Path) -> Path:
    return output.with_name(f"{output.stem}_preview{output.suffix}")


def _run_ffmpeg(
    command: list[str],
    total_duration: float,
    progress_callback: ProgressCallback | None,
) -> None:
    try:
        process = subprocess.Popen(
            [*command, "-progress", "pipe:1", "-nostats"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError as exc:
        raise MergeError(f"Could not start FFmpeg: {exc}") from exc

    if process.stdout is None or process.stderr is None:
        process.kill()
        raise MergeError("Could not read FFmpeg progress.")

    error_lines: deque[str] = deque(maxlen=50)

    def collect_errors() -> None:
        for line in process.stderr:
            line = line.strip()
            if line:
                error_lines.append(line)

    stderr_thread = threading.Thread(target=collect_errors, daemon=True)
    stderr_thread.start()

    try:
        if progress_callback is not None:
            progress_callback(0.0, total_duration, "")
        progress_values: dict[str, str] = {}
        for line in process.stdout:
            key, separator, value = line.strip().partition("=")
            if not separator:
                continue
            progress_values[key] = value
            if key != "progress":
                continue

            if value == "end":
                current_time = total_duration
            else:
                try:
                    current_time = int(
                        progress_values.get(
                            "out_time_us", progress_values.get("out_time_ms", "0")
                        )
                    ) / 1_000_000
                except ValueError:
                    current_time = 0.0
            speed = progress_values.get("speed", "").strip()
            if progress_callback is not None:
                progress_callback(
                    min(max(current_time, 0.0), total_duration),
                    total_duration,
                    speed,
                )
            progress_values.clear()

        return_code = process.wait()
    except BaseException:
        if process.poll() is None:
            process.kill()
        process.wait()
        raise
    finally:
        stderr_thread.join()

    if return_code:
        detail = "\n".join(error_lines) or "FFmpeg returned an error."
        raise MergeError(f"FFmpeg could not create the output: {detail}")


def merge_videos(
    inputs: Sequence[Path],
    output: Path,
    interval: float,
    *,
    overwrite: bool = False,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
    progress_callback: ProgressCallback | None = None,
    file_intervals: Mapping[Path, float] | None = None,
    audio_track: Path | None = None,
    audio_from_video: Path | None = None,
    audio_mode: AudioMode = AudioMode.MIX,
    audio_volume: float = 1.0,
    no_audio: bool = False,
    fade_in: float = 0.0,
    fade_out: float = 0.0,
    file_trims: Mapping[
        Path,
        TrimRange | Sequence[TrimRange],
    ]
    | None = None,
    background_audio_volume: float = 1.0,
    audio_start: float = 0.0,
    audio_fade_in: float = 0.0,
    audio_fade_out: float = 0.0,
    audio_delay: float = 0.0,
    preview: bool = False,
    speed: float = 1.0,
    file_speeds: Mapping[Path, float] | None = None,
) -> None:
    options = MergeOptions(
        default_interval=interval,
        file_intervals=file_intervals or {},
        file_trims=file_trims or {},
        default_speed=speed,
        file_speeds=file_speeds or {},
        audio_track=audio_track,
        audio_from_video=audio_from_video,
        audio_mode=audio_mode,
        audio_volume=audio_volume,
        no_audio=no_audio,
        fade_in=fade_in,
        fade_out=fade_out,
        overwrite=overwrite,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        background_audio_volume=background_audio_volume,
        audio_start=audio_start,
        audio_fade_in=audio_fade_in,
        audio_fade_out=audio_fade_out,
        audio_delay=audio_delay,
        preview=preview,
    )
    VideoMerger(options).merge(
        inputs,
        output,
        progress_callback=progress_callback,
    )
