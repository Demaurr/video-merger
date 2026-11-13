"""Hardware-accelerated clip preview built on QtMultimedia."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QUrl, Qt, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStackedLayout,
    QVBoxLayout,
    QWidget,
)

from video_merger.gui.widgets import SeekBar, fmt_time


class PlayerPane(QWidget):
    """Video surface, scrubber, frame stepping and in/out trim marks."""

    rangeAdded = Signal(float, float)

    def __init__(self) -> None:
        super().__init__()
        self.fps = 30.0
        self.duration = 0.0
        self.path: Path | None = None

        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.audio.setVolume(0.6)
        self.player.setAudioOutput(self.audio)
        self.video = QVideoWidget()
        self.video.setStyleSheet("background:#0b0d10;")
        self.video.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.player.setVideoOutput(self.video)

        self.message = QLabel("Add videos to get started.\nDrop files anywhere in this window.")
        self.message.setAlignment(Qt.AlignCenter)
        self.message.setObjectName("muted")
        self.message.setStyleSheet("background:#0b0d10;")
        self.message.setWordWrap(True)

        surface = QWidget()
        self._stack = QStackedLayout(surface)
        self._stack.addWidget(self.message)
        self._stack.addWidget(self.video)

        self.play_button = QPushButton("▶")
        self.play_button.setObjectName("icon")
        self.play_button.setFixedWidth(34)
        self.play_button.setToolTip("Play / pause (Space)")
        self.time_label = QLabel("0:00.00 / 0:00.00")
        self.time_label.setObjectName("muted")
        self.seek = SeekBar()
        self.seek.setToolTip("Click to jump · drag the empty track to select a section · "
                             "drag the handles to adjust · right-click to clear")
        back = self._tool("‹", "Back one frame (←)")
        forward = self._tool("›", "Forward one frame (→)")
        self.mark_in = self._tool("In", "Set the selection start at the playhead (I)")
        self.mark_out = self._tool("Out", "Set the selection end at the playhead (O)")
        self.add_range = QPushButton("Keep range")
        self.add_range.setToolTip("Keep only the selected section in the merge")
        self.add_range.setEnabled(False)

        controls = QHBoxLayout()
        controls.setSpacing(4)
        for widget in (self.play_button, back, forward):
            controls.addWidget(widget)
        controls.addSpacing(6)
        controls.addWidget(self.time_label)
        controls.addStretch(1)
        for widget in (self.mark_in, self.mark_out, self.add_range):
            controls.addWidget(widget)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(surface, 1)
        layout.addWidget(self.seek)
        layout.addLayout(controls)

        self.play_button.clicked.connect(self.toggle)
        back.clicked.connect(lambda: self.step(-1))
        forward.clicked.connect(lambda: self.step(1))
        self.mark_in.clicked.connect(self.set_in)
        self.mark_out.clicked.connect(self.set_out)
        self.add_range.clicked.connect(self._emit_range)
        self.seek.seekRequested.connect(self.seek_to)
        self.seek.selectionChanged.connect(self._update_add)
        self.player.positionChanged.connect(self._position)
        self.player.durationChanged.connect(self._duration)
        self.player.playbackStateChanged.connect(self._state)
        self.player.errorOccurred.connect(self._error)

    @staticmethod
    def _tool(text: str, tip: str) -> QPushButton:
        button = QPushButton(text)
        button.setToolTip(tip)
        button.setObjectName("flat")
        button.setMinimumWidth(30)
        return button

    # ------------------------------------------------------------------ API
    def load(self, path: Path | None, duration: float = 0.0, fps: float | None = None) -> None:
        self.player.pause()
        self.path = path
        self.seek.set_selection(None, None)
        if path is None:
            self.player.setSource(QUrl())
            self.duration = 0.0
            self.seek.set_state(0.0, 0.0)
            self.message.setText("Select a video to preview it.")
            self._stack.setCurrentWidget(self.message)
            self._time(0.0)
            return
        self.fps = fps or 30.0
        self.duration = duration
        self.seek.set_state(duration, 0.0)
        self.message.setText("Loading preview…")
        self._stack.setCurrentWidget(self.video)
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.player.setPosition(0)
        self.player.pause()

    def set_ranges(self, ranges: list[tuple[float, float]]) -> None:
        self.seek.ranges = ranges
        self.seek.update()

    def toggle(self) -> None:
        if self.path is None:
            return
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def pause(self) -> None:
        self.player.pause()

    def step(self, frames: int) -> None:
        if self.path is None:
            return
        self.player.pause()
        delta = round(1000 * frames / max(self.fps, 1.0))
        self.seek_to(max(0.0, self.player.position() + delta) / 1000)

    def seek_to(self, seconds: float) -> None:
        if self.path is not None:
            self.player.setPosition(int(max(0.0, seconds) * 1000))
            self.seek.set_state(position=seconds)
            self._time(seconds)

    def set_in(self) -> None:
        if self.path is not None:
            now = self.player.position() / 1000
            end = self.seek.mark_out
            self.seek.set_selection(now, end if end is not None and end > now else None)

    def set_out(self) -> None:
        if self.path is not None:
            now = self.player.position() / 1000
            start = self.seek.mark_in
            self.seek.set_selection(start if start is not None and start < now else None, now)

    def set_selection(self, start: float | None, end: float | None) -> None:
        self.seek.set_selection(start, end)

    def set_add_label(self, text: str, tip: str) -> None:
        self.add_range.setText(text)
        self.add_range.setToolTip(tip)

    # -------------------------------------------------------------- internal
    def _update_add(self) -> None:
        self.add_range.setEnabled(self.seek.selection() is not None)

    def _emit_range(self) -> None:
        selection = self.seek.selection()
        if selection is not None:
            self.rangeAdded.emit(*selection)
            self.seek.set_selection(None, None)

    def _position(self, ms: int) -> None:
        self.seek.set_state(position=ms / 1000)
        self._time(ms / 1000)

    def _duration(self, ms: int) -> None:
        if ms > 0:
            self.duration = ms / 1000
            self.seek.set_state(duration=self.duration)
            self._time(self.player.position() / 1000)

    def _time(self, seconds: float) -> None:
        self.time_label.setText(f"{fmt_time(seconds)} / {fmt_time(self.duration)}")

    def _state(self, state) -> None:
        self.play_button.setText("❚❚" if state == QMediaPlayer.PlayingState else "▶")

    def _error(self, _error, text: str) -> None:
        if self.path is not None:
            self.message.setText(f"This clip can't be previewed here.\n{text}")
            self._stack.setCurrentWidget(self.message)
