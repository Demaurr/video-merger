from __future__ import annotations

import functools
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Mapping, Sequence

from video_merger.encoding import (
    EncoderChoice,
    audio_arguments,
    audio_bitrate_kbps,
    check_container,
    container_arguments,
    format_bitrate,
    pass_plans,
    quality_arguments,
    resolve_encoder,
    software_fallback,
    video_bitrate_for_size,
    wants_two_pass,
)
from video_merger.filters import (
    GraphExtras,
    _filter_graph,
    transitioned_duration,
)
from video_merger.process import run_ffmpeg, start_ffmpeg
from video_merger.media import (
    MediaError,
    VideoInfo,
    measure_loudness,
    probe_audio,
    probe_audio_duration,
    probe_video,
)
from video_merger.models import (
    AudioMode,
    FitMode,
    InterleaveStrategy,
    MAX_TRANSITION_SEGMENTS,
    MergeCancelled,
    MergeError,
    MergeOptions,
    ProgressCallback,
    Segment,
    TrimRange,
)
from video_merger.schedule_plan import _publish_file, save_schedule_plan
from video_merger.scheduler import build_schedule, validate_schedule

# FFmpeg is stopped if its output time stops advancing. Once frames are flowing
# even a 4K picture-in-picture render crawling at 0.02x moves on within seconds,
# so a minute of silence means a wedged process. Before the first frame the
# graph may still be initialising (thousands of segments take ~50 s), so that
# phase gets a much longer allowance. A stalled attempt is retried once because
# FFmpeg occasionally deadlocks when it has to loop an audio input under load.
STALL_TIMEOUT_SECONDS = 60.0
STARTUP_STALL_TIMEOUT_SECONDS = 300.0
STALL_RETRIES = 1


