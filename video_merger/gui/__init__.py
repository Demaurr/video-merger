"""PySide6 desktop interface for Video Merger."""

from __future__ import annotations

import sys

_MISSING_PYSIDE = (
    "The Video Merger desktop app needs PySide6, which is not installed.\n\n"
    'Install it with:  pip install "video-merger[gui]"'
)


def main(argv: list[str] | None = None) -> int:
    """Entry point of the ``video-merger-gui`` command.

    PySide6 is an optional dependency, so it is imported here rather than at
    package import time, and a missing install is reported instead of raising.
    """
    try:
        from video_merger.gui.app import main as run_app
    except ModuleNotFoundError as exc:
        if exc.name is None or exc.name.split(".")[0] != "PySide6":
            raise
        _report_missing_pyside()
        return 1
    return run_app(argv)


def _report_missing_pyside() -> None:
    if sys.stderr is not None:
        print(_MISSING_PYSIDE, file=sys.stderr)
        return
    # Started through the windowed launcher (pythonw): there is no console to
    # print to, so use a native message box.
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, _MISSING_PYSIDE, "Video Merger", 0x10)
