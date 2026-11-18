"""Choosing and configuring the FFmpeg video encoder.

Everything here is plain FFmpeg: hardware encoders are found by asking the
build what it has and then *trying* each one on a single frame, because a
build lists NVENC/QSV/AMF encoders even on machines with no such hardware.
"""

from __future__ import annotations

import functools
import os
import subprocess
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path

from video_merger.process import MediaError, run_ffmpeg
from video_merger.models import HwAccel, MergeError, MergeOptions, VideoCodec

SOFTWARE_ENCODERS: dict[VideoCodec, tuple[str, ...]] = {
    VideoCodec.H264: ("libx264",),
    VideoCodec.H265: ("libx265",),
    VideoCodec.AV1: ("libsvtav1", "libaom-av1", "librav1e"),
    VideoCodec.VP9: ("libvpx-vp9",),
}
HARDWARE_ENCODERS: dict[HwAccel, dict[VideoCodec, str]] = {
    HwAccel.NVENC: {
        VideoCodec.H264: "h264_nvenc",
        VideoCodec.H265: "hevc_nvenc",
        VideoCodec.AV1: "av1_nvenc",
    },
    HwAccel.QSV: {
        VideoCodec.H264: "h264_qsv",
        VideoCodec.H265: "hevc_qsv",
        VideoCodec.AV1: "av1_qsv",
        VideoCodec.VP9: "vp9_qsv",
    },
    HwAccel.AMF: {
        VideoCodec.H264: "h264_amf",
        VideoCodec.H265: "hevc_amf",
        VideoCodec.AV1: "av1_amf",
    },
    HwAccel.VIDEOTOOLBOX: {
        VideoCodec.H264: "h264_videotoolbox",
        VideoCodec.H265: "hevc_videotoolbox",
    },
}
# What "auto" tries, in order.
AUTO_ORDER = (HwAccel.NVENC, HwAccel.QSV, HwAccel.AMF, HwAccel.VIDEOTOOLBOX)

# Sensible constant-quality defaults. Scales differ per codec, so these are
# chosen to look comparable rather than being the same number.
DEFAULT_CRF = {
    VideoCodec.H264: 20,
    VideoCodec.H265: 24,
    VideoCodec.AV1: 30,
    VideoCodec.VP9: 31,
}
PREVIEW_CRF = {
    VideoCodec.H264: 32,
    VideoCodec.H265: 34,
    VideoCodec.AV1: 42,
    VideoCodec.VP9: 42,
}
DEFAULT_PRESET = "veryfast"
PREVIEW_PRESET = "ultrafast"
AUDIO_BITRATE_KBPS = 192
PREVIEW_AUDIO_BITRATE_KBPS = 96
# Share of the requested size aimed for, leaving room for container overhead
# and rate-control drift so the file lands under the target, not over it.
TARGET_SIZE_SAFETY = 0.96

_PRESET_RANK = {
    name: index
    for index, name in enumerate(
        (
            "ultrafast", "superfast", "veryfast", "faster", "fast",
            "medium", "slow", "slower", "veryslow", "placebo",
        )
    )
}
_SVTAV1_PRESET = [12, 11, 10, 9, 8, 7, 5, 4, 3, 2]  # by rank
_VP9_CPU_USED = [5, 5, 4, 3, 3, 2, 2, 1, 1, 0]
_NVENC_PRESET = ["p1", "p1", "p2", "p3", "p3", "p4", "p5", "p6", "p7", "p7"]
_AMF_QUALITY = ["speed"] * 4 + ["balanced"] * 3 + ["quality"] * 3
_AUDIO_FOR_WEBM = ("libopus", "128k")


@dataclass(frozen=True)
class EncoderChoice:
    """The encoder picked for a job and how it was reached."""

    name: str
    codec: VideoCodec
    hw: HwAccel  # HwAccel.NONE for a software encoder
    note: str = ""  # why a fallback happened, for the log
    supports_two_pass: bool = False

    @property
    def is_hardware(self) -> bool:
        return self.hw is not HwAccel.NONE


@dataclass
class PassPlan:
    """The FFmpeg arguments for one encoding pass."""

    args: list[str]
    passlog: str | None = None
    number: int = 0  # 0: single pass; 1, 2: first / second pass
    extra: dict = field(default_factory=dict)


def _run(ffmpeg: str, args: list[str], timeout: float) -> subprocess.CompletedProcess:
    return run_ffmpeg([ffmpeg, "-hide_banner", "-nostdin", *args], timeout=timeout)


@functools.lru_cache(maxsize=None)
def listed_encoders(ffmpeg: str) -> frozenset[str]:
    """Names of every video encoder this FFmpeg build contains."""
    try:
        result = _run(ffmpeg, ["-encoders"], 30)
    except MediaError:
        return frozenset()
    names: set[str] = set()
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("V") and len(parts[0]) == 6:
            names.add(parts[1])
    return frozenset(names)


