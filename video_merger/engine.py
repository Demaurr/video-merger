from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
from collections import deque
from pathlib import Path
from typing import Callable, Mapping, Sequence

from video_merger.filters import _filter_graph
from video_merger.media import MediaError, probe_audio, probe_video
from video_merger.models import (
    AudioMode,
    FitMode,
    InterleaveStrategy,
    MergeError,
    MergeOptions,
    ProgressCallback,
    Segment,
    TrimRange,
)
from video_merger.schedule_plan import save_schedule_plan
from video_merger.scheduler import build_schedule, validate_schedule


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
        log_callback: Callable[[str], None] | None = None,
        schedule: Sequence[Segment] | None = None,
        export_plan: Path | None = None,
    ) -> None:
        if len(inputs) < 2:
            raise MergeError("Provide at least two input videos.")
        if self.options.pip_mode and len(inputs) != 2:
            raise MergeError(
                "Picture-in-picture mode requires exactly two input videos."
            )
        if self.options.pip_mode and schedule is not None:
            raise MergeError(
                "Picture-in-picture mode cannot be combined with a supplied schedule."
            )
        if schedule is not None and self.options.input_order is not None:
            raise MergeError(
                "Input order cannot be combined with a supplied schedule."
            )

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

        if self.options.split_screen:
            unmatched_speeds = set(self.options.file_speeds) - set(resolved_inputs)
            if unmatched_speeds:
                unmatched = ", ".join(
                    str(path) for path in sorted(unmatched_speeds)
                )
                raise MergeError(f"Speed specified for input not provided: {unmatched}.")
        elif self.options.pip_mode:
            unmatched_speeds = set(self.options.file_speeds) - set(resolved_inputs)
            if unmatched_speeds:
                unmatched = ", ".join(
                    str(path) for path in sorted(unmatched_speeds)
                )
                raise MergeError(f"Speed specified for input not provided: {unmatched}.")
        elif schedule is None:
            input_paths = set(resolved_inputs)
            unmatched_paths = set(self.options.file_intervals) - input_paths
            if unmatched_paths:
                unmatched = ", ".join(str(path) for path in sorted(unmatched_paths))
                raise MergeError(
                    f"Interval specified for input not provided: {unmatched}."
                )
            unmatched_trims = set(self.options.file_trims) - input_paths
            if unmatched_trims:
                unmatched = ", ".join(str(path) for path in sorted(unmatched_trims))
                raise MergeError(f"Trim specified for input not provided: {unmatched}.")
            unmatched_speeds = set(self.options.file_speeds) - input_paths
            if unmatched_speeds:
                unmatched = ", ".join(str(path) for path in sorted(unmatched_speeds))
                raise MergeError(f"Speed specified for input not provided: {unmatched}.")
            unmatched_weights = set(self.options.file_weights) - input_paths
            if unmatched_weights:
                unmatched = ", ".join(str(path) for path in sorted(unmatched_weights))
                raise MergeError(
                    f"Weight specified for input not provided: {unmatched}."
                )

        try:
            videos = [
                probe_video(path, self.options.ffprobe) for path in resolved_inputs
            ]
        except MediaError as exc:
            raise MergeError(str(exc)) from exc

        color_adjustments = self.options.resolved_color_adjustments(resolved_inputs)
        if self.options.split_screen:
            per_video_speeds = [
                self.options.file_speeds.get(path, self.options.default_speed)
                for path in resolved_inputs
            ]
            segments: list[Segment] = []
            total_duration = max(
                video.duration / speed
                for video, speed in zip(videos, per_video_speeds)
            )
        elif self.options.pip_mode:
            per_video_speeds = [
                self.options.file_speeds.get(path, self.options.default_speed)
                for path in resolved_inputs
            ]
            segments = []
            total_duration = videos[0].duration / per_video_speeds[0]
        elif schedule is None:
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
            per_video_weights = [
                self.options.file_weights.get(path, 1.0) for path in resolved_inputs
            ]
            segments = build_schedule(
                videos,
                per_video_intervals,
                per_video_trims,
                per_video_speeds,
                self.options.strategy,
                per_video_weights,
                source_order=self.options.resolved_input_order(len(videos)),
            )
        else:
            segments = validate_schedule(videos, schedule)
            per_video_speeds = []
        if (
            export_plan is not None
            and not self.options.split_screen
            and not self.options.pip_mode
        ):
            save_schedule_plan(
                export_plan,
                resolved_inputs,
                segments,
                overwrite=self.options.overwrite,
                output=output,
            )
        if not self.options.split_screen and not self.options.pip_mode:
            total_duration = sum(segment.output_duration for segment in segments)
        width, height = self.options.resolution or (
            max(2, videos[0].width - videos[0].width % 2),
            max(2, videos[0].height - videos[0].height % 2),
        )
        if self.options.preview:
            scale = min(1.0, 480 / max(width, height))
            width = max(2, int(width * scale) - int(width * scale) % 2)
            height = max(2, int(height * scale) - int(height * scale) % 2)
        split_grid = None
        split_positions = None
        if self.options.split_screen:
            split_grid = self.options.resolved_split_grid(
                len(videos),
                width,
                height,
                self.options.split_gap,
            )
            split_positions = self.options.resolved_split_positions(
                resolved_inputs,
                split_grid,
            )
        if self.options.pip_mode:
            pip_width, pip_height = self.options.pip_size or (
                max(2, (width // 4) // 2 * 2),
                max(2, (height // 4) // 2 * 2),
            )
            pip_x, pip_y = self.options.pip_position or (
                max(0, width - pip_width - 16),
                max(0, height - pip_height - 16),
            )
            if pip_x + pip_width > width or pip_y + pip_height > height:
                raise MergeError(
                    "Picture-in-picture overlay must fit within the output dimensions."
                )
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
            fit_mode=self.options.fit_mode,
            split_grid=split_grid,
            video_speeds=(
                per_video_speeds
                if self.options.split_screen or self.options.pip_mode
                else None
            ),
            split_gap=self.options.split_gap,
            split_positions=split_positions,
            pip_mode=self.options.pip_mode,
            pip_size=self.options.pip_size,
            pip_position=self.options.pip_position,
            pip_opacity=self.options.pip_opacity,
            pip_border_color=self.options.pip_border_color,
            pip_border_width=self.options.pip_border_width,
            color_adjustments=color_adjustments,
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
            for input_index, path in enumerate(resolved_inputs):
                if (
                    self.options.split_screen
                    and videos[input_index].duration / per_video_speeds[input_index]
                    < total_duration
                ) or (self.options.pip_mode and input_index == 1):
                    command.extend(["-stream_loop", "-1"])
                command.extend(["-i", str(path)])
            if audio_track is not None and include_audio:
                command.extend(["-stream_loop", "-1", "-i", str(audio_track)])
            command.extend(["-filter_complex_script", str(filter_path), "-map", "[outv]"])
            if include_audio:
                command.extend(["-map", "[outa]"])
            if self.options.split_screen or self.options.pip_mode:
                command.extend(["-t", f"{total_duration:.9f}"])
            command.extend(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    self.options.encoder_preset
                    or ("ultrafast" if self.options.preview else "veryfast"),
                ]
            )
            if self.options.bitrate is not None:
                command.extend(["-b:v", self.options.bitrate])
            else:
                command.extend(
                    ["-crf", "32" if self.options.preview else "20"]
                )
            if include_audio:
                command.extend(
                    ["-c:a", "aac", "-b:a", "96k" if self.options.preview else "192k"]
                )
            if self.options.metadata_title is not None:
                command.extend(["-metadata", f"title={self.options.metadata_title}"])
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
                log_callback,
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
    log_callback: Callable[[str], None] | None = None,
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
                if log_callback is not None:
                    log_callback(line)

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
    strategy: InterleaveStrategy | str = InterleaveStrategy.ROUND_ROBIN,
    file_weights: Mapping[Path, float] | None = None,
    input_order: Sequence[int] | None = None,
    encoder_preset: str | None = None,
    bitrate: str | None = None,
    metadata_title: str | None = None,
    resolution: tuple[int, int] | None = None,
    fit_mode: FitMode | str = FitMode.PAD,
    log_callback: Callable[[str], None] | None = None,
    schedule: Sequence[Segment] | None = None,
    export_plan: Path | None = None,
) -> None:
    options = MergeOptions(
        default_interval=interval,
        file_intervals=file_intervals or {},
        file_trims=file_trims or {},
        default_speed=speed,
        file_speeds=file_speeds or {},
        strategy=strategy,
        file_weights=file_weights or {},
        input_order=input_order,
        encoder_preset=encoder_preset,
        bitrate=bitrate,
        metadata_title=metadata_title,
        resolution=resolution,
        fit_mode=fit_mode,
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
        log_callback=log_callback,
        schedule=schedule,
        export_plan=export_plan,
    )