class _FFmpegStalled(MergeError):
    """FFmpeg stayed alive but stopped making progress."""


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
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Merge ``inputs`` into ``output``.

        Setting ``cancel_event`` from any thread stops the merge promptly: the
        FFmpeg process is terminated, every temporary file (including the
        partially written output) is removed, an existing output is left
        untouched, and :class:`MergeCancelled` is raised.
        """
        _raise_if_cancelled(cancel_event)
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
        watermark = self.options.watermark
        if watermark is not None and not watermark.path.is_file():
            raise MergeError(f"Watermark image does not exist: '{watermark.path}'.")
        check_container(self.options.codec, output)
        encoder = resolve_encoder(self.options)
        if encoder.note and log_callback is not None:
            log_callback(encoder.note)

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
            if (
                self.options.transition is not None
                and len(segments) > MAX_TRANSITION_SEGMENTS
            ):
                raise MergeError(
                    f"Transitions support at most {MAX_TRANSITION_SEGMENTS} sections "
                    f"but this merge has {len(segments)}; use a longer interval."
                )
            total_duration = transitioned_duration(segments, self.options.transition)
        width, height, layout = _output_layout(self.options, videos[0])
        split_grid = None
        split_positions = None
        if self.options.split_screen:
            split_grid = layout.resolved_split_grid(
                len(videos),
                width,
                height,
                layout.split_gap,
            )
            split_positions = layout.resolved_split_positions(
                resolved_inputs,
                split_grid,
            )
        if self.options.pip_mode:
            layout.resolved_pip_geometry(
                (videos[1].width, videos[1].height),
                (width, height),
            )
        audio_track_index = (
            len(resolved_inputs)
            if audio_track is not None and not self.options.no_audio
            else None
        )
        include_audio = not self.options.no_audio
        watermark_index = (
            len(resolved_inputs) + (1 if audio_track_index is not None else 0)
            if watermark is not None
            else None
        )
        extras = self._graph_extras(
            resolved_inputs,
            videos,
            watermark_index,
            include_audio,
            cancel_event,
            log_callback,
        )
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
            split_gap=layout.split_gap,
            split_positions=split_positions,
            pip_mode=self.options.pip_mode,
            pip_size=layout.pip_size,
            pip_position=layout.pip_position,
            pip_margin=layout.pip_margin,
            pip_opacity=self.options.pip_opacity,
            pip_border_color=self.options.pip_border_color,
            pip_border_width=layout.pip_border_width,
            color_adjustments=color_adjustments,
            extras=extras,
        )

        temporary_output: Path | None = None
        filter_path: Path | None = None
        pass_dir: Path | None = None
        try:
            output_fd, temporary_name = tempfile.mkstemp(
                prefix=f".{output.stem}.",
                suffix=f".partial{output.suffix}",
                dir=output.parent,
            )
            os.close(output_fd)
            temporary_output = Path(temporary_name)
            _raise_if_cancelled(cancel_event)
            # The filter script is only read by FFmpeg, so keep it out of the
            # user's output folder.
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                suffix=".txt",
                prefix="video-merger-",
                delete=False,
            ) as filter_file:
                filter_file.write(filter_graph)
                filter_path = Path(filter_file.name)

            base = [
                self.options.ffmpeg,
                "-hide_banner",
                "-nostdin",  # never read the terminal / parent's stdin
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
                    base.extend(["-stream_loop", "-1"])
                base.extend(["-i", str(path)])
            if audio_track is not None and include_audio:
                loops = _audio_loop_count(
                    probe_audio_duration(audio_track, self.options.ffprobe),
                    self.options.audio_start
                    + max(0.0, total_duration - self.options.audio_delay),
                )
                if loops:
                    base.extend(["-stream_loop", str(loops)])
                base.extend(["-i", str(audio_track)])
            if watermark is not None:
                base.extend(["-i", str(watermark.path)])
            base.extend(
                [*_filter_script_option(self.options.ffmpeg), str(filter_path), "-map", "[outv]"]
            )
            if include_audio:
                base.extend(["-map", "[outa]"])
            if self.options.split_screen or self.options.pip_mode:
                base.extend(["-t", f"{total_duration:.9f}"])

            def encode(choice: EncoderChoice) -> None:
                commands = self._encode_commands(
                    base,
                    choice,
                    output,
                    temporary_output,
                    total_duration,
                    include_audio,
                    pass_dir,
                )
                for index, (command, discard) in enumerate(commands):
                    self._run_with_retry(
                        command,
                        total_duration,
                        _slice_progress(progress_callback, index, len(commands)),
                        log_callback,
                        cancel_event,
                    )
                    _raise_if_cancelled(cancel_event)

            pass_dir = Path(tempfile.mkdtemp(prefix="video-merger-pass-"))
            try:
                encode(encoder)
            except MergeError as exc:
                if (
                    not encoder.is_hardware
                    or isinstance(exc, MergeCancelled)
                ):
                    raise
                # Hardware encoders fail for reasons a probe cannot see (busy
                # session limits, odd sizes); the CPU always works.
                if log_callback is not None:
                    log_callback(
                        f"Hardware encoder {encoder.name} failed ({exc}); "
                        "retrying on the CPU."
                    )
                encode(software_fallback(self.options))
            _raise_if_cancelled(cancel_event)  # never publish after a cancel
            if not temporary_output.is_file() or temporary_output.stat().st_size == 0:
                raise MergeError("FFmpeg completed without creating a valid output file.")

            _publish_file(temporary_output, output, overwrite=self.options.overwrite)
        except OSError as exc:
            raise MergeError(f"Could not create output '{output}': {exc}") from exc
        finally:
            if filter_path is not None:
                filter_path.unlink(missing_ok=True)
            if pass_dir is not None:
                shutil.rmtree(pass_dir, ignore_errors=True)
            if temporary_output is not None:
                temporary_output.unlink(missing_ok=True)

    def _run_with_retry(
        self,
        command: list[str],
        total_duration: float,
        progress_callback: ProgressCallback | None,
        log_callback: Callable[[str], None] | None,
        cancel_event: threading.Event | None,
    ) -> None:
        for attempt in range(STALL_RETRIES + 1):
            try:
                _run_ffmpeg(
                    command,
                    total_duration,
                    progress_callback,
                    log_callback,
                    cancel_event,
                )
                return
            except _FFmpegStalled:
                if attempt == STALL_RETRIES:
                    raise
                if log_callback is not None:
                    log_callback("FFmpeg stopped responding; retrying once.")

    def _encode_commands(
        self,
        base: list[str],
        choice: EncoderChoice,
        output: Path,
        temporary_output: Path,
        total_duration: float,
        include_audio: bool,
        pass_dir: Path,
    ) -> list[tuple[list[str], bool]]:
        """Full FFmpeg command lines, one per pass: ``(command, is_discarded_pass)``."""
        options = self.options
        bitrate = options.bitrate
        if options.target_size_mb is not None and not options.preview:
            bitrate = format_bitrate(
                video_bitrate_for_size(
                    options.target_size_mb,
                    total_duration,
                    audio_kbps=audio_bitrate_kbps(options.preview),
                    include_audio=include_audio,
                )
            )
        two_pass = (
            wants_two_pass(options, choice) if not options.preview else False
        )
        quality = quality_arguments(options, choice, bitrate=bitrate)
        if options.threads is not None:
            quality += ["-threads", str(options.threads)]
        plans = pass_plans(quality, choice, two_pass, str(pass_dir / "pass"))
        commands: list[tuple[list[str], bool]] = []
        for plan in plans:
            command = [*base, *plan.args]
            if plan.number == 1:
                # Analysis pass: nothing is kept, so skip the real audio encode.
                if include_audio:
                    command += ["-c:a", "pcm_s16le"]
                command += ["-f", "null", os.devnull]
                commands.append((command, True))
                continue
            if include_audio:
                command += audio_arguments(output, options.preview)
            if options.metadata_title is not None:
                command += ["-metadata", f"title={options.metadata_title}"]
            if output.suffix.lower() in {".mp4", ".m4v", ".mov", ".3gp", ".3g2", ".mj2"}:
                command += ["-movflags", "+faststart"]
            command += container_arguments(choice, output)
            command.append(str(temporary_output))
            commands.append((command, False))
        return commands

    def _graph_extras(
        self,
        inputs: Sequence[Path],
        videos: Sequence[VideoInfo],
        watermark_index: int | None,
        include_audio: bool,
        cancel_event: threading.Event | None,
        log_callback: Callable[[str], None] | None,
    ) -> GraphExtras:
        options = self.options
        unknown = set(options.file_captions) - set(inputs)
        if unknown:
            names = ", ".join(str(path) for path in sorted(unknown))
            raise MergeError(f"Caption specified for input not provided: {names}.")
        captions: dict[int, str] = {}
        for index, path in enumerate(inputs):
            text = options.file_captions.get(path)
            if text is None and options.captions:
                text = path.stem
            if text is not None:
                captions[index] = text
        styles = []
        if captions:
            styles.append(options.caption_style)
        if options.title is not None:
            styles.append(options.title.style)
        for style in styles:
            if style.font_file is not None and not style.font_file.is_file():
                raise MergeError(f"Font file does not exist: '{style.font_file}'.")
        gains = None
        if options.loudness_target is not None and include_audio:
            gains = _loudness_gains(
                inputs,
                videos,
                options.loudness_target,
                options.ffmpeg,
                cancel_event,
                log_callback,
            )
        return GraphExtras(
            transition=options.transition,
            audio_crossfade=options.audio_crossfade,
            captions=captions,
            caption_style=options.caption_style,
            title=options.title,
            watermark=options.watermark,
            watermark_index=watermark_index,
            audio_gains=gains,
            ducking=options.ducking,
            loudness_limiter=gains is not None,
        )


MAX_LOUDNESS_GAIN_DB = 30.0


def _loudness_gains(
    inputs: Sequence[Path],
    videos: Sequence[VideoInfo],
    target: float,
    ffmpeg: str,
    cancel_event: threading.Event | None,
    log_callback: Callable[[str], None] | None,
) -> list[float]:
    """Static gain (dB) that brings each input's audio to ``target`` LUFS."""
    unique = list(dict.fromkeys(path for path, video in zip(inputs, videos) if video.has_audio))

    def measure(path: Path) -> float | None:
        _raise_if_cancelled(cancel_event)
        return measure_loudness(path, ffmpeg)

    try:
        with ThreadPoolExecutor(max_workers=max(1, min(4, len(unique)))) as pool:
            measured = dict(zip(unique, pool.map(measure, unique)))
    except MediaError as exc:
        raise MergeError(str(exc)) from exc
    gains = []
    for path in inputs:
        loudness = measured.get(path)
        if loudness is None:
            gains.append(0.0)
            continue
        gain = max(-MAX_LOUDNESS_GAIN_DB, min(MAX_LOUDNESS_GAIN_DB, target - loudness))
        gains.append(gain)
        if log_callback is not None:
            log_callback(f"Loudness {path.name}: {loudness:.1f} LUFS, gain {gain:+.1f} dB")
    return gains


