from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from video_merger.models import MAX_SEGMENTS, MergeError, Segment

PLAN_FORMAT = "video-merger-schedule"
PLAN_VERSION = 1


@dataclass(frozen=True, slots=True)
class SchedulePlan:
    inputs: tuple[Path, ...]
    segments: tuple[Segment, ...]


def save_schedule_plan(
    path: Path,
    inputs: Sequence[Path],
    segments: Sequence[Segment],
    *,
    overwrite: bool = False,
    output: Path | None = None,
) -> None:
    destination = Path(path).expanduser().resolve()
    resolved_inputs = tuple(
        Path(input_path).expanduser().resolve() for input_path in inputs
    )
    if len(resolved_inputs) < 2:
        raise MergeError("A schedule plan requires at least two input videos.")
    protected_paths = list(resolved_inputs)
    if output is not None:
        protected_paths.append(Path(output).expanduser().resolve())
    if any(_same_path(destination, protected) for protected in protected_paths):
        raise MergeError(
            "The schedule plan path must be different from input and output files."
        )
    if not destination.parent.is_dir():
        raise MergeError(
            f"Schedule plan directory does not exist: '{destination.parent}'."
        )
    if destination.exists() and not destination.is_file():
        raise MergeError(f"Schedule plan path is not a file: '{destination}'.")
    if destination.exists() and not overwrite:
        raise MergeError(
            f"Schedule plan already exists: '{destination}'. "
            "Use --overwrite to replace it."
        )

    document = {
        "format": PLAN_FORMAT,
        "version": PLAN_VERSION,
        "inputs": [str(input_path) for input_path in resolved_inputs],
        "segments": [
            {
                "source_index": segment.source_index,
                "start": segment.start,
                "duration": segment.duration,
                "speed": segment.speed,
            }
            for segment in segments
        ],
    }

    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix=f".{destination.name}.",
            suffix=".tmp",
            dir=destination.parent,
            delete=False,
        ) as plan_file:
            json.dump(document, plan_file, indent=2, allow_nan=False)
            plan_file.write("\n")
            plan_file.flush()
            os.fsync(plan_file.fileno())
            temporary_path = Path(plan_file.name)
        _publish_file(temporary_path, destination, overwrite=overwrite)
    except (OSError, ValueError, TypeError) as exc:
        raise MergeError(
            f"Could not export schedule plan '{destination}': {exc}"
        ) from exc
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def load_schedule_plan(path: Path) -> SchedulePlan:
    source_path = Path(path).expanduser().resolve()
    try:
        with source_path.open(encoding="utf-8") as plan_file:
            document = json.load(plan_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise MergeError(
            f"Could not read schedule plan '{source_path}': {exc}"
        ) from exc

    if not isinstance(document, dict):
        raise MergeError("Schedule plan must contain a JSON object.")
    if document.get("format") != PLAN_FORMAT:
        raise MergeError(f"Not a {PLAN_FORMAT} plan file.")
    version = document.get("version")
    if type(version) is not int or version != PLAN_VERSION:
        raise MergeError(f"Unsupported schedule plan version: {version!r}.")

    raw_inputs = document.get("inputs")
    if (
        not isinstance(raw_inputs, list)
        or len(raw_inputs) < 2
        or any(not isinstance(item, str) or not item for item in raw_inputs)
    ):
        raise MergeError("Schedule plan must include at least two input file paths.")
    inputs = tuple(Path(item).expanduser().resolve() for item in raw_inputs)

    raw_segments = document.get("segments")
    if (
        not isinstance(raw_segments, list)
        or not raw_segments
        or len(raw_segments) > MAX_SEGMENTS
    ):
        raise MergeError(
            f"Schedule plan must contain between 1 and {MAX_SEGMENTS} segments."
        )
    segments: list[Segment] = []
    for index, item in enumerate(raw_segments):
        if not isinstance(item, dict):
            raise MergeError(f"Schedule plan segment {index + 1} must be an object.")
        source_index = item.get("source_index")
        start = item.get("start")
        duration = item.get("duration")
        speed = item.get("speed")
        if type(source_index) is not int or not 0 <= source_index < len(inputs):
            raise MergeError(
                f"Schedule plan segment {index + 1} has an invalid source index."
            )
        if any(not _is_finite_number(value) for value in (start, duration, speed)):
            raise MergeError(
                f"Schedule plan segment {index + 1} has non-finite timing or speed."
            )
        if start < 0 or duration <= 0 or speed <= 0:
            raise MergeError(
                f"Schedule plan segment {index + 1} has invalid timing or speed."
            )
        try:
            segments.append(Segment(source_index, start, duration, speed))
        except MergeError as exc:
            raise MergeError(
                f"Schedule plan segment {index + 1} is invalid: {exc}"
            ) from exc

    return SchedulePlan(inputs, tuple(segments))


def plan_from_clips(
    clips: Sequence[tuple[Path, float, float] | tuple[Path, float, float, float]],
) -> SchedulePlan:
    """Build a cut list: the given sections, in order, as one schedule.

    Each clip is ``(video, start, end)`` or ``(video, start, end, speed)``.
    The plan's inputs are the distinct videos in order of first use, so the
    result can be passed straight to ``VideoMerger.merge(..., schedule=...)``.
    """
    if not clips:
        raise MergeError("Provide at least one clip.")
    if len(clips) > MAX_SEGMENTS:
        raise MergeError(f"A cut list can contain at most {MAX_SEGMENTS} clips.")
    inputs: list[Path] = []
    segments: list[Segment] = []
    for number, clip in enumerate(clips, start=1):
        path, start, end = clip[0], clip[1], clip[2]
        speed = clip[3] if len(clip) > 3 else 1.0
        if not all(_is_finite_number(value) for value in (start, end, speed)):
            raise MergeError(f"Clip {number} must use finite numbers.")
        if start < 0 or end <= start:
            raise MergeError(
                f"Clip {number} must have start >= 0 and end after start."
            )
        resolved = Path(path).expanduser().resolve()
        if resolved not in inputs:
            inputs.append(resolved)
        segments.append(
            Segment(inputs.index(resolved), float(start), float(end - start), float(speed))
        )
    if len(inputs) < 2:
        raise MergeError("A cut list needs clips from at least two different videos.")
    return SchedulePlan(tuple(inputs), tuple(segments))


def _publish_file(temporary: Path, destination: Path, *, overwrite: bool) -> None:
    """Move a finished temporary file into place.

    Without ``overwrite`` a hard link is used so an existing destination is
    never replaced, even if it appeared while the file was being written.
    FAT/exFAT drives and some network shares cannot hard-link; there the file
    is moved after checking that the destination is still free.
    """
    if overwrite:
        os.replace(temporary, destination)
        return
    try:
        os.link(temporary, destination)
    except FileExistsError:
        raise
    except OSError:
        if os.path.lexists(destination):
            raise FileExistsError(f"'{destination}' already exists") from None
        os.rename(temporary, destination)
    else:
        temporary.unlink()


def _same_path(first: Path, second: Path) -> bool:
    return os.path.normcase(str(first.resolve())) == os.path.normcase(
        str(second.resolve())
    )


def _is_finite_number(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False
