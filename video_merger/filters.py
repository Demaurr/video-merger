from __future__ import annotations

import math
from typing import Sequence

from video_merger.media import VideoInfo
from video_merger.models import AudioMode, FitMode, MergeError, Segment

__all__ = ["_filter_graph"]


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
    fit_mode: FitMode | str = FitMode.PAD,
) -> str:
    try:
        fit_mode = FitMode(fit_mode)
    except (TypeError, ValueError) as exc:
        valid_modes = ", ".join(mode.value for mode in FitMode)
        raise MergeError(f"Fit mode must be one of: {valid_modes}.") from exc

    filters: list[str] = []
    concat_inputs: list[str] = []
    for segment_index, segment in enumerate(segments):
        source = videos[segment.source_index]
        start = _timestamp(segment.start)
        duration = _timestamp(segment.duration)
        video_label = f"v{segment_index}"
        audio_label = f"a{segment_index}"
        if fit_mode is FitMode.PAD:
            fit_filters = (
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2"
            )
        elif fit_mode is FitMode.CROP:
            fit_filters = (
                f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height}"
            )
        else:
            fit_filters = f"scale={width}:{height}"
        filters.append(
            f"[{segment.source_index}:v:0]"
            f"trim=start={start}:duration={duration},"
            f"setpts=(PTS-STARTPTS)/{segment.speed:.12g},"
            f"{fit_filters},"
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
