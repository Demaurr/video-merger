from __future__ import annotations

import math
from typing import Sequence

from video_merger.media import VideoInfo
from video_merger.models import (
    AudioMode,
    ColorAdjustment,
    FitMode,
    MergeError,
    Segment,
)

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


def _color_filters(adjustment: ColorAdjustment) -> str:
    if adjustment == ColorAdjustment():
        return ""
    filters = [
        "eq="
        f"brightness={adjustment.brightness:.12g}:"
        f"contrast={adjustment.contrast:.12g}:"
        f"saturation={adjustment.saturation:.12g}:"
        f"gamma={adjustment.gamma:.12g}"
    ]
    if adjustment.hue:
        filters.append(f"hue=h={adjustment.hue:.12g}")
    return ",".join(filters) + ","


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
    split_grid: tuple[int, int] | None = None,
    video_speeds: Sequence[float] | None = None,
    split_gap: int = 0,
    split_positions: Sequence[tuple[int, int]] | None = None,
    pip_mode: bool = False,
    pip_size: tuple[int, int] | None = None,
    pip_position: tuple[int, int] | None = None,
    pip_opacity: float = 1.0,
    pip_border_color: str | None = None,
    pip_border_width: int = 2,
    color_adjustments: Sequence[ColorAdjustment] | None = None,
) -> str:
    try:
        fit_mode = FitMode(fit_mode)
    except (TypeError, ValueError) as exc:
        valid_modes = ", ".join(mode.value for mode in FitMode)
        raise MergeError(f"Fit mode must be one of: {valid_modes}.") from exc

    if len(color_adjustments or ()) not in (0, len(videos)):
        raise MergeError("Provide one color adjustment for each input video.")
    effective_colors = color_adjustments or [ColorAdjustment()] * len(videos)
    if pip_mode:
        return _pip_filter_graph(
            videos,
            width,
            height,
            video_speeds or [1.0] * len(videos),
            audio_track_index=audio_track_index,
            audio_mode=audio_mode,
            total_duration=total_duration,
            include_audio=include_audio,
            audio_volume=audio_volume,
            fade_in=fade_in,
            fade_out=fade_out,
            background_audio_volume=background_audio_volume,
            audio_start=audio_start,
            audio_fade_in=audio_fade_in,
            audio_fade_out=audio_fade_out,
            audio_delay=audio_delay,
            pip_size=pip_size,
            pip_position=pip_position,
            pip_opacity=pip_opacity,
            pip_border_color=pip_border_color,
            pip_border_width=pip_border_width,
            fit_mode=fit_mode,
            color_adjustments=effective_colors,
        )
    if split_grid is not None:
        return _split_filter_graph(
            videos,
            width,
            height,
            split_grid,
            video_speeds or [1.0] * len(videos),
            audio_track_index=audio_track_index,
            audio_mode=audio_mode,
            total_duration=total_duration,
            include_audio=include_audio,
            audio_volume=audio_volume,
            fade_in=fade_in,
            fade_out=fade_out,
            background_audio_volume=background_audio_volume,
            audio_start=audio_start,
            audio_fade_in=audio_fade_in,
            audio_fade_out=audio_fade_out,
            audio_delay=audio_delay,
            fit_mode=fit_mode,
            gap=split_gap,
            positions=split_positions,
            color_adjustments=effective_colors,
        )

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
            f"{_color_filters(effective_colors[segment.source_index])}"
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


