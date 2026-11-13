from __future__ import annotations

import math
import random
from typing import Sequence

from video_merger.media import VideoInfo
from video_merger.models import (
    MAX_SEGMENTS,
    MIN_SECTION_SECONDS,
    InterleaveStrategy,
    MergeError,
    Segment,
    TrimRange,
    _normalize_trim_ranges,
    _validate_interval,
    _validate_speed,
    _validate_weight,
)


def build_schedule(
    videos: Sequence[VideoInfo],
    intervals: float | Sequence[float],
    trims: Sequence[TrimRange | Sequence[TrimRange] | None] | None = None,
    speeds: float | Sequence[float] = 1.0,
    strategy: InterleaveStrategy | str = InterleaveStrategy.ROUND_ROBIN,
    weights: Sequence[float] | None = None,
    source_order: Sequence[int] | None = None,
) -> list[Segment]:
    if len(videos) < 2:
        raise MergeError("Provide at least two input videos.")
    if source_order is None:
        per_video_order = list(range(len(videos)))
    else:
        per_video_order = list(source_order)
        if (
            len(per_video_order) != len(videos)
            or any(
                not isinstance(index, int)
                or isinstance(index, bool)
                for index in per_video_order
            )
            or set(per_video_order) != set(range(len(videos)))
        ):
            raise MergeError(
                "Input order must list every input number exactly once."
            )
    try:
        strategy = InterleaveStrategy(strategy)
    except (TypeError, ValueError) as exc:
        valid_strategies = ", ".join(item.value for item in InterleaveStrategy)
        raise MergeError(f"Strategy must be one of: {valid_strategies}.") from exc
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

    if weights is None:
        per_video_weights = [1.0] * len(videos)
    else:
        per_video_weights = list(weights)
        if len(per_video_weights) != len(videos):
            raise MergeError("Provide one weight for each input video.")
    for weight in per_video_weights:
        _validate_weight(weight, "Each weight")
    if strategy is not InterleaveStrategy.WEIGHTED and any(
        weight != 1 for weight in per_video_weights
    ):
        raise MergeError("Per-video weights require the weighted strategy.")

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
                _section_count(end - start, interval)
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
    if strategy is InterleaveStrategy.ROUND_ROBIN:
        round_count = max(len(sections) for sections in per_video_segments)
        for round_index in range(round_count):
            for source_index in per_video_order:
                sections = per_video_segments[source_index]
                if round_index < len(sections):
                    start, duration = sections[round_index]
                    segments.append(
                        Segment(
                            source_index,
                            start,
                            duration,
                            speed=per_video_speeds[source_index],
                        )
                    )
    elif strategy is InterleaveStrategy.SEQUENTIAL:
        for source_index in per_video_order:
            sections = per_video_segments[source_index]
            segments.extend(
                Segment(
                    source_index,
                    start,
                    duration,
                    speed=per_video_speeds[source_index],
                )
                for start, duration in sections
            )
    elif strategy is InterleaveStrategy.RANDOM:
        cursors = [0] * len(videos)
        active_sources = [
            source_index for source_index in per_video_order
            if per_video_segments[source_index]
        ]
        while active_sources:
            source_index = random.choice(active_sources)
            start, duration = per_video_segments[source_index][cursors[source_index]]
            segments.append(
                Segment(source_index, start, duration, speed=per_video_speeds[source_index])
            )
            cursors[source_index] += 1
            if cursors[source_index] == len(per_video_segments[source_index]):
                active_sources.remove(source_index)
    else:
        try:
            target_duration = math.fsum(
                duration / speed
                for sections, speed in zip(per_video_segments, per_video_speeds)
                for _, duration in sections
            )
        except (OverflowError, ValueError) as exc:
            raise MergeError(
                "The selected speeds produce an invalid output duration."
            ) from exc
        max_weight = max(per_video_weights)
        normalized_weights = [weight / max_weight for weight in per_video_weights]
        if any(weight == 0 for weight in normalized_weights):
            raise MergeError(
                "The relative video weights are too different to represent."
            )
        total_weight = math.fsum(normalized_weights)
        remaining_quotas = [
            target_duration * (weight / total_weight)
            for weight in normalized_weights
        ]
        quota_source_order = per_video_order
        remaining_quotas[quota_source_order[-1]] = target_duration - math.fsum(
            quota
            for source_index, quota in enumerate(remaining_quotas)
            if source_index != quota_source_order[-1]
        )
        if any(
            not math.isfinite(quota) or quota <= 0
            for quota in remaining_quotas
        ):
            raise MergeError(
                "The relative video weights are too different to represent."
            )
        cursors = [0] * len(videos)
        while any(quota > 0 for quota in remaining_quotas):
            if len(segments) >= MAX_SEGMENTS:
                raise MergeError(
                    "The weighted strategy creates too many sections "
                    f"(maximum {MAX_SEGMENTS}); increase the interval."
                )
            active_sources = [
                source_index for source_index in per_video_order
                if remaining_quotas[source_index] > 0
            ]
            source_index = random.choices(
                active_sources,
                weights=[normalized_weights[index] for index in active_sources],
                k=1,
            )[0]
            source_sections = per_video_segments[source_index]
            start, duration = source_sections[
                cursors[source_index] % len(source_sections)
            ]
            speed = per_video_speeds[source_index]
            remaining_duration = remaining_quotas[source_index]
            segment_duration = duration / speed
            # Float residue left over after the quota is spent must not become
            # a section of its own, so a section that ends within the tolerance
            # of the quota finishes it.
            if segment_duration >= remaining_duration - MIN_SECTION_SECONDS:
                if segment_duration > remaining_duration:
                    duration = remaining_duration * speed
                remaining_quotas[source_index] = 0.0
            else:
                remaining_quotas[source_index] -= segment_duration
            segments.append(Segment(source_index, start, duration, speed=speed))
            cursors[source_index] += 1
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


