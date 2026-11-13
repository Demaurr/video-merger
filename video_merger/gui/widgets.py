"""Small reusable widgets: inputs, timelines and the layout canvas."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Sequence

from PySide6.QtCore import QMimeData, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QDrag,
    QFont,
    QFontMetrics,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QButtonGroup,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStyle,
    QStyledItemDelegate,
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
        # The up/down buttons are hidden by the stylesheet (see theme.py); arrow
        # keys and the wheel, while focused, still step the value. QAbstractSpinBox
        # NoButtons is avoided on purpose: combined with a stylesheet it collapses
        # the text field to one pixel.
        self.setButtonSymbols(QAbstractSpinBox.UpDownArrows)
        self.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.lineEdit().setTextMargins(5, 0, 4, 0)
        self.setFixedHeight(theme.CONTROL_HEIGHT)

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
        self.spin.setFixedWidth(72)
        self.spin.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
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


class Segmented(QFrame):
    """A pill-shaped single-choice switch; emits currentChanged(key).

    ``short`` optionally maps a key to a shorter label used by ``set_compact``
    when the window is too narrow for the full text.
    """

    currentChanged = Signal(str)

    def __init__(self, options: Sequence[tuple[str, str]],
                 short: dict[str, str] | None = None) -> None:
        super().__init__()
        self.setObjectName("segmented")
        self._labels = dict(options)
        self._short = short or {}
        layout = QHBoxLayout(self)
        layout.setContentsMargins(1, 1, 1, 1)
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

    def set_compact(self, compact: bool) -> None:
        for key, button in self._buttons.items():
            button.setText(self._short.get(key, self._labels[key]) if compact else self._labels[key])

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
_ROLE_TAG = re.compile(r"\s{2,}[▣◧]\s*(\w+)\s*$")
_ORDINAL = re.compile(r"^\d+\s+")


class InputDelegate(QStyledItemDelegate):
    """Draws a video row: thumbnail, bold name, muted details, optional role pill.

    The item text keeps the plain form ``"1  name  ▣ Role\ndetails"`` so it stays
    readable to tooltips, tests and screen readers; this only changes the paint.
    """

    HEIGHT = 52

    def sizeHint(self, option, index) -> QSize:
        return QSize(0, self.HEIGHT)

    def paint(self, painter: QPainter, option, index) -> None:
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(option.rect).adjusted(1, 1, -1, -1)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)
        if selected or hovered:
            painter.setPen(QPen(QColor(theme.ACCENT), 1) if selected else Qt.NoPen)
            painter.setBrush(QColor(theme.ACCENT_SOFT if selected else theme.RAISED))
            painter.drawRoundedRect(rect, 8, 8)

        icon = index.data(Qt.DecorationRole)
        left = rect.left() + 8
        if icon is not None:
            pixmap = icon.pixmap(QSize(72, 40))
            target = QRectF(left, rect.top() + (rect.height() - 40) / 2, 72, 40)
            clip = QPainterPath()
            clip.addRoundedRect(target, 5, 5)
            painter.setClipPath(clip)
            painter.drawPixmap(target.toRect(), pixmap)
            painter.setClipping(False)
            left = target.right() + 10

        first, _, second = str(index.data(Qt.DisplayRole) or "").partition("\n")
        tag = _ROLE_TAG.search(first)
        name = _ORDINAL.sub("", _ROLE_TAG.sub("", first))
        number = index.row() + 1
        right = rect.right() - 8
        if tag and icon is not None:
            # The role (Background/Overlay) sits on the thumbnail's lower edge so the
            # file name keeps the whole row.
            pill_font = QFont(option.font)
            pill_font.setPointSizeF(max(6.5, option.font.pointSizeF() - 2.5))
            pill_font.setBold(True)
            metrics = QFontMetrics(pill_font)
            width = min(72.0, metrics.horizontalAdvance(tag.group(1)) + 10.0)
            pill = QRectF(rect.left() + 8 + (72 - width) / 2, rect.bottom() - 15, width, 13)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, 190))
            painter.drawRoundedRect(pill, 6.5, 6.5)
            painter.setFont(pill_font)
            painter.setPen(QColor("#ffffff"))
            painter.drawText(pill, Qt.AlignCenter, tag.group(1))

        title_font = QFont(option.font)
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.setPen(QColor(theme.TEXT))
        title_metrics = QFontMetrics(title_font)
        text = f"{number}  {name}"
        painter.drawText(QRectF(left, rect.top() + 7, max(10.0, right - left), 18),
                         Qt.AlignLeft | Qt.AlignVCenter,
                         title_metrics.elidedText(text, Qt.ElideMiddle, int(max(10.0, right - left))))
        detail_font = QFont(option.font)
        detail_font.setPointSizeF(max(7.0, option.font.pointSizeF() - 1))
        painter.setFont(detail_font)
        painter.setPen(QColor(theme.MUTED))
        detail_metrics = QFontMetrics(detail_font)
        width = int(max(10.0, rect.right() - 8 - left))
        painter.drawText(QRectF(left, rect.top() + 27, width, 16), Qt.AlignLeft | Qt.AlignVCenter,
                         detail_metrics.elidedText(second, Qt.ElideRight, width))
        painter.restore()


class InputList(QListWidget):
    """Reorderable list that also accepts video files dropped from Explorer."""

    filesDropped = Signal(list)
    orderChanged = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setItemDelegate(InputDelegate(self))
        self.setMouseTracking(True)
        self.setIconSize(QSize(72, 40))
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
RANGE_MIME = "application/x-videomerger-range"


class SeekBar(QWidget):
    """Scrubber with a draggable selection.

    * click: jump there            * drag the playhead: scrub
    * drag on empty track: select  * drag a handle: adjust the selection
    * drag the selection body: carry it onto the cut list
    * right-click: clear the selection
    """

    seekRequested = Signal(float)
    selectionChanged = Signal()

    HANDLE = 7

    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(36)
        self.setMouseTracking(True)
        self.duration = 0.0
        self.position = 0.0
        self.ranges: list[tuple[float, float]] = []
        self.mark_in: float | None = None
        self.mark_out: float | None = None
        self.color = QColor(theme.ACCENT)
        self._mode = ""
        self._anchor = 0.0
        self._press_x = 0.0

    # -- state
    def set_state(self, duration: float | None = None, position: float | None = None) -> None:
        if duration is not None:
            self.duration = max(0.0, duration)
        if position is not None:
            self.position = position
        self.update()

    def selection(self) -> tuple[float, float] | None:
        if self.mark_in is None or self.mark_out is None:
            return None
        a, b = sorted((self.mark_in, self.mark_out))
        return (a, b) if b - a > 0.01 else None

    def set_selection(self, start: float | None, end: float | None) -> None:
        self.mark_in, self.mark_out = start, end
        self.update()
        self.selectionChanged.emit()

    # -- geometry
    def _x(self, seconds: float) -> float:
        return 10 + (self.width() - 20) * (seconds / self.duration if self.duration else 0)

    def _seconds(self, x: float) -> float:
        span = max(1, self.width() - 20)
        return max(0.0, min(1.0, (x - 10) / span)) * self.duration

    def _hit(self, x: float) -> str:
        sel = self.selection()
        if sel is not None:
            xa, xb = self._x(sel[0]), self._x(sel[1])
            if abs(x - xa) <= self.HANDLE:
                return "in"
            if abs(x - xb) <= self.HANDLE:
                return "out"
        if abs(x - self._x(self.position)) <= self.HANDLE:
            return "playhead"
        if sel is not None and self._x(sel[0]) < x < self._x(sel[1]):
            return "body"
        return "track"

    # -- painting
    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        mid = self.height() / 2
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.BORDER))
        p.drawRoundedRect(QRectF(10, mid - 3, self.width() - 20, 6), 3, 3)
        if not self.duration:
            return
        if self.ranges:
            fill = QColor(self.color)
            fill.setAlpha(150)
            p.setBrush(fill)
            for start, end in self.ranges:
                width = max(3.0, self._x(end) - self._x(start))
                p.drawRoundedRect(QRectF(self._x(start), mid - 5, width, 10), 3, 3)
        sel = self.selection()
        if sel is not None:
            xa, xb = self._x(sel[0]), self._x(sel[1])
            green = QColor(theme.OK)
            p.setBrush(QColor(green.red(), green.green(), green.blue(), 55))
            p.drawRect(QRectF(xa, 3, xb - xa, self.height() - 6))
            p.setBrush(green)
            for x in (xa, xb):
                p.drawRoundedRect(QRectF(x - 3, 3, 6, self.height() - 6), 2, 2)
        elif self.mark_in is not None or self.mark_out is not None:
            p.setPen(QPen(QColor(theme.OK), 2))
            for mark in (self.mark_in, self.mark_out):
                if mark is not None:
                    p.drawLine(QPointF(self._x(mark), 4), QPointF(self._x(mark), self.height() - 4))
            p.setPen(Qt.NoPen)
        x = self._x(self.position)
        p.setBrush(QColor(theme.TEXT))
        p.drawRoundedRect(QRectF(x - 1.5, 1, 3, self.height() - 2), 1.5, 1.5)
        p.drawEllipse(QPointF(x, 3), 4, 4)

    # -- mouse
    def mousePressEvent(self, event) -> None:
        if not self.duration:
            return
        if event.button() == Qt.RightButton:
            self.set_selection(None, None)
            return
        if event.button() != Qt.LeftButton:
            return
        x = event.position().x()
        self._press_x = x
        self._mode = self._hit(x)
        if self._mode == "track":
            self._anchor = self._seconds(x)
        elif self._mode == "playhead":
            self.seekRequested.emit(self._seconds(x))

    def mouseMoveEvent(self, event) -> None:
        x = event.position().x()
        if not (event.buttons() & Qt.LeftButton) or not self._mode:
            hit = self._hit(x) if self.duration else "track"
            self.setCursor({"in": Qt.SizeHorCursor, "out": Qt.SizeHorCursor,
                            "playhead": Qt.SizeHorCursor, "body": Qt.OpenHandCursor
                            }.get(hit, Qt.PointingHandCursor))
            return
        seconds = self._seconds(x)
        if self._mode == "playhead":
            self.seekRequested.emit(seconds)
        elif self._mode == "track":
            if abs(x - self._press_x) > 4:
                a, b = sorted((self._anchor, seconds))
                self.set_selection(a, b)
        elif self._mode in ("in", "out"):
            sel = self.selection() or (0.0, 0.0)
            if self._mode == "in":
                self.set_selection(min(seconds, sel[1] - 0.05), sel[1])
            else:
                self.set_selection(sel[0], max(seconds, sel[0] + 0.05))
        elif self._mode == "body" and abs(x - self._press_x) > 8:
            self._mode = ""
            self._start_drag()

    def mouseReleaseEvent(self, event) -> None:
        if self._mode == "track" and abs(event.position().x() - self._press_x) <= 4:
            self.seekRequested.emit(self._seconds(event.position().x()))
        elif self._mode == "body":  # a plain click inside the selection seeks
            self.seekRequested.emit(self._seconds(event.position().x()))
        self._mode = ""

    def _start_drag(self) -> None:
        sel = self.selection()
        if sel is None:
            return
        mime = QMimeData()
        mime.setData(RANGE_MIME, f"{sel[0]},{sel[1]}".encode())
        mime.setText(f"{fmt_time(sel[0])} → {fmt_time(sel[1])}")
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.CopyAction)


# --------------------------------------------------------------- cut-list strip
class CutStrip(QWidget):
    """Ordered clips of the cut list.

    * click selects (the player jumps to it)   * drag a clip to reorder it
    * drag a clip's edge to trim it            * Delete removes it
    * drop a range from the seek bar to insert it where you drop
    """

    selected = Signal(int)
    reordered = Signal(int, int)
    edgeDragged = Signal(int, float, float)
    rangeDropped = Signal(float, float, int)
    removeRequested = Signal(int)

    EDGE = 6
    MIN_W = 34

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumHeight(86)
        self.setMouseTracking(True)
        self.setAcceptDrops(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.clips: list = []
        self.colors: list[QColor] = []
        self.names: list[str] = []
        self.current = -1
        self._rects: list[QRectF] = []
        self._press: tuple[int, str, float] | None = None
        self._drop_index: int | None = None
        self._ghost: tuple[int, float] | None = None
        self._edge_base: tuple[float, float] = (0.0, 0.0)

    def set_clips(self, clips, colors, names, current: int) -> None:
        self.clips, self.colors, self.names, self.current = list(clips), colors, names, current
        self.update()

    def total(self) -> float:
        return sum(c.output_duration for c in self.clips)

    def _layout(self) -> list[QRectF]:
        count = len(self.clips)
        width = max(1, self.width() - 8)
        total = self.total() or 1.0
        raw = [max(self.MIN_W, width * c.output_duration / total) for c in self.clips]
        scale = min(1.0, (width - 3 * count) / max(1.0, sum(raw)))
        x, rects = 4.0, []
        for w in raw:
            rects.append(QRectF(x, 22, w * scale, self.height() - 52))
            x += w * scale + 3
        return rects

    def _secs_per_px(self) -> float:
        width = sum(r.width() for r in self._rects) or 1.0
        return self.total() / width

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        self._rects = self._layout()
        if not self.clips:
            p.setPen(QColor(theme.MUTED))
            p.drawText(self.rect().adjusted(8, 0, -8, 0), Qt.AlignCenter | Qt.TextWordWrap,
                       "Drag across a video's timeline to select a section, then drop it here.\n"
                       "Clips play in the order shown.")
            return
        font = QFont(self.font().family(), 9)
        p.setFont(font)
        for i, (clip, rect) in enumerate(zip(self.clips, self._rects)):
            color = self.colors[i] if i < len(self.colors) else QColor(theme.ACCENT)
            p.setPen(Qt.NoPen)
            faded = self._ghost is not None and self._ghost[0] == i
            p.setBrush(QColor(color.red(), color.green(), color.blue(), 110 if faded else 255))
            p.drawRoundedRect(rect, 5, 5)
            if i == self.current:
                p.setPen(QPen(QColor("white"), 2))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 5, 5)
            p.setPen(QColor("#0b0d10"))
            label = f"{i + 1}  {self.names[i] if i < len(self.names) else ''}"
            p.drawText(rect.adjusted(8, 4, -6, 0), Qt.AlignLeft | Qt.AlignTop,
                       QFontMetrics(font).elidedText(label, Qt.ElideRight, int(rect.width()) - 14))
            speed = f" · {clip.speed:g}×" if clip.speed != 1 else ""
            p.drawText(rect.adjusted(8, 0, -6, -4), Qt.AlignLeft | Qt.AlignBottom,
                       QFontMetrics(font).elidedText(
                           f"{fmt_time(clip.start)}–{fmt_time(clip.end)}{speed}",
                           Qt.ElideRight, int(rect.width()) - 14))
        p.setPen(QColor(theme.MUTED))
        p.drawText(QRectF(4, 2, self.width() - 8, 18), Qt.AlignLeft | Qt.AlignVCenter,
                   f"{len(self.clips)} clip{'s' if len(self.clips) != 1 else ''}")
        p.drawText(QRectF(4, 2, self.width() - 8, 18), Qt.AlignRight | Qt.AlignVCenter,
                   f"Output length {fmt_time(self.total())}")
        if self._drop_index is not None:
            if self._drop_index < len(self._rects):
                x = self._rects[self._drop_index].left() - 2
            else:
                x = self._rects[-1].right() + 2
            p.setPen(QPen(QColor(theme.TEXT), 3))
            p.drawLine(QPointF(x, 18), QPointF(x, self.height() - 26))
        if self._ghost is not None:
            _i, gx = self._ghost
            p.setPen(QPen(QColor(theme.TEXT), 1, Qt.DashLine))
            p.setBrush(Qt.NoBrush)
            p.drawRect(QRectF(gx - 20, 22, 40, self.height() - 52))

    # -- helpers
    def _index_at(self, pos: QPointF) -> int:
        for i, rect in enumerate(self._rects):
            if rect.adjusted(-1, 0, 1, 0).contains(pos.x(), rect.center().y()) and \
                    22 <= pos.y() <= self.height() - 30:
                return i
        return -1

    def _insert_index(self, x: float) -> int:
        for i, rect in enumerate(self._rects):
            if x < rect.center().x():
                return i
        return len(self._rects)

    def _edge(self, i: int, x: float) -> str:
        rect = self._rects[i]
        if abs(x - rect.left()) <= self.EDGE:
            return "left"
        if abs(x - rect.right()) <= self.EDGE:
            return "right"
        return "body"

    # -- mouse
    def mousePressEvent(self, event) -> None:
        self.setFocus()
        i = self._index_at(event.position())
        if i < 0 or event.button() != Qt.LeftButton:
            return
        part = self._edge(i, event.position().x())
        self._press = (i, part, event.position().x())
        clip = self.clips[i]
        self._edge_base = (clip.start, clip.end)
        self.selected.emit(i)

    def mouseMoveEvent(self, event) -> None:
        x = event.position().x()
        if self._press is None or not (event.buttons() & Qt.LeftButton):
            i = self._index_at(event.position())
            if i >= 0 and self._edge(i, x) != "body":
                self.setCursor(Qt.SizeHorCursor)
            elif i >= 0:
                self.setCursor(Qt.OpenHandCursor)
            else:
                self.setCursor(Qt.ArrowCursor)
            return
        i, part, press_x = self._press
        clip = self.clips[i]
        if part == "left":
            delta = (x - press_x) * self._secs_per_px() * clip.speed
            self.edgeDragged.emit(i, self._edge_base[0] + delta, self._edge_base[1])
        elif part == "right":
            delta = (x - press_x) * self._secs_per_px() * clip.speed
            self.edgeDragged.emit(i, self._edge_base[0], self._edge_base[1] + delta)
        elif abs(x - press_x) > 6:
            self.setCursor(Qt.ClosedHandCursor)
            self._ghost = (i, x)
            target = self._insert_index(x)
            self._drop_index = None if target in (i, i + 1) else target
            self.update()

    def mouseReleaseEvent(self, _event) -> None:
        if self._press is not None and self._ghost is not None:
            i = self._press[0]
            target = self._drop_index
            if target is not None:
                self.reordered.emit(i, target - 1 if target > i else target)
        self._press, self._ghost, self._drop_index = None, None, None
        self.setCursor(Qt.ArrowCursor)
        self.update()

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key_Delete, Qt.Key_Backspace) and self.current >= 0:
            self.removeRequested.emit(self.current)
        elif event.key() in (Qt.Key_Left, Qt.Key_Right) and self.clips:
            step = -1 if event.key() == Qt.Key_Left else 1
            self.selected.emit(max(0, min(len(self.clips) - 1, self.current + step)))
        else:
            super().keyPressEvent(event)

    # -- drops from the seek bar
    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasFormat(RANGE_MIME):
            event.acceptProposedAction()

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasFormat(RANGE_MIME):
            self._rects = self._layout()
            self._drop_index = self._insert_index(event.position().x())
            self.update()
            event.acceptProposedAction()

    def dragLeaveEvent(self, _event) -> None:
        self._drop_index = None
        self.update()

    def dropEvent(self, event) -> None:
        if not event.mimeData().hasFormat(RANGE_MIME):
            return
        text = bytes(event.mimeData().data(RANGE_MIME)).decode()
        start, end = (float(v) for v in text.split(","))
        index = self._insert_index(event.position().x())
        self._drop_index = None
        self.update()
        event.acceptProposedAction()
        self.rangeDropped.emit(start, end, index)


# ------------------------------------------------------------- schedule strip
class ScheduleBar(QWidget):
    """The order the interleaved segments will appear in the output.

    Drag a segment sideways to move it; ``reordered(from, to)`` reports the
    segment's index before and after the move.
    """

    reordered = Signal(int, int)

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumHeight(54)
        self.setMouseTracking(True)
        self.segments: tuple[Segment, ...] = ()
        self.names: list[str] = []
        self.message = ""
        self._rects: list[tuple[QRectF, int]] = []
        self._press: tuple[int, float] | None = None
        self._drag_x: float | None = None
        self._target: int | None = None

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
            color = series_color(seg.source_index)
            if self._press is not None and self._drag_x is not None and self._press[0] == index:
                color.setAlpha(90)
            p.setBrush(color)
            p.drawRect(rect.adjusted(0, 0, -0.6 if w > 3 else 0, 0))
            self._rects.append((rect, index))
            x += w
        if self._target is not None:
            if self._target < len(self._rects):
                mark = self._rects[self._target][0].left()
            else:
                mark = self._rects[-1][0].right()
            p.setPen(QPen(QColor(theme.TEXT), 3))
            p.drawLine(QPointF(mark, 0), QPointF(mark, 33))
        p.setPen(QColor(theme.MUTED))
        p.setFont(QFont(self.font().family(), 9))
        p.drawText(QRectF(0, 34, width, 18), Qt.AlignLeft | Qt.AlignVCenter,
                   f"{len(self.segments)} segments")
        p.drawText(QRectF(0, 34, width, 18), Qt.AlignRight | Qt.AlignVCenter,
                   f"Output length {fmt_time(total)}")

    def _index_at(self, x: float) -> int:
        for rect, index in self._rects:
            if rect.left() <= x < rect.right() + 0.6:
                return index
        return -1

    def _insert_index(self, x: float) -> int:
        for rect, index in self._rects:
            if x < rect.center().x():
                return index
        return len(self._rects)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and event.position().y() <= 32:
            index = self._index_at(event.position().x())
            if index >= 0:
                self._press = (index, event.position().x())

    def mouseReleaseEvent(self, _event) -> None:
        if self._press is not None and self._drag_x is not None and self._target is not None:
            source = self._press[0]
            target = self._target - 1 if self._target > source else self._target
            if target != source:
                self.reordered.emit(source, target)
        self._press = self._drag_x = self._target = None
        self.setCursor(Qt.ArrowCursor)
        self.update()

    def mouseMoveEvent(self, event) -> None:
        if self._press is not None and event.buttons() & Qt.LeftButton:
            x = event.position().x()
            if self._drag_x is not None or abs(x - self._press[1]) > 4:
                self._drag_x = x
                target = self._insert_index(x)
                self._target = None if target in (self._press[0], self._press[0] + 1) else target
                self.setCursor(Qt.ClosedHandCursor)
                QToolTip.hideText()
                self.update()
            return
        self.setCursor(Qt.OpenHandCursor if self._index_at(event.position().x()) >= 0
                       and event.position().y() <= 32 else Qt.ArrowCursor)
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
