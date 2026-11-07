"""Small reusable widgets: inputs, timelines and the layout canvas."""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QButtonGroup,
    QDoubleSpinBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QPushButton,
    QSizePolicy,
    QSlider,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from video_merger.gui import theme
from video_merger.models import Segment

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm", ".mpeg", ".mpg"}


def fmt_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(int(minutes), 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:05.2f}"
    return f"{minutes}:{secs:05.2f}"


def series_color(index: int) -> QColor:
    return QColor(theme.SERIES[index % len(theme.SERIES)])


# --------------------------------------------------------------------- inputs
class NumberSpin(QDoubleSpinBox):
    """Spin box that renders clean numbers and never scrolls by accident."""

    def __init__(self, low: float, high: float, step: float = 1.0, decimals: int = 2,
                 suffix: str = "") -> None:
        super().__init__()
        self.setRange(low, high)
        self.setSingleStep(step)
        self.setDecimals(decimals)
        if suffix:
            self.setSuffix(suffix)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setButtonSymbols(QAbstractSpinBox.UpDownArrows)

    def wheelEvent(self, event) -> None:  # don't hijack scrolling over the panel
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()

    def textFromValue(self, value: float) -> str:
        return f"{value:.{self.decimals()}f}".rstrip("0").rstrip(".") or "0"


class OptionalSpin(NumberSpin):
    """A spin box with a 'Default' state, stored as an empty string."""

    def __init__(self, low: float, high: float, step: float = 1.0, decimals: int = 2,
                 suffix: str = "", placeholder: str = "Default") -> None:
        super().__init__(low - step, high, step, decimals, suffix)
        self._floor = low - step
        self.setSpecialValueText(placeholder)
        self.setValue(self._floor)

    def text_value(self) -> str:
        return "" if self.value() <= self._floor else f"{self.value():g}"

    def set_text_value(self, text: str) -> None:
        try:
            self.setValue(float(text) if str(text).strip() else self._floor)
        except ValueError:
            self.setValue(self._floor)

    def is_default(self) -> bool:
        return self.value() <= self._floor


class SliderSpin(QWidget):
    """Slider and spin box kept in sync; emits valueChanged(float)."""

    valueChanged = Signal(float)

    def __init__(self, low: float, high: float, step: float, decimals: int = 2,
                 default: float = 0.0, suffix: str = "") -> None:
        super().__init__()
        self._scale = 10 ** decimals
        self._default = default
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(round(low * self._scale), round(high * self._scale))
        self.slider.setSingleStep(max(1, round(step * self._scale)))
        self.spin = NumberSpin(low, high, step, decimals, suffix)
        self.spin.setFixedWidth(84)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(self.slider, 1)
        layout.addWidget(self.spin)
        self.slider.valueChanged.connect(self._from_slider)
        self.spin.valueChanged.connect(self._from_spin)
        self.slider.mouseDoubleClickEvent = lambda _e: self.setValue(self._default)
        self.setValue(default)

    def _from_slider(self, raw: int) -> None:
        value = raw / self._scale
        self.spin.blockSignals(True)
        self.spin.setValue(value)
        self.spin.blockSignals(False)
        self.valueChanged.emit(value)

    def _from_spin(self, value: float) -> None:
        self.slider.blockSignals(True)
        self.slider.setValue(round(value * self._scale))
        self.slider.blockSignals(False)
        self.valueChanged.emit(value)

    def value(self) -> float:
        return self.spin.value()

    def setValue(self, value: float) -> None:
        self.spin.setValue(value)