def _pip_filter_graph(
    videos: Sequence[VideoInfo],
    width: int,
    height: int,
    speeds: Sequence[float],
    *,
    audio_track_index: int | None,
    audio_mode: AudioMode,
    total_duration: float | None,
    include_audio: bool,
    audio_volume: float,
    fade_in: float,
    fade_out: float,
    background_audio_volume: float,
    audio_start: float,
    audio_fade_in: float,
    audio_fade_out: float,
    audio_delay: float,
    pip_size: tuple[int, int] | None,
    pip_position: tuple[int, int] | None,
    pip_opacity: float,
    pip_border_color: str | None,
    pip_border_width: int,
    fit_mode: FitMode,
    color_adjustments: Sequence[ColorAdjustment],
) -> str:
    if len(videos) != 2:
        raise MergeError(
            "Picture-in-picture mode requires exactly two input videos."
        )
    if len(speeds) != 2 or len(color_adjustments) != 2:
        raise MergeError(
            "Picture-in-picture mode requires settings for both input videos."
        )
    total_duration = total_duration or videos[0].duration / speeds[0]
    overlay_width, overlay_height = pip_size or (
        max(2, (width // 4) // 2 * 2),
        max(2, (height // 4) // 2 * 2),
    )
    x, y = pip_position or (
        max(0, width - overlay_width - 16),
        max(0, height - overlay_height - 16),
    )
    if x + overlay_width > width or y + overlay_height > height:
        raise MergeError(
            "Picture-in-picture overlay must fit within the output dimensions."
        )
    filters: list[str] = []
    if fit_mode is FitMode.CROP:
        background_fit = (
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height}"
        )
    elif fit_mode is FitMode.STRETCH:
        background_fit = f"scale={width}:{height}"
    else:
        background_fit = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2"
        )
    filters.append(
        f"[0:v:0]setpts=(PTS-STARTPTS)/{speeds[0]:.12g},"
        f"{_color_filters(color_adjustments[0])}{background_fit},"
        "setsar=1,fps=30,format=yuv420p[background]"
    )
    filters.append(
        f"[1:v:0]setpts=(PTS-STARTPTS)/{speeds[1]:.12g},"
        f"{_color_filters(color_adjustments[1])}"
        f"scale={overlay_width}:{overlay_height}:"
        "force_original_aspect_ratio=decrease,"
        f"pad={overlay_width}:{overlay_height}:(ow-iw)/2:(oh-ih)/2:"
        "color=black@0,setsar=1,fps=30,format=rgba,"
        f"colorchannelmixer=aa={pip_opacity:.12g}[overlay]"
    )
    filters.append(
        f"[background][overlay]overlay=x={x}:y={y}:"
        "eof_action=repeat:shortest=1:format=auto[composed]"
    )
    video_label = "composed"
    if pip_border_color is not None:
        filters.append(
            f"[{video_label}]drawbox=x={x}:y={y}:w={overlay_width}:"
            f"h={overlay_height}:color={pip_border_color}:"
            f"t={pip_border_width}[bordered]"
        )
        video_label = "bordered"
    if fade_in > 0:
        filters.append(
            f"[{video_label}]fade=t=in:st=0:d="
            f"{_timestamp(min(fade_in, total_duration))}[vfadein]"
        )
        video_label = "vfadein"
    if fade_out > 0:
        filters.append(
            f"[{video_label}]fade=t=out:st="
            f"{_timestamp(max(0, total_duration - fade_out))}:"
            f"d={_timestamp(min(fade_out, total_duration))}[vfadeout]"
        )
        video_label = "vfadeout"
    filters.append(f"[{video_label}]null[outv]")

    if include_audio:
        if videos[0].has_audio:
            base_filters = [
                "aresample=48000",
                "aformat=sample_fmts=fltp:channel_layouts=stereo",
                "asetpts=PTS-STARTPTS",
            ]
            tempo = _atempo_filters(speeds[0])
            if tempo:
                base_filters.append(tempo)
            base_filters.extend(
                [
                    "apad",
                    f"atrim=duration={_timestamp(total_duration)}",
                    "asetpts=PTS-STARTPTS",
                ]
            )
            filters.append(f"[0:a:0]{','.join(base_filters)}[basea]")
        else:
            filters.append(
                "anullsrc=r=48000:cl=stereo,"
                f"atrim=duration={_timestamp(total_duration)},"
                "asetpts=PTS-STARTPTS[basea]"
            )
        audio_label = "basea"
        if audio_track_index is not None:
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
                        f"{_timestamp(max(0, available_duration - audio_fade_out))}:"
                        f"d={_timestamp(min(audio_fade_out, available_duration))}"
                    )
                track_filters.append(
                    f"atrim=duration={_timestamp(available_duration)}"
                )
                if audio_delay > 0:
                    track_filters.append(
                        f"adelay=delays={_timestamp(audio_delay * 1000)}:all=1"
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
                filters.extend(["[basea]anullsink", "[track]anull[mixeda]"])
            audio_label = "mixeda"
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
                f"{_timestamp(max(0, total_duration - fade_out))}:"
                f"d={_timestamp(min(fade_out, total_duration))}[afadeout]"
            )
            audio_label = "afadeout"
        filters.append(f"[{audio_label}]anull[outa]")
    return ";\n".join(filters)


def _split_filter_graph(
    videos: Sequence[VideoInfo],
    width: int,
    height: int,
    grid: tuple[int, int],
    speeds: Sequence[float],
    *,
    audio_track_index: int | None,
    audio_mode: AudioMode,
    total_duration: float | None,
    include_audio: bool,
    audio_volume: float,
    fade_in: float,
    fade_out: float,
    background_audio_volume: float,
    audio_start: float,
    audio_fade_in: float,
    audio_fade_out: float,
    audio_delay: float,
    fit_mode: FitMode,
    gap: int,
    positions: Sequence[tuple[int, int]] | None,
    color_adjustments: Sequence[ColorAdjustment],
) -> str:
    columns, rows = grid
    if len(videos) < 2:
        raise MergeError("Split-screen merging requires at least two input videos.")
    if columns * rows < len(videos):
        raise MergeError(
            f"Split grid {columns}x{rows} cannot fit {len(videos)} videos."
        )
    if len(speeds) != len(videos):
        raise MergeError("A playback speed is required for every split-screen input.")
    if not isinstance(gap, int) or isinstance(gap, bool) or gap < 0 or gap % 2:
        raise MergeError("Split-screen gap must be a nonnegative even pixel value.")
    if positions is None:
        positions = tuple(
            (index // columns, index % columns) for index in range(len(videos))
        )
    if len(positions) != len(videos):
        raise MergeError("A grid position is required for every split-screen input.")
    if any(
        row < 0 or row >= rows or column < 0 or column >= columns
        for row, column in positions
    ):
        raise MergeError("A split-screen position falls outside the selected grid.")
    if len(set(positions)) != len(positions):
        raise MergeError("Every split-screen video must use a unique grid position.")
    available_width = width - gap * (columns - 1)
    available_height = height - gap * (rows - 1)
    tile_width = (available_width // columns) // 2 * 2
    tile_height = (available_height // rows) // 2 * 2
    if tile_width < 2 or tile_height < 2:
        raise MergeError(
            f"Split grid {columns}x{rows} is too dense for output "
            f"resolution {width}x{height}."
        )
    if total_duration is None:
        total_duration = max(
            info.duration / speed for info, speed in zip(videos, speeds)
        )

    filters: list[str] = []
    tile_labels: list[str] = []
    for index, speed in enumerate(speeds):
        if fit_mode is FitMode.PAD:
            fit_filters = (
                f"scale={tile_width}:{tile_height}:"
                "force_original_aspect_ratio=decrease,"
                f"pad={tile_width}:{tile_height}:(ow-iw)/2:(oh-ih)/2"
            )
        elif fit_mode is FitMode.CROP:
            fit_filters = (
                f"scale={tile_width}:{tile_height}:"
                "force_original_aspect_ratio=increase,"
                f"crop={tile_width}:{tile_height}"
            )
        else:
            fit_filters = f"scale={tile_width}:{tile_height}"
        label = f"tile{index}"
        tile_labels.append(f"[{label}]")
        filters.append(
            f"[{index}:v:0]setpts=(PTS-STARTPTS)/{speed:.12g},"
            f"{_color_filters(color_adjustments[index])}"
            f"{fit_filters},setsar=1,fps=30,format=yuv420p[{label}]"
        )

    layout = "|".join(
        f"{column * (tile_width + gap)}_{row * (tile_height + gap)}"
        for row, column in positions
    )
    filters.append(
        f"{''.join(tile_labels)}xstack=inputs={len(videos)}:"
        f"layout={layout}:fill=black[stacked]"
    )
    filters.append(f"[stacked]pad={width}:{height}:0:0:black[canvas]")
    video_label = "canvas"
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
    filters.append(f"[{video_label}]null[outv]")

    if include_audio:
        base_audio = "basea"
        audio_labels: list[str] = []
        for index, (info, speed) in enumerate(zip(videos, speeds)):
            if not info.has_audio:
                continue
            audio_filters = [
                "aresample=48000",
                "aformat=sample_fmts=fltp:channel_layouts=stereo",
                "asetpts=PTS-STARTPTS",
            ]
            atempo_filters = _atempo_filters(speed)
            if atempo_filters:
                audio_filters.append(atempo_filters)
            audio_filters.extend(
                [
                    "apad",
                    f"atrim=duration={_timestamp(total_duration)}",
                    "asetpts=PTS-STARTPTS",
                ]
            )
            label = f"splitaudio{index}"
            audio_labels.append(f"[{label}]")
            filters.append(
                f"[{index}:a:0]{','.join(audio_filters)}[{label}]"
            )
        if len(audio_labels) > 1:
            filters.append(
                f"{''.join(audio_labels)}amix=inputs={len(audio_labels)}:"
                f"duration=first:dropout_transition=0[{base_audio}]"
            )
        elif audio_labels:
            filters.append(f"{audio_labels[0]}anull[{base_audio}]")
        else:
            filters.append(
                "anullsrc=r=48000:cl=stereo,"
                f"atrim=duration={_timestamp(total_duration)},"
                f"asetpts=PTS-STARTPTS[{base_audio}]"
            )

        audio_label = base_audio
        if audio_track_index is not None:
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
                        f"{_timestamp(max(0, available_duration - audio_fade_out))}:"
                        f"d={_timestamp(min(audio_fade_out, available_duration))}"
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
                filters.extend(["[basea]anullsink", "[track]anull[mixeda]"])
            audio_label = "mixeda"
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
                f"{_timestamp(max(0, total_duration - fade_out))}:"
                f"d={_timestamp(min(fade_out, total_duration))}[afadeout]"
            )
            audio_label = "afadeout"
        filters.append(f"[{audio_label}]anull[outa]")

    return ";\n".join(filters)
