"""Interleave, split-screen, or picture-in-picture several videos with FFmpeg.

Typical library use::

    from video_merger import MergeOptions, VideoMerger

    VideoMerger(MergeOptions(default_interval=2.0, overwrite=True)).merge(
        ["first.mp4", "second.mp4"], "merged.mp4"
    )

Everything listed in ``__all__`` is the supported public API. FFmpeg and
ffprobe must be installed separately; point ``MergeOptions.ffmpeg`` and
``MergeOptions.ffprobe`` at them if they are not on ``PATH``.
"""

__version__ = "0.4.0"

from video_merger.batch import (
    BatchJob,
    BatchQueue,
    JobEvent,
    JobState,
    run_batch,
)
from video_merger.encoding import detect_hardware_encoders, resolve_encoder
from video_merger.engine import VideoMerger, merge_videos
from video_merger.process import run_ffmpeg, run_ffprobe
from video_merger.media import (
    MediaError,
    measure_loudness,
    VideoInfo,
    probe_audio,
    probe_audio_duration,
    probe_video,
)
from video_merger.models import (
    ENCODING_PRESETS,
    MAX_SEGMENTS,
    AudioMode,
    ColorAdjustment,
    Ducking,
    FitMode,
    HwAccel,
    InterleaveStrategy,
    MergeCancelled,
    MergeError,
    MergeOptions,
    ProgressCallback,
    Segment,
    TextStyle,
    TitleCard,
    TrimRange,
    Transition,
    TransitionKind,
    VideoCodec,
    Watermark,
)
from video_merger.schedule_plan import (
    SchedulePlan,
    load_schedule_plan,
    plan_from_clips,
    save_schedule_plan,
)
from video_merger.scheduler import build_schedule, validate_schedule
from video_merger.tools import extract_frame, gif_to_mp4, save_frame, trim_section

__all__ = [
    "BatchJob",
    "BatchQueue",
    "Ducking",
    "HwAccel",
    "JobEvent",
    "JobState",
    "TextStyle",
    "TitleCard",
    "Transition",
    "TransitionKind",
    "VideoCodec",
    "Watermark",
    "detect_hardware_encoders",
    "extract_frame",
    "gif_to_mp4",
    "save_frame",
    "trim_section",
    "measure_loudness",
    "resolve_encoder",
    "run_batch",
    "run_ffmpeg",
    "run_ffprobe",
    "ENCODING_PRESETS",
    "MAX_SEGMENTS",
    "AudioMode",
    "ColorAdjustment",
    "FitMode",
    "InterleaveStrategy",
    "MediaError",
    "MergeCancelled",
    "MergeError",
    "MergeOptions",
    "ProgressCallback",
    "SchedulePlan",
    "Segment",
    "TrimRange",
    "VideoInfo",
    "VideoMerger",
    "__version__",
    "build_schedule",
    "load_schedule_plan",
    "merge_videos",
    "plan_from_clips",
    "probe_audio",
    "probe_audio_duration",
    "probe_video",
    "save_schedule_plan",
    "validate_schedule",
]