class Segmented(QWidget):
    """Joined toggle buttons; emits currentChanged(key)."""

    currentChanged = Signal(str)

    def __init__(self, options: Sequence[tuple[str, str]]) -> None:
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._group = QButtonGroup(self)
        self._buttons: dict[str, QPushButton] = {}
        for key, label in options:
            button = QPushButton(label)
            button.setObjectName("segment")
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            self._group.addButton(button)
            self._buttons[key] = button
            layout.addWidget(button)
            button.clicked.connect(lambda _c=False, k=key: self.currentChanged.emit(k))
        buttons = list(self._buttons.values())
        buttons[0].setStyleSheet("border-top-left-radius:6px;border-bottom-left-radius:6px;")
        buttons[-1].setStyleSheet("border-top-right-radius:6px;border-bottom-right-radius:6px;")

    def current(self) -> str:
        return next((k for k, b in self._buttons.items() if b.isChecked()), "")

    def setCurrent(self, key: str) -> None:
        if key in self._buttons:
            self._buttons[key].setChecked(True)


class Collapsible(QWidget):
    """A section header that hides advanced controls until needed."""

    def __init__(self, title: str, expanded: bool = False) -> None:
        super().__init__()
        self._toggle = QToolButton()
        self._toggle.setObjectName("flat")
        self._toggle.setText(title)
        self._toggle.setCheckable(True)
        self._toggle.setChecked(expanded)
        self._toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self._toggle.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)
        self._toggle.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.body = QWidget()
        self.body.setVisible(expanded)
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 4, 0, 4)
        self.body_layout.setSpacing(8)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._toggle)
        layout.addWidget(self.body)
        self._toggle.toggled.connect(self._toggled)

    def _toggled(self, open_: bool) -> None:
        self.body.setVisible(open_)
        self._toggle.setArrowType(Qt.DownArrow if open_ else Qt.RightArrow)


def heading(text: str) -> QLabel:
    label = QLabel(text.upper())
    label.setObjectName("heading")
    return label


def hint(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("hint")
    label.setWordWrap(True)
    return label


# ------------------------------------------------------------------ input list
class InputList(QListWidget):
    """Reorderable list that also accepts video files dropped from Explorer."""

    filesDropped = Signal(list)
    orderChanged = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setIconSize(QSize(88, 50))
        self.setSelectionMode(QListWidget.SingleSelection)
        self.setDragDropMode(QListWidget.InternalMove)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setAcceptDrops(True)
        self.setVerticalScrollMode(QListWidget.ScrollPerPixel)

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            paths = [Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()]
            event.acceptProposedAction()
            self.filesDropped.emit(paths)
            return
        super().dropEvent(event)
        self.orderChanged.emit()


# ------------------------------------------------------------------- seek bar
class SeekBar(QWidget):
    """Playback scrubber that also shows kept trim ranges and in/out marks."""

    seekRequested = Signal(float)

    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(30)
        self.setCursor(Qt.PointingHandCursor)
        self.duration = 0.0
        self.position = 0.0
        self.ranges: list[tuple[float, float]] = []
        self.mark_in: float | None = None
        self.mark_out: float | None = None
        self.color = QColor(theme.ACCENT)
        self._dragging = False

    def set_state(self, duration: float | None = None, position: float | None = None) -> None:
        if duration is not None:
            self.duration = max(0.0, duration)
        if position is not None:
            self.position = position
        self.update()

    def _x(self, seconds: float) -> float:
        return 8 + (self.width() - 16) * (seconds / self.duration if self.duration else 0)

    def _seconds(self, x: float) -> float:
        span = max(1, self.width() - 16)
        return max(0.0, min(1.0, (x - 8) / span)) * self.duration

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        mid = self.height() / 2
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.BORDER))
        p.drawRoundedRect(QRectF(8, mid - 3, self.width() - 16, 6), 3, 3)
        if not self.duration:
            return
        if self.ranges:
            fill = QColor(self.color)
            fill.setAlpha(150)
            p.setBrush(fill)
            for start, end in self.ranges:
                width = max(3.0, self._x(end) - self._x(start))
                p.drawRoundedRect(QRectF(self._x(start), mid - 5, width, 10), 3, 3)
        if self.mark_in is not None or self.mark_out is not None:
            a = self.mark_in if self.mark_in is not None else 0.0
            b = self.mark_out if self.mark_out is not None else self.duration
            p.setBrush(QColor(255, 255, 255, 50))
            p.drawRect(QRectF(self._x(min(a, b)), 2, abs(self._x(b) - self._x(a)), self.height() - 4))
            p.setPen(QPen(QColor(theme.OK), 2))
            for mark in (self.mark_in, self.mark_out):
                if mark is not None:
                    p.drawLine(QPointF(self._x(mark), 3), QPointF(self._x(mark), self.height() - 3))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.TEXT))
        p.drawRoundedRect(QRectF(self._x(self.position) - 1.5, 2, 3, self.height() - 4), 1.5, 1.5)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self.duration:
            self._dragging = True
            self.seekRequested.emit(self._seconds(event.position().x()))

    def mouseMoveEvent(self, event) -> None:
        if self._dragging:
            self.seekRequested.emit(self._seconds(event.position().x()))

    def mouseReleaseEvent(self, _event) -> None:
        self._dragging = False


