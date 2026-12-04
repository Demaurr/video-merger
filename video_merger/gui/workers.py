"""Background tasks so the UI thread never blocks on FFmpeg."""

from __future__ import annotations

import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import QObject, QRunnable, QThread, Signal
from PySide6.QtGui import QImage

from video_merger.cli import _format_merge_info
from video_merger.encoding import detect_hardware_encoders
from video_merger.gui.job import Job
from video_merger.media import MediaError, probe_video
from video_merger.merge import VideoMerger
from video_merger.models import MergeCancelled, Segment
from video_merger.tools import extract_frame


class _TaskSignals(QObject):
    probed = Signal(str, object)
    probe_failed = Signal(str, str)
    thumbnail = Signal(str, QImage)


class ProbeTask(QRunnable):
    """Reads metadata and grabs a thumbnail for one video."""

    def __init__(self, path: Path, ffmpeg: str, ffprobe: str, signals: _TaskSignals) -> None:
        super().__init__()
        self.path, self.ffmpeg, self.ffprobe, self.signals = path, ffmpeg, ffprobe, signals

    def run(self) -> None:
        key = str(self.path)
        try:
            info = probe_video(self.path, self.ffprobe)
        except MediaError as exc:
            self.signals.probe_failed.emit(key, str(exc))
            return
        except Exception as exc:  # never let a worker thread die silently
            self.signals.probe_failed.emit(key, str(exc))
            return
        self.signals.probed.emit(key, info)
        at = min(1.0, info.duration / 3) if info.duration else 0.0
        try:
            data = extract_frame(self.path, at, max_width=480, ffmpeg=self.ffmpeg, timeout=25)
        except MediaError:
            return
        image = QImage.fromData(data, "PNG")
        if not image.isNull():
            self.signals.thumbnail.emit(key, image)


class RenderWorker(QThread):
    progress = Signal(float, str)
    log = Signal(str)
    succeeded = Signal(str)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, job: Job, schedule: tuple[Segment, ...] | None, parent=None) -> None:
        super().__init__(parent)
        self.job, self.schedule = job, schedule
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        """Ask the engine to stop; FFmpeg is terminated and temp files removed."""
        self._cancel_event.set()

    def run(self) -> None:
        job = self.job
        handle = None
        try:
            handle = job.log_file.open("w", encoding="utf-8") if job.log_file else None

            def on_log(message: str) -> None:
                line = message.rstrip()
                self.log.emit(line)
                if handle is not None:
                    handle.write(line + "\n")
                    handle.flush()

            def on_progress(current: float, total: float, message: str) -> None:
                self.progress.emit(current / total if total else 0.0, message)

            options = job.options
            if self.schedule is not None and options.input_order is not None:
                # The schedule already plays the videos in that order, and the
                # engine refuses an explicit order next to a schedule.
                options = replace(options, input_order=None)
            VideoMerger(options).merge(
                job.inputs,
                job.output,
                progress_callback=on_progress,
                log_callback=on_log,
                schedule=self.schedule,
                export_plan=job.export_plan,
                cancel_event=self._cancel_event,
            )
        except MergeCancelled:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc))
        else:
            self.succeeded.emit(str(job.actual_output))
        finally:
            if handle is not None:
                handle.close()


class HardwareWorker(QThread):
    """Finds which graphics-card encoders work, without freezing the window."""

    found = Signal(object)  # {HwAccel: [VideoCodec, ...]}

    def __init__(self, ffmpeg: str, parent=None) -> None:
        super().__init__(parent)
        self.ffmpeg = ffmpeg

    def run(self) -> None:
        try:
            result = detect_hardware_encoders(self.ffmpeg)
        except Exception:
            result = {}
        self.found.emit(result)


class InspectWorker(QThread):
    report = Signal(str)
    failed = Signal(str)

    def __init__(self, job: Job, schedule: tuple[Segment, ...] | None, parent=None) -> None:
        super().__init__(parent)
        self.job, self.schedule = job, schedule

    def run(self) -> None:
        job, options = self.job, self.job.options
        args = SimpleNamespace(
            inputs=job.inputs,
            output=job.output,
            import_plan=job.import_plan,
            export_plan=None,
            trim=list(options.file_trims.items()),
            weight=list(options.file_weights.items()),
            file_interval=list(options.file_intervals.items()),
            interval=options.default_interval,
            strategy=options.strategy.value,
            clip=job.schedule is not None,
        )
        try:
            text = _format_merge_info(
                args,
                options,
                dict(options.file_intervals),
                {p: list(r) for p, r in options.file_trims.items()},
                dict(options.file_speeds),
                dict(options.file_weights),
                self.schedule,
                None,
            )
        except Exception as exc:
            self.failed.emit(str(exc))
        else:
            self.report.emit(text)


def new_task_signals() -> _TaskSignals:
    return _TaskSignals()
