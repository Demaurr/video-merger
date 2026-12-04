"""A job queue for running many merges, one after another or in parallel.

Meant for other programs as much as for the command line::

    from video_merger import BatchQueue, MergeOptions

    with BatchQueue(max_workers=2, max_attempts=2) as queue:
        queue.add(["a.mp4", "b.mp4"], "ab.mp4", MergeOptions(overwrite=True))
        queue.add(["c.mp4", "d.mp4"], "cd.mp4", MergeOptions(overwrite=True))
        queue.wait()
    print(queue.summary())

The queue is thread-based because the work happens in FFmpeg subprocesses.
All methods are safe to call from any thread, and listeners (``on_event``) are
called from worker threads, so GUI code should hand events to its own thread.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Sequence

from video_merger.engine import VideoMerger, _preview_output_path
from video_merger.models import MergeCancelled, MergeError, MergeOptions, Segment

LOG_LINES_KEPT = 200
PROGRESS_EVENT_INTERVAL = 0.2  # seconds between "progress" events per job


class JobState(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


_FINISHED = (JobState.DONE, JobState.FAILED, JobState.CANCELLED)


@dataclass(eq=False)
class BatchJob:
    """One merge to run. ``state`` and the fields below it are managed by the queue."""

    inputs: list[Path]
    output: Path
    options: MergeOptions = field(default_factory=MergeOptions)
    schedule: Sequence[Segment] | None = None
    export_plan: Path | None = None
    name: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    state: JobState = JobState.PENDING
    error: str | None = None
    attempts: int = 0
    progress: float = 0.0
    speed: str = ""
    started_at: float | None = None
    finished_at: float | None = None
    log: list[str] = field(default_factory=list)
    _cancel: threading.Event = field(default_factory=threading.Event, repr=False)

    def __post_init__(self) -> None:
        self.inputs = [Path(path) for path in self.inputs]
        self.output = Path(self.output)
        if not self.name:
            self.name = self.output.name

    @property
    def actual_output(self) -> Path:
        """Where the file lands (a preview gets a ``_preview`` suffix)."""
        resolved = self.output.expanduser().resolve()
        return _preview_output_path(resolved) if self.options.preview else resolved

    @property
    def elapsed(self) -> float | None:
        if self.started_at is None:
            return None
        return (self.finished_at or time.monotonic()) - self.started_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "inputs": [str(path) for path in self.inputs],
            "output": str(self.actual_output),
            "state": self.state.value,
            "error": self.error,
            "attempts": self.attempts,
            "progress": round(self.progress, 4),
            "seconds": None if self.elapsed is None else round(self.elapsed, 2),
        }


@dataclass(frozen=True)
class JobEvent:
    """What a listener is told. ``kind`` is one of: added, removed, moved,
    started, progress, log, retrying, done, failed, cancelled, requeued,
    paused, resumed, idle."""

    kind: str
    job: BatchJob | None = None
    message: str = ""


MergerFactory = Callable[[MergeOptions], Any]


class BatchQueue:
    def __init__(
        self,
        max_workers: int = 1,
        *,
        max_attempts: int = 1,
        stop_on_failure: bool = False,
        on_event: Callable[[JobEvent], None] | None = None,
        paused: bool = False,
        merger_factory: MergerFactory = VideoMerger,
    ) -> None:
        if not isinstance(max_workers, int) or isinstance(max_workers, bool) or not 1 <= max_workers <= 64:
            raise MergeError("Workers must be a whole number from 1 to 64.")
        if not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or not 1 <= max_attempts <= 20:
            raise MergeError("Attempts must be a whole number from 1 to 20.")
        self.max_workers = max_workers
        self.max_attempts = max_attempts
        self.stop_on_failure = stop_on_failure
        self._listeners: list[Callable[[JobEvent], None]] = [on_event] if on_event else []
        self._factory = merger_factory
        self._jobs: list[BatchJob] = []
        self._cond = threading.Condition(threading.RLock())
        self._paused = paused
        self._closed = False
        self._threads: list[threading.Thread] = []

    # ---- events -------------------------------------------------------
    def subscribe(self, listener: Callable[[JobEvent], None]) -> None:
        with self._cond:
            self._listeners.append(listener)

    def _emit(self, kind: str, job: BatchJob | None = None, message: str = "") -> None:
        with self._cond:
            listeners = list(self._listeners)
        event = JobEvent(kind, job, message)
        for listener in listeners:
            try:
                listener(event)
            except Exception:  # a broken listener must not kill a worker
                pass

    # ---- building the queue -------------------------------------------
    def add(
        self,
        inputs: Sequence[Path] | BatchJob,
        output: Path | None = None,
        options: MergeOptions | None = None,
        *,
        schedule: Sequence[Segment] | None = None,
        export_plan: Path | None = None,
        name: str = "",
    ) -> BatchJob:
        """Queue a merge (or an already built :class:`BatchJob`) and return it."""
        if isinstance(inputs, BatchJob):
            job = inputs
        else:
            if output is None:
                raise MergeError("A queued job needs an output path.")
            job = BatchJob(
                list(inputs), output, options or MergeOptions(),
                schedule=schedule, export_plan=export_plan, name=name,
            )
        with self._cond:
            if self._closed:
                raise MergeError("The queue has been shut down.")
            if any(existing is job for existing in self._jobs):
                raise MergeError("That job is already in the queue.")
            target = _same_key(job.actual_output)
            for existing in self._jobs:
                if existing.state in (JobState.PENDING, JobState.RUNNING) and (
                    _same_key(existing.actual_output) == target
                ):
                    raise MergeError(
                        f"Another queued job already writes '{job.actual_output}'."
                    )
            self._jobs.append(job)
            self._start_workers()
            self._cond.notify_all()
        self._emit("added", job)
        return job

    def add_many(self, jobs: Sequence[BatchJob]) -> list[BatchJob]:
        return [self.add(job) for job in jobs]

    def jobs(self) -> list[BatchJob]:
        """The jobs in queue order (the live objects; treat them as read-only)."""
        with self._cond:
            return list(self._jobs)

    def get(self, job_id: str) -> BatchJob:
        with self._cond:
            return self._find(job_id)

    def _find(self, job_id: str) -> BatchJob:
        for job in self._jobs:
            if job.id == job_id:
                return job
        raise MergeError(f"No job with id '{job_id}'.")

    def remove(self, job_id: str) -> None:
        with self._cond:
            job = self._find(job_id)
            if job.state is JobState.RUNNING:
                raise MergeError("Cancel a running job before removing it.")
            self._jobs.remove(job)
            self._cond.notify_all()
        self._emit("removed", job)

    def clear_finished(self) -> int:
        with self._cond:
            finished = [job for job in self._jobs if job.state in _FINISHED]
            for job in finished:
                self._jobs.remove(job)
            self._cond.notify_all()
        for job in finished:
            self._emit("removed", job)
        return len(finished)

    def move(self, job_id: str, index: int) -> None:
        """Put a waiting job at ``index`` (0 runs next among waiting jobs)."""
        with self._cond:
            job = self._find(job_id)
            if job.state is not JobState.PENDING:
                raise MergeError("Only waiting jobs can be reordered.")
            self._jobs.remove(job)
            self._jobs.insert(max(0, min(index, len(self._jobs))), job)
            self._cond.notify_all()
        self._emit("moved", job)

    def move_up(self, job_id: str) -> None:
        with self._cond:
            self.move(job_id, self._jobs.index(self._find(job_id)) - 1)

    def move_down(self, job_id: str) -> None:
        with self._cond:
            self.move(job_id, self._jobs.index(self._find(job_id)) + 1)

    # ---- control ------------------------------------------------------
    def pause(self) -> None:
        """Stop starting new jobs; running ones finish."""
        with self._cond:
            self._paused = True
        self._emit("paused")

    def resume(self) -> None:
        with self._cond:
            self._paused = False
            self._cond.notify_all()
        self._emit("resumed")

    @property
    def paused(self) -> bool:
        return self._paused

    def cancel(self, job_id: str) -> None:
        with self._cond:
            job = self._find(job_id)
            if job.state is JobState.PENDING:
                self._finish(job, JobState.CANCELLED, "Cancelled before it started.")
            elif job.state is JobState.RUNNING:
                job._cancel.set()
                return
            else:
                return
        self._emit("cancelled", job)

    def cancel_all(self) -> None:
        with self._cond:
            ids = [job.id for job in self._jobs if job.state in (JobState.PENDING, JobState.RUNNING)]
        for job_id in ids:
            self.cancel(job_id)

    def retry(self, job_id: str) -> None:
        """Put a failed or cancelled job back in the queue (at its place)."""
        with self._cond:
            job = self._find(job_id)
            if job.state not in (JobState.FAILED, JobState.CANCELLED):
                raise MergeError("Only failed or cancelled jobs can be retried.")
            target = _same_key(job.actual_output)
            if any(
                other is not job
                and other.state in (JobState.PENDING, JobState.RUNNING)
                and _same_key(other.actual_output) == target
                for other in self._jobs
            ):
                raise MergeError(f"Another queued job already writes '{job.actual_output}'.")
            job.state = JobState.PENDING
            job.error = None
            job.attempts = 0
            job.progress = 0.0
            job.speed = ""
            job.finished_at = None
            job._cancel = threading.Event()
            self._start_workers()
            self._cond.notify_all()
        self._emit("requeued", job)

    def retry_failed(self) -> int:
        with self._cond:
            ids = [job.id for job in self._jobs if job.state is JobState.FAILED]
        for job_id in ids:
            self.retry(job_id)
        return len(ids)

    def wait(self, timeout: float | None = None) -> bool:
        """Block until nothing is running and nothing can start. ``True`` if idle."""
        with self._cond:
            return self._cond.wait_for(self._is_idle, timeout)

    def _is_idle(self) -> bool:
        if any(job.state is JobState.RUNNING for job in self._jobs):
            return False
        if self._closed or self._paused:
            return True
        return not any(job.state is JobState.PENDING for job in self._jobs)

    def shutdown(self, *, cancel: bool = True, timeout: float | None = 30) -> None:
        """Stop the workers. Running jobs are cancelled unless ``cancel=False``."""
        with self._cond:
            if cancel:
                for job in self._jobs:
                    if job.state is JobState.RUNNING:
                        job._cancel.set()
            self._closed = True
            self._cond.notify_all()
            threads = list(self._threads)
        if cancel:
            self.cancel_all()
        for thread in threads:
            thread.join(timeout)

    def __enter__(self) -> BatchQueue:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.shutdown(cancel=exc_info[0] is not None)

    def summary(self) -> dict[str, int]:
        with self._cond:
            counts = {state.value: 0 for state in JobState}
            for job in self._jobs:
                counts[job.state.value] += 1
        return counts

    # ---- workers ------------------------------------------------------
    def _start_workers(self) -> None:
        # Called with the lock held.
        while len(self._threads) < self.max_workers:
            thread = threading.Thread(
                target=self._worker, name=f"video-merger-worker-{len(self._threads)}", daemon=True
            )
            self._threads.append(thread)
            thread.start()

    def _next_job(self) -> BatchJob | None:
        with self._cond:
            while True:
                if self._closed:
                    return None
                if not self._paused:
                    job = next(
                        (candidate for candidate in self._jobs if candidate.state is JobState.PENDING),
                        None,
                    )
                    if job is not None:
                        job.state = JobState.RUNNING
                        job.attempts += 1
                        job.error = None
                        job.progress = 0.0
                        job.speed = ""
                        job.started_at = time.monotonic()
                        job.finished_at = None
                        if job.attempts == 1 or job._cancel.is_set():
                            job._cancel = threading.Event()
                        return job
                self._cond.wait()

    def _finish(self, job: BatchJob, state: JobState, error: str | None = None) -> None:
        # Called with the lock held.
        job.state = state
        job.error = error
        job.finished_at = time.monotonic()
        if state is JobState.DONE:
            job.progress = 1.0
        self._cond.notify_all()

    def _worker(self) -> None:
        while True:
            job = self._next_job()
            if job is None:
                return
            self._emit("started", job)
            self._execute(job)
            with self._cond:
                if not any(j.state in (JobState.PENDING, JobState.RUNNING) for j in self._jobs):
                    idle = True
                else:
                    idle = False
            if idle:
                self._emit("idle")

    def _job_options(self, job: BatchJob) -> MergeOptions:
        options = job.options
        if self.max_workers > 1 and options.threads is None:
            # Parallel encodes share the CPU; without a cap each one spawns a
            # thread per core and they thrash.
            share = max(1, (os.cpu_count() or 1) // self.max_workers)
            options = replace(options, threads=min(256, share))
        return options

    def _execute(self, job: BatchJob) -> None:
        last_emit = [0.0]

        def on_progress(current: float, total: float, speed: str) -> None:
            job.progress = min(1.0, current / total) if total else 0.0
            job.speed = speed
            now = time.monotonic()
            if now - last_emit[0] >= PROGRESS_EVENT_INTERVAL:
                last_emit[0] = now
                self._emit("progress", job)

        def on_log(message: str) -> None:
            job.log.append(message)
            del job.log[:-LOG_LINES_KEPT]
            self._emit("log", job, message)

        error: str | None = None
        cancelled = False
        try:
            options = self._job_options(job)
            self._factory(options).merge(
                job.inputs,
                job.output,
                progress_callback=on_progress,
                log_callback=on_log,
                schedule=job.schedule,
                export_plan=job.export_plan,
                cancel_event=job._cancel,
            )
        except MergeCancelled:
            cancelled = True
        except MergeError as exc:
            error = str(exc)
        except Exception as exc:  # a worker thread must never die with a job unfinished
            error = f"{type(exc).__name__}: {exc}"

        skipped: list[BatchJob] = []
        with self._cond:
            if cancelled:
                self._finish(job, JobState.CANCELLED, "Cancelled.")
                kind = "cancelled"
            elif error is None:
                self._finish(job, JobState.DONE)
                kind = "done"
            elif job.attempts < self.max_attempts and not job._cancel.is_set() and not self._closed:
                job.state = JobState.PENDING
                job.error = error
                kind = "retrying"
                self._cond.notify_all()
            else:
                self._finish(job, JobState.FAILED, error)
                kind = "failed"
                if self.stop_on_failure:
                    skipped = [j for j in self._jobs if j.state is JobState.PENDING]
                    for other in skipped:
                        self._finish(other, JobState.CANCELLED, "Skipped after an earlier failure.")
        self._emit(kind, job, error or "")
        for other in skipped:
            self._emit("cancelled", other)


def _same_key(path: Path) -> str:
    return os.path.normcase(str(path))


def run_batch(
    jobs: Sequence[BatchJob],
    *,
    max_workers: int = 1,
    max_attempts: int = 1,
    stop_on_failure: bool = False,
    on_event: Callable[[JobEvent], None] | None = None,
    merger_factory: MergerFactory = VideoMerger,
) -> list[BatchJob]:
    """Run ``jobs`` to completion and return them with their final state."""
    queue = BatchQueue(
        max_workers,
        max_attempts=max_attempts,
        stop_on_failure=stop_on_failure,
        on_event=on_event,
        paused=True,
        merger_factory=merger_factory,
    )
    try:
        queue.add_many(jobs)
        queue.resume()
        queue.wait()
    except BaseException:
        queue.shutdown(cancel=True)
        raise
    queue.shutdown(cancel=False)
    return list(jobs)