# ------------------------------------------------------------- schedule strip
class ScheduleBar(QWidget):
    """Shows the order the interleaved segments will appear in the output."""

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumHeight(54)
        self.setMouseTracking(True)
        self.segments: tuple[Segment, ...] = ()
        self.names: list[str] = []
        self.message = ""
        self._rects: list[tuple[QRectF, int]] = []

    def set_schedule(self, segments: Sequence[Segment], names: Sequence[str]) -> None:
        self.segments, self.names, self.message = tuple(segments), list(names), ""
        self.update()

    def set_message(self, message: str) -> None:
        self.segments, self.message = (), message
        self.update()

    def total(self) -> float:
        return sum(s.output_duration for s in self.segments)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        self._rects = []
        if not self.segments:
            p.setPen(QColor(theme.MUTED))
            p.drawText(self.rect().adjusted(4, 0, -4, 0), Qt.AlignVCenter | Qt.TextWordWrap,
                       self.message or "Add two or more videos to see the merge timeline.")
            return
        total = self.total() or 1.0
        width = self.width()
        x = 0.0
        p.setPen(Qt.NoPen)
        for index, seg in enumerate(self.segments):
            w = width * seg.output_duration / total
            rect = QRectF(x, 4, max(w, 1.0), 26)
            p.setBrush(series_color(seg.source_index))
            p.drawRect(rect.adjusted(0, 0, -0.6 if w > 3 else 0, 0))
            self._rects.append((rect, index))
            x += w
        p.setPen(QColor(theme.MUTED))
        p.setFont(QFont(self.font().family(), 9))
        p.drawText(QRectF(0, 34, width, 18), Qt.AlignLeft | Qt.AlignVCenter,
                   f"{len(self.segments)} segments")
        p.drawText(QRectF(0, 34, width, 18), Qt.AlignRight | Qt.AlignVCenter,
                   f"Output length {fmt_time(total)}")

    def mouseMoveEvent(self, event) -> None:
        for rect, index in self._rects:
            if rect.contains(event.position()):
                seg = self.segments[index]
                name = self.names[seg.source_index] if seg.source_index < len(self.names) else "?"
                speed = f" @ {seg.speed:g}x" if seg.speed != 1 else ""
                QToolTip.showText(
                    event.globalPosition().toPoint(),
                    f"{name}\n{fmt_time(seg.start)} → {fmt_time(seg.start + seg.duration)}{speed}",
                    self,
                )
                return
        QToolTip.hideText()