def _slice_progress(
    callback: ProgressCallback | None,
    index: int,
    count: int,
) -> ProgressCallback | None:
    """Report one pass of ``count`` as its share of a single 0..total range."""
    if callback is None or count == 1:
        return callback

    def report(current: float, total: float, speed: str) -> None:
        callback((index * total + current) / count, total, speed)

    return report


PREVIEW_LONG_SIDE = 480


def _output_layout(
    options: MergeOptions,
    first_video: VideoInfo,
) -> tuple[int, int, MergeOptions]:
    """Output width and height, plus the options to lay the picture out with.

    The size defaults to the first input's, rounded down to even pixels because
    H.264 cannot encode odd dimensions. A preview is shrunk so its long side is
    at most ``PREVIEW_LONG_SIDE``; the returned options have their pixel
    measurements (picture-in-picture box, split gap) shrunk by the same factor.
    """
    width, height = options.resolution or (
        max(2, first_video.width - first_video.width % 2),
        max(2, first_video.height - first_video.height % 2),
    )
    if not options.preview:
        return width, height, options
    scale = min(1.0, PREVIEW_LONG_SIDE / max(width, height))
    return (
        max(2, int(width * scale) // 2 * 2),
        max(2, int(height * scale) // 2 * 2),
        options.scaled_layout(scale),
    )


@functools.lru_cache(maxsize=None)
def _filter_script_option(ffmpeg: str) -> tuple[str, ...]:
    """The FFmpeg option that reads the filter graph from a file.

    The graph can be far too long for the command line (thousands of sections),
    so it is passed as a file. FFmpeg 7 spells that ``-/filter_complex`` and
    deprecates ``-filter_complex_script``, which older builds still need. One
    quick run without inputs tells the two apart: an old build rejects the new
    spelling as an unrecognized option, a new one tries to read the file.
    """
    try:
        result = run_ffmpeg(
            [ffmpeg, "-hide_banner", "-/filter_complex", os.devnull, "-f", "null", "-"],
            timeout=30,
        )
    except MediaError:
        return ("-filter_complex_script",)
    if "unrecognized option" in result.stderr.lower():
        return ("-filter_complex_script",)
    return ("-/filter_complex",)


def _same_path(first: Path, second: Path) -> bool:
    return os.path.normcase(str(first.resolve())) == os.path.normcase(
        str(second.resolve())
    )


def _audio_loop_count(track_duration: float | None, needed: float) -> int:
    """How many times FFmpeg must repeat an audio track to cover ``needed`` seconds.

    0 when the track is already long enough (the common case: no looping, so no
    endless input stream for FFmpeg to juggle); -1 (loop forever) only when the
    length is unknown.
    """
    if track_duration is None:
        return -1
    if track_duration >= needed + 0.25:
        return 0
    return max(1, math.ceil(needed / track_duration))


def _raise_if_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise MergeCancelled("The merge was cancelled.")


def _stop_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()


def _preview_output_path(output: Path) -> Path:
    return output.with_name(f"{output.stem}_preview{output.suffix}")


def _run_ffmpeg(
    command: list[str],
    total_duration: float,
    progress_callback: ProgressCallback | None,
    log_callback: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> None:
    _raise_if_cancelled(cancel_event)
    try:
        process = start_ffmpeg([*command, "-progress", "pipe:1", "-nostats"])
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
    finished = threading.Event()
    stalled = threading.Event()
    best_time = [-1.0]
    last_advance = [time.monotonic()]

    def watch() -> None:
        # Polls so a cancel is honoured even while FFmpeg is silent, and so a
        # wedged FFmpeg (alive, but its output time no longer advancing) is stopped.
        while not finished.is_set():
            if cancel_event is not None and cancel_event.wait(0.1):
                _stop_process(process)
                return
            if cancel_event is None:
                finished.wait(0.1)
            limit = (
                STALL_TIMEOUT_SECONDS if best_time[0] > 0 else STARTUP_STALL_TIMEOUT_SECONDS
            )
            if time.monotonic() - last_advance[0] > limit:
                stalled.set()
                _stop_process(process)
                return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()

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
            if current_time > best_time[0]:
                best_time[0] = current_time
                last_advance[0] = time.monotonic()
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
        finished.set()
        stderr_thread.join()
        watcher.join(timeout=5)
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()

    _raise_if_cancelled(cancel_event)
    if stalled.is_set():
        raise _FFmpegStalled(
            "FFmpeg stopped making progress and was stopped. No output was written."
        )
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
    cancel_event: threading.Event | None = None,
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
        cancel_event=cancel_event,
    )
