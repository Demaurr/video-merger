"""Dialog for watching a draft render before committing to the real one."""

from __future__ import annotations

import shutil
from pathlib import Path

from PySide6.QtCore import QUrl, Qt
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSlider,
    QVBoxLayout,
)

from video_merger.gui.widgets import fmt_time, hint


class PreviewDialog(QDialog):
    """Plays a draft file. ``choice`` is ``"final"`` or ``"discard"`` after closing."""

    def __init__(self, path: Path, target_name: str, parent=None) -> None:
        super().__init__(parent)
        self.path = path
        self.choice = "discard"
        self.setWindowTitle("Preview")
        self.resize(900, 620)

        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        self.video = QVideoWidget()
        self.video.setStyleSheet("background:#0b0d10;")
        self.player.setVideoOutput(self.video)

        self.play_button = QPushButton("⏸")
        self.play_button.setFixedWidth(42)
        self.slider = QSlider(Qt.Horizontal)
        self.time_label = QLabel("0:00.00 / 0:00.00")
        self.time_label.setObjectName("muted")

        save = QPushButton("Save draft copy…")
        discard = QPushButton("Discard")
        final = QPushButton(f"Render full quality  →  {target_name}")
        final.setObjectName("primary")

        transport = QHBoxLayout()
        transport.addWidget(self.play_button)
        transport.addWidget(self.slider, 1)
        transport.addWidget(self.time_label)
        actions = QHBoxLayout()
        actions.addWidget(save)
        actions.addStretch(1)
        actions.addWidget(discard)
        actions.addWidget(final)

        layout = QVBoxLayout(self)
        layout.addWidget(self.video, 1)
        layout.addLayout(transport)
        layout.addWidget(hint("This is a quick, lower-resolution draft. Nothing has been "
                              "written to your output location yet."))
        layout.addLayout(actions)

        self.play_button.clicked.connect(self._toggle)
        self.slider.sliderMoved.connect(self.player.setPosition)
        self.player.positionChanged.connect(self._position)
        self.player.durationChanged.connect(self._duration)
        self.player.playbackStateChanged.connect(
            lambda s: self.play_button.setText("⏸" if s == QMediaPlayer.PlayingState else "▶"))
        self.player.mediaStatusChanged.connect(self._status)
        save.clicked.connect(self._save_copy)
        discard.clicked.connect(self.reject)
        final.clicked.connect(self._render_final)

        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.player.play()

    def _toggle(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def _position(self, ms: int) -> None:
        if not self.slider.isSliderDown():
            self.slider.setValue(ms)
        self.time_label.setText(
            f"{fmt_time(ms / 1000)} / {fmt_time(self.player.duration() / 1000)}")

    def _duration(self, ms: int) -> None:
        self.slider.setRange(0, ms)

    def _status(self, status) -> None:
        if status == QMediaPlayer.EndOfMedia:  # rewind so Play watches it again
            self.player.setPosition(0)
            self.player.pause()

    def _save_copy(self) -> None:
        chosen, _ = QFileDialog.getSaveFileName(
            self, "Save draft copy", "draft.mp4", "MP4 video (*.mp4)")
        if chosen:
            try:
                shutil.copyfile(self.path, chosen)
            except OSError as exc:
                QMessageBox.warning(self, "Save draft copy", str(exc))

    def _render_final(self) -> None:
        self.choice = "final"
        self.accept()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Space:
            self._toggle()
        else:
            super().keyPressEvent(event)

    def done(self, result: int) -> None:
        # Release the file so the temporary folder can be deleted on Windows.
        self.player.stop()
        self.player.setSource(QUrl())
        super().done(result)
