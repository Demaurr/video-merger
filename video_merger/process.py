"""The one place that starts FFmpeg and ffprobe.

Every child process the library runs goes through here, so the flags that
matter live in a single spot: no console window on Windows (``NO_WINDOW``),
no inherited stdin, forgiving text decoding, and a timeout where a caller
wants one. A new feature that needs FFmpeg should call these helpers rather
than ``subprocess`` directly; ``tests/test_no_window.py`` enforces that.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Sequence

# Keeps ffmpeg/ffprobe from flashing a console window on Windows (0 elsewhere).
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class MediaError(Exception):
    """Raised when an input file cannot be used, or FFmpeg cannot be run."""


def _name(command: Sequence[object]) -> str:
    return Path(str(command[0])).stem or "FFmpeg"


def run_ffmpeg(
    command: Sequence[object],
    *,
    timeout: float | None = None,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """Run ``command`` to completion and return the finished process.

    ``text=False`` returns ``stdout`` as bytes (for image or media data). A
    non-zero exit status is *not* an error here, because callers read FFmpeg's
    messages to decide what it means; failing to start, or running past
    ``timeout``, raises :class:`MediaError`.
    """
    try:
        return subprocess.run(
            [str(part) for part in command],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=text,
            encoding="utf-8" if text else None,
            errors="replace" if text else None,
            timeout=timeout,
            check=False,
            creationflags=NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaError(
            f"{_name(command)} did not finish within {timeout:g} seconds."
        ) from exc
    except OSError as exc:
        raise MediaError(f"Could not run {_name(command)}: {exc}") from exc


# ffprobe is started exactly the same way.
run_ffprobe = run_ffmpeg


def start_ffmpeg(command: Sequence[object]) -> subprocess.Popen:
    """Start ``command`` with line-buffered UTF-8 pipes for progress reading.

    The caller owns the process: it must read both pipes and stop it. Raises
    :class:`OSError` if the program cannot be started.
    """
    return subprocess.Popen(
        [str(part) for part in command],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=NO_WINDOW,
    )