# ------------------------------------------------------------- layout preview
class LayoutPreview(QWidget):
    """Schematic output canvas for split-screen and picture-in-picture.

    In PiP mode the overlay can be dragged; the new top-left is emitted in
    output pixels via ``overlayMoved``.
    """

    overlayMoved = Signal(int, int)

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumHeight(120)
        self.setMouseTracking(True)
        self.canvas = (1280, 720)
        self.tiles: list[tuple[QRectF, int, str]] = []  # rect (output px), source index, label
        self.thumbs: dict[int, QImage] = {}
        self.pip: tuple[QRectF, int, str, QColor | None, float] | None = None
        self.message = ""
        self._drag: QPointF | None = None
        self._scale = 1.0
        self._origin = QPointF()

    def clear(self, message: str = "") -> None:
        self.tiles, self.pip, self.message = [], None, message
        self.update()

    def _fit(self) -> None:
        cw, ch = self.canvas
        self._scale = max(0.01, min((self.width() - 16) / cw, (self.height() - 16) / ch))
        self._origin = QPointF((self.width() - cw * self._scale) / 2,
                               (self.height() - ch * self._scale) / 2)

    def _map(self, rect: QRectF) -> QRectF:
        return QRectF(self._origin.x() + rect.x() * self._scale,
                      self._origin.y() + rect.y() * self._scale,
                      rect.width() * self._scale, rect.height() * self._scale)

    def _draw_tile(self, p: QPainter, rect: QRectF, index: int, label: str,
                   opacity: float = 1.0) -> None:
        p.save()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#0b0d10"))
        p.drawRect(rect)
        image = self.thumbs.get(index)
        if image is not None and not image.isNull():
            p.setOpacity(opacity)
            scaled = image.scaled(rect.size().toSize(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            target = QRectF(0, 0, scaled.width(), scaled.height())
            target.moveCenter(rect.center())
            p.drawImage(target, scaled)
            p.setOpacity(1.0)
        badge = QRectF(rect.left() + 6, rect.top() + 6, 22, 20)
        p.setBrush(series_color(index))
        p.drawRoundedRect(badge, 4, 4)
        p.setPen(QColor("#0b0d10"))
        p.setFont(QFont(self.font().family(), 9, QFont.Bold))
        p.drawText(badge, Qt.AlignCenter, str(index + 1))
        if label:
            p.setPen(QColor("white"))
            elided = QFontMetrics(p.font()).elidedText(
                label, Qt.ElideMiddle, max(10, int(rect.width() - 40)))
            p.drawText(rect.adjusted(34, 6, -6, 0), Qt.AlignLeft | Qt.AlignTop, elided)
        p.restore()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        if not self.tiles:
            p.setPen(QColor(theme.MUTED))
            p.drawText(self.rect().adjusted(8, 0, -8, 0), Qt.AlignCenter | Qt.TextWordWrap,
                       self.message or "Add videos to preview the layout.")
            return
        self._fit()
        cw, ch = self.canvas
        canvas = self._map(QRectF(0, 0, cw, ch))
        p.setPen(QPen(QColor(theme.BORDER), 1))
        p.setBrush(QColor("#0b0d10"))
        p.drawRect(canvas)
        p.setClipRect(canvas)
        for rect, index, label in self.tiles:
            self._draw_tile(p, self._map(rect), index, label)
        if self.pip is not None:
            rect, index, label, border, opacity = self.pip
            target = self._map(rect)
            self._draw_tile(p, target, index, label, opacity)
            pen = QPen(border, max(2.0, 4 * self._scale)) if border is not None else QPen(
                QColor(theme.ACCENT), 1.5, Qt.DashLine)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawRect(target)

    def mousePressEvent(self, event) -> None:
        if self.pip is not None and self._map(self.pip[0]).contains(event.position()):
            self._drag = event.position() - self._map(self.pip[0]).topLeft()
            self.setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, event) -> None:
        if self.pip is None:
            return
        if self._drag is None:
            inside = self._map(self.pip[0]).contains(event.position())
            self.setCursor(Qt.OpenHandCursor if inside else Qt.ArrowCursor)
            return
        top_left = event.position() - self._drag
        cw, ch = self.canvas
        pw, ph = self.pip[0].width(), self.pip[0].height()
        x = (top_left.x() - self._origin.x()) / self._scale
        y = (top_left.y() - self._origin.y()) / self._scale
        x = int(max(0, min(cw - pw, x))) // 2 * 2
        y = int(max(0, min(ch - ph, y))) // 2 * 2
        self.pip = (QRectF(x, y, pw, ph), *self.pip[1:])
        self.update()
        self.overlayMoved.emit(x, y)

    def mouseReleaseEvent(self, _event) -> None:
        self._drag = None
        if self.pip is not None:
            self.setCursor(Qt.OpenHandCursor)
