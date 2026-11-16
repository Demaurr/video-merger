from __future__ import annotations

import os
import sys

from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

from video_merger.gui.theme import apply_theme


def main(argv: list[str] | None = None) -> int:
    # Qt's FFmpeg backend is very chatty on stderr by default.
    os.environ.setdefault("QT_LOGGING_RULES", "qt.multimedia.ffmpeg*=false")
    QCoreApplication.setOrganizationName("VideoMerger")
    QCoreApplication.setApplicationName("Video Merger")
    app = QApplication(sys.argv if argv is None else argv)
    apply_theme(app)
    from video_merger.gui.window import MainWindow

    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