_probe_lock = threading.Lock()
_probe_cache: dict[tuple[str, str], bool] = {}


def encoder_works(ffmpeg: str, name: str) -> bool:
    """Whether ``name`` can really encode a frame here (cached per process)."""
    key = (ffmpeg, name)
    with _probe_lock:
        if key in _probe_cache:
            return _probe_cache[key]
    if name not in listed_encoders(ffmpeg):
        works = False
    else:
        try:
            result = _run(
                ffmpeg,
                [
                    "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=black:s=256x144:r=5:d=0.4",
                    "-frames:v", "2", "-pix_fmt", "yuv420p",
                    "-c:v", name, "-f", "null", os.devnull,
                ],
                60,
            )
            works = result.returncode == 0
        except MediaError:
            works = False
    with _probe_lock:
        _probe_cache[key] = works
    return works


def clear_encoder_cache() -> None:
    """Forget detection results (tests, or after installing drivers)."""
    listed_encoders.cache_clear()
    with _probe_lock:
        _probe_cache.clear()


def detect_hardware_encoders(ffmpeg: str = "ffmpeg") -> dict[HwAccel, list[VideoCodec]]:
    """Working hardware encoders, as ``{family: [codecs]}``; empty if none."""
    found: dict[HwAccel, list[VideoCodec]] = {}
    for family in AUTO_ORDER:
        codecs = [
            codec
            for codec, name in HARDWARE_ENCODERS[family].items()
            if encoder_works(ffmpeg, name)
        ]
        if codecs:
            found[family] = codecs
    return found


def _software_encoder(ffmpeg: str, codec: VideoCodec) -> str:
    available = listed_encoders(ffmpeg)
    for name in SOFTWARE_ENCODERS[codec]:
        if name in available:
            return name
    raise MergeError(
        f"This FFmpeg build has no {codec.value.upper()} encoder "
        f"(looked for {', '.join(SOFTWARE_ENCODERS[codec])})."
    )


def resolve_encoder(options: MergeOptions) -> EncoderChoice:
    """Pick the encoder for ``options``, falling back to the CPU when needed."""
    ffmpeg, codec, wanted = options.ffmpeg, options.codec, options.hw_accel
    note = ""
    if wanted is not HwAccel.NONE:
        families = AUTO_ORDER if wanted is HwAccel.AUTO else (wanted,)
        for family in families:
            name = HARDWARE_ENCODERS[family].get(codec)
            if name is not None and encoder_works(ffmpeg, name):
                return EncoderChoice(name, codec, family)
        note = (
            f"No working hardware {codec.value.upper()} encoder"
            + ("" if wanted is HwAccel.AUTO else f" for {wanted.value}")
            + "; using the CPU."
        )
    name = _software_encoder(ffmpeg, codec)
    return EncoderChoice(
        name,
        codec,
        HwAccel.NONE,
        note,
        supports_two_pass=name in {"libx264", "libx265", "libvpx-vp9", "libaom-av1"},
    )


def software_fallback(options: MergeOptions) -> EncoderChoice:
    return resolve_encoder(replace(options, hw_accel=HwAccel.NONE))


def check_container(codec: VideoCodec, output: Path) -> None:
    """Reject codec/container pairs FFmpeg cannot (or should not) write."""
    suffix = output.suffix.lower()
    if suffix == ".webm" and codec not in (VideoCodec.VP9, VideoCodec.AV1):
        raise MergeError("The .webm container only holds VP9 or AV1 video.")
    if suffix in {".avi", ".flv", ".wmv"} and codec in (VideoCodec.AV1, VideoCodec.VP9):
        raise MergeError(f"The {suffix} container cannot hold {codec.value.upper()} video.")


def audio_arguments(output: Path, preview: bool) -> list[str]:
    if output.suffix.lower() == ".webm":
        return ["-c:a", _AUDIO_FOR_WEBM[0], "-b:a", "64k" if preview else _AUDIO_FOR_WEBM[1]]
    return ["-c:a", "aac", "-b:a", f"{audio_bitrate_kbps(preview)}k"]


def audio_bitrate_kbps(preview: bool) -> int:
    return PREVIEW_AUDIO_BITRATE_KBPS if preview else AUDIO_BITRATE_KBPS


