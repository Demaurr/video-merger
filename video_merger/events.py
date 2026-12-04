"""Machine-readable progress: one JSON object per line.

This is what ``video-merger --progress-json`` writes to standard output, and
it can be used from Python too, to give another program the same stream::

    events = JsonEvents(sys.stdout)
    events.start(inputs=["a.mp4", "b.mp4"], output="out.mp4")
    VideoMerger(options).merge(..., progress_callback=events.progress)
    events.done(output="out.mp4")

Every line is a complete JSON document with ``"schema": 1`` and an
``"event"`` name:

``start``      a merge is beginning (``inputs``, ``output``)
``progress``   ``percent`` 0-100, ``seconds`` / ``total_seconds`` of output,
               ``speed`` (a number such as 2.1, or null), ``eta_seconds``
``log``        an FFmpeg warning or message (``message``)
``retry``      an attempt failed and will be repeated (``message``)
``done``       finished (``output``, ``seconds`` taken)
``error``      failed (``message``)
``cancelled``  stopped on request
``batch_start`` / ``batch_done``  around a batch (``jobs``, ``workers`` /
               ``summary``)

In a batch, per-job events also carry ``job`` (1-based position) and ``id``.
Lines use ASCII-only escapes, so they survive any console encoding.
New fields may be added to events; existing ones keep their meaning.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
from typing import Any, TextIO

SCHEMA_VERSION = 1


def parse_speed(text: str) -> float | None:
    """FFmpeg's ``speed`` text (``"2.1x"``) as a number, or ``None``."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)x\s*", text or "")
    return float(match[1]) if match else None


def _clean(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


class JsonEvents:
    """Thread-safe writer of the event stream (parallel jobs share one)."""

    def __init__(self, stream: TextIO, *, min_interval: float = 0.25) -> None:
        self._stream = stream
        self._lock = threading.Lock()
        self._min_interval = min_interval
        self._last: dict[Any, float] = {}
        self._started: dict[Any, float] = {}

    def emit(self, event: str, **fields: Any) -> None:
        document = {"schema": SCHEMA_VERSION, "event": event}
        document.update({key: _clean(value) for key, value in fields.items() if value is not None or key == "speed"})
        line = json.dumps(document, ensure_ascii=True, separators=(",", ":"))
        with self._lock:
            try:
                self._stream.write(line + "\n")
                self._stream.flush()
            except (OSError, ValueError):
                pass  # a closed pipe must not take the merge down with it

    def start(self, *, job: int | None = None, **fields: Any) -> None:
        self._started[job] = time.monotonic()
        self.emit("start", job=job, **fields)

    def progress(self, current: float, total: float, speed: str = "", *, job: int | None = None, **fields: Any) -> None:
        """A ``ProgressCallback``; pass ``job=`` through ``functools.partial`` in a batch."""
        now = time.monotonic()
        finished = total > 0 and current >= total
        with self._lock:
            if not finished and now - self._last.get(job, -1e9) < self._min_interval:
                return
            self._last[job] = now
        fraction = min(1.0, max(0.0, current / total)) if total > 0 else 0.0
        elapsed = now - self._started.get(job, now)
        eta = elapsed * (1 - fraction) / fraction if fraction > 0.02 and elapsed > 0 else None
        self.emit(
            "progress",
            job=job,
            percent=round(fraction * 100, 2),
            seconds=round(current, 3),
            total_seconds=round(total, 3),
            speed=parse_speed(speed),
            eta_seconds=None if eta is None else round(eta, 2),
            **fields,
        )

    def log(self, message: str, *, job: int | None = None, **fields: Any) -> None:
        self.emit("log", job=job, message=message, **fields)

    def done(self, *, job: int | None = None, **fields: Any) -> None:
        started = self._started.get(job)
        seconds = None if started is None else round(time.monotonic() - started, 2)
        self.emit("done", job=job, seconds=seconds, **fields)

    def error(self, message: str, *, job: int | None = None, **fields: Any) -> None:
        self.emit("error", job=job, message=message, **fields)

    def cancelled(self, *, job: int | None = None, **fields: Any) -> None:
        self.emit("cancelled", job=job, **fields)