def _section_count(span: float, interval: float) -> int:
    """How many sections of ``interval`` seconds cover ``span`` seconds.

    ``span / interval`` is rarely exact in floating point: 2.1 / 0.7 is
    3.0000000000000004, which a bare ``ceil`` turns into a fourth section that
    is 0 (or a few femtoseconds) long. FFmpeg reads a zero duration as "no
    limit", so that leftover is folded into the previous section instead.
    """
    count = math.ceil(span / interval)
    if count > 1 and span - (count - 1) * interval < MIN_SECTION_SECONDS:
        count -= 1
    return count


def validate_schedule(
    videos: Sequence[VideoInfo],
    segments: Sequence[Segment],
) -> list[Segment]:
    if len(videos) < 2:
        raise MergeError("Provide at least two input videos.")
    if not segments or len(segments) > MAX_SEGMENTS:
        raise MergeError(
            f"The schedule must contain between 1 and {MAX_SEGMENTS} segments."
        )
    validated = list(segments)
    for index, segment in enumerate(validated):
        if (
            type(segment.source_index) is not int
            or not 0 <= segment.source_index < len(videos)
        ):
            raise MergeError(f"Schedule segment {index + 1} has an invalid source.")
        values = (segment.start, segment.duration, segment.speed)
        if any(
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(value)
            for value in values
        ):
            raise MergeError(
                f"Schedule segment {index + 1} has non-finite timing or speed."
            )
        if segment.start < 0 or segment.duration <= 0 or segment.speed <= 0:
            raise MergeError(
                f"Schedule segment {index + 1} has invalid timing or speed."
            )
        if segment.start + segment.duration > videos[segment.source_index].duration:
            raise MergeError(
                f"Schedule segment {index + 1} exceeds the duration of "
                f"'{videos[segment.source_index].path}'."
            )
    try:
        total_duration = math.fsum(segment.output_duration for segment in validated)
    except (OverflowError, ValueError) as exc:
        raise MergeError("Schedule has an invalid total output duration.") from exc
    if not math.isfinite(total_duration) or total_duration <= 0:
        raise MergeError("Schedule has an invalid total output duration.")
    return validated