def video_bitrate_for_size(
    target_mb: float,
    duration: float,
    *,
    audio_kbps: int,
    include_audio: bool,
) -> int:
    """Video bit rate (bit/s) that lands a ``duration``-second file at ``target_mb``."""
    if duration <= 0:
        raise MergeError("Cannot aim for a file size with an empty output.")
    total_bits = target_mb * 1024 * 1024 * 8 * TARGET_SIZE_SAFETY
    audio_bits = audio_kbps * 1000 * duration if include_audio else 0
    video_bits = total_bits - audio_bits
    rate = int(video_bits / duration)
    if rate < 20_000:
        raise MergeError(
            f"{target_mb:g} MB is too small for {duration:.1f} seconds of video; "
            "raise the target size or shorten the output."
        )
    return rate


def format_bitrate(bits_per_second: int) -> str:
    return f"{max(1, bits_per_second // 1000)}k"


def wants_two_pass(options: MergeOptions, choice: EncoderChoice) -> bool:
    """Two-pass is used when asked for, or automatically for a size target."""
    if options.two_pass is False:
        return False
    rate_controlled = options.bitrate is not None or options.target_size_mb is not None
    if not rate_controlled:
        return False
    if options.two_pass is None:
        return choice.supports_two_pass
    if not choice.supports_two_pass:
        raise MergeError(
            f"Encoder {choice.name} does not support two-pass encoding."
        )
    return True


def quality_arguments(
    options: MergeOptions,
    choice: EncoderChoice,
    *,
    bitrate: str | None,
) -> list[str]:
    """Encoder, preset and rate-control arguments (no pass flags)."""
    preview = options.preview
    codec = choice.codec
    rank = _PRESET_RANK[
        options.encoder_preset or (PREVIEW_PRESET if preview else DEFAULT_PRESET)
    ]
    crf = options.crf
    if crf is None:
        crf = (PREVIEW_CRF if preview else DEFAULT_CRF)[codec]
    name = choice.name
    args = ["-c:v", name]
    if choice.is_hardware:
        if choice.hw is HwAccel.NVENC:
            args += ["-preset", _NVENC_PRESET[rank]]
            args += ["-rc", "vbr", "-b:v", bitrate] if bitrate else ["-rc", "vbr", "-cq", str(crf), "-b:v", "0"]
        elif choice.hw is HwAccel.QSV:
            args += ["-preset", _qsv_preset(rank)]
            args += ["-b:v", bitrate] if bitrate else ["-global_quality", str(crf)]
        elif choice.hw is HwAccel.AMF:
            args += ["-quality", _AMF_QUALITY[rank]]
            args += (
                ["-rc", "vbr_peak", "-b:v", bitrate]
                if bitrate
                else ["-rc", "cqp", "-qp_i", str(crf), "-qp_p", str(crf)]
            )
        else:  # VideoToolbox: quality is 1-100, higher is better
            args += ["-b:v", bitrate] if bitrate else ["-q:v", str(max(1, min(100, 100 - crf * 2)))]
        return args
    if name == "libx264" or name == "libx265":
        args += ["-preset", list(_PRESET_RANK)[rank]]
        args += ["-b:v", bitrate] if bitrate else ["-crf", str(crf)]
    elif name == "libsvtav1":
        args += ["-preset", str(_SVTAV1_PRESET[rank])]
        args += ["-b:v", bitrate] if bitrate else ["-crf", str(crf)]
    elif name == "libvpx-vp9":
        args += ["-deadline", "realtime" if rank <= 1 else "good", "-cpu-used", str(_VP9_CPU_USED[rank]), "-row-mt", "1"]
        args += ["-b:v", bitrate] if bitrate else ["-crf", str(crf), "-b:v", "0"]
    elif name == "libaom-av1":
        args += ["-cpu-used", str(min(8, 8 - rank)), "-row-mt", "1"]
        args += ["-b:v", bitrate] if bitrate else ["-crf", str(crf), "-b:v", "0"]
    else:  # librav1e
        args += ["-b:v", bitrate] if bitrate else ["-qp", str(crf * 4)]
    return args


def _qsv_preset(rank: int) -> str:
    return list(_PRESET_RANK)[min(rank, 8)] if rank != 9 else "veryslow"


def container_arguments(choice: EncoderChoice, output: Path) -> list[str]:
    args: list[str] = []
    if choice.codec is VideoCodec.H265 and output.suffix.lower() in {".mp4", ".m4v", ".mov"}:
        args += ["-tag:v", "hvc1"]  # lets Apple players open HEVC in MP4
    return args


def pass_plans(
    base: list[str],
    choice: EncoderChoice,
    two_pass: bool,
    passlog: str | None,
) -> list[PassPlan]:
    """Turn the quality arguments into one or two passes."""
    if not two_pass:
        return [PassPlan(base)]
    assert passlog is not None
    first = [*base, "-pass", "1", "-passlogfile", passlog]
    second = [*base, "-pass", "2", "-passlogfile", passlog]
    return [PassPlan(first, passlog, 1), PassPlan(second, passlog, 2)]
