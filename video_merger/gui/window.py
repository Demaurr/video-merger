"""Main window of the PySide6 desktop application."""

from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QRectF, QSettings, QSize, Qt, QThreadPool, QTimer, QUrl
from PySide6.QtGui import (
    QAction,
    QColor,
    QDesktopServices,
    QIcon,
    QImage,
    QKeySequence,
    QPainter,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from video_merger.gui.options import (
    DEFAULT_FILE_SETTINGS,
    DEFAULT_STATE,
    load_desktop_session,
    save_desktop_profile,
)
from video_merger.gui import theme
from video_merger.gui.cli_profile import list_cli_profiles, load_cli_profile, save_cli_profile
from video_merger.gui.job import (
    PIP_PRESETS,
    CutClip,
    Job,
    check_job_files,
    interleave_schedule,
    pip_inputs,
    prepare_cut_job,
    prepare_job,
    resolution_for,
)
from video_merger.gui.player import PlayerPane
from video_merger.gui.preview import PreviewDialog
from video_merger.gui.widgets import (
    VIDEO_EXTENSIONS,
    Collapsible,
    CutStrip,
    InputList,
    LayoutPreview,
    NumberSpin,
    OptionalSpin,
    ScheduleBar,
    Segmented,
    SliderSpin,
    fmt_time,
    heading,
    hint,
    series_color,
)
from video_merger.gui.workers import (
    InspectWorker,
    ProbeTask,
    RenderWorker,
    new_task_signals,
)
from video_merger.media import VideoInfo
from video_merger.models import ENCODING_PRESETS, MergeError, Segment
from video_merger.scheduler import validate_schedule
from video_merger.schedule_plan import load_schedule_plan, plan_from_clips, save_schedule_plan

MODE_PAGES = ("interleave", "cuts", "split", "pip")

COLOR_LABELS = {
    "brightness": ("Brightness", -1.0, 1.0, 0.01, 0.0),
    "contrast": ("Contrast", 0.0, 2.0, 0.01, 1.0),
    "saturation": ("Saturation", 0.0, 3.0, 0.01, 1.0),
    "gamma": ("Gamma", 0.1, 10.0, 0.05, 1.0),
    "hue": ("Hue", -180.0, 180.0, 1.0, 0.0),
}
RANGE_PATTERN = re.compile(r"\s*([^:]+)\s*:\s*([^:]+)\s*")


def _form() -> QFormLayout:
    form = QFormLayout()
    form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
    # Below this width a label moves above its field instead of squeezing it.
    form.setRowWrapPolicy(QFormLayout.WrapLongRows)
    form.setHorizontalSpacing(12)
    form.setVerticalSpacing(8)
    form.setContentsMargins(0, 0, 0, 0)
    return form


def _panel(widget: QWidget | None = None) -> QFrame:
    frame = QFrame()
    frame.setObjectName("panel")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(8, 8, 8, 8)
    layout.setSpacing(6)
    if widget is not None:
        layout.addWidget(widget)
    return frame


def _scroll(content: QWidget) -> QScrollArea:
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    area.setWidget(content)
    return area


def _page() -> tuple[QWidget, QVBoxLayout]:
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(4, 8, 6, 10)
    layout.setSpacing(10)
    return page, layout


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Video Merger")
        self.setAcceptDrops(True)
        self.resize(1280, 800)
        self.setMinimumSize(520, 460)
        self._tier = ""  # "full", "compact" or "narrow"; see _apply_responsive
        self._balanced = False

        self.state: dict[str, Any] = dict(DEFAULT_STATE)
        self.inputs: list[Path] = []
        self.file_settings: dict[str, dict[str, str]] = {}
        self.infos: dict[Path, VideoInfo] = {}
        self.errors: dict[Path, str] = {}
        self.thumbs: dict[Path, QImage] = {}
        self.selected: Path | None = None
        self.schedule: tuple[Segment, ...] = ()
        self.cuts: list[CutClip] = []
        self.cut_index = -1
        self.cut_mode = False
        self._fit_touched = False
        self._manual_order = False
        self._schedule_key: object = None
        # A hand-made timeline order read from a profile, adopted by the next schedule.
        self._saved_order: tuple[Segment, ...] | None = None
        # The output size the PiP pixel settings were last made for.
        self._pip_dims: tuple[int, int] | None = None
        self._loading = False
        self._setters: dict[str, Callable[[Any], None]] = {}
        self._clip_setters: dict[str, Callable[[str], None]] = {}
        self._render: RenderWorker | None = None
        self._render_is_preview = False
        self._preview_dir: tempfile.TemporaryDirectory | None = None
        self._inspect: InspectWorker | None = None
        self._pool = QThreadPool.globalInstance()
        self._signals = new_task_signals()
        self._signals.probed.connect(self._on_probed)
        self._signals.probe_failed.connect(self._on_probe_failed)
        self._signals.thumbnail.connect(self._on_thumbnail)
        self.settings = QSettings()

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(120)
        self._refresh_timer.timeout.connect(self._refresh)

        self._build_menu()
        self._build_ui()
        self._build_shortcuts()
        self._apply_state(self.state)
        self._restore_geometry()
        self._refresh()

    # ================================================================== build
    def _build_menu(self) -> None:
        bar = self.menuBar()
        file_menu = bar.addMenu("&File")
        for text, shortcut, slot in (
            ("Add videos…", QKeySequence.Open, self._add_files),
            ("Add folder…", "Ctrl+Shift+F", self._add_folder),
            (None, None, None),
            ("Open profile…", "Ctrl+Shift+O", self._open_profile),
            ("Save profile…", QKeySequence.Save, self._save_profile),
            ("Import CLI profile…", None, self._import_cli_profile),
            ("Export as CLI profile…", None, self._export_cli_profile),
            (None, None, None),
            ("Reset everything", None, self._reset),
            ("Quit", QKeySequence.Quit, self.close),
        ):
            if text is None:
                file_menu.addSeparator()
                continue
            action = QAction(text, self)
            if shortcut:
                action.setShortcut(shortcut if isinstance(shortcut, QKeySequence.StandardKey)
                                   else QKeySequence(shortcut))
            action.triggered.connect(slot)
            file_menu.addAction(action)
        view = bar.addMenu("&View")
        self.log_action = QAction("Show log", self, checkable=True)
        self.log_action.setShortcut("Ctrl+L")
        self.log_action.toggled.connect(lambda on: self.log_panel.setVisible(on))
        view.addAction(self.log_action)

    def _build_shortcuts(self) -> None:
        def add(key: str, slot: Callable[[], None]) -> None:
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.WindowShortcut)
            shortcut.activated.connect(slot)

        add("Space", self.player.toggle)
        add("Left", lambda: self.player.step(-1))
        add("Right", lambda: self.player.step(1))
        add("I", self.player.set_in)
        add("O", self.player.set_out)
        add("Ctrl+Return", self._render_clicked)
        add("Ctrl+P", self._preview_clicked)

    def _build_ui(self) -> None:
        root = QWidget()
        outer = QVBoxLayout(root)
        outer.setContentsMargins(10, 2, 10, 10)
        outer.setSpacing(8)
        self.setCentralWidget(root)

        # Header: brand, mode switch, pane toggles (compact windows), output summary
        header = QFrame()
        header.setObjectName("header")
        header_row = QHBoxLayout(header)
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(8)
        title = QLabel("Video Merger")
        title.setObjectName("brand")
        self.mode_switch = Segmented(
            [("interleave", "Interleave"), ("cuts", "Cut list"), ("split", "Split screen"),
             ("pip", "Picture in picture")],
            short={"cuts": "Cuts", "split": "Split", "pip": "PiP"},
        )
        self.mode_switch.currentChanged.connect(self._mode_changed)
        self.videos_toggle = self._pane_toggle("Videos", "Show or hide the video list")
        self.settings_toggle = self._pane_toggle("Settings", "Show or hide the settings panel")
        header_row.addWidget(title)
        header_row.addSpacing(10)
        header_row.addWidget(self.mode_switch)
        header_row.addStretch(1)
        header_row.addWidget(self.videos_toggle)
        header_row.addWidget(self.settings_toggle)
        self.summary = QLabel("")
        self.summary.setObjectName("muted")
        header_row.addWidget(self.summary)
        outer.addWidget(header)

        # Body
        body = QSplitter(Qt.Horizontal)
        body.setChildrenCollapsible(False)
        self.inputs_pane = self._build_inputs()
        self.settings_pane = self._build_settings()
        body.addWidget(self.inputs_pane)
        body.addWidget(self._build_center())
        body.addWidget(self.settings_pane)
        body.setStretchFactor(0, 0)
        body.setStretchFactor(1, 1)
        body.setStretchFactor(2, 0)
        body.setSizes([232, 640, 340])
        self.body_splitter = body

        self.log_panel = QPlainTextEdit()
        self.log_panel.setReadOnly(True)
        self.log_panel.setMaximumBlockCount(5000)
        self.log_panel.setFixedHeight(130)
        self.log_panel.setStyleSheet("font-family:Consolas,monospace;font-size:12px;")
        self.log_panel.setVisible(False)

        outer.addWidget(body, 1)
        outer.addWidget(self.log_panel)
        outer.addWidget(self._build_footer())

    def _pane_toggle(self, text: str, tip: str) -> QToolButton:
        button = QToolButton()
        button.setObjectName("flat")
        button.setText(text)
        button.setToolTip(tip)
        button.setCheckable(True)
        button.setCursor(Qt.PointingHandCursor)
        button.setVisible(False)
        button.toggled.connect(lambda _on: self._sync_panes())
        return button

    # ---- responsive layout
    # Wide windows show videos | stage | settings. Narrower ones fold the video
    # list into a header toggle, and the narrowest fold the settings away too, so
    # the stage always keeps room to work in.
    COMPACT_WIDTH = 940
    NARROW_WIDTH = 640

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_responsive()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._balanced:
            self._balanced = True
            if self.settings.value("center_split2") is None:
                QTimer.singleShot(0, self._balance_center)

    def _apply_responsive(self) -> None:
        width = self.width()
        tier = "full" if width >= self.COMPACT_WIDTH else "compact" if width >= self.NARROW_WIDTH else "narrow"
        if tier == self._tier:
            return
        self._tier = tier
        self.mode_switch.set_compact(tier != "full")
        self.videos_toggle.setVisible(tier != "full")
        self.settings_toggle.setVisible(tier == "narrow")
        self._sync_panes()
        if tier != "full":
            QTimer.singleShot(0, self._favour_stage)

    def _favour_stage(self) -> None:
        """In tighter windows the stage keeps the room; the side panes stay slim."""
        total = self.body_splitter.width()
        side = 300 if self.settings_pane.isVisible() else 0
        left = 190 if self.inputs_pane.isVisible() else 0
        if total > side + left:
            self.body_splitter.setSizes([left, total - side - left, side])

    def _sync_panes(self) -> None:
        self.inputs_pane.setVisible(self._tier in ("", "full") or self.videos_toggle.isChecked())
        self.settings_pane.setVisible(self._tier != "narrow" or self.settings_toggle.isChecked())
        if self._tier not in ("", "full"):
            QTimer.singleShot(0, self._favour_stage)

    # ---- left: inputs
    def _build_inputs(self) -> QWidget:
        wrapper = QWidget()
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        top = QHBoxLayout()
        top.setSpacing(2)
        top.addWidget(heading("Videos"))
        self.count_label = QLabel("")
        self.count_label.setObjectName("muted")
        top.addSpacing(4)
        top.addWidget(self.count_label)
        top.addStretch(1)
        self.up_button = self._icon_button("↑", "Move up", lambda: self._move_selected(-1))
        self.down_button = self._icon_button("↓", "Move down", lambda: self._move_selected(1))
        self.remove_button = self._icon_button("✕", "Remove selected video", self._remove_selected)
        for button in (self.up_button, self.down_button, self.remove_button):
            top.addWidget(button)
        layout.addLayout(top)

        self.list = InputList()
        self.list.setSpacing(0)
        self.list.currentItemChanged.connect(self._selection_changed)
        self.list.filesDropped.connect(self._add_paths)
        self.list.orderChanged.connect(self._order_changed)
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._list_menu)

        self.empty_state = QLabel("Drop videos here\nor use Add videos")
        self.empty_state.setAlignment(Qt.AlignCenter)
        self.empty_state.setObjectName("muted")
        self.empty_state.setStyleSheet(
            f"border:1px dashed {theme.BORDER_STRONG};border-radius:8px;color:{theme.MUTED};")
        stack = QStackedWidget()
        stack.addWidget(self.empty_state)
        stack.addWidget(self.list)
        self.list_stack = stack
        layout.addWidget(_panel(stack), 1)

        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        add = QPushButton("＋  Add videos")
        add.clicked.connect(self._add_files)
        folder = QPushButton("Folder")
        folder.clicked.connect(self._add_folder)
        buttons.addWidget(add, 1)
        buttons.addWidget(folder)
        layout.addLayout(buttons)
        wrapper.setMinimumWidth(200)
        return wrapper

    @staticmethod
    def _icon_button(text: str, tip: str, slot: Callable[[], None]) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName("flat")
        button.setFixedWidth(28)
        button.setToolTip(tip)
        button.clicked.connect(slot)
        return button

    # ---- center: preview + timeline/layout
    def _build_center(self) -> QWidget:
        splitter = QSplitter(Qt.Vertical)
        splitter.setChildrenCollapsible(False)
        self.player = PlayerPane()
        self.player.rangeAdded.connect(self._range_added)
        splitter.addWidget(_panel(self.player))

        self.bottom_stack = QStackedWidget()
        # interleave: schedule strip
        schedule_page = QWidget()
        sl = QVBoxLayout(schedule_page)
        sl.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        row.addWidget(heading("Merge timeline"))
        drag_hint = hint("drag a segment to move it")
        drag_hint.setWordWrap(False)
        row.addWidget(drag_hint)
        row.addStretch(1)
        self.reset_order_button = QPushButton("Edited by hand · Reset order")
        self.reset_order_button.setObjectName("flat")
        self.reset_order_button.clicked.connect(self._reshuffle)
        self.reset_order_button.setVisible(False)
        row.addWidget(self.reset_order_button)
        self.shuffle_button = QPushButton("Reshuffle")
        self.shuffle_button.setObjectName("flat")
        self.shuffle_button.clicked.connect(self._reshuffle)
        row.addWidget(self.shuffle_button)
        sl.addLayout(row)
        self.schedule_bar = ScheduleBar()
        self.schedule_bar.reordered.connect(self._segment_moved)
        sl.addWidget(self.schedule_bar)
        sl.addStretch(1)
        # split / pip: layout canvas
        layout_page = QWidget()
        ll = QVBoxLayout(layout_page)
        ll.setContentsMargins(0, 0, 0, 0)
        self.layout_heading = heading("Layout")
        head = QHBoxLayout()
        head.addWidget(self.layout_heading)
        head.addStretch(1)
        self.canvas_swap = QPushButton("⇄ Swap background and overlay")
        self.canvas_swap.setObjectName("flat")
        self.canvas_swap.clicked.connect(self._pip_swap)
        head.addWidget(self.canvas_swap)
        ll.addLayout(head)
        self.layout_preview = LayoutPreview()
        self.layout_preview.overlayMoved.connect(self._pip_dragged)
        ll.addWidget(self.layout_preview, 1)
        self.bottom_stack.addWidget(schedule_page)
        self.bottom_stack.addWidget(layout_page)
        cuts_page_widget = QWidget()
        cl = QVBoxLayout(cuts_page_widget)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.addWidget(heading("Cut list"))
        self.cut_strip = CutStrip()
        self.cut_strip.selected.connect(self._cut_selected)
        self.cut_strip.reordered.connect(self._cut_reorder)
        self.cut_strip.edgeDragged.connect(self._cut_edge)
        self.cut_strip.rangeDropped.connect(self._cut_dropped)
        self.cut_strip.removeRequested.connect(self._cut_remove)
        cl.addWidget(self.cut_strip, 1)
        self.bottom_stack.addWidget(cuts_page_widget)
        self.bottom_panel = _panel(self.bottom_stack)
        splitter.addWidget(self.bottom_panel)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([560, 150])
        self.center_splitter = splitter
        return splitter

    def _balance_center(self) -> None:
        """Give the layout canvas room in split/PiP, and keep the strips slim otherwise."""
        # The timeline and cut strips are one row of content: cap their height so the
        # player gets the rest. The layout canvas is free to grow.
        strips = self.mode in ("interleave", "cuts")
        cap = 132 if self.mode == "interleave" else 160
        self.bottom_panel.setMaximumHeight(cap if strips else 16777215)
        total = sum(self.center_splitter.sizes()) or self.center_splitter.height()
        if total <= 0:
            return
        bottom = cap if strips else min(max(180, int(total * 0.42)), total // 2)
        self.center_splitter.setSizes([total - bottom, bottom])

    # ---- right: settings
    def _build_settings(self) -> QWidget:
        tabs = QTabWidget()
        tabs.setDocumentMode(True)
        tabs.setUsesScrollButtons(False)
        tabs.tabBar().setExpanding(False)
        tabs.tabBar().setElideMode(Qt.ElideNone)
        tabs.addTab(_scroll(self._tab_merge()), "Merge")
        tabs.addTab(_scroll(self._tab_clip()), "Clip")
        tabs.addTab(_scroll(self._tab_audio()), "Audio")
        tabs.addTab(_scroll(self._tab_look()), "Look")
        tabs.addTab(_scroll(self._tab_output()), "Output")
        self.tabs = tabs
        panel = _panel(tabs)
        panel.setMinimumWidth(290)
        panel.layout().setContentsMargins(8, 2, 4, 6)
        return panel

    # ------------------------------------------------------------- binding
    def _bind(self, key: str, signal, getter: Callable[[], Any],
              setter: Callable[[Any], None]) -> None:
        def changed(*_args: Any) -> None:
            if self._loading:
                return
            self.state[key] = getter()
            self._after_change(key)

        signal.connect(changed)
        self._setters[key] = setter

    def num(self, key: str, low: float, high: float, step: float = 1.0, decimals: int = 2,
            suffix: str = "") -> NumberSpin:
        spin = NumberSpin(low, high, step, decimals, suffix)
        self._bind(key, spin.valueChanged, lambda: f"{spin.value():g}",
                   lambda v: spin.setValue(float(v or DEFAULT_STATE.get(key) or 0)))
        return spin

    def slider(self, key: str, low: float, high: float, step: float, decimals: int,
               default: float, suffix: str = "") -> SliderSpin:
        widget = SliderSpin(low, high, step, decimals, default, suffix)
        self._bind(key, widget.valueChanged, lambda: f"{widget.value():g}",
                   lambda v: widget.setValue(float(v or default)))
        return widget

    def combo(self, key: str, items: list[tuple[str, str]]) -> QComboBox:
        box = QComboBox()
        for label, data in items:
            box.addItem(label, data)

        def setter(value: Any) -> None:
            index = box.findData(value)
            box.setCurrentIndex(index if index >= 0 else 0)

        self._bind(key, box.currentIndexChanged, lambda: box.currentData() or "", setter)
        return box

    def check(self, key: str, label: str) -> QCheckBox:
        box = QCheckBox(label)
        self._bind(key, box.toggled, box.isChecked, lambda v: box.setChecked(bool(v)))
        return box

    def line(self, key: str, placeholder: str = "") -> QLineEdit:
        edit = QLineEdit()
        edit.setPlaceholderText(placeholder)
        self._bind(key, edit.textChanged, lambda: edit.text().strip(),
                   lambda v: edit.setText(str(v)))
        return edit

    def path_field(self, key: str, caption: str, filters: str, save: bool = False,
                   placeholder: str = "") -> QWidget:
        edit = self.line(key, placeholder)
        browse = QPushButton("…")
        browse.setFixedWidth(34)

        def pick() -> None:
            start = edit.text() or self.settings.value("last_dir", "", str)
            if save:
                chosen, _ = QFileDialog.getSaveFileName(self, caption, start, filters)
            else:
                chosen, _ = QFileDialog.getOpenFileName(self, caption, start, filters)
            if chosen:
                edit.setText(chosen)

        browse.clicked.connect(pick)
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.addWidget(edit, 1)
        row.addWidget(browse)
        return holder

    def _quiet_set(self, key: str, value: Any) -> None:
        setter = self._setters.get(key)
        if setter is not None:
            setter(value)

    # ----------------------------------------------------------------- tabs
    def _tab_merge(self) -> QWidget:
        page, layout = _page()
        common = _form()
        self.speed_spin = self.num("speed", 0.1, 8.0, 0.1, 2, " ×")
        common.addRow("Playback speed", self.speed_spin)
        self.common_form = common
        layout.addLayout(common)

        self.mode_stack = QStackedWidget()
        # --- interleave
        inter, il = _page()
        il.setContentsMargins(0, 0, 0, 0)
        form = _form()
        form.addRow("Segment length", self.num("interval", 0.1, 3600, 0.5, 2, " s"))
        self.strategy = self.combo("strategy", [
            ("Round-robin", "round-robin"), ("Random", "random"),
            ("Weighted", "weighted"), ("Sequential", "sequential")])
        form.addRow("Order", self.strategy)
        il.addLayout(form)
        il.addWidget(hint("Takes a slice of each video in turn. Set custom lengths, "
                          "weights and trims per video in the Clip tab."))
        adv = Collapsible("Advanced")
        aform = _form()
        aform.addRow("Input order", self.line("input_order", "e.g. 2,1,3"))
        aform.addRow("Import plan", self.path_field(
            "import_plan", "Import schedule plan", "Plans (*.json);;All files (*.*)"))
        adv.body_layout.addLayout(aform)
        il.addWidget(adv)
        il.addStretch(1)
        # --- cut list
        cuts_page, kl = _page()
        kl.setContentsMargins(0, 0, 0, 0)
        kl.addWidget(hint(
            "Build the video clip by clip, in the order you want. Drag across a video's "
            "timeline to select a section, then drop it into the strip below the player "
            "(or press Add to cut list). Mix sections from different videos freely."))
        kl.addWidget(heading("Selected clip"))
        self.cut_title = QLabel("Nothing selected")
        self.cut_title.setObjectName("muted")
        self.cut_title.setWordWrap(True)
        kl.addWidget(self.cut_title)
        form = _form()
        self.cut_start = NumberSpin(0, 86400, 0.1, 2, " s")
        self.cut_end = NumberSpin(0, 86400, 0.1, 2, " s")
        self.cut_speed = NumberSpin(0.1, 8, 0.1, 2, " ×")
        for spin in (self.cut_start, self.cut_end, self.cut_speed):
            spin.valueChanged.connect(self._cut_fields_changed)
        form.addRow("Start", self.cut_start)
        form.addRow("End", self.cut_end)
        form.addRow("Speed", self.cut_speed)
        kl.addLayout(form)
        row = QHBoxLayout()
        self.cut_duplicate = QPushButton("Duplicate")
        self.cut_duplicate.clicked.connect(self._cut_duplicate)
        self.cut_remove = QPushButton("Remove")
        self.cut_remove.clicked.connect(lambda: self._cut_remove(self.cut_index))
        row.addWidget(self.cut_duplicate)
        row.addWidget(self.cut_remove)
        row.addStretch(1)
        kl.addLayout(row)
        kadv = Collapsible("Save or load a cut list")
        krow = QHBoxLayout()
        save_cuts = QPushButton("Save…")
        save_cuts.clicked.connect(self._save_cuts)
        load_cuts = QPushButton("Load…")
        load_cuts.clicked.connect(self._load_cuts)
        krow.addWidget(save_cuts)
        krow.addWidget(load_cuts)
        krow.addStretch(1)
        kadv.body_layout.addLayout(krow)
        kadv.body_layout.addWidget(hint("Cut lists are saved as schedule plans, so they also "
                                        "work with --import-plan on the command line."))
        kl.addWidget(kadv)
        kl.addStretch(1)
        # --- split
        split, sl = _page()
        sl.setContentsMargins(0, 0, 0, 0)
        form = _form()
        self.grid_combo = QComboBox()
        self.grid_combo.currentIndexChanged.connect(self._grid_changed)
        form.addRow("Grid", self.grid_combo)
        form.addRow("Gap", self.num("split_gap", 0, 200, 2, 0, " px"))
        sl.addLayout(form)
        sl.addWidget(hint("Videos fill the grid in list order. Pin a video to a specific "
                          "cell in the Clip tab."))
        sl.addStretch(1)
        # --- pip
        pip, pl = _page()
        pl.setContentsMargins(0, 0, 0, 0)
        form = _form()
        self.pip_main = QComboBox()
        self.pip_overlay = QComboBox()
        self.pip_main.currentIndexChanged.connect(self._pip_roles_changed)
        self.pip_overlay.currentIndexChanged.connect(self._pip_roles_changed)
        swap = QPushButton("⇄ Swap")
        swap.setObjectName("flat")
        swap.clicked.connect(self._pip_swap)
        form.addRow("Background", self.pip_main)
        form.addRow("Overlay", self.pip_overlay)
        pl.addLayout(form)
        pl.addWidget(swap, 0, Qt.AlignRight)
        form = _form()
        self.pip_preset = QComboBox()
        for name in (*PIP_PRESETS, "Custom"):
            self.pip_preset.addItem(name)
        self.pip_preset.currentIndexChanged.connect(self._pip_preset_changed)
        form.addRow("Position", self.pip_preset)
        self.pip_size_slider = SliderSpin(10, 80, 1, 0, 25, " %")
        self.pip_size_slider.valueChanged.connect(self._pip_size_changed)
        form.addRow("Overlay size", self.pip_size_slider)
        form.addRow("Opacity", self.slider("pip_opacity", 0.05, 1.0, 0.05, 2, 1.0))
        self.border_button = QPushButton("None")
        self.border_button.clicked.connect(self._pick_border)
        clear_border = QPushButton("✕")
        clear_border.setObjectName("flat")
        clear_border.clicked.connect(lambda: self._set_border(""))
        border_row = QHBoxLayout()
        border_row.addWidget(self.border_button, 1)
        border_row.addWidget(clear_border)
        form.addRow("Border", border_row)
        pl.addLayout(form)
        padv = Collapsible("Advanced")
        pform = _form()
        pform.addRow("Border width", self._optional_text("pip_border_width", 2, 100, 2, "px"))
        pform.addRow("Edge margin", self._optional_text("pip_margin", 0, 400, 2, "px"))
        padv.body_layout.addLayout(pform)
        pl.addWidget(padv)
        pl.addWidget(hint("Drag the overlay in the layout preview to place it freely."))
        pl.addStretch(1)
        for page_widget in (inter, cuts_page, split, pip):
            self.mode_stack.addWidget(page_widget)
        layout.addWidget(self.mode_stack)
        layout.addStretch(1)
        return page

    def _optional_text(self, key: str, low: int, high: int, step: int, suffix: str) -> OptionalSpin:
        spin = OptionalSpin(low, high, step, 0, f" {suffix}", "Auto")
        self._bind(key, spin.valueChanged, lambda: spin.text_value(),
                   lambda v: spin.set_text_value(str(v)))
        return spin

    def _tab_clip(self) -> QWidget:
        page, layout = _page()
        self.clip_stack = QStackedWidget()
        empty = QLabel("Select a video in the list\nto adjust it individually.")
        empty.setAlignment(Qt.AlignCenter)
        empty.setObjectName("muted")
        self.clip_stack.addWidget(empty)

        content = QWidget()
        cl = QVBoxLayout(content)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(12)
        self.clip_title = QLabel("")
        self.clip_title.setStyleSheet("font-weight:600;font-size:14px;")
        self.clip_title.setWordWrap(True)
        self.clip_meta = QLabel("")
        self.clip_meta.setObjectName("muted")
        self.clip_meta.setWordWrap(True)
        cl.addWidget(self.clip_title)
        cl.addWidget(self.clip_meta)

        self.clip_form = _form()
        self.clip_interval = self._clip_spin("interval", OptionalSpin(0.1, 3600, 0.5, 2, " s"))
        self.clip_speed = self._clip_spin("speed", OptionalSpin(0.1, 8, 0.1, 2, " ×"))
        self.clip_weight = self._clip_spin("weight", OptionalSpin(0.1, 100, 0.5, 2))
        self.clip_row = OptionalSpin(1, 20, 1, 0, "", "Auto")
        self.clip_col = OptionalSpin(1, 20, 1, 0, "", "Auto")
        self.clip_row.valueChanged.connect(self._clip_cell_changed)
        self.clip_col.valueChanged.connect(self._clip_cell_changed)
        cell = QWidget()
        cell_row = QHBoxLayout(cell)
        cell_row.setContentsMargins(0, 0, 0, 0)
        cell_row.addWidget(QLabel("Row"))
        cell_row.addWidget(self.clip_row, 1)
        cell_row.addWidget(QLabel("Col"))
        cell_row.addWidget(self.clip_col, 1)
        self._clip_rows = {
            "interval": self._clip_row("Segment length", self.clip_interval),
            "speed": self._clip_row("Speed", self.clip_speed),
            "weight": self._clip_row("Weight", self.clip_weight),
            "cell": self._clip_row("Grid cell", cell),
        }
        cl.addLayout(self.clip_form)

        self.trim_section = QWidget()
        tl = QVBoxLayout(self.trim_section)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.addWidget(heading("Kept ranges"))
        self.trim_list = QListWidget()
        self.trim_list.setFixedHeight(96)
        self.trim_list.setStyleSheet(
            f"QListWidget{{background:{theme.BG};border:1px solid {theme.BORDER};border-radius:6px;}}")
        tl.addWidget(self.trim_list)
        trim_buttons = QHBoxLayout()
        remove = QPushButton("Remove")
        remove.clicked.connect(self._remove_range)
        clear = QPushButton("Clear all")
        clear.clicked.connect(self._clear_ranges)
        trim_buttons.addWidget(remove)
        trim_buttons.addWidget(clear)
        trim_buttons.addStretch(1)
        tl.addLayout(trim_buttons)
        tl.addWidget(hint("Scrub the preview, press I and O to mark a section, then "
                          "Keep range. No ranges means the whole video is used."))
        cl.addWidget(self.trim_section)

        color = Collapsible("Colour override")
        cform = _form()
        self._clip_color: dict[str, OptionalSpin] = {}
        for name, (label, low, high, step, _default) in COLOR_LABELS.items():
            spin = self._clip_spin(f"color_{name}", OptionalSpin(low, high, step, 2, "", "Global"))
            self._clip_color[name] = spin
            cform.addRow(label, spin)
        color.body_layout.addLayout(cform)
        cl.addWidget(color)
        cl.addStretch(1)
        self.clip_stack.addWidget(content)
        layout.addWidget(self.clip_stack)
        return page

    def _clip_spin(self, key: str, spin: OptionalSpin) -> OptionalSpin:
        def changed(_value: float) -> None:
            if self._loading or self.selected is None:
                return
            self.file_settings[str(self.selected)][key] = spin.text_value()
            self._schedule_refresh()

        spin.valueChanged.connect(changed)
        self._clip_setters[key] = spin.set_text_value
        return spin

    def _clip_row(self, label: str, widget: QWidget) -> tuple[QLabel, QWidget]:
        title = QLabel(label)
        self.clip_form.addRow(title, widget)
        return title, widget

    def _tab_audio(self) -> QWidget:
        page, layout = _page()
        layout.addWidget(self.check("no_audio", "Silent output (remove all audio)"))
        self.audio_panel = QWidget()
        al = QVBoxLayout(self.audio_panel)
        al.setContentsMargins(0, 0, 0, 0)
        al.setSpacing(12)
        form = _form()
        self.audio_source = QComboBox()
        for label, data in (("Original clip audio", "clips"), ("Music / audio file", "file"),
                            ("Audio from one of the videos", "video")):
            self.audio_source.addItem(label, data)
        self.audio_source.currentIndexChanged.connect(self._audio_source_changed)
        form.addRow("Source", self.audio_source)
        self.audio_file = self.path_field(
            "audio_track", "Choose audio", "Audio (*.mp3 *.wav *.aac *.m4a *.flac *.ogg);;All files (*.*)")
        self.audio_video = QComboBox()
        self.audio_video.currentIndexChanged.connect(self._audio_video_changed)
        self.audio_file_label = QLabel("File")
        self.audio_video_label = QLabel("Video")
        form.addRow(self.audio_file_label, self.audio_file)
        form.addRow(self.audio_video_label, self.audio_video)
        self.audio_mode = self.combo("audio_mode", [("Replace clip audio", "replace"),
                                                    ("Mix with clip audio", "mix")])
        self.audio_mode_label = QLabel("Mode")
        form.addRow(self.audio_mode_label, self.audio_mode)
        form.addRow("Volume", self.slider("audio_volume", 0, 2, 0.05, 2, 1.0, " ×"))
        al.addLayout(form)
        self.audio_bg = Collapsible("Background track timing")
        bform = _form()
        bform.addRow("Track volume", self.slider("background_audio_volume", 0, 2, 0.05, 2, 1.0, " ×"))
        bform.addRow("Start at", self.num("audio_start", 0, 36000, 1, 2, " s"))
        bform.addRow("Delay", self.num("audio_delay", 0, 600, 0.5, 2, " s"))
        bform.addRow("Fade in", self.num("audio_fade_in", 0, 120, 0.5, 2, " s"))
        bform.addRow("Fade out", self.num("audio_fade_out", 0, 120, 0.5, 2, " s"))
        self.audio_bg.body_layout.addLayout(bform)
        al.addWidget(self.audio_bg)
        layout.addWidget(self.audio_panel)
        layout.addStretch(1)
        return page

    def _tab_look(self) -> QWidget:
        page, layout = _page()
        layout.addWidget(heading("Frame"))
        form = _form()
        self.res_preset = QComboBox()
        for label in ("Auto", "480p", "720p", "1080p", "1440p", "2160p", "Custom"):
            self.res_preset.addItem(label)
        self.res_preset.currentIndexChanged.connect(self._resolution_changed)
        self.orientation = QComboBox()
        for label in ("Source", "Landscape", "Portrait", "Square"):
            self.orientation.addItem(label)
        self.orientation.currentIndexChanged.connect(self._resolution_changed)
        self.res_custom = QLineEdit()
        self.res_custom.setPlaceholderText("1920x1080")
        self.res_custom.textChanged.connect(self._custom_resolution)
        self.res_custom.editingFinished.connect(self._resolution_edited)
        form.addRow("Resolution", self.res_preset)
        form.addRow("Orientation", self.orientation)
        self.res_custom_label = QLabel("Size")
        form.addRow(self.res_custom_label, self.res_custom)
        self.fit_combo = self.combo("fit", [("Pad (letterbox)", "pad"), ("Crop to fill", "crop"),
                                            ("Stretch", "stretch")])
        self.fit_combo.activated.connect(lambda _i: setattr(self, "_fit_touched", True))
        form.addRow("Fit", self.fit_combo)
        layout.addLayout(form)
        layout.addWidget(heading("Fades"))
        form = _form()
        form.addRow("Fade in", self.num("fade_in", 0, 60, 0.5, 2, " s"))
        form.addRow("Fade out", self.num("fade_out", 0, 60, 0.5, 2, " s"))
        layout.addLayout(form)
        row = QHBoxLayout()
        row.addWidget(heading("Colour"))
        row.addStretch(1)
        reset = QPushButton("Reset")
        reset.setObjectName("flat")
        reset.clicked.connect(self._reset_colors)
        row.addWidget(reset)
        layout.addLayout(row)
        form = _form()
        for name, (label, low, high, step, default) in COLOR_LABELS.items():
            form.addRow(label, self.slider(name, low, high, step, 2, default))
        layout.addLayout(form)
        layout.addWidget(hint("Double-click a slider to reset it."))
        layout.addStretch(1)
        return page

    def _tab_output(self) -> QWidget:
        page, layout = _page()
        form = _form()
        form.addRow("Save as", self.path_field(
            "output", "Save merged video", "MP4 video (*.mp4);;MKV (*.mkv);;MOV (*.mov);;All files (*.*)",
            save=True, placeholder="merged.mp4"))
        layout.addLayout(form)
        layout.addWidget(self.check("overwrite", "Replace the file if it already exists"))
        adv = Collapsible("Encoding")
        aform = _form()
        aform.addRow("Speed preset", self.combo("encoder_preset", [("Automatic", ""), *[(p, p) for p in ENCODING_PRESETS]]))
        aform.addRow("Video bitrate", self.line("bitrate", "Automatic (e.g. 5M)"))
        aform.addRow("Title tag", self.line("metadata_title", "Optional"))
        adv.body_layout.addLayout(aform)
        layout.addWidget(adv)
        tools = Collapsible("Plans, logs and tools")
        tform = _form()
        tform.addRow("Export plan", self.path_field(
            "export_plan", "Export schedule plan", "Plans (*.json);;All files (*.*)", save=True))
        tform.addRow("Write log", self.path_field(
            "log_file", "Write log file", "Log (*.txt *.log);;All files (*.*)", save=True))
        tform.addRow("FFmpeg", self.line("ffmpeg"))
        tform.addRow("ffprobe", self.line("ffprobe"))
        tools.body_layout.addLayout(tform)
        layout.addWidget(tools)
        layout.addStretch(1)
        return page

    def _build_footer(self) -> QFrame:
        footer = QFrame()
        footer.setObjectName("footer")
        row = QHBoxLayout(footer)
        row.setContentsMargins(12, 6, 8, 6)
        row.setSpacing(8)
        self.status = QLabel("Add at least two videos to begin.")
        self.status.setObjectName("muted")
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        # A long message must wrap or clip, never widen the window.
        self.status.setMinimumWidth(0)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setFixedWidth(160)
        self.progress.setVisible(False)
        self.details_button = QPushButton("Details")
        self.details_button.setObjectName("flat")
        self.details_button.setToolTip("Show exactly what will be rendered, without rendering")
        self.details_button.clicked.connect(self._show_details)
        self.preview_button = QPushButton("Preview")
        self.preview_button.setToolTip(
            "Render a quick draft and watch it before saving anything (Ctrl+P)")
        self.preview_button.clicked.connect(self._preview_clicked)
        self.render_button = QPushButton("Render")
        self.render_button.setObjectName("primary")
        self.render_button.setMinimumWidth(110)
        self.render_button.clicked.connect(self._render_clicked)
        row.addWidget(self.status, 1)
        row.addWidget(self.progress)
        row.addWidget(self.details_button)
        row.addWidget(self.preview_button)
        row.addWidget(self.render_button)
        return footer

    # ============================================================== state
    def _apply_state(self, state: dict[str, Any]) -> None:
        self._loading = True
        try:
            self.state = {**DEFAULT_STATE, **state}
            for key, setter in self._setters.items():
                setter(self.state.get(key, DEFAULT_STATE.get(key, "")))
            self.mode_switch.setCurrent(self.mode)
            self.mode_stack.setCurrentIndex(MODE_PAGES.index(self.mode))
            preset = str(self.state.get("resolution_preset") or "Auto")
            self.res_preset.setCurrentText(preset if self.res_preset.findText(preset) >= 0 else "Custom")
            self.orientation.setCurrentText(str(self.state.get("orientation") or "Source"))
            self.res_custom.setText(self.state["resolution"] if self.res_preset.currentText() == "Custom" else "")
            source = "file" if self.state["audio_track"] else "video" if self.state["audio_from_video"] else "clips"
            self.audio_source.setCurrentIndex(self.audio_source.findData(source))
            self.pip_preset.setCurrentText("Custom" if self.state["pip_position"] else "Automatic")
            self._set_border_label()
            size = re.fullmatch(r"\s*(\d+)\s*x\s*(\d+)\s*", str(self.state["pip_size"]))
            ow, _oh = self._output_dims()
            self.pip_size_slider.setValue(
                max(10, min(80, round(int(size.group(1)) * 100 / ow))) if size else 25)
            self._pip_dims = self._known_output_dims()
        finally:
            self._loading = False

    def _after_change(self, key: str) -> None:
        if key in {"strategy", "interval", "input_order", "import_plan"}:
            self._schedule_key = None
        self._schedule_refresh()

    def _schedule_refresh(self) -> None:
        self._refresh_timer.start()

    @property
    def mode(self) -> str:
        return "cuts" if self.cut_mode else self.state["mode"]

    def _mode_changed(self, mode: str) -> None:
        self.cut_mode = mode == "cuts"
        if not self.cut_mode:
            self.state["mode"] = mode
        self.mode_stack.setCurrentIndex(MODE_PAGES.index(mode))
        self._balance_center()
        self._refresh_resolution()  # a PiP background decides an Auto size
        if not self._fit_touched:  # like the CLI, split screen fills tiles by default
            wanted = "crop" if mode == "split" else "pad"
            if self.state["fit"] != wanted:
                self.state["fit"] = wanted
                self._quiet(lambda: self._quiet_set("fit", wanted))
        if self.cut_mode:
            self.player.set_add_label("Add to cut list", "Append the selected section to the "
                                      "cut list, or drag the selection onto the strip")
        else:
            self.player.set_add_label("Keep range", "Keep only the selected section in the merge")
        self._refresh()

    # ============================================================== inputs
    def _add_files(self) -> None:
        start = self.settings.value("last_dir", "", str)
        files, _ = QFileDialog.getOpenFileNames(
            self, "Add videos", start,
            "Videos (*.mp4 *.mov *.mkv *.avi *.m4v *.webm *.mpeg *.mpg);;All files (*.*)")
        if files:
            self.settings.setValue("last_dir", str(Path(files[0]).parent))
            self._add_paths([Path(f) for f in files])

    def _add_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "Add all videos in folder", self.settings.value("last_dir", "", str))
        if folder:
            self.settings.setValue("last_dir", folder)
            self._add_paths([Path(folder)])

    def _add_paths(self, paths: list[Path]) -> None:
        found: list[Path] = []
        for path in paths:
            if path.is_dir():
                found.extend(sorted(p for p in path.iterdir()
                                    if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS))
            elif path.is_file():
                found.append(path)
        skipped = 0
        added = 0
        for path in found:
            resolved = path.expanduser().resolve()
            if resolved in self.inputs or resolved.suffix.lower() not in VIDEO_EXTENSIONS:
                skipped += 1
                continue
            self.inputs.append(resolved)
            self.file_settings.setdefault(str(resolved), dict(DEFAULT_FILE_SETTINGS))
            self._probe(resolved)
            added += 1
        self._rebuild_list(select=self.inputs[-1] if added else None)
        if skipped and not added:
            self.status.setText("Those files are already added or aren't videos.")

    def _probe(self, path: Path) -> None:
        self._pool.start(ProbeTask(path, str(self.state["ffmpeg"]),
                                   str(self.state["ffprobe"]), self._signals))

    def _rebuild_list(self, select: Path | None = None) -> None:
        keep = select or self.selected
        self.list.blockSignals(True)
        self.list.clear()
        for index, path in enumerate(self.inputs):
            item = QListWidgetItem()
            item.setData(Qt.UserRole, str(path))
            self._style_item(item, index, path)
            self.list.addItem(item)
            if path == keep:
                self.list.setCurrentItem(item)
        self.list.blockSignals(False)
        self.list_stack.setCurrentIndex(1 if self.inputs else 0)
        self._refresh_resolution()  # the main video may have changed
        if keep not in self.inputs:
            keep = self.inputs[0] if self.inputs else None
            if keep is not None:
                self.list.setCurrentRow(0)
        self._select(keep)
        self._schedule_key = None
        self._schedule_refresh()

    def _style_item(self, item: QListWidgetItem, index: int, path: Path) -> None:
        info = self.infos.get(path)
        error = self.errors.get(path)
        if error:
            meta = "Can't read this file"
        elif info is None:
            meta = "Reading…"
        else:
            meta = f"{fmt_time(info.duration)} · {info.width}×{info.height}"
        item.setText(f"{index + 1}  {path.name}{self._role_tag(path)}\n{meta}")
        item.setToolTip(str(path) + (f"\n{error}" if error else ""))
        item.setSizeHint(QSize(0, 52))
        item.setIcon(QIcon(self._thumb_icon(index, path)))

    def _thumb_icon(self, index: int, path: Path) -> QPixmap:
        size = QSize(72, 40)
        pixmap = QPixmap(size)
        pixmap.fill(QColor("#0b0d10"))
        image = self.thumbs.get(path)
        painter = QPainter(pixmap)
        if image is not None:
            scaled = image.scaled(size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            painter.drawImage((size.width() - scaled.width()) // 2,
                              (size.height() - scaled.height()) // 2, scaled)
        painter.fillRect(0, 0, 4, size.height(), series_color(index))
        painter.end()
        return pixmap

    def _order_changed(self) -> None:
        by_name = {str(p): p for p in self.inputs}
        self.inputs = [by_name[self.list.item(i).data(Qt.UserRole)] for i in range(self.list.count())]
        self._rebuild_list()

    def _move_selected(self, delta: int) -> None:
        if self.selected is None:
            return
        i = self.inputs.index(self.selected)
        j = i + delta
        if 0 <= j < len(self.inputs):
            self.inputs[i], self.inputs[j] = self.inputs[j], self.inputs[i]
            self._rebuild_list()

    def _remove_selected(self) -> None:
        if self.selected is None:
            return
        i = self.inputs.index(self.selected)
        path = self.inputs.pop(i)
        self.file_settings.pop(str(path), None)
        if any(c.path == path for c in self.cuts):
            self.cuts = [c for c in self.cuts if c.path != path]
            self.cut_index = min(self.cut_index, len(self.cuts) - 1)
        self.selected = None
        self._rebuild_list(select=self.inputs[min(i, len(self.inputs) - 1)] if self.inputs else None)

    def _on_probed(self, key: str, info: VideoInfo) -> None:
        path = Path(key)
        if path not in self.inputs:
            return
        self.infos[path] = info
        self.errors.pop(path, None)
        self._refresh_resolution()  # an Auto size comes from the main video
        self._refresh_item(path)
        if path == self.selected:
            self._select(path, reload_player=True)
        self._schedule_key = None
        self._schedule_refresh()

    def _on_probe_failed(self, key: str, detail: str) -> None:
        path = Path(key)
        self.errors[path] = detail
        self._log(f"Could not read {path.name}: {detail}")
        self._refresh_item(path)
        if path == self.selected:
            self.clip_meta.setText(detail)

    def _on_thumbnail(self, key: str, image: QImage) -> None:
        path = Path(key)
        self.thumbs[path] = image
        self._refresh_item(path)
        self._schedule_refresh()

    def _refresh_item(self, path: Path) -> None:
        if path not in self.inputs:
            return
        index = self.inputs.index(path)
        item = self.list.item(index)
        if item is not None:
            self._style_item(item, index, path)

    # --------------------------------------------------------- selection
    def _selection_changed(self, current: QListWidgetItem | None, _previous: Any) -> None:
        self._select(Path(current.data(Qt.UserRole)) if current else None)

    def _select(self, path: Path | None, reload_player: bool = True) -> None:
        self.selected = path
        self.up_button.setEnabled(path is not None)
        self.down_button.setEnabled(path is not None)
        self.remove_button.setEnabled(path is not None)
        if path is None:
            self.clip_stack.setCurrentIndex(0)
            self.player.load(None)
            return
        info = self.infos.get(path)
        index = self.inputs.index(path) + 1
        self.clip_title.setText(f"{index}. {path.name}")
        self.clip_meta.setText(self.errors.get(path) or self._meta_text(info))
        settings = self.file_settings.setdefault(str(path), dict(DEFAULT_FILE_SETTINGS))
        self._loading = True
        try:
            for key, setter in self._clip_setters.items():
                setter(settings.get(key, ""))
            row, _, col = settings.get("position", "").partition(",")
            self.clip_row.set_text_value(row)
            self.clip_col.set_text_value(col)
        finally:
            self._loading = False
        self._populate_ranges()
        self.clip_stack.setCurrentIndex(1)
        if reload_player and (info is not None or path in self.errors):
            if path != self.player.path:
                self.player.load(path, info.duration if info else 0.0, info.fps if info else None)
        elif info is None:
            self.player.load(None)
            self.player.message.setText("Reading file…")

    # -------------------------------------------------------- trim ranges
    def _ranges(self) -> list[tuple[float, float]]:
        if self.selected is None:
            return []
        text = self.file_settings[str(self.selected)].get("trim", "")
        ranges = []
        for part in filter(None, (p.strip() for p in text.split(";"))):
            m = RANGE_PATTERN.fullmatch(part)
            if m:
                try:
                    ranges.append((float(m.group(1)), float(m.group(2))))
                except ValueError:
                    pass
        return ranges

    def _store_ranges(self, ranges: list[tuple[float, float]]) -> None:
        if self.selected is None:
            return
        self.file_settings[str(self.selected)]["trim"] = ";".join(
            f"{a:.3f}:{b:.3f}" for a, b in ranges)
        self._populate_ranges()
        self._schedule_key = None
        self._schedule_refresh()

    def _populate_ranges(self) -> None:
        ranges = self._ranges()
        self.trim_list.clear()
        for a, b in ranges:
            self.trim_list.addItem(f"{fmt_time(a)}  →  {fmt_time(b)}   ({b - a:.1f}s)")
        if self.cut_mode:  # show which parts of this video the cut list uses
            ranges = [(c.start, c.end) for c in self.cuts if c.path == self.selected]
        self.player.set_ranges(ranges)

    def _range_added(self, start: float, end: float) -> None:
        if self.cut_mode:
            self._add_cut(start, end, None)
            return
        self._store_ranges(sorted([*self._ranges(), (start, end)]))
        self.tabs.setCurrentIndex(1)

    # ------------------------------------------------------------ cut list
    def _source_duration(self, path: Path) -> float | None:
        info = self.infos.get(path)
        return info.duration if info else None

    def _add_cut(self, start: float, end: float, index: int | None) -> None:
        path = self.player.path or self.selected
        if path is None:
            return
        limit = self._source_duration(path)
        if limit is not None:
            end = min(end, limit)
        if end - start < 0.1:
            return
        position = len(self.cuts) if index is None else max(0, min(index, len(self.cuts)))
        self.cuts.insert(position, CutClip(path, start, end))
        self.cut_index = position
        self._after_cuts_changed()

    def _after_cuts_changed(self) -> None:
        self._refresh_cuts()
        self._schedule_refresh()

    def _refresh_cuts(self) -> None:
        colors = [series_color(self.inputs.index(c.path) if c.path in self.inputs else 0)
                  for c in self.cuts]
        self.cut_strip.set_clips(self.cuts, colors, [c.path.name for c in self.cuts],
                                 self.cut_index)
        clip = self.cuts[self.cut_index] if 0 <= self.cut_index < len(self.cuts) else None
        self._loading = True
        try:
            for spin in (self.cut_start, self.cut_end, self.cut_speed):
                spin.setEnabled(clip is not None)
            self.cut_duplicate.setEnabled(clip is not None)
            self.cut_remove.setEnabled(clip is not None)
            if clip is None:
                self.cut_title.setText("Nothing selected")
            else:
                self.cut_title.setText(f"{self.cut_index + 1}. {clip.path.name}")
                self.cut_start.setValue(clip.start)
                self.cut_end.setValue(clip.end)
                self.cut_speed.setValue(clip.speed)
        finally:
            self._loading = False
        if self.cut_mode:
            self._populate_ranges()

    def _cut_selected(self, index: int) -> None:
        if not 0 <= index < len(self.cuts):
            return
        self.cut_index = index
        clip = self.cuts[index]
        if clip.path != self.selected and clip.path in self.inputs:
            self.list.setCurrentRow(self.inputs.index(clip.path))
        self._refresh_cuts()
        QTimer.singleShot(250, lambda: self.player.seek_to(clip.start))

    def _cut_reorder(self, source: int, target: int) -> None:
        clip = self.cuts.pop(source)
        self.cuts.insert(target, clip)
        self.cut_index = target
        self._after_cuts_changed()

    def _cut_edge(self, index: int, start: float, end: float) -> None:
        if not 0 <= index < len(self.cuts):
            return
        clip = self.cuts[index]
        limit = self._source_duration(clip.path)
        start = max(0.0, start)
        end = min(end, limit) if limit is not None else end
        if end - start < 0.1:
            return
        clip.start, clip.end = start, end
        self.cut_index = index
        self._after_cuts_changed()

    def _cut_dropped(self, start: float, end: float, index: int) -> None:
        self._add_cut(start, end, index)

    def _cut_remove(self, index: int) -> None:
        if 0 <= index < len(self.cuts):
            del self.cuts[index]
            self.cut_index = min(index, len(self.cuts) - 1)
            self._after_cuts_changed()

    def _cut_duplicate(self) -> None:
        if 0 <= self.cut_index < len(self.cuts):
            c = self.cuts[self.cut_index]
            self.cuts.insert(self.cut_index + 1, CutClip(c.path, c.start, c.end, c.speed))
            self.cut_index += 1
            self._after_cuts_changed()

    def _cut_fields_changed(self, _value: float) -> None:
        if self._loading or not 0 <= self.cut_index < len(self.cuts):
            return
        clip = self.cuts[self.cut_index]
        start, end, speed = self.cut_start.value(), self.cut_end.value(), self.cut_speed.value()
        limit = self._source_duration(clip.path)
        if limit is not None:
            end = min(end, limit)
        if end - start >= 0.1:
            clip.start, clip.end = start, end
        clip.speed = speed
        self._after_cuts_changed()

    def _save_cuts(self) -> None:
        try:
            plan = plan_from_clips([(c.path, c.start, c.end, c.speed) for c in self.cuts])
        except MergeError as exc:
            QMessageBox.warning(self, "Save cut list", str(exc))
            return
        chosen, _ = QFileDialog.getSaveFileName(
            self, "Save cut list", "cut-list.json", "Plans (*.json)")
        if chosen:
            try:
                save_schedule_plan(Path(chosen), plan.inputs, plan.segments, overwrite=True)
            except MergeError as exc:
                QMessageBox.warning(self, "Save cut list", str(exc))

    def _load_cuts(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self, "Load cut list", "", "Plans (*.json);;All files (*.*)")
        if not chosen:
            return
        try:
            plan = load_schedule_plan(Path(chosen))
        except MergeError as exc:
            QMessageBox.warning(self, "Load cut list", str(exc))
            return
        self._add_paths([p for p in plan.inputs if p.is_file()])
        self.cuts = [
            CutClip(plan.inputs[s.source_index], s.start, s.start + s.duration, s.speed)
            for s in plan.segments
        ]
        self.cut_index = 0 if self.cuts else -1
        self.mode_switch.setCurrent("cuts")
        self._mode_changed("cuts")
        self._after_cuts_changed()

    def _remove_range(self) -> None:
        row = self.trim_list.currentRow()
        ranges = self._ranges()
        if 0 <= row < len(ranges):
            del ranges[row]
            self._store_ranges(ranges)

    def _clear_ranges(self) -> None:
        self._store_ranges([])

    def _clip_cell_changed(self, _value: float) -> None:
        if self._loading or self.selected is None:
            return
        row, col = self.clip_row.text_value(), self.clip_col.text_value()
        value = f"{int(float(row))},{int(float(col))}" if row and col else ""
        self.file_settings[str(self.selected)]["position"] = value
        self._schedule_refresh()

    # --------------------------------------------------- dependent controls
    def _grid_changed(self, _index: int) -> None:
        if self._loading:
            return
        self.state["split_grid"] = self.grid_combo.currentData() or ""
        self._schedule_refresh()

    def _audio_source_changed(self, _index: int) -> None:
        if self._loading:
            return
        source = self.audio_source.currentData()
        if source != "file":
            self.state["audio_track"] = ""
            self._quiet(lambda: self._quiet_set("audio_track", ""))
        if source != "video":
            self.state["audio_from_video"] = ""
        elif not self.state["audio_from_video"] and self.inputs:
            self.state["audio_from_video"] = str(self.inputs[0])
        self._schedule_refresh()
        self._sync_audio_visibility()

    def _audio_video_changed(self, _index: int) -> None:
        if not self._loading and self.audio_source.currentData() == "video":
            self.state["audio_from_video"] = self.audio_video.currentData() or ""
            self._schedule_refresh()

    def _sync_audio_visibility(self) -> None:
        source = self.audio_source.currentData()
        muted = bool(self.state["no_audio"])
        self.audio_panel.setEnabled(not muted)
        for widget, show in ((self.audio_file, source == "file"), (self.audio_file_label, source == "file"),
                             (self.audio_video, source == "video"), (self.audio_video_label, source == "video"),
                             (self.audio_mode, source != "clips"), (self.audio_mode_label, source != "clips"),
                             (self.audio_bg, source in ("file", "video"))):
            widget.setVisible(show)

    def _quiet(self, fn: Callable[[], None]) -> None:
        was = self._loading
        self._loading = True
        try:
            fn()
        finally:
            self._loading = was

    def _resolution_changed(self, _index: int = 0) -> None:
        if self._loading:
            return
        self.state["resolution_preset"] = self.res_preset.currentText()
        self.state["orientation"] = self.orientation.currentText()
        if self.state["resolution_preset"] == "Custom":
            self.state["resolution"] = self.res_custom.text().strip()
        self._refresh_resolution()
        self._schedule_refresh()

    def _resolution_edited(self) -> None:
        self._refresh_resolution()
        self._schedule_refresh()

    def _custom_resolution(self, text: str) -> None:
        if not self._loading and self.res_preset.currentText() == "Custom":
            # PiP pixels follow once typing is finished (see _refresh_resolution):
            # a half-typed "1280x7" must not shrink the overlay.
            self.state["resolution"] = text.strip()
            self._schedule_refresh()

    def _refresh_resolution(self) -> None:
        """Recompute the derived output size and keep PiP pixels in step with it.

        Called whenever something the size depends on changes: the preset, the
        orientation, a typed size, or which video is the main one.
        """
        if self._loading:
            return
        preset = str(self.state.get("resolution_preset") or "Auto")
        if preset != "Custom":
            main = self._main_info()
            if preset == "Auto" and main is None:
                return  # nothing to derive a size from yet; keep what is stored
            self.state["resolution"] = resolution_for(
                preset, str(self.state.get("orientation") or "Source"),
                (main.width, main.height) if main else None)
        new = self._known_output_dims()
        old, self._pip_dims = self._pip_dims, new
        if old is not None and new is not None and old != new:
            self._rescale_pip(old, new)

    def _rescale_pip(self, old: tuple[int, int], new: tuple[int, int]) -> None:
        """Convert the PiP pixel settings from ``old`` to ``new`` output dimensions."""
        fx, fy = new[0] / old[0], new[1] / old[1]
        uniform = min(fx, fy)

        def even(value: float, minimum: int) -> int:
            return max(minimum, int(value) // 2 * 2)

        def pair(key: str, separator: str) -> tuple[int, int] | None:
            found = re.fullmatch(rf"\s*(\d+)\s*{separator}\s*(\d+)\s*", str(self.state[key]))
            return (int(found.group(1)), int(found.group(2))) if found else None

        updates: dict[str, str] = {}
        size = pair("pip_size", "[xX]")
        if size:
            updates["pip_size"] = f"{even(size[0] * fx, 2)}x{even(size[1] * fy, 2)}"
        position = pair("pip_position", ",")
        if position and self.pip_preset.currentText() == "Custom":
            updates["pip_position"] = f"{even(position[0] * fx, 0)},{even(position[1] * fy, 0)}"
        for key, minimum in (("pip_margin", 0), ("pip_border_width", 2)):
            text = str(self.state[key]).strip()
            if text.isdigit():
                updates[key] = str(even(int(text) * uniform, minimum))
        self.state.update(updates)

        def show() -> None:
            for key, value in updates.items():
                self._quiet_set(key, value)
            if "pip_size" in updates:
                self.pip_size_slider.setValue(
                    max(10, min(80, round(int(updates["pip_size"].split("x")[0]) * 100 / new[0]))))

        self._quiet(show)
        self._apply_pip_preset()  # presets other than Custom follow the new size

    def _reset_colors(self) -> None:
        self._loading = True
        try:
            for name, (_l, _lo, _hi, _s, default) in COLOR_LABELS.items():
                self.state[name] = f"{default:g}"
                self._setters[name](self.state[name])
        finally:
            self._loading = False
        self._schedule_refresh()

    def _main_info(self) -> VideoInfo | None:
        if not self.inputs:
            return None
        path = self.inputs[0]
        if self.state["mode"] == "pip":
            try:
                path = pip_inputs(self.inputs, self.state)[0]
            except MergeError:
                pass
        return self.infos.get(path)

    def _known_output_dims(self) -> tuple[int, int] | None:
        """The output size, or None while it depends on a video not yet read."""
        match = re.fullmatch(r"\s*(\d+)\s*[xX]\s*(\d+)\s*", str(self.state.get("resolution", "")))
        if match and int(match.group(1)) > 0 and int(match.group(2)) > 0:
            return int(match.group(1)), int(match.group(2))
        main = self._main_info()
        return (main.width, main.height) if main else None

    def _output_dims(self) -> tuple[int, int]:
        return self._known_output_dims() or (1280, 720)

    # ------------------------------------------------------------ PiP
    def _role_tag(self, path: Path) -> str:
        if self.mode != "pip" or len(self.inputs) < 2:
            return ""
        try:
            main, overlay = pip_inputs(self.inputs, self.state)
        except MergeError:
            return ""
        return "   ▣ Background" if path == main else "   ◧ Overlay" if path == overlay else ""

    def _restyle_items(self) -> None:
        for index, path in enumerate(self.inputs):
            item = self.list.item(index)
            if item is not None:
                self._style_item(item, index, path)

    @staticmethod
    def _meta_text(info: VideoInfo | None) -> str:
        if info is None:
            return "Reading file…"
        first = [fmt_time(info.duration), f"{info.width}×{info.height}"]
        if info.fps:
            first.append(f"{info.fps:g} fps")
        first.append(info.video_codec)
        second = [f"audio {info.audio_codec}" if info.has_audio else "no audio"]
        if info.file_size_bytes:
            second.append(f"{info.file_size_bytes / 1_000_000:.1f} MB")
        if info.bitrate:
            second.append(f"{info.bitrate / 1_000_000:.1f} Mbps")
        return " · ".join(first) + "\n" + " · ".join(second)

    def _list_menu(self, pos) -> None:
        item = self.list.itemAt(pos)
        if item is None:
            return
        path = Path(item.data(Qt.UserRole))
        menu = QMenu(self)
        can_pip = len(self.inputs) >= 2
        background = menu.addAction("Use as picture-in-picture background")
        overlay = menu.addAction("Use as picture-in-picture overlay")
        swap = menu.addAction("Swap background and overlay")
        for action in (background, overlay, swap):
            action.setEnabled(can_pip)
        menu.addSeparator()
        remove = menu.addAction("Remove")
        chosen = menu.exec(self.list.viewport().mapToGlobal(pos))
        if chosen is background:
            self._pip_assign(path, "main")
        elif chosen is overlay:
            self._pip_assign(path, "overlay")
        elif chosen is swap:
            self._pip_assign(None, "swap")
        elif chosen is remove:
            self.list.setCurrentItem(item)
            self._remove_selected()

    def _pip_assign(self, path: Path | None, role: str) -> None:
        try:
            main, overlay = (str(p) for p in pip_inputs(self.inputs, self.state))
        except MergeError:
            return
        if role == "swap":
            main, overlay = overlay, main
        elif role == "main":
            if str(path) == overlay:
                overlay = main
            main = str(path)
        else:
            if str(path) == main:
                main = overlay
            overlay = str(path)
        self.state["pip_main"], self.state["pip_overlay"] = main, overlay
        self.mode_switch.setCurrent("pip")
        self._mode_changed("pip")
        self._apply_pip_preset()
        self._schedule_refresh()

    def _pip_swap(self) -> None:
        main, overlay = self.pip_main.currentIndex(), self.pip_overlay.currentIndex()
        self.pip_main.setCurrentIndex(overlay)
        self.pip_overlay.setCurrentIndex(main)

    def _pip_roles_changed(self, _index: int) -> None:
        if self._loading or self.pip_main.count() == 0:
            return
        main, overlay = self.pip_main.currentData(), self.pip_overlay.currentData()
        if main == overlay:  # keep the two roles distinct
            other = next((self.pip_overlay.itemData(i) for i in range(self.pip_overlay.count())
                          if self.pip_overlay.itemData(i) != main), "")
            self._quiet(lambda: self.pip_overlay.setCurrentIndex(self.pip_overlay.findData(other)))
            overlay = other
        self.state["pip_main"], self.state["pip_overlay"] = main, overlay
        self._refresh_resolution()  # an Auto size follows the background video
        self._apply_pip_preset()
        self._schedule_refresh()

    def _pip_geometry(self) -> tuple[int, int, tuple[int, int], int] | None:
        try:
            state = {**self.state, "pip_position": "", "mode": "pip"}
            job = prepare_job(self.inputs, state, self.file_settings)
            main, overlay = job.inputs
            ow, oh = self._output_dims()
            info = self.infos.get(overlay)
            if info is None:
                return None
            size, _pos, _bw = job.options.resolved_pip_geometry((info.width, info.height), (ow, oh))
            margin = job.options.pip_margin
            if margin is None:
                margin = max(2, ((min(size) + 39) // 40) * 2)
            return ow, oh, size, margin
        except (MergeError, ValueError):
            return None

    def _apply_pip_preset(self) -> None:
        preset = self.pip_preset.currentText()
        if preset == "Custom":
            return
        if preset == "Automatic":
            self.state["pip_position"] = ""
            return
        geometry = self._pip_geometry()
        if geometry is None:
            return
        ow, oh, (pw, ph), m = geometry
        spots = {
            "Top left": (m, m), "Top right": (ow - pw - m, m),
            "Bottom left": (m, oh - ph - m), "Bottom right": (ow - pw - m, oh - ph - m),
            "Center": ((ow - pw) // 2, (oh - ph) // 2),
        }
        x, y = spots[preset]
        x = max(0, min(ow - pw, x)) // 2 * 2
        y = max(0, min(oh - ph, y)) // 2 * 2
        self.state["pip_position"] = f"{x},{y}"

    def _pip_preset_changed(self, _index: int) -> None:
        if self._loading:
            return
        self._apply_pip_preset()
        self._schedule_refresh()

    def _pip_size_changed(self, percent: float) -> None:
        if self._loading:
            return
        ow, oh = self._output_dims()
        self.state["pip_size"] = f"{max(2, int(ow * percent / 100) // 2 * 2)}x{max(2, int(oh * percent / 100) // 2 * 2)}"
        self._apply_pip_preset()
        self._schedule_refresh()

    def _pip_dragged(self, x: int, y: int) -> None:
        self.state["pip_position"] = f"{x},{y}"
        self._quiet(lambda: self.pip_preset.setCurrentText("Custom"))
        self._schedule_refresh()

    def _pick_border(self) -> None:
        current = QColor(self.state["pip_border"] or "#ffffff")
        color = QColorDialog.getColor(current, self, "Overlay border colour")
        if color.isValid():
            self._set_border(color.name())

    def _set_border(self, value: str) -> None:
        self.state["pip_border"] = value
        self._set_border_label()
        self._schedule_refresh()

    def _set_border_label(self) -> None:
        value = self.state["pip_border"]
        if value and value.startswith("#"):
            fg = "#000" if QColor(value).lightness() > 128 else "#fff"
            self.border_button.setText(value.upper())
            self.border_button.setStyleSheet(f"background:{value};color:{fg};")
        else:
            self.border_button.setText(value or "None")
            self.border_button.setStyleSheet("")

    def _reshuffle(self) -> None:
        self._schedule_key = None
        self._refresh()

    def _segment_moved(self, source: int, target: int) -> None:
        """Manual reorder of the merge timeline; the render uses this exact order."""
        segments = list(self.schedule)
        if not (0 <= source < len(segments) and 0 <= target < len(segments)):
            return
        segments.insert(target, segments.pop(source))
        self.schedule = tuple(segments)
        self._manual_order = True
        self.schedule_bar.set_schedule(self.schedule, [p.name for p in self.inputs])
        self.reset_order_button.setVisible(True)

    # =============================================================== refresh
    def _refresh(self) -> None:
        mode = self.mode
        n = len(self.inputs)
        self.count_label.setText(f"{n} video{'s' if n != 1 else ''}" if n else "")
        self.bottom_stack.setCurrentIndex({"interleave": 0, "cuts": 2}.get(mode, 1))
        self.common_form.setRowVisible(0, mode != "cuts")
        self._refresh_cuts()
        self.layout_heading.setText("LAYOUT" if mode == "split" else "PICTURE IN PICTURE")
        self.canvas_swap.setVisible(mode == "pip")
        self._restyle_items()
        self.shuffle_button.setVisible(self.state["strategy"] == "random" and mode == "interleave")
        self._sync_clip_visibility(mode)
        self._sync_choices()
        self._sync_audio_visibility()
        self.res_custom.setVisible(self.res_preset.currentText() == "Custom")
        self.res_custom_label.setVisible(self.res_preset.currentText() == "Custom")
        self.layout_preview.thumbs = {i: self.thumbs[p] for i, p in enumerate(self.inputs) if p in self.thumbs}

        job: Job | None = None
        problem = ""
        try:
            job = self._build_job()
        except (MergeError, ValueError, OSError) as exc:
            problem = str(exc)
        if mode == "interleave":
            self._refresh_schedule(job, problem)
        elif mode == "cuts":
            pass
        else:
            self._refresh_layout(job, problem, mode)

        if self._render is None:
            if problem:
                self.status.setText(problem)
                self.status.setObjectName("error" if n >= 2 else "muted")
            else:
                self.status.setText(self._ready_message(mode))
                self.status.setObjectName("muted")
            self.status.style().unpolish(self.status)
            self.status.style().polish(self.status)
            self.render_button.setEnabled(job is not None)
        total = (self.cut_strip.total() if mode == "cuts"
                 else self.schedule_bar.total() if mode == "interleave" and self.schedule else 0)
        self.summary.setText(f"Output ≈ {fmt_time(total)}" if total else "")

    def _ready_message(self, mode: str) -> str:
        label = {"interleave": "Interleave", "cuts": "Cut list", "split": "Split screen",
                 "pip": "Picture in picture"}[mode]
        count = len(self.cuts) if mode == "cuts" else len(self.inputs)
        unit = "clips" if mode == "cuts" else "videos"
        return f"Ready · {label} · {count} {unit}"

    def _sync_clip_visibility(self, mode: str) -> None:
        show = {
            "interval": mode == "interleave",
            "weight": mode == "interleave" and self.state["strategy"] == "weighted",
            "speed": True,
            "cell": mode == "split",
        }
        for key, (label, widget) in self._clip_rows.items():
            label.setVisible(show[key])
            widget.setVisible(show[key])
        self.trim_section.setVisible(mode == "interleave")

    def _sync_choices(self) -> None:
        """Keep list-derived combo boxes (PiP roles, grid, audio video) current."""
        names = [(p.name, str(p)) for p in self.inputs]
        self._loading = True
        try:
            for combo in (self.pip_main, self.pip_overlay, self.audio_video):
                current = combo.currentData()
                combo.clear()
                for label, data in names:
                    combo.addItem(label, data)
                index = combo.findData(current)
                combo.setCurrentIndex(index if index >= 0 else 0)
            if names:
                main = self.state["pip_main"] if self.state["pip_main"] in dict(
                    (d, l) for l, d in names) else names[0][1]
                overlay = self.state["pip_overlay"]
                if overlay not in dict((d, l) for l, d in names) or overlay == main:
                    overlay = next((d for _l, d in names if d != main), "")
                self.state["pip_main"], self.state["pip_overlay"] = main, overlay
                self.pip_main.setCurrentIndex(self.pip_main.findData(main))
                self.pip_overlay.setCurrentIndex(max(0, self.pip_overlay.findData(overlay)))
                video = self.state["audio_from_video"]
                if video:
                    self.audio_video.setCurrentIndex(max(0, self.audio_video.findData(video)))
                if self.audio_source.currentData() == "video":
                    # The combo falls back to the first video when the chosen one
                    # was removed or none was picked yet; render what it shows.
                    self.state["audio_from_video"] = self.audio_video.currentData() or ""
            count = max(1, len(self.inputs))
            choices = [("Auto", "")]
            for columns in range(1, count + 1):
                choices.append((f"{columns} × {(count + columns - 1) // columns}",
                                f"{columns}x{(count + columns - 1) // columns}"))
            self.grid_combo.clear()
            seen: set[str] = set()
            for label, data in choices:
                if data not in seen:
                    seen.add(data)
                    self.grid_combo.addItem(label, data)
            wanted = self.state["split_grid"]
            if wanted and self.grid_combo.findData(wanted) < 0:
                self.grid_combo.addItem(wanted.replace("x", " × "), wanted)
            self.grid_combo.setCurrentIndex(max(0, self.grid_combo.findData(wanted)))
        finally:
            self._loading = False

    def _refresh_schedule(self, job: Job | None, problem: str) -> None:
        if job is None:
            self.schedule = ()
            self._manual_order = False
            self.reset_order_button.setVisible(False)
            self.schedule_bar.set_message(
                problem if len(self.inputs) >= 2 else "Add two or more videos to see the merge timeline.")
            return
        key = (
            tuple(self.inputs), self.state["interval"], self.state["speed"], self.state["strategy"],
            self.state["input_order"], self.state["import_plan"],
            tuple(sorted((k, v["interval"], v["speed"], v["weight"], v["trim"])
                         for k, v in self.file_settings.items())),
            tuple(sorted((str(p), i.duration) for p, i in self.infos.items())),
        )
        if key != self._schedule_key:
            try:
                self.schedule = interleave_schedule(job, self.infos)
                self._schedule_key = key
                self._manual_order = False
                self._adopt_saved_order()
            except (MergeError, ValueError, OSError) as exc:
                self.schedule = ()
                self._manual_order = False
                self._schedule_key = None
                self.schedule_bar.set_message(str(exc))
                return
        self.schedule_bar.set_schedule(self.schedule, [p.name for p in self.inputs])
        self.reset_order_button.setVisible(self._manual_order)

    def _adopt_saved_order(self) -> None:
        """Restore the hand-ordered timeline stored in a profile, if it still fits."""
        saved, self._saved_order = self._saved_order, None
        if saved is None:
            return
        if any(p not in self.infos for p in self.inputs):
            self._saved_order = saved  # metadata still loading: try again
            return
        try:
            validate_schedule([self.infos[p] for p in self.inputs], saved)
        except MergeError:
            return  # the videos changed since the profile was saved
        self.schedule = tuple(saved)
        self._manual_order = True

    def _refresh_layout(self, job: Job | None, problem: str, mode: str) -> None:
        preview = self.layout_preview
        if job is None:
            preview.clear(problem or "Add two or more videos.")
            return
        ow, oh = self._output_dims()
        preview.canvas = (ow, oh)
        names = {p: i for i, p in enumerate(self.inputs)}
        try:
            if mode == "split":
                opts = job.options
                columns, rows = opts.resolved_split_grid(len(job.inputs), ow, oh)
                positions = opts.resolved_split_positions(job.inputs, (columns, rows))
                gap = opts.split_gap
                cw = (ow - gap * (columns - 1)) / columns
                ch = (oh - gap * (rows - 1)) / rows
                preview.tiles = [
                    (QRectF(col * (cw + gap), row * (ch + gap), cw, ch), names[path], path.name)
                    for path, (row, col) in zip(job.inputs, positions)
                ]
                preview.pip = None
            else:
                main, overlay = job.inputs
                info = self.infos.get(overlay)
                if info is None:
                    preview.clear("Reading video details…")
                    return
                (pw, ph), (x, y), _bw = job.options.resolved_pip_geometry(
                    (info.width, info.height), (ow, oh))
                preview.tiles = [(QRectF(0, 0, ow, oh), names[main], main.name)]
                border = job.options.pip_border_color
                preview.pip = (QRectF(x, y, pw, ph), names[overlay], overlay.name,
                               QColor(border) if border and QColor(border).isValid() else None,
                               job.options.pip_opacity)
        except (MergeError, ValueError) as exc:
            preview.clear(str(exc))
            return
        preview.update()

    # ================================================================ render
    def _render_clicked(self) -> None:
        if self._render is not None:
            self._cancel_render()
            return
        self._start_render(preview=False)

    def _preview_clicked(self) -> None:
        if self._render is None:
            self._start_render(preview=True)

    def _discard_preview(self) -> None:
        folder, self._preview_dir = self._preview_dir, None
        if folder is not None:
            try:
                folder.cleanup()
            except OSError:
                shutil.rmtree(folder.name, ignore_errors=True)

    def _start_render(self, preview: bool) -> None:
        overrides: dict[str, Any] = {}
        if preview:
            self._discard_preview()
            self._preview_dir = tempfile.TemporaryDirectory(prefix="video-merger-preview-")
            overrides = {
                "preview": True, "overwrite": True, "export_plan": "", "log_file": "",
                "output": str(Path(self._preview_dir.name) / "preview.mp4"),
            }
        job = self._checked_job(overrides)
        if job is None:
            self._discard_preview()
            return
        if not preview and job.actual_output.exists() and not job.options.overwrite:
            answer = QMessageBox.question(
                self, "File exists", f"“{job.actual_output.name}” already exists. Replace it?")
            if answer != QMessageBox.Yes:
                return
            job = self._checked_job({"overwrite": True})
            if job is None:
                return
        self._render_is_preview = preview
        schedule = job.schedule
        if job.mode == "interleave":
            self._refresh_timer.stop()
            self._refresh()
            schedule = self.schedule or None
        self.player.pause()
        self.log_panel.clear()
        self._log(f"{'Rendering a preview of' if preview else 'Rendering'} "
                  f"{len(job.inputs)} videos → {job.actual_output}")
        worker = RenderWorker(job, schedule, self)
        worker.progress.connect(self._render_progress)
        worker.log.connect(self._log)
        worker.succeeded.connect(self._render_done)
        worker.failed.connect(self._render_failed)
        worker.cancelled.connect(self._render_cancelled)
        worker.finished.connect(self._render_finished)
        self._render = worker
        self._set_busy(True)
        worker.start()

    def _build_job(self, overrides: dict[str, Any] | None = None) -> Job:
        # Final renders are never drafts; the Preview button asks for one explicitly.
        state = {**self.state, "preview": False, **(overrides or {})}
        if self.cut_mode:
            if not self.cuts:
                raise MergeError("Add clips to the cut list: drag across a video's timeline "
                                 "to select a section, then drop it on the strip.")
            return prepare_cut_job(self.cuts, state, self.file_settings)
        return prepare_job(self.inputs, state, self.file_settings)

    def _checked_job(self, overrides: dict[str, Any] | None = None) -> Job | None:
        try:
            job = self._build_job(overrides)
            check_job_files(job)
            return job
        except (MergeError, ValueError, OSError) as exc:
            QMessageBox.warning(self, "Can't render yet", str(exc))
            return None

    def _set_busy(self, busy: bool) -> None:
        self.progress.setVisible(busy)
        self.progress.setValue(0)
        self.render_button.setText("Cancel" if busy else "Render")
        self.render_button.setObjectName("danger" if busy else "primary")
        self.render_button.style().unpolish(self.render_button)
        self.render_button.style().polish(self.render_button)
        self.details_button.setEnabled(not busy)
        self.preview_button.setEnabled(not busy)
        self.mode_switch.setEnabled(not busy)
        self.tabs.setEnabled(not busy)
        self.list.setEnabled(not busy)

    def _cancel_render(self) -> None:
        if self._render is not None:
            self.status.setText("Cancelling…")
            self._render.cancel()

    def _render_progress(self, fraction: float, speed: str) -> None:
        self.progress.setValue(int(fraction * 1000))
        label = "Rendering preview" if self._render_is_preview else "Rendering"
        self.status.setText(f"{label}… {fraction * 100:.0f}%" + (f" · {speed}" if speed else ""))

    def _show_preview(self, path: Path) -> None:
        dialog = PreviewDialog(path, Path(str(self.state["output"]) or "merged.mp4").name, self)
        dialog.exec()
        wants_final = dialog.choice == "final"
        dialog.deleteLater()
        self._discard_preview()
        if wants_final:
            QTimer.singleShot(0, lambda: self._start_render(preview=False))
        else:
            self.status.setText("Preview discarded — nothing was saved")

    def _render_done(self, output: str) -> None:
        if self._render_is_preview:
            self._log(f"Preview ready: {output}")
            self.status.setText("Preview ready")
            self._show_preview(Path(output))
            return
        self._log(f"Render complete: {output}")
        self.status.setText(f"Done · {Path(output).name}")
        box = QMessageBox(self)
        box.setWindowTitle("Render complete")
        box.setText(f"Created {Path(output).name}")
        box.setInformativeText(str(Path(output).parent))
        play = box.addButton("Play", QMessageBox.AcceptRole)
        folder = box.addButton("Show folder", QMessageBox.ActionRole)
        box.addButton("Close", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is play:
            QDesktopServices.openUrl(QUrl.fromLocalFile(output))
        elif box.clickedButton() is folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(output).parent)))

    def _render_failed(self, message: str) -> None:
        self._log(f"ERROR: {message}")
        self.status.setText("Render failed")
        self._discard_preview()
        QMessageBox.critical(self, "Render failed", message)

    def _render_cancelled(self) -> None:
        self._log("Render cancelled. FFmpeg was stopped and no partial files were left.")
        self.status.setText("Render cancelled")
        self._discard_preview()

    def _render_finished(self) -> None:
        worker, self._render = self._render, None
        if worker is not None:
            worker.deleteLater()
        self._set_busy(False)
        self._refresh()

    # ================================================================ details
    def _show_details(self) -> None:
        job = self._checked_job()
        if job is None:
            return
        schedule = job.schedule
        if job.mode == "interleave":
            self._refresh()
            schedule = self.schedule or None
        self.details_button.setEnabled(False)
        self.status.setText("Inspecting — nothing will be rendered…")
        worker = InspectWorker(job, schedule, self)
        worker.report.connect(self._details_ready)
        worker.failed.connect(self._details_failed)
        worker.finished.connect(lambda: (self.details_button.setEnabled(self._render is None),
                                         worker.deleteLater(), self._refresh()))
        self._inspect = worker
        worker.start()

    def _details_failed(self, message: str) -> None:
        QMessageBox.warning(self, "Merge details", message)

    def _details_ready(self, report: str) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("Merge details")
        dialog.resize(820, 640)
        layout = QVBoxLayout(dialog)
        text = QPlainTextEdit(report)
        text.setReadOnly(True)
        text.setStyleSheet("font-family:Consolas,monospace;font-size:12px;")
        layout.addWidget(text, 1)
        row = QHBoxLayout()
        save = QPushButton("Save report…")
        copy = QPushButton("Copy")
        close = QPushButton("Close")
        close.setObjectName("primary")
        row.addWidget(save)
        row.addWidget(copy)
        row.addStretch(1)
        row.addWidget(close)
        layout.addLayout(row)
        copy.clicked.connect(lambda: QApplication.clipboard().setText(report))
        close.clicked.connect(dialog.accept)

        def save_report() -> None:
            chosen, _ = QFileDialog.getSaveFileName(dialog, "Save report", "merge-details.txt", "Text (*.txt)")
            if chosen:
                try:
                    Path(chosen).write_text(report + "\n", encoding="utf-8")
                except OSError as exc:
                    QMessageBox.warning(dialog, "Save report", str(exc))

        save.clicked.connect(save_report)
        dialog.exec()

    # ============================================================== profiles
    def _save_profile(self) -> None:
        name, ok = QInputDialog.getText(self, "Save profile", "Profile name (letters, numbers, - _):")
        if not ok or not name.strip():
            return
        try:
            path = save_desktop_profile(
                name.strip(), self.inputs, self.state, self.file_settings,
                cut_mode=self.cut_mode,
                cuts=[(c.path, c.start, c.end, c.speed) for c in self.cuts],
                schedule=(
                    [(s.source_index, s.start, s.duration, s.speed) for s in self.schedule]
                    if self._manual_order and not self.cut_mode else None
                ),
            )
        except MergeError as exc:
            QMessageBox.warning(self, "Save profile", str(exc))
            return
        self.status.setText(f"Saved profile → {path}")
        self._log(f"Saved profile: {path}")

    def _open_profile(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self, "Open profile", "config/desktop_profiles", "Profiles (*.json);;All files (*.*)")
        if not chosen:
            return
        try:
            session = load_desktop_session(Path(chosen))
            self._fit_touched = True  # keep the profile's fit when the mode changes
        except MergeError as exc:
            QMessageBox.warning(self, "Open profile", str(exc))
            return
        self._load_session(session.inputs, session.state, session.file_settings)
        known = set(self.inputs)
        cuts = [CutClip(path.expanduser().resolve(), start, end, speed)
                for path, start, end, speed in session.cuts]
        if cuts and all(clip.path in known for clip in cuts):
            self.cuts, self.cut_index = cuts, 0
            if session.cut_mode:
                self.mode_switch.setCurrent("cuts")
                self._mode_changed("cuts")
            self._after_cuts_changed()
        if session.schedule:
            self._saved_order = tuple(Segment(*section) for section in session.schedule)
        self._log(f"Loaded profile: {chosen}")

    def _export_cli_profile(self) -> None:
        name, ok = QInputDialog.getText(
            self, "Export CLI profile",
            "Profile name (saved as config/NAME.json, usable with --profile NAME):")
        if not ok or not name.strip():
            return
        try:
            path = save_cli_profile(name.strip(), self.inputs, self.state, self.file_settings,
                                    self.cuts, self.cut_mode)
        except MergeError as exc:
            QMessageBox.warning(self, "Export CLI profile", str(exc))
            return
        self.status.setText(f"Saved {path} — run: video-merger --profile {name.strip()}")
        self._log(f"Saved CLI profile: {path}")

    def _import_cli_profile(self) -> None:
        names = list_cli_profiles()
        if not names:
            QMessageBox.information(self, "Import CLI profile",
                                    "No profiles found in the config folder.")
            return
        name, ok = QInputDialog.getItem(self, "Import CLI profile", "Profile:", names, 0, False)
        if not ok:
            return
        try:
            session = load_cli_profile(name)
        except MergeError as exc:
            QMessageBox.warning(self, "Import CLI profile", str(exc))
            return
        self._fit_touched = True
        self._load_session(session.inputs, session.state, session.file_settings)
        if session.cuts:
            self.cuts, self.cut_index = session.cuts, 0
            self.mode_switch.setCurrent("cuts")
            self._mode_changed("cuts")
            self._after_cuts_changed()
        self._log(f"Imported CLI profile: {name}")

    def _load_session(self, inputs: list[Path], state: dict[str, Any],
                      file_settings: dict[str, dict[str, Any]]) -> None:
        self.inputs = [p.expanduser().resolve() for p in inputs]
        self.file_settings = {str(Path(k).expanduser().resolve()): {**DEFAULT_FILE_SETTINGS, **v}
                              for k, v in file_settings.items()}
        for p in self.inputs:
            self.file_settings.setdefault(str(p), dict(DEFAULT_FILE_SETTINGS))
        self.infos.clear()
        self.errors.clear()
        self.thumbs.clear()
        self.selected = None
        self.cuts, self.cut_index, self.cut_mode = [], -1, False
        self._schedule_key = None
        self._saved_order = None
        self._pip_dims = None
        self._apply_state(state)
        for p in self.inputs:
            self._probe(p)
        self._rebuild_list(select=self.inputs[0] if self.inputs else None)

    def _reset(self) -> None:
        if self.inputs and QMessageBox.question(
                self, "Reset", "Remove all videos and restore default settings?") != QMessageBox.Yes:
            return
        self._fit_touched = False
        self._load_session([], dict(DEFAULT_STATE), {})

    # ================================================================= misc
    def _log(self, message: str) -> None:
        self.log_panel.appendPlainText(message)

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        paths = [Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self._add_paths(paths)

    def _restore_geometry(self) -> None:
        geometry = self.settings.value("geometry")
        if geometry is not None:
            self.restoreGeometry(geometry)
        for key, splitter in (("body_split2", self.body_splitter), ("center_split2", self.center_splitter)):
            sizes = self.settings.value(key)
            if sizes and len(sizes) == splitter.count():
                try:
                    splitter.setSizes([int(s) for s in sizes])
                except (TypeError, ValueError):
                    pass
        self._apply_responsive()

    def closeEvent(self, event) -> None:
        if self._render is not None:
            answer = QMessageBox.question(
                self, "Render in progress", "Cancel the render and quit?")
            if answer != QMessageBox.Yes:
                event.ignore()
                return
            self._render.cancel()
            self._render.wait(8000)
        self.player.load(None)
        self._discard_preview()
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.setValue("body_split2", self.body_splitter.sizes())
        self.settings.setValue("center_split2", self.center_splitter.sizes())
        super().closeEvent(event)
