"""Compatibility exports for the video-merging API."""

from video_merger.engine import (
    VideoMerger,
    _preview_output_path as _preview_output_path,
    merge_videos,
)
from video_merger.filters import _filter_graph as _filter_graph
from video_merger.models import (
    AudioMode,
    ColorAdjustment,
    FitMode,
    InterleaveStrategy,
    MergeCancelled,
    MergeError,
    MergeOptions,
    ProgressCallback,
    Segment,
    TrimRange,
    _validate_resolution as _validate_resolution,
)
from video_merger.scheduler import build_schedule

__all__ = [
    "AudioMode",
    "ColorAdjustment",
    "FitMode",
    "InterleaveStrategy",
    "MergeCancelled",
    "MergeError",
    "MergeOptions",
    "ProgressCallback",
    "Segment",
    "TrimRange",
    "VideoMerger",
    "build_schedule",
    "merge_videos",
]
