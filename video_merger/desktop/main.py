from __future__ import annotations

import base64
import math
import queue
import re
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from tkinter import (
    BooleanVar,
    Canvas,
    DoubleVar,
    Scale,
    END,
    HORIZONTAL,
    Menu,
    StringVar,
    TclError,
    Tk,
    Toplevel,
    filedialog,
    messagebox,
    simpledialog,
    ttk,
)
from tkinter.scrolledtext import ScrolledText
from typing import Any

from video_merger.desktop.options import (
    COLOR_FIELDS,
    DEFAULT_FILE_SETTINGS,
    DEFAULT_STATE,
    load_desktop_profile,
    options_from_state,
    parse_time,
    save_desktop_profile,
)
from video_merger.cli import _format_merge_info
from video_merger.media import MediaError, VideoInfo, probe_video
from video_merger.merge import MergeError, VideoMerger
from video_merger.models import (
    ENCODING_PRESETS,
    AudioMode,
    InterleaveStrategy,
    MergeOptions,
    Segment,
)
from video_merger.scheduler import build_schedule
from video_merger.schedule_plan import load_schedule_plan

VIDEO_TYPES = (
    ("Video files", "*.mp4 *.mov *.mkv *.avi *.m4v *.webm *.mpeg *.mpg"),
    ("All files", "*.*"),
)
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm", ".mpeg", ".mpg"}
COLOR_LABELS = {
    "brightness": "Brightness  (-1 to 1)",
    "contrast": "Contrast  (0 to 2)",
    "saturation": "Saturation  (0 to 3)",
    "gamma": "Gamma  (0.1 to 10)",
    "hue": "Hue  (degrees)",
}


class SettingsPage(ttk.Frame):
    def __init__(self, master: ttk.Notebook) -> None:
        super().__init__(master)
        self.canvas = Canvas(self, highlightthickness=0)
        scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.content = ttk.Frame(self.canvas, padding=(12, 12, 18, 12))
        self.content.bind(
            "<Configure>",
            lambda _event: self.canvas.configure(
                scrollregion=self.canvas.bbox("all")
            ),
        )
        self.window_id = self.canvas.create_window(
            (0, 0), window=self.content, anchor="nw"
        )
        self.canvas.configure(yscrollcommand=scrollbar.set)
        self.canvas.bind(
            "<Configure>",
            lambda event: self.canvas.itemconfigure(self.window_id, width=event.width),
        )
        self.canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.canvas.bind_all("<MouseWheel>", self._mousewheel, add="+")

    def _mousewheel(self, event: Any) -> None:
        target = self.winfo_containing(event.x_root, event.y_root)
        while target is not None:
            if target is self or target is self.content:
                self.canvas.yview_scroll(-int(event.delta / 120), "units")
                return
            target = target.master


class VideoMergerApp(Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Video Merger")
        self.geometry("1480x940")
        self.minsize(1120, 740)
        self.configure(background="#eef1f5")

        self.inputs: list[Path] = []
        self.file_settings: dict[str, dict[str, str]] = {}
        self.video_info: dict[str, VideoInfo] = {}
        self.probe_errors: dict[str, str] = {}
        self.variables: dict[str, StringVar | BooleanVar] = {}
        self.file_variables: dict[str, StringVar] = {}
        self.color_overrides: dict[str, BooleanVar] = {}
        self.color_scales: dict[str, Scale] = {}
        self.color_value_labels: dict[str, StringVar] = {}
        self.events: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self.rendering = False
        self.drag_index: int | None = None
        self.preview_timer: str | None = None
        self.event_poll_timer: str | None = None
        self._destroying = False
        self.preview_photo: Any = None
        self.preview_request_id = 0
        self.preview_inflight = False
        self.pending_preview: tuple[Path, float, int] | None = None
        self.selected_path: Path | None = None
        self._switching_selection = False
        self.layout_cells: list[dict[str, Any]] = []
        self.layout_tiles: list[dict[str, Any]] = []
        self.layout_drag: dict[str, Any] | None = None
        self.layout_drag_point: tuple[int, int] | None = None
        self._rendering_layout = False
        self.layout_previews: dict[str, str] = {}
        self.layout_preview_pending: set[str] = set()
        self.layout_scaled_images: list[str] = []
        self.timeline_schedule: list[Segment] = []
        self.timeline_signature: tuple[Any, ...] | None = None
        self.timeline_segment_bounds: list[tuple[float, float, int]] = []
        self.timeline_drag_index: int | None = None
        self.timeline_manual = False

        self._configure_style()
        self._build()
        self._populate_defaults()
        self._bind_layout_state()
        self._refresh_inputs()
        self.event_poll_timer = self.after(100, self._poll_events)
        self.protocol("WM_DELETE_WINDOW", self._close)

    def _configure_style(self) -> None:
        style = ttk.Style(self)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("App.TFrame", background="#eef1f5")
        style.configure("Panel.TFrame", background="white")
        style.configure("Title.TLabel", font=("Segoe UI", 19, "bold"))
        style.configure("Subtitle.TLabel", foreground="#5c6675")
        style.configure("Section.TLabel", font=("Segoe UI", 10, "bold"))
        style.configure("Treeview", rowheight=30, font=("Segoe UI", 9))
        style.configure("Treeview.Heading", font=("Segoe UI", 9, "bold"))
        style.configure("Primary.TButton", font=("Segoe UI", 10, "bold"))
        style.configure("TNotebook.Tab", padding=(12, 8))

    def _build(self) -> None:
        shell = ttk.Frame(self, style="App.TFrame", padding=(16, 12))
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        shell.grid(row=0, column=0, sticky="nsew")
        header = ttk.Frame(shell, style="App.TFrame")
        header.pack(fill="x", pady=(0, 12))
        ttk.Label(header, text="Video Merger", style="Title.TLabel").pack(side="left")
        ttk.Label(
            header,
            text="Arrange, preview, trim, and merge your videos",
            style="Subtitle.TLabel",
        ).pack(side="left", padx=(14, 0), pady=(8, 0))
        profile_menu = Menu(self, tearoff=False)
        profile_menu.add_command(label="Save current profile…", command=self._save_profile)
        profile_menu.add_command(label="Load profile…", command=self._load_profile_dialog)
        profile_button = ttk.Menubutton(header, text="Profiles", menu=profile_menu)
        profile_button.pack(side="right")

        self.panes = ttk.Panedwindow(shell, orient=HORIZONTAL)
        self.panes.pack(fill="both", expand=True)
        self.workspace = ttk.Frame(self.panes, style="Panel.TFrame", padding=12)
        self.settings_panel = ttk.Frame(self.panes, style="Panel.TFrame", padding=10)
        self.panes.add(self.workspace, weight=7)
        self.panes.add(self.settings_panel, weight=4)
        self._build_workspace()
        self._build_settings()
        self._build_footer(self)
        self.after(150, self._set_sash)

    def _set_sash(self) -> None:
        width = self.panes.winfo_width()
        if width > 1:
            self.panes.sashpos(0, max(620, width * 2 // 3))

    def _build_workspace(self) -> None:
        preview_header = ttk.Frame(self.workspace)
        preview_header.pack(fill="x", pady=(0, 7))
        ttk.Label(
            preview_header,
            text="GENERATE VIDEO MERGER",
            style="Section.TLabel",
        ).pack(
            side="left"
        )
        mode = self.variables.setdefault("mode", StringVar())
        self.mode_buttons = ttk.Frame(preview_header)
        self.mode_buttons.pack(side="right")
        for value, label in (
            ("interleave", "Interleave"),
            ("split", "Split screen"),
            ("pip", "Picture in picture"),
        ):
            ttk.Radiobutton(
                self.mode_buttons,
                text=label,
                value=value,
                variable=mode,
                command=self._mode_changed,
            ).pack(side="left", padx=(6, 0))

        self.layout_controls = ttk.Frame(self.workspace)
        self.layout_controls.pack(fill="x", pady=(0, 6))
        self.split_controls = ttk.Frame(self.layout_controls)
        ttk.Label(self.split_controls, text="Grid").pack(side="left")
        self.grid_choice = StringVar(value="Auto")
        self.grid_combo = ttk.Combobox(
            self.split_controls,
            textvariable=self.grid_choice,
            state="readonly",
            width=14,
        )
        self.grid_combo.pack(side="left", padx=(5, 10))
        self.grid_combo.bind("<<ComboboxSelected>>", self._grid_choice_changed)
        ttk.Label(self.split_controls, text="Resolution").pack(side="left")
        self.resolution_preset = self.variables.setdefault(
            "resolution_preset",
            StringVar(),
        )
        self.resolution_combo = ttk.Combobox(
            self.split_controls,
            textvariable=self.resolution_preset,
            state="readonly",
            width=9,
            values=("Auto", "480p", "720p", "1080p", "1440p", "2160p", "Custom"),
        )
        self.resolution_combo.pack(side="left", padx=(5, 8))
        self.resolution_combo.bind(
            "<<ComboboxSelected>>",
            self._resolution_choice_changed,
        )
        ttk.Label(self.split_controls, text="Orientation").pack(side="left")
        self.orientation_choice = self.variables.setdefault(
            "orientation",
            StringVar(),
        )
        self.orientation_combo = ttk.Combobox(
            self.split_controls,
            textvariable=self.orientation_choice,
            state="readonly",
            width=11,
            values=("Source", "Landscape", "Portrait", "Square"),
        )
        self.orientation_combo.pack(side="left", padx=(5, 8))
        self.orientation_combo.bind(
            "<<ComboboxSelected>>",
            self._orientation_choice_changed,
        )
        ttk.Label(
            self.split_controls,
            text="Drag tiles to arrange.",
            style="Subtitle.TLabel",
        ).pack(side="left")

        self.pip_controls = ttk.Frame(self.layout_controls)
        ttk.Label(self.pip_controls, text="Main").pack(side="left")
        self.pip_main_combo = ttk.Combobox(
            self.pip_controls,
            textvariable=self.variables.setdefault("pip_main", StringVar()),
            state="readonly",
            width=16,
        )
        self.pip_main_combo.pack(side="left", padx=(5, 8))
        self.pip_main_combo.bind("<<ComboboxSelected>>", self._pip_inputs_changed)
        ttk.Label(self.pip_controls, text="PiP").pack(side="left")
        self.pip_overlay_combo = ttk.Combobox(
            self.pip_controls,
            textvariable=self.variables.setdefault("pip_overlay", StringVar()),
            state="readonly",
            width=16,
        )
        self.pip_overlay_combo.pack(side="left", padx=(5, 8))
        self.pip_overlay_combo.bind("<<ComboboxSelected>>", self._pip_inputs_changed)
        ttk.Label(self.pip_controls, text="Overlay position").pack(side="left")
        self.pip_preset = StringVar(value="Automatic")
        self.pip_position_combo = ttk.Combobox(
            self.pip_controls,
            textvariable=self.pip_preset,
            state="readonly",
            width=18,
            values=(
                "Automatic",
                "Top left",
                "Top right",
                "Bottom left",
                "Bottom right",
                "Center",
            ),
        )
        self.pip_position_combo.pack(side="left", padx=(5, 8))
        self.pip_position_combo.bind(
            "<<ComboboxSelected>>",
            self._pip_preset_changed,
        )
        ttk.Button(
            self.pip_controls,
            text="Auto size & position",
            command=self._reset_pip_geometry,
        ).pack(side="left", padx=(0, 10))
        ttk.Label(self.pip_controls, text="Opacity").pack(side="left")
        self.pip_opacity_scale_value = DoubleVar(value=1.0)
        self.pip_opacity_scale = ttk.Scale(
            self.pip_controls,
            from_=0,
            to=1,
            variable=self.pip_opacity_scale_value,
            command=self._pip_opacity_changed,
            length=120,
        )
        self.pip_opacity_scale.pack(side="left", padx=(5, 4))
        self.pip_opacity_label = StringVar(value="100%")
        ttk.Label(
            self.pip_controls,
            textvariable=self.pip_opacity_label,
            width=5,
        ).pack(side="left")
        self.layout_hint = StringVar(value="Choose a mode and arrange the videos here.")
        ttk.Label(
            self.workspace,
            textvariable=self.layout_hint,
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(0, 4))

        self.preview_notebook = ttk.Notebook(self.workspace)
        self.preview_notebook.pack(fill="both", expand=True)
        layout_page = ttk.Frame(self.preview_notebook, style="Panel.TFrame")
        source_page = ttk.Frame(self.preview_notebook, style="Panel.TFrame")
        self.preview_notebook.add(layout_page, text="Merge layout")
        self.preview_notebook.add(source_page, text="Source video")
        self.layout_canvas = Canvas(
            layout_page,
            background="#121923",
            highlightthickness=0,
            height=300,
        )
        self.layout_canvas.pack(fill="both", expand=True)
        self.layout_canvas.bind("<Configure>", self._render_layout)
        self.layout_canvas.bind("<ButtonPress-1>", self._layout_press)
        self.layout_canvas.bind("<B1-Motion>", self._layout_motion)
        self.layout_canvas.bind("<ButtonRelease-1>", self._layout_release)
        self.preview_title = StringVar(value="Select a video to preview")
        preview_header_source = ttk.Frame(source_page)
        preview_header_source.pack(fill="x", padx=8, pady=(8, 4))
        ttk.Label(
            preview_header_source,
            textvariable=self.preview_title,
            style="Subtitle.TLabel",
        ).pack(side="right")
        self.preview_canvas = ttk.Frame(
            source_page,
            style="Panel.TFrame",
            relief="solid",
            borderwidth=1,
            height=300,
        )
        self.preview_canvas.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.preview_canvas.pack_propagate(False)
        self.preview_image = ttk.Label(
            self.preview_canvas,
            text="Add videos, then select one to inspect a frame.",
            anchor="center",
            justify="center",
            background="#15191f",
            foreground="#dce2ea",
            font=("Segoe UI", 11),
        )
        self.preview_image.pack(fill="both", expand=True)

        self.interleave_timeline_panel = ttk.Frame(self.workspace)
        ttk.Label(
            self.interleave_timeline_panel,
            text="INTERLEAVE TIMELINE  ·  drag a section to change its place",
            style="Section.TLabel",
        ).pack(anchor="w", pady=(5, 2))
        self.interleave_timeline = Canvas(
            self.interleave_timeline_panel,
            height=64,
            background="#15191f",
            highlightthickness=0,
        )
        self.interleave_timeline.pack(fill="x", expand=True)
        self.interleave_timeline.bind("<Configure>", self._render_interleave_timeline)
        self.interleave_timeline.bind("<ButtonPress-1>", self._timeline_press)
        self.interleave_timeline.bind("<B1-Motion>", self._timeline_motion)
        self.interleave_timeline.bind("<ButtonRelease-1>", self._timeline_release)

        self.seek_frame = ttk.Frame(self.workspace)
        self.seek_frame.pack(fill="x", pady=(8, 2))
        self.seek_scale = ttk.Scale(
            self.seek_frame,
            from_=0,
            to=1,
            orient=HORIZONTAL,
            command=self._seek_changed,
        )
        self.seek_scale.pack(side="left", fill="x", expand=True, padx=(0, 10))
        self.seek_scale.bind("<ButtonRelease-1>", self._seek_released)
        self.playhead = StringVar(value="00:00.000")
        ttk.Entry(self.seek_frame, textvariable=self.playhead, width=12).pack(side="left")
        ttk.Button(self.seek_frame, text="Go", command=self._go_to_time).pack(
            side="left", padx=(5, 0)
        )
        playback = ttk.Frame(self.workspace)
        playback.pack(fill="x", pady=(5, 0))
        ttk.Button(
            playback,
            text="− 1 frame",
            command=lambda: self._step_preview(-1),
        ).pack(side="left")
        ttk.Button(
            playback,
            text="+ 1 frame",
            command=lambda: self._step_preview(1),
        ).pack(side="left")
        ttk.Label(
            playback,
            text="Scrub the timeline or enter an exact timestamp.",
            style="Subtitle.TLabel",
        ).pack(side="right")
        ttk.Button(
            playback,
            text="Set included start",
            command=self._set_trim_start_from_playhead,
        ).pack(side="left", padx=(12, 4))
        ttk.Button(
            playback,
            text="Set included end",
            command=self._set_trim_end_from_playhead,
        ).pack(side="left", padx=4)
        ttk.Button(
            playback,
            text="Add range",
            command=self._add_trim_range,
        ).pack(side="left", padx=4)
        self.trim_timeline = Canvas(
            self.workspace,
            height=38,
            background="#15191f",
            highlightthickness=0,
        )
        self.trim_timeline.pack(fill="x", pady=(4, 0))
        self.trim_timeline.bind("<Configure>", self._render_trim_timeline)
        self.media_summary = StringVar(
            value="Select a video. Use the timeline and Go button to find precise trim points."
        )
        ttk.Label(
            self.workspace,
            textvariable=self.media_summary,
            style="Subtitle.TLabel",
            wraplength=800,
        ).pack(anchor="w", pady=(5, 10))

        toolbar = ttk.Frame(self.workspace)
        toolbar.pack(fill="x", pady=(0, 7))
        ttk.Label(toolbar, text="INPUTS", style="Section.TLabel").pack(side="left")
        ttk.Label(
            toolbar,
            text="Drag rows to set merge order",
            style="Subtitle.TLabel",
        ).pack(side="left", padx=8)
        ttk.Button(toolbar, text="+ Add videos", command=self._add_files).pack(
            side="right", padx=(6, 0)
        )
        ttk.Button(toolbar, text="Add folder", command=self._add_folder).pack(
            side="right"
        )
        ttk.Button(toolbar, text="Remove", command=self._remove_selected).pack(
            side="right", padx=(0, 6)
        )
        columns = ("number", "file", "duration", "range", "resolution")
        self.input_tree = ttk.Treeview(
            self.workspace,
            columns=columns,
            show="headings",
            selectmode="browse",
            height=6,
        )
        for key, title, width in (
            ("number", "#", 42),
            ("file", "Video  ·  drag to reorder", 290),
            ("duration", "Length", 90),
            ("range", "Selected timing", 130),
            ("resolution", "Size", 100),
        ):
            self.input_tree.heading(key, text=title)
            self.input_tree.column(
                key,
                width=width,
                anchor="w" if key == "file" else "center",
                stretch=key == "file",
            )
        self.input_tree.pack(fill="x", expand=False)
        self.input_tree.bind("<ButtonPress-1>", self._drag_start)
        self.input_tree.bind("<ButtonRelease-1>", self._drag_finish)
        self.input_tree.bind("<<TreeviewSelect>>", self._selection_changed)
        self.input_tree.bind("<Delete>", lambda _event: self._remove_selected())
        self.input_tree.tag_configure("bad", foreground="#b42318")

    def _bind_layout_state(self) -> None:
        self._last_layout_mode = str(self.variables["mode"].get())
        for key in (
            "mode",
            "split_grid",
            "split_gap",
            "pip_position",
            "pip_size",
            "pip_margin",
            "pip_opacity",
            "pip_border",
            "pip_border_width",
            "resolution",
            "resolution_preset",
            "orientation",
            "input_order",
            "strategy",
            "interval",
            "speed",
            "import_plan",
            "pip_main",
            "pip_overlay",
        ):
            self.variables[key].trace_add("write", self._layout_state_changed)
        self._sync_layout_controls()

    def _layout_state_changed(self, *_args: str) -> None:
        if self._rendering_layout:
            return
        mode = str(self.variables["mode"].get())
        if mode != self._last_layout_mode:
            self._last_layout_mode = mode
            self.preview_notebook.select(0)
        self._sync_layout_controls()
        self._render_layout()

    def _mode_changed(self) -> None:
        self._last_layout_mode = str(self.variables["mode"].get())
        self.preview_notebook.select(0)
        self._sync_layout_controls()
        self._render_interleave_timeline()
        self._render_layout()

    def _sync_layout_controls(self) -> None:
        mode = str(self.variables["mode"].get())
        self.split_controls.pack_forget()
        self.pip_controls.pack_forget()
        if mode == "split":
            self.split_controls.pack(side="left", fill="x")
            self._update_grid_choices()
            self._sync_resolution_controls()
            self.layout_hint.set(
                "Drag videos between grid cells to set their split positions."
            )
        elif mode == "pip":
            self.pip_controls.pack(side="left", fill="x")
            self._sync_pip_input_choices()
            try:
                opacity = float(self.variables["pip_opacity"].get())
            except ValueError:
                opacity = 1.0
            opacity = min(1.0, max(0.0, opacity))
            self.pip_opacity_scale_value.set(opacity)
            self.pip_opacity_label.set(f"{opacity:.0%}")
            self._sync_pip_preset()
            self.layout_hint.set(
                "Drag the overlay to position it; drag its lower-right handle to resize."
            )
        else:
            self.layout_hint.set(
                "Interleave follows the input list order; drag list rows below to reorder."
            )
        if mode == "interleave":
            self.interleave_timeline_panel.pack(
                fill="x",
                before=self.seek_frame,
            )
        else:
            self.interleave_timeline_panel.pack_forget()
        self._render_interleave_timeline()

    def _sync_resolution_controls(self) -> None:
        preset = str(self.variables["resolution_preset"].get() or "Auto")
        if preset not in ("Auto", "480p", "720p", "1080p", "1440p", "2160p", "Custom"):
            preset = "Custom"
        self.resolution_preset.set(preset)
        orientation = str(self.variables["orientation"].get() or "Source")
        if orientation not in ("Source", "Landscape", "Portrait", "Square"):
            orientation = "Source"
        self.orientation_choice.set(orientation)

    def _resolution_choice_changed(self, _event: Any = None) -> None:
        preset = self.resolution_preset.get()
        self.variables["resolution_preset"].set(preset)
        if preset == "Auto":
            self.variables["resolution"].set("")
        elif preset == "Custom":
            return
        else:
            self._apply_resolution_selection()

    def _orientation_choice_changed(self, _event: Any = None) -> None:
        self.variables["orientation"].set(self.orientation_choice.get())
        self._apply_resolution_selection()

    def _apply_resolution_selection(self) -> None:
        preset = self.resolution_preset.get()
        orientation = self.orientation_choice.get()
        if preset == "Auto":
            if orientation == "Source":
                self.variables["resolution"].set("")
                return
            if not self.inputs:
                self.variables["resolution"].set("")
                return
            main_path = (
                self._pip_input_paths()[0]
                if self.variables["mode"].get() == "pip" and len(self.inputs) > 1
                else self.inputs[0]
            )
            info = self.video_info.get(str(main_path))
            if info is None:
                self.variables["resolution"].set("")
                return
            width, height = info.width, info.height
            if orientation == "Portrait" and width > height:
                width, height = height, width
            elif orientation == "Landscape" and height > width:
                width, height = height, width
            elif orientation == "Square":
                width = height = min(width, height)
        else:
            short_side = int(preset.removesuffix("p"))
            long_side = {
                480: 854,
                720: 1280,
                1080: 1920,
                1440: 2560,
                2160: 3840,
            }[short_side]
            if orientation in ("Source", "Landscape"):
                width, height = long_side, short_side
            elif orientation == "Portrait":
                width, height = short_side, long_side
            else:
                width = height = short_side
        self.variables["resolution"].set(f"{width}x{height}")

    def _sync_pip_input_choices(self) -> None:
        names = [str(path) for path in self.inputs]
        self.pip_main_combo.configure(values=names)
        self.pip_overlay_combo.configure(values=names)
        main = str(self.variables["pip_main"].get())
        overlay = str(self.variables["pip_overlay"].get())
        if main not in names and self.inputs:
            main = names[0]
            self.variables["pip_main"].set(main)
        if overlay not in names or overlay == main:
            candidate = next((name for name in names if name != main), "")
            self.variables["pip_overlay"].set(candidate)

    def _pip_inputs_changed(self, _event: Any = None) -> None:
        self._sync_pip_input_choices()
        self._render_layout()
        self._ensure_layout_previews()

    def _pip_input_paths(self) -> list[Path]:
        if len(self.inputs) < 2:
            raise MergeError("Picture-in-picture mode requires two input videos.")
        selected_main = str(self.variables["pip_main"].get()).strip()
        selected_overlay = str(self.variables["pip_overlay"].get()).strip()
        main = Path(selected_main) if selected_main else self.inputs[0]
        overlay = Path(selected_overlay) if selected_overlay else next(
            path for path in self.inputs if path != main
        )
        if main not in self.inputs or overlay not in self.inputs or main == overlay:
            raise MergeError("Choose two different videos for PiP main and overlay.")
        return [main, overlay]

    def _update_grid_choices(self) -> None:
        count = max(1, len(self.inputs))
        choices = ["Auto"]
        for columns in range(1, count + 1):
            rows = (count + columns - 1) // columns
            label = f"{columns} × {rows}"
            if label not in choices:
                choices.append(label)
        grid_text = str(self.variables["split_grid"].get()).strip()
        current = "Auto"
        if grid_text:
            match = re.fullmatch(r"\s*(\d+)\s*[xX]\s*(\d+)\s*", grid_text)
            if match:
                current = f"{match.group(1)} × {match.group(2)}"
                if current not in choices:
                    choices.append(current)
        self.grid_combo.configure(values=choices)
        self.grid_choice.set(current)

    def _grid_choice_changed(self, _event: Any = None) -> None:
        choice = self.grid_choice.get()
        self.variables["split_grid"].set(
            "" if choice == "Auto" else choice.replace("×", "x").replace(" ", "")
        )

    def _sync_pip_preset(self) -> None:
        position = str(self.variables["pip_position"].get()).strip()
        if not position:
            self.pip_preset.set("Automatic")
            return
        self.pip_preset.set("Custom")
        self.pip_position_combo.configure(
            values=(
                "Automatic",
                "Top left",
                "Top right",
                "Bottom left",
                "Bottom right",
                "Center",
                "Custom",
            )
        )

    def _pip_preset_changed(self, _event: Any = None) -> None:
        preset = self.pip_preset.get()
        if preset == "Automatic":
            self.variables["pip_position"].set("")
            return
        if preset == "Custom":
            return
        geometry = self._pip_geometry()
        if geometry is None:
            return
        output_width, output_height, (pip_width, pip_height), _ = geometry
        margin = self._pip_margin_value((pip_width, pip_height))
        positions = {
            "Top left": (margin, margin),
            "Top right": (output_width - pip_width - margin, margin),
            "Bottom left": (margin, output_height - pip_height - margin),
            "Bottom right": (
                output_width - pip_width - margin,
                output_height - pip_height - margin,
            ),
            "Center": (
                (output_width - pip_width) // 2,
                (output_height - pip_height) // 2,
            ),
        }
        x, y = positions[preset]
        x = max(0, min(output_width - pip_width, x)) // 2 * 2
        y = max(0, min(output_height - pip_height, y)) // 2 * 2
        self.variables["pip_position"].set(f"{x},{y}")

    def _reset_pip_geometry(self) -> None:
        self.variables["pip_size"].set("")
        self.variables["pip_position"].set("")

    def _pip_opacity_changed(self, value: str) -> None:
        opacity = min(1.0, max(0.0, float(value)))
        self.pip_opacity_label.set(f"{opacity:.0%}")
        self.variables["pip_opacity"].set(f"{opacity:.2f}")
        self._render_layout()

    def _output_dimensions(self) -> tuple[int, int]:
        resolution = str(self.variables["resolution"].get()).strip()
        if resolution:
            match = re.fullmatch(r"\s*(\d+)\s*[xX]\s*(\d+)\s*", resolution)
            if match and int(match.group(1)) > 0 and int(match.group(2)) > 0:
                return int(match.group(1)), int(match.group(2))
        if self.inputs:
            path = self.inputs[0]
            if self.variables["mode"].get() == "pip" and len(self.inputs) > 1:
                try:
                    path = self._pip_input_paths()[0]
                except MergeError:
                    pass
            info = self.video_info.get(str(path))
            if info is not None:
                return info.width, info.height
        return 1280, 720

    def _pip_margin_value(
        self,
        pip_dimensions: tuple[int, int] | None = None,
    ) -> int:
        margin_text = str(self.variables["pip_margin"].get()).strip()
        if not margin_text:
            if pip_dimensions is None:
                return 0
            return max(2, ((min(pip_dimensions) + 39) // 40) * 2)
        try:
            margin = int(margin_text)
        except ValueError:
            return 0
        return margin if margin >= 0 and margin % 2 == 0 else 0

    def _pip_geometry(
        self,
    ) -> tuple[int, int, tuple[int, int], tuple[int, int]] | None:
        if len(self.inputs) < 2:
            return None
        output_width, output_height = self._output_dimensions()
        try:
            pip_inputs = self._pip_input_paths()
        except MergeError:
            return None
        overlay_info = self.video_info.get(str(pip_inputs[1]))
        source_dimensions = (
            (overlay_info.width, overlay_info.height)
            if overlay_info is not None
            else (output_width, output_height)
        )
        size_text = str(self.variables["pip_size"].get()).strip()
        match = re.fullmatch(r"\s*(\d+)\s*[xX]\s*(\d+)\s*", size_text)
        size = (
            (int(match.group(1)), int(match.group(2)))
            if match is not None
            else None
        )
        if size is not None and (
            min(size) < 2 or any(dimension % 2 for dimension in size)
        ):
            size = None
        if size is not None:
            size = (
                min(output_width // 2 * 2, size[0]),
                min(output_height // 2 * 2, size[1]),
            )
        position_text = str(self.variables["pip_position"].get()).strip()
        position_match = re.fullmatch(
            r"\s*(\d+)\s*,\s*(\d+)\s*",
            position_text,
        )
        margin_text = str(self.variables["pip_margin"].get()).strip()
        border_width_text = str(self.variables["pip_border_width"].get()).strip()
        try:
            margin = int(margin_text) if margin_text else None
        except ValueError:
            margin = None
        if margin is not None and (margin < 0 or margin % 2):
            margin = None
        try:
            border_width = int(border_width_text) if border_width_text else None
        except ValueError:
            border_width = None
        if border_width is not None and (border_width < 1 or border_width % 2):
            border_width = None
        try:
            opacity = float(self.variables["pip_opacity"].get() or 1)
        except ValueError:
            opacity = 1.0
        if not 0 <= opacity <= 1:
            opacity = 1.0
        border_color = str(self.variables["pip_border"].get()).strip() or None
        if border_color is not None and re.fullmatch(
            r"(?:[A-Za-z]+|#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?)",
            border_color,
        ) is None:
            border_color = None
        try:
            options = MergeOptions(
                pip_mode=True,
                pip_size=size,
                pip_margin=margin,
                pip_opacity=opacity,
                pip_border_color=border_color,
                pip_border_width=border_width,
            )
            (pip_width, pip_height), (x, y), _ = (
                options.resolved_pip_geometry(
                    source_dimensions,
                    (output_width, output_height),
                )
            )
        except (MergeError, ValueError):
            return None
        if position_match is not None:
            x, y = (
                int(position_match.group(1)),
                int(position_match.group(2)),
            )
        x = min(max(0, x), max(0, output_width - pip_width) // 2 * 2)
        y = min(max(0, y), max(0, output_height - pip_height) // 2 * 2)
        return output_width, output_height, (pip_width, pip_height), (x, y)

    def _stage_bounds(self) -> tuple[float, float, float, float]:
        canvas_width = max(1, self.layout_canvas.winfo_width())
        canvas_height = max(1, self.layout_canvas.winfo_height())
        output_width, output_height = self._output_dimensions()
        scale = min(
            max(1, canvas_width - 32) / output_width,
            max(1, canvas_height - 32) / output_height,
        )
        scale = max(0.01, scale)
        width = output_width * scale
        height = output_height * scale
        return (
            (canvas_width - width) / 2,
            (canvas_height - height) / 2,
            width,
            height,
        )

    def _stage_grid(self) -> tuple[int, int]:
        count = max(1, len(self.inputs))
        grid_text = str(self.variables["split_grid"].get()).strip()
        match = re.fullmatch(r"\s*(\d+)\s*[xX]\s*(\d+)\s*", grid_text)
        if match:
            columns, rows = int(match.group(1)), int(match.group(2))
            if columns > 0 and rows > 0 and columns * rows >= count:
                return columns, rows
        width, height = self._output_dimensions()
        try:
            gap = max(0, int(self.variables["split_gap"].get() or 0))
        except ValueError:
            gap = 0
        if gap % 2:
            gap = 0
        try:
            return MergeOptions(
                split_screen=True,
                split_gap=gap,
            ).resolved_split_grid(count, width, height)
        except MergeError:
            return MergeOptions(split_screen=True).resolved_split_grid(
                count,
                width,
                height,
            )

    def _resolved_stage_positions(
        self,
        columns: int,
        rows: int,
    ) -> tuple[tuple[int, int], ...]:
        positions: dict[Path, tuple[int, int]] = {}
        for path in self.inputs:
            raw = self.file_settings.get(str(path), {}).get("position", "").strip()
            match = re.fullmatch(r"\s*(\d+)\s*,\s*(\d+)\s*", raw)
            if match:
                positions[path] = (int(match.group(1)), int(match.group(2)))
        order: tuple[int, ...] | None = None
        order_text = str(self.variables["input_order"].get()).strip()
        if order_text:
            try:
                order = tuple(int(value.strip()) for value in order_text.split(","))
            except ValueError:
                order = None
        try:
            options = MergeOptions(
                split_screen=True,
                split_grid=(columns, rows),
                split_positions=positions,
                input_order=order,
            )
            return options.resolved_split_positions(self.inputs, (columns, rows))
        except MergeError:
            return tuple(
                (index // columns, index % columns)
                for index in range(len(self.inputs))
            )

    def _interleave_schedule_state(
        self,
    ) -> tuple[MergeOptions, tuple[VideoInfo, ...], tuple[Any, ...]]:
        inputs = list(self.inputs)
        if len(inputs) < 2:
            raise MergeError("Add at least two videos to build the interleave timeline.")
        if any(str(path) not in self.video_info for path in inputs):
            raise MergeError("Waiting for video metadata before building the timeline.")
        self._save_selected_settings()
        state = self._state()
        state.update(
            {
                "mode": "interleave",
                "split_grid": "",
                "split_gap": "0",
                "pip_position": "",
                "pip_size": "",
                "pip_margin": "",
                "pip_opacity": "1",
                "pip_border": "",
                "pip_border_width": "",
            }
        )
        file_settings = {
            path: {
                **settings,
                "position": "",
            }
            for path, settings in self.file_settings.items()
            if Path(path) in inputs
        }
        options = options_from_state(inputs, state, file_settings)
        videos = tuple(self.video_info[str(path)] for path in inputs)
        signature = (
            tuple(str(path) for path in inputs),
            tuple(video.duration for video in videos),
            options.default_interval,
            tuple(sorted((str(path), value) for path, value in options.file_intervals.items())),
            tuple(
                sorted(
                    (
                        str(path),
                        tuple(tuple(item) for item in ranges),
                    )
                    for path, ranges in options.file_trims.items()
                )
            ),
            options.default_speed,
            tuple(sorted((str(path), value) for path, value in options.file_speeds.items())),
            options.strategy.value,
            tuple(sorted((str(path), value) for path, value in options.file_weights.items())),
            options.input_order,
            str(state["import_plan"]).strip(),
        )
        return options, videos, signature

    def _refresh_interleave_schedule(self) -> None:
        try:
            options, videos, signature = self._interleave_schedule_state()
            if signature == self.timeline_signature and self.timeline_schedule:
                return
            import_plan = str(self.variables["import_plan"].get()).strip()
            if import_plan:
                plan = load_schedule_plan(Path(import_plan).expanduser())
                if plan.inputs != tuple(path.resolve() for path in self.inputs):
                    raise MergeError("Plan inputs must match the current input list and order.")
                schedule = list(plan.segments)
            else:
                inputs = list(self.inputs)
                schedule = build_schedule(
                    videos,
                    [
                        options.file_intervals.get(path, options.default_interval)
                        for path in inputs
                    ],
                    [options.file_trims.get(path) for path in inputs],
                    [
                        options.file_speeds.get(path, options.default_speed)
                        for path in inputs
                    ],
                    options.strategy,
                    [options.file_weights.get(path, 1.0) for path in inputs],
                    source_order=options.resolved_input_order(len(inputs)),
                )
            self.timeline_schedule = schedule
            self.timeline_signature = signature
            self.timeline_manual = False
        except (MergeError, ValueError, OSError) as exc:
            self.timeline_schedule = []
            self.timeline_signature = None
            self.interleave_timeline.delete("all")
            self.interleave_timeline.create_text(
                8,
                32,
                anchor="w",
                text=str(exc),
                fill="#ffb5a8",
                font=("Segoe UI", 9),
            )

    def _render_interleave_timeline(self, _event: Any = None) -> None:
        if not hasattr(self, "interleave_timeline"):
            return
        canvas = self.interleave_timeline
        canvas.delete("all")
        self.timeline_segment_bounds.clear()
        if str(self.variables["mode"].get()) != "interleave":
            return
        try:
            self._refresh_interleave_schedule()
            if not self.timeline_schedule:
                if canvas.winfo_width() > 1:
                    canvas.create_text(
                        8,
                        32,
                        anchor="w",
                        text="Add at least two readable videos to build the timeline.",
                        fill="#aeb9c8",
                        font=("Segoe UI", 9),
                    )
                return
            total = sum(segment.output_duration for segment in self.timeline_schedule)
            if not total:
                return
            width = max(1, canvas.winfo_width())
            left_margin, right_margin = 8, 8
            usable_width = max(1, width - left_margin - right_margin)
            colors = ("#3577a7", "#3b8c75", "#ba7543", "#8164ab", "#a94e65")
            elapsed = 0.0
            y0, y1 = 14, max(24, canvas.winfo_height() - 13)
            self.timeline_segment_bounds = []
            for index, segment in enumerate(self.timeline_schedule):
                start = left_margin + elapsed / total * usable_width
                elapsed += segment.output_duration
                end = (
                    width - right_margin
                    if index == len(self.timeline_schedule) - 1
                    else left_margin + elapsed / total * usable_width
                )
                self.timeline_segment_bounds.append((start, end, index))
                color = colors[segment.source_index % len(colors)]
                canvas.create_rectangle(
                    start,
                    y0,
                    max(start + 1, end),
                    y1,
                    fill=color,
                    outline="#f4d477" if index == self.timeline_drag_index else "#1c2631",
                    width=2 if index == self.timeline_drag_index else 1,
                )
                if end - start >= 34:
                    canvas.create_text(
                        (start + end) / 2,
                        (y0 + y1) / 2,
                        text=f"{segment.source_index + 1}",
                        fill="white",
                        font=("Segoe UI", 8, "bold"),
                    )
            canvas.create_text(
                left_margin,
                2,
                anchor="nw",
                text="0:00",
                fill="#c6d0dc",
                font=("Segoe UI", 8),
            )
            canvas.create_text(
                width - right_margin,
                2,
                anchor="ne",
                text=self._format_duration(total),
                fill="#c6d0dc",
                font=("Segoe UI", 8),
            )
            canvas.create_text(
                width / 2,
                y1 + 1,
                anchor="n",
                text=(
                    f"{len(self.timeline_schedule)} sections  ·  "
                    + "   ".join(
                        f"{index + 1}: {path.name}"
                        for index, path in enumerate(self.inputs)
                    )
                ),
                fill="#aeb9c8",
                font=("Segoe UI", 8),
            )
        except (MergeError, ValueError, OSError) as exc:
            canvas.create_text(
                8,
                32,
                anchor="w",
                text=str(exc),
                fill="#ffb5a8",
                font=("Segoe UI", 9),
            )

    def _timeline_press(self, event: Any) -> None:
        self.timeline_drag_index = next(
            (
                index
                for left, right, index in self.timeline_segment_bounds
                if left <= event.x <= right
            ),
            None,
        )
        self._render_interleave_timeline()

    def _timeline_motion(self, event: Any) -> None:
        if self.timeline_drag_index is None:
            return
        destination = next(
            (
                index
                for left, right, index in self.timeline_segment_bounds
                if left <= event.x <= right
            ),
            None,
        )
        if destination is not None and destination != self.timeline_drag_index:
            self.timeline_schedule.insert(
                destination,
                self.timeline_schedule.pop(self.timeline_drag_index),
            )
            self.timeline_drag_index = destination
            self.timeline_manual = True
            self._render_interleave_timeline()

    def _timeline_release(self, _event: Any) -> None:
        if self.timeline_drag_index is None:
            return
        self.timeline_drag_index = None
        self._render_interleave_timeline()
        self.status.set("Interleave section order updated")

    def _render_trim_timeline(self, _event: Any = None) -> None:
        if not hasattr(self, "trim_timeline"):
            return
        canvas = self.trim_timeline
        canvas.delete("all")
        path = self.selected_path
        info = self.video_info.get(str(path)) if path is not None else None
        if info is None or info.duration <= 0:
            canvas.create_text(
                8,
                19,
                anchor="w",
                text="Included ranges for the selected video will appear here.",
                fill="#aeb9c8",
                font=("Segoe UI", 9),
            )
            return
        width = max(1, canvas.winfo_width())
        left, right = 8, max(9, width - 8)
        track_y0, track_y1 = 12, 27
        canvas.create_rectangle(
            left,
            track_y0,
            right,
            track_y1,
            fill="#292f39",
            outline="#596579",
        )
        ranges: list[tuple[float, float]] = []
        for item in self.trim_tree.get_children():
            values = self.trim_tree.item(item, "values")
            try:
                ranges.append((float(values[0]), float(values[1])))
            except (TypeError, ValueError, IndexError):
                continue
        if not ranges:
            ranges = [(0.0, info.duration)]
        for start, end in ranges:
            start = min(max(0.0, start), info.duration)
            end = min(max(start, end), info.duration)
            x0 = left + start / info.duration * (right - left)
            x1 = left + end / info.duration * (right - left)
            canvas.create_rectangle(
                x0,
                track_y0 + 1,
                max(x0 + 1, x1),
                track_y1 - 1,
                fill="#3e9b77",
                outline="",
            )
        for marker, color in (
            (self.trim_start.get(), "#f4d477"),
            (self.trim_end.get(), "#ff927d"),
        ):
            try:
                seconds = parse_time(marker)
            except ValueError:
                continue
            if 0 <= seconds <= info.duration:
                x = left + seconds / info.duration * (right - left)
                canvas.create_line(x, 5, x, 34, fill=color, width=2)
        canvas.create_text(
            left,
            1,
            anchor="nw",
            text="0",
            fill="#c6d0dc",
            font=("Segoe UI", 8),
        )
        canvas.create_text(
            right,
            1,
            anchor="ne",
            text=self._format_duration(info.duration),
            fill="#c6d0dc",
            font=("Segoe UI", 8),
        )

    def _render_layout(self, _event: Any = None) -> None:
        if not hasattr(self, "layout_canvas") or self._rendering_layout:
            return
        self._rendering_layout = True
        try:
            canvas = self.layout_canvas
            canvas.delete("all")
            for image in self.layout_scaled_images:
                try:
                    self.tk.call("image", "delete", image)
                except TclError:
                    pass
            self.layout_scaled_images.clear()
            self.layout_cells.clear()
            self.layout_tiles.clear()
            if not self.inputs:
                canvas.create_text(
                    max(1, canvas.winfo_width()) / 2,
                    max(1, canvas.winfo_height()) / 2,
                    text="Add videos to build your merge layout",
                    fill="#dce4ef",
                    font=("Segoe UI", 13),
                )
                return
            mode = str(self.variables["mode"].get())
            if mode == "pip":
                try:
                    layout_inputs = self._pip_input_paths()
                except MergeError:
                    layout_inputs = []
            else:
                layout_inputs = list(self.inputs)
            output_width, output_height = self._output_dimensions()
            x0, y0, stage_width, stage_height = self._stage_bounds()
            canvas.create_rectangle(
                x0,
                y0,
                x0 + stage_width,
                y0 + stage_height,
                fill="#090d12",
                outline="#8b98a9",
                width=1,
            )
            if mode == "split":
                requested_grid = str(self.variables["split_grid"].get()).strip()
                columns, rows = self._stage_grid()
                if requested_grid:
                    requested_match = re.fullmatch(
                        r"\s*(\d+)\s*[xX]\s*(\d+)\s*",
                        requested_grid,
                    )
                    if (
                        requested_match is None
                        or int(requested_match.group(1))
                        * int(requested_match.group(2))
                        < len(self.inputs)
                    ):
                        self.layout_hint.set(
                            f"Grid '{requested_grid}' cannot fit these videos; "
                            f"showing {columns} × {rows} until the grid is corrected."
                        )
                positions = self._resolved_stage_positions(columns, rows)
                try:
                    gap_pixels = max(0, int(self.variables["split_gap"].get() or 0))
                except ValueError:
                    gap_pixels = 0
                gap = min(
                    stage_width / max(1, columns * 8),
                    stage_height / max(1, rows * 8),
                    gap_pixels * stage_width / output_width,
                )
                tile_width = (stage_width - gap * (columns - 1)) / columns
                tile_height = (stage_height - gap * (rows - 1)) / rows
                palette = ("#285c83", "#356c68", "#785438", "#624c83", "#3e6481")
                path_at_position = {
                    position: path for path, position in zip(self.inputs, positions)
                }
                for row in range(rows):
                    for column in range(columns):
                        path = path_at_position.get((row, column))
                        index = self.inputs.index(path) if path is not None else -1
                        left = x0 + column * (tile_width + gap)
                        top = y0 + row * (tile_height + gap)
                        bounds = (left, top, left + tile_width, top + tile_height)
                        self.layout_cells.append(
                            {
                                "path": path,
                                "row": row,
                                "column": column,
                                "bounds": bounds,
                            }
                        )
                        is_selected = path == self.selected_path
                        is_drop_target = (
                            self.layout_drag is not None
                            and self.layout_drag.get("kind") == "split"
                            and self.layout_drag_point is not None
                            and left <= self.layout_drag_point[0] <= left + tile_width
                            and top <= self.layout_drag_point[1] <= top + tile_height
                        )
                        canvas.create_rectangle(
                            *bounds,
                            fill=(
                                palette[index % len(palette)]
                                if path is not None
                                else "#1a222d"
                            ),
                            outline=(
                                "#ffffff"
                                if is_drop_target
                                else "#f5c451"
                                if is_selected
                                else "#586779"
                            ),
                            width=3 if is_drop_target or is_selected else 1,
                            dash=(4, 3) if path is None else "",
                        )
                        if path is None:
                            canvas.create_text(
                                left + tile_width / 2,
                                top + tile_height / 2,
                                text="Drop video here",
                                fill="#8290a1",
                                font=("Segoe UI", 9),
                            )
                            continue
                        image = self._scaled_layout_image(
                            str(path),
                            tile_width - 8,
                            tile_height - 34,
                        )
                        if image is not None:
                            canvas.create_image(
                                left + tile_width / 2,
                                top + tile_height / 2 + 9,
                                image=image,
                                anchor="center",
                            )
                        info = self.video_info.get(str(path))
                        duration = (
                            f"  ·  {self._format_duration(info.duration)}"
                            if info is not None
                            else ""
                        )
                        canvas.create_text(
                            left + 10,
                            top + 8,
                            anchor="nw",
                            text=f"{index + 1}  {path.name}{duration}",
                            fill="white",
                            font=("Segoe UI", 10, "bold"),
                            width=max(40, tile_width - 20),
                        )
                        self.layout_tiles.append(
                            {"path": path, "bounds": bounds, "index": index}
                        )
                canvas.create_text(
                    x0 + 8,
                    y0 + stage_height - 7,
                    anchor="sw",
                    text=f"{columns} × {rows}",
                    fill="#dce4ef",
                    font=("Segoe UI", 9),
                )
            elif mode == "pip" and len(layout_inputs) >= 2:
                background_path, overlay_path = layout_inputs
                background_image = self._scaled_layout_image(
                    str(background_path),
                    stage_width - 8,
                    stage_height - 8,
                )
                canvas.create_rectangle(
                    x0,
                    y0,
                    x0 + stage_width,
                    y0 + stage_height,
                    fill="#244967",
                    outline="#d2dbe6",
                    width=1,
                )
                if background_image is not None:
                    canvas.create_image(
                        x0 + stage_width / 2,
                        y0 + stage_height / 2,
                        image=background_image,
                        anchor="center",
                    )
                canvas.create_text(
                    x0 + 12,
                    y0 + 10,
                    anchor="nw",
                    text=f"MAIN  ·  {background_path.name}",
                    fill="white",
                    font=("Segoe UI", 10, "bold"),
                )
                geometry = self._pip_geometry()
                if geometry is not None:
                    _, _, (pip_width, pip_height), (pip_x, pip_y) = geometry
                    scale_x = stage_width / output_width
                    scale_y = stage_height / output_height
                    left = x0 + pip_x * scale_x
                    top = y0 + pip_y * scale_y
                    right = left + pip_width * scale_x
                    bottom = top + pip_height * scale_y
                    overlay_image = self._scaled_layout_image(
                        str(overlay_path),
                        right - left - 6,
                        bottom - top - 6,
                    )
                    if overlay_image is not None:
                        canvas.create_image(
                            (left + right) / 2,
                            (top + bottom) / 2,
                            image=overlay_image,
                            anchor="center",
                        )
                    opacity = self.pip_opacity_scale_value.get()
                    shade = "gray12" if opacity < 0.2 else (
                        "gray25" if opacity < 0.4 else (
                            "gray50" if opacity < 0.7 else "gray75"
                        )
                    )
                    canvas.create_rectangle(
                        left,
                        top,
                        right,
                        bottom,
                        fill="#ad6b3f",
                        stipple=shade,
                        outline="#f5c451",
                        width=3,
                    )
                    canvas.create_text(
                        left + 7,
                        top + 7,
                        anchor="nw",
                        text=f"PiP  ·  {overlay_path.name}",
                        fill="white",
                        font=("Segoe UI", 9, "bold"),
                        width=max(30, right - left - 14),
                    )
                    handle = min(12, max(6, min(right - left, bottom - top) / 4))
                    canvas.create_rectangle(
                        right - handle,
                        bottom - handle,
                        right,
                        bottom,
                        fill="#f5c451",
                        outline="#18212c",
                        width=1,
                    )
                    self.layout_tiles.append(
                        {
                            "path": overlay_path,
                            "bounds": (left, top, right, bottom),
                            "output_position": (pip_x, pip_y),
                            "output_size": (pip_width, pip_height),
                            "handle": handle,
                        }
                    )
                else:
                    self.layout_hint.set(
                        "Check the PiP size, position, and output dimensions."
                    )
            elif mode == "pip":
                canvas.create_text(
                    x0 + stage_width / 2,
                    y0 + stage_height / 2,
                    text="Add a second video to create a picture-in-picture merge",
                    fill="#dce4ef",
                    font=("Segoe UI", 11, "bold"),
                    width=max(100, stage_width - 24),
                )
            else:
                canvas.create_text(
                    x0 + stage_width / 2,
                    y0 + stage_height / 2,
                    text="INTERLEAVE  ·  input order",
                    fill="#dce4ef",
                    font=("Segoe UI", 12, "bold"),
                )
                for index, path in enumerate(self.inputs):
                    center_x = x0 + stage_width * (index + 1) / (len(self.inputs) + 1)
                    image = self._scaled_layout_image(
                        str(path),
                        stage_width / max(1, len(self.inputs)) - 10,
                        stage_height * 0.55,
                    )
                    if image is not None:
                        canvas.create_image(
                            center_x,
                            y0 + stage_height * 0.60,
                            image=image,
                            anchor="center",
                        )
                    canvas.create_text(
                        center_x,
                        y0 + stage_height * 0.92,
                        text=f"{index + 1}. {path.name}",
                        fill="#dce4ef",
                        font=("Segoe UI", 9),
                        width=max(60, stage_width / max(1, len(self.inputs)) - 8),
                    )
        finally:
            self._rendering_layout = False

    def _scaled_layout_image(
        self,
        path: str,
        max_width: float,
        max_height: float,
    ) -> str | None:
        image = self.layout_previews.get(path)
        if image is None:
            return None
        width = int(self.tk.call("image", "width", image))
        height = int(self.tk.call("image", "height", image))
        if width < 1 or height < 1:
            return None
        factor = max(
            1,
            math.ceil(width / max(1, int(max_width))),
            math.ceil(height / max(1, int(max_height))),
        )
        if factor == 1:
            return image
        scaled = self.tk.call("image", "create", "photo")
        self.tk.call(scaled, "copy", image, "-subsample", factor, factor)
        self.layout_scaled_images.append(str(scaled))
        return str(scaled)

    def _ensure_layout_previews(self) -> None:
        ffmpeg = str(self._state().get("ffmpeg", "ffmpeg"))
        for path in self.inputs:
            key = str(path)
            if key in self.layout_previews or key in self.layout_preview_pending:
                continue
            self.layout_preview_pending.add(key)
            threading.Thread(
                target=self._extract_layout_preview,
                args=(path, ffmpeg),
                daemon=True,
            ).start()

    def _extract_layout_preview(self, path: Path, ffmpeg: str) -> None:
        command = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            "0",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            "scale=640:360:force_original_aspect_ratio=decrease",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "pipe:1",
        ]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                timeout=25,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.events.put(("layout_preview_error", str(path), str(exc)))
            return
        if result.returncode or not result.stdout:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            self.events.put(
                (
                    "layout_preview_error",
                    str(path),
                    detail or "FFmpeg could not decode a layout frame.",
                )
            )
            return
        self.events.put(
            (
                "layout_preview",
                str(path),
                base64.b64encode(result.stdout).decode("ascii"),
            )
        )

    def _layout_press(self, event: Any) -> None:
        mode = str(self.variables["mode"].get())
        if mode == "pip":
            overlay = self.layout_tiles[0] if self.layout_tiles else None
            if overlay is None:
                return
            left, top, right, bottom = overlay["bounds"]
            if not (left <= event.x <= right and top <= event.y <= bottom):
                return
            handle = overlay["handle"]
            resizing = event.x >= right - handle and event.y >= bottom - handle
            self.layout_drag = {
                "kind": "pip_resize" if resizing else "pip_move",
                "start": (event.x, event.y),
                "origin": (left, top, right, bottom),
                "geometry": overlay,
            }
            return
        if mode != "split":
            return
        cell = next(
            (
                item
                for item in self.layout_cells
                if item["path"] is not None
                and item["bounds"][0] <= event.x <= item["bounds"][2]
                and item["bounds"][1] <= event.y <= item["bounds"][3]
            ),
            None,
        )
        if cell is None:
            return
        path = cell["path"]
        self.layout_drag = {
            "kind": "split",
            "path": path,
            "source": (cell["row"], cell["column"]),
        }
        if path in self.inputs:
            self.input_tree.selection_set(str(path))
            self._selection_changed()

    def _layout_motion(self, event: Any) -> None:
        if self.layout_drag is None:
            return
        self.layout_drag_point = (event.x, event.y)
        if self.layout_drag["kind"] in {"pip_move", "pip_resize"}:
            self._render_layout()
            drag = self.layout_drag
            left, top, right, bottom = drag["origin"]
            dx = event.x - drag["start"][0]
            dy = event.y - drag["start"][1]
            canvas = self.layout_canvas
            output_width, output_height = self._output_dimensions()
            x0, y0, stage_width, stage_height = self._stage_bounds()
            scale_x = stage_width / output_width
            scale_y = stage_height / output_height
            if drag["kind"] == "pip_move":
                new_left = min(
                    max(x0, left + dx),
                    x0 + stage_width - (right - left),
                )
                new_top = min(
                    max(y0, top + dy),
                    y0 + stage_height - (bottom - top),
                )
                new_right = new_left + (right - left)
                new_bottom = new_top + (bottom - top)
            else:
                output_pip_width, output_pip_height = (
                    self._resized_pip_dimensions(drag["geometry"], dx, dy)
                )
                if not str(self.variables["pip_position"].get()).strip():
                    margin = max(
                        2,
                        ((min(output_pip_width, output_pip_height) + 39) // 40) * 2,
                    )
                    left = x0 + max(
                        0,
                        output_width - output_pip_width - margin,
                    ) * scale_x
                    top = y0 + max(
                        0,
                        output_height - output_pip_height - margin,
                    ) * scale_y
                new_right = left + output_pip_width * scale_x
                new_bottom = top + output_pip_height * scale_y
                new_left, new_top = left, top
            canvas.create_rectangle(
                new_left,
                new_top,
                new_right,
                new_bottom,
                fill="#ad6b3f",
                stipple="gray50",
                outline="#fff0a6",
                width=3,
            )
            canvas.create_text(
                new_left + 6,
                new_top + 6,
                anchor="nw",
                text="Drop to set overlay",
                fill="white",
                font=("Segoe UI", 9, "bold"),
            )
        else:
            self._render_layout()

    def _layout_release(self, event: Any) -> None:
        drag, self.layout_drag = self.layout_drag, None
        self.layout_drag_point = None
        if drag is None:
            return
        if drag["kind"] == "split":
            target = next(
                (
                    cell
                    for cell in self.layout_cells
                    if cell["bounds"][0] <= event.x <= cell["bounds"][2]
                    and cell["bounds"][1] <= event.y <= cell["bounds"][3]
                ),
                None,
            )
            if target is not None:
                self._move_split_tile(
                    drag["path"],
                    drag["source"],
                    (target["row"], target["column"]),
                )
        else:
            geometry = drag["geometry"]
            left, top, right, bottom = geometry["bounds"]
            dx = event.x - drag["start"][0]
            dy = event.y - drag["start"][1]
            if dx == 0 and dy == 0:
                self._render_layout()
                return
            if drag["kind"] == "pip_move":
                left += dx
                top += dy
                x0, y0, stage_width, stage_height = self._stage_bounds()
                output_width, output_height, (pip_width, pip_height), _ = (
                    self._pip_geometry()
                    or (1, 1, (2, 2), (0, 0))
                )
                left = min(max(x0, left), x0 + stage_width - (right - geometry["bounds"][0]))
                top = min(max(y0, top), y0 + stage_height - (bottom - geometry["bounds"][1]))
                x = int((left - x0) * output_width / max(stage_width, 1)) // 2 * 2
                y = int((top - y0) * output_height / max(stage_height, 1)) // 2 * 2
                x = min(max(0, x), max(0, output_width - pip_width) // 2 * 2)
                y = min(max(0, y), max(0, output_height - pip_height) // 2 * 2)
                self.variables["pip_position"].set(f"{x},{y}")
            else:
                self._set_pip_size_from_drag(geometry, dx, dy)
        self._sync_layout_controls()
        self._render_layout()

    def _move_split_tile(
        self,
        path: Path,
        source: tuple[int, int],
        target: tuple[int, int],
    ) -> None:
        if source == target or path not in self.inputs:
            return
        columns, rows = self._stage_grid()
        if not (0 <= target[0] < rows and 0 <= target[1] < columns):
            return
        positions = self._resolved_stage_positions(columns, rows)
        occupant = next(
            (
                candidate
                for candidate, position in zip(self.inputs, positions)
                if position == target
            ),
            None,
        )
        self._save_selected_settings()
        settings = self.file_settings.setdefault(str(path), dict(DEFAULT_FILE_SETTINGS))
        settings["position"] = f"{target[0] + 1},{target[1] + 1}"
        if occupant is not None and occupant != path:
            other_settings = self.file_settings.setdefault(
                str(occupant),
                dict(DEFAULT_FILE_SETTINGS),
            )
            other_settings["position"] = f"{source[0] + 1},{source[1] + 1}"
        if self.selected_path == path:
            self.file_variables["position"].set(settings["position"])
        elif self.selected_path == occupant and occupant is not None:
            self.file_variables["position"].set(
                self.file_settings[str(occupant)]["position"]
            )
        self._refresh_inputs()
        self._render_layout()

    def _set_pip_size_from_drag(
        self,
        geometry: dict[str, Any],
        dx: int,
        dy: int,
    ) -> None:
        width, height = self._resized_pip_dimensions(geometry, dx, dy)
        if width >= 2 and height >= 2:
            self.variables["pip_size"].set(f"{width}x{height}")

    def _resized_pip_dimensions(
        self,
        geometry: dict[str, Any],
        dx: int,
        dy: int,
    ) -> tuple[int, int]:
        output_width, output_height = self._output_dimensions()
        old_size = geometry["output_size"]
        position = geometry["output_position"]
        _, _, stage_width, stage_height = self._stage_bounds()
        width_scale = stage_width / max(output_width, 1)
        height_scale = stage_height / max(output_height, 1)
        pip_inputs = self._pip_input_paths()
        overlay_info = self.video_info.get(str(pip_inputs[1]))
        aspect = (
            overlay_info.width / overlay_info.height
            if overlay_info is not None and overlay_info.height
            else old_size[0] / max(1, old_size[1])
        )
        width_in_output = old_size[0] + dx / max(width_scale, 0.001)
        height_in_output = old_size[1] + dy / max(height_scale, 0.001)
        requested_width = max(width_in_output, height_in_output * aspect)
        position_text = str(self.variables["pip_position"].get()).strip()
        if position_text:
            maximum_width = output_width - position[0]
            maximum_height = output_height - position[1]
        else:
            maximum_width = output_width
            maximum_height = output_height
        maximum_width = max(2, maximum_width // 2 * 2)
        maximum_height = max(2, maximum_height // 2 * 2)
        width = min(
            maximum_width,
            max(2, int(requested_width) // 2 * 2),
        )
        height = min(
            maximum_height,
            max(2, int(width / aspect) // 2 * 2),
        )
        width = min(width, max(2, int(height * aspect) // 2 * 2))
        return width, height

    def _build_settings(self) -> None:
        heading = ttk.Frame(self.settings_panel)
        heading.pack(fill="x", padx=3, pady=(0, 8))
        ttk.Label(heading, text="SETTINGS", style="Section.TLabel").pack(side="left")
        self.settings_context = StringVar(value="Select a video to edit its clip settings")
        ttk.Label(
            heading,
            textvariable=self.settings_context,
            style="Subtitle.TLabel",
        ).pack(side="right")

        self.notebook = ttk.Notebook(self.settings_panel)
        self.notebook.pack(fill="both", expand=True)
        self.clip_tab = SettingsPage(self.notebook)
        self.layout_tab = SettingsPage(self.notebook)
        self.audio_tab = SettingsPage(self.notebook)
        self.color_tab = SettingsPage(self.notebook)
        self.output_tab = SettingsPage(self.notebook)
        self.notebook.add(self.clip_tab, text="Clip")
        self.notebook.add(self.layout_tab, text="Layout")
        self.notebook.add(self.audio_tab, text="Audio")
        self.notebook.add(self.color_tab, text="Color")
        self.notebook.add(self.output_tab, text="Output")
        self._build_clip_tab(self.clip_tab.content)
        self._build_layout_tab(self.layout_tab.content)
        self._build_audio_tab(self.audio_tab.content)
        self._build_color_tab(self.color_tab.content)
        self._build_output_tab(self.output_tab.content)

    def _build_clip_tab(self, content: ttk.Frame) -> None:
        self._label(content, "Clip timing")
        ttk.Label(
            content,
            text="Preview a frame, then mark the start and end. Add multiple ranges to exclude unwanted parts.",
            wraplength=350,
            foreground="#596579",
        ).pack(anchor="w", pady=(0, 10))
        controls = ttk.Frame(content)
        controls.pack(fill="x")
        self.trim_start = StringVar(value="0")
        self.trim_end = StringVar(value="")
        ttk.Label(controls, text="From (seconds)").grid(row=0, column=0, sticky="w")
        ttk.Label(controls, text="To (seconds)").grid(row=0, column=1, sticky="w", padx=(8, 0))
        ttk.Entry(controls, textvariable=self.trim_start, width=15).grid(
            row=1, column=0, sticky="ew"
        )
        ttk.Entry(controls, textvariable=self.trim_end, width=15).grid(
            row=1, column=1, sticky="ew", padx=(8, 0)
        )
        controls.columnconfigure((0, 1), weight=1)

        self.trim_tree = ttk.Treeview(
            content,
            columns=("from", "to", "duration"),
            show="headings",
            height=5,
        )
        for key, title in (("from", "From"), ("to", "To"), ("duration", "Length")):
            self.trim_tree.heading(key, text=title)
            self.trim_tree.column(key, width=85, anchor="center")
        self.trim_tree.pack(fill="x")
        trim_actions = ttk.Frame(content)
        trim_actions.pack(fill="x", pady=(5, 12))
        ttk.Button(
            trim_actions,
            text="Remove selected range",
            command=self._remove_trim_range,
        ).pack(side="left")
        ttk.Button(
            trim_actions,
            text="Clear trims",
            command=self._clear_trim_ranges,
        ).pack(side="right")
        ttk.Separator(content).pack(fill="x", pady=6)
        self._file_field(content, "interval", "Section interval override (seconds)")
        self._file_field(content, "speed", "Playback speed override")
        self._file_field(content, "weight", "Selection weight (weighted strategy)")
        ttk.Label(
            content,
            text="Set included start/end under the playback timeline, then add each included range here. Multiple ranges per video are supported.",
            wraplength=350,
            foreground="#596579",
        ).pack(anchor="w", pady=(6, 0))

    def _build_layout_tab(self, content: ttk.Frame) -> None:
        self._label(content, "Merge arrangement")
        self._dropdown(
            content,
            "mode",
            "Mode",
            ("interleave", "split", "pip"),
        )
        self._dropdown(
            content,
            "strategy",
            "Interleave strategy",
            tuple(item.value for item in InterleaveStrategy),
        )
        self._field(content, "interval", "Default section interval (seconds)")
        self._field(content, "speed", "Default playback speed")
        self._field(content, "input_order", "Input order (e.g. 2,3,1)")
        ttk.Label(
            content,
            text="The list order is the default. PiP always uses the first input as background.",
            wraplength=350,
            foreground="#596579",
        ).pack(anchor="w", pady=(0, 8))
        ttk.Separator(content).pack(fill="x", pady=7)
        self._label(content, "Split-screen")
        self._field(content, "split_grid", "Grid (columns x rows; blank = auto)")
        self._field(content, "split_gap", "Tile gap (even pixels)")
        self._file_field(content, "position", "Selected video's position (row,column)")
        ttk.Label(
            content,
            text="Short clips loop to the longest clip. Drag tiles in the layout preview to set positions automatically.",
            wraplength=350,
            foreground="#596579",
        ).pack(anchor="w", pady=(0, 8))
        ttk.Separator(content).pack(fill="x", pady=7)
        self._label(content, "Picture-in-picture")
        self._field(content, "pip_position", "Overlay position (X,Y)")
        self._field(content, "pip_size", "Maximum size (WIDTHxHEIGHT)")
        self._field(content, "pip_margin", "Margin (pixels)")
        self._field(content, "pip_opacity", "Opacity (0–1)")
        self._field(content, "pip_border", "Border color")
        self._field(content, "pip_border_width", "Border width (even pixels)")
        ttk.Label(
            content,
            text="Drag the overlay in the layout preview to set its coordinates. Drag its lower-right handle to resize; aspect ratio is preserved.",
            wraplength=350,
            foreground="#596579",
        ).pack(anchor="w", pady=(3, 0))

    def _build_audio_tab(self, content: ttk.Frame) -> None:
        self._label(content, "Audio sources")
        self._browse_field(content, "audio_track", "External audio")
        self._dropdown(
            content,
            "audio_from_video",
            "Use audio from input",
            (),
        )
        self._dropdown(
            content,
            "audio_mode",
            "Selected audio behavior",
            tuple(item.value for item in AudioMode),
        )
        self._check(content, "no_audio", "Disable all audio")
        ttk.Label(
            content,
            text="By default, available source audio is retained; split-screen mixes input audio.",
            wraplength=350,
            foreground="#596579",
        ).pack(anchor="w", pady=(0, 10))
        ttk.Separator(content).pack(fill="x", pady=7)
        self._label(content, "Volumes & fades")
        for key, title in (
            ("audio_volume", "Primary audio volume"),
            ("background_audio_volume", "Background audio volume"),
            ("audio_start", "External track start (sec)"),
            ("audio_delay", "Audio delay (sec)"),
            ("fade_in", "Output fade-in (sec)"),
            ("fade_out", "Output fade-out (sec)"),
            ("audio_fade_in", "External track fade-in"),
            ("audio_fade_out", "External track fade-out"),
        ):
            self._field(content, key, title)

    def _build_color_tab(self, content: ttk.Frame) -> None:
        self._label(content, "Global color")
        for key in COLOR_FIELDS:
            self._color_slider(content, key, COLOR_LABELS[key])
        ttk.Separator(content).pack(fill="x", pady=8)
        self._label(content, "Selected video override")
        ttk.Label(
            content,
            text="Blank values inherit the global adjustment.",
            foreground="#596579",
        ).pack(anchor="w", pady=(0, 5))
        for key in COLOR_FIELDS:
            self._color_slider(content, key, COLOR_LABELS[key], per_video=True)

    def _build_output_tab(self, content: ttk.Frame) -> None:
        self._label(content, "Output video")
        self._browse_field(content, "output", "Save as")
        self._field(content, "resolution", "Resolution (WIDTHxHEIGHT)")
        self._dropdown(content, "fit", "Fit mode", ("pad", "crop", "stretch"))
        self._check(content, "preview", "Create a low-resolution preview")
        self._check(content, "overwrite", "Overwrite existing output")
        self._dropdown(
            content,
            "encoder_preset",
            "Encoding preset",
            ("", *ENCODING_PRESETS),
        )
        self._field(content, "bitrate", "Video bitrate (e.g. 5M)")
        self._field(content, "metadata_title", "Metadata title")
        ttk.Separator(content).pack(fill="x", pady=7)
        self._label(content, "Schedule plans & logging")
        self._browse_field(content, "import_plan", "Import plan")
        self._browse_field(content, "export_plan", "Export plan")
        self._browse_field(content, "log_file", "Write log to")
        self._field(content, "ffmpeg", "FFmpeg executable")
        self._field(content, "ffprobe", "ffprobe executable")
        ttk.Label(
            content,
            text="Schedule plans apply to regular interleave mode.",
            foreground="#596579",
        ).pack(anchor="w", pady=(5, 0))

    def _build_footer(self, parent: ttk.Frame) -> None:
        footer = ttk.Frame(parent, style="App.TFrame", padding=(0, 10, 0, 0))
        footer.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 10))
        top = ttk.Frame(footer, style="App.TFrame")
        top.pack(fill="x")
        self.status = StringVar(value="Ready — add at least two videos to begin")
        ttk.Label(top, textvariable=self.status, style="Subtitle.TLabel").pack(
            side="left", fill="x", expand=True
        )
        self.progress = ttk.Progressbar(top, mode="determinate", maximum=100, length=240)
        self.progress.pack(side="left", padx=10)
        self.info_button = ttk.Button(
            top,
            text="Merge details (--info)",
            command=self._show_merge_info,
        )
        self.info_button.pack(side="right", padx=(0, 6))
        self.validate_button = ttk.Button(
            top, text="Validate", command=self._validate_settings
        )
        self.validate_button.pack(side="right", padx=(6, 0))
        self.merge_button = ttk.Button(
            top,
            text="Merge videos",
            style="Primary.TButton",
            command=self._start_merge,
        )
        self.merge_button.pack(side="right")
        self.log = ScrolledText(footer, height=3, state="disabled", wrap="word")
        self.log.pack(fill="x", pady=(6, 0))

    def _color_slider(
        self,
        parent: ttk.Frame,
        name: str,
        label: str,
        *,
        per_video: bool = False,
    ) -> None:
        ranges = {
            "brightness": (-1.0, 1.0, 0.01),
            "contrast": (0.0, 3.0, 0.01),
            "saturation": (0.0, 3.0, 0.01),
            "gamma": (0.1, 10.0, 0.1),
            "hue": (-180.0, 180.0, 1.0),
        }
        lower, upper, resolution = ranges[name]
        key = f"color_{name}" if per_video else name
        variable_map = self.file_variables if per_video else self.variables
        variable = variable_map.setdefault(key, StringVar())
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=4)
        heading = ttk.Frame(row)
        heading.pack(fill="x")
        ttk.Label(heading, text=label).pack(side="left")
        value_label = StringVar(value=variable.get())
        self.color_value_labels[key] = value_label
        ttk.Label(heading, textvariable=value_label, foreground="#526174").pack(
            side="right"
        )
        if per_video:
            enabled = self.color_overrides.setdefault(key, BooleanVar(value=False))
            ttk.Checkbutton(
                heading,
                text="Override",
                variable=enabled,
                command=lambda key=key: self._toggle_color_override(key),
            ).pack(side="right", padx=(4, 8))
        scale = Scale(
            row,
            from_=lower,
            to=upper,
            resolution=resolution,
            orient=HORIZONTAL,
            showvalue=False,
            variable=variable,
            length=280,
            highlightthickness=0,
            bd=0,
            command=lambda value, key=key, per_video=per_video: self._color_changed(
                key, value, per_video
            ),
        )
        scale.pack(fill="x")
        self.color_scales[key] = scale
        if per_video:
            scale.configure(state="disabled")
        else:
            try:
                variable.set(f"{float(variable.get() or DEFAULT_STATE[name]):.2f}")
            except ValueError:
                variable.set(str(DEFAULT_STATE[name]))
            value_label.set(variable.get())

    def _toggle_color_override(self, key: str) -> None:
        enabled = self.color_overrides[key].get()
        scale = self.color_scales[key]
        scale.configure(state="normal" if enabled else "disabled")
        if enabled and not self.file_variables[key].get().strip():
            name = key.removeprefix("color_")
            self.file_variables[key].set(self.variables[name].get())
        self._save_selected_settings()

    def _color_changed(self, key: str, value: str, per_video: bool) -> None:
        try:
            parsed = float(value)
        except ValueError:
            return
        step = 1 if key.endswith("hue") else 2
        display = f"{parsed:.{step}f}"
        self.color_value_labels[key].set(display)
        variable = self.file_variables[key] if per_video else self.variables[key]
        if variable.get() != display:
            variable.set(display)
        if self._switching_selection:
            return
        if per_video:
            if self.color_overrides[key].get():
                self._save_selected_settings()
        else:
            for name in COLOR_FIELDS:
                override_key = f"color_{name}"
                if not self.color_overrides[override_key].get():
                    self.file_variables[override_key].set(self.variables[name].get())
                    self.color_value_labels[override_key].set(self.variables[name].get())


    def _label(self, parent: ttk.Frame, text: str) -> None:
        ttk.Label(parent, text=text, style="Section.TLabel").pack(
            anchor="w", pady=(3, 7)
        )

    def _field(self, parent: ttk.Frame, key: str, label: str) -> ttk.Entry:
        variable = self.variables.get(key)
        if variable is None:
            variable = StringVar()
            self.variables[key] = variable
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=3)
        ttk.Label(row, text=label).pack(anchor="w")
        entry = ttk.Entry(row, textvariable=variable)
        entry.pack(fill="x", pady=(2, 0))
        if key == "resolution":
            entry.bind("<FocusOut>", lambda _event: self._mark_custom_resolution())
            entry.bind("<Return>", lambda _event: self._mark_custom_resolution())
        return entry

    def _mark_custom_resolution(self) -> None:
        value = str(self.variables["resolution"].get()).strip()
        if value:
            self.variables["resolution_preset"].set("Custom")
        else:
            self.variables["resolution_preset"].set("Auto")

    def _file_field(self, parent: ttk.Frame, key: str, label: str) -> ttk.Entry:
        variable = self.file_variables.setdefault(key, StringVar())
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=3)
        ttk.Label(row, text=label).pack(anchor="w")
        entry = ttk.Entry(row, textvariable=variable)
        entry.pack(fill="x", pady=(2, 0))
        entry.bind("<FocusOut>", lambda _event: self._save_selected_field())
        entry.bind("<Return>", lambda _event: self._save_selected_field())
        return entry

    def _dropdown(
        self,
        parent: ttk.Frame,
        key: str,
        label: str,
        values: tuple[str, ...],
    ) -> ttk.Combobox:
        variable = self.variables.get(key)
        if variable is None:
            variable = StringVar()
            self.variables[key] = variable
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=3)
        ttk.Label(row, text=label).pack(anchor="w")
        combo = ttk.Combobox(
            row,
            textvariable=variable,
            values=values,
            state="readonly",
        )
        combo.pack(fill="x", pady=(2, 0))
        if key == "audio_from_video":
            self.audio_video_combo = combo
        return combo

    def _check(self, parent: ttk.Frame, key: str, label: str) -> None:
        variable = self.variables.get(key)
        if variable is None:
            variable = BooleanVar()
            self.variables[key] = variable
        ttk.Checkbutton(parent, text=label, variable=variable).pack(
            anchor="w", pady=5
        )

    def _browse_field(self, parent: ttk.Frame, key: str, label: str) -> None:
        variable = self.variables.get(key)
        if variable is None:
            variable = StringVar()
            self.variables[key] = variable
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=3)
        ttk.Label(row, text=label).pack(anchor="w")
        line = ttk.Frame(row)
        line.pack(fill="x", pady=(2, 0))
        ttk.Entry(line, textvariable=variable).pack(side="left", fill="x", expand=True)

        def browse() -> None:
            if key == "output":
                selected = filedialog.asksaveasfilename(
                    title="Choose output video",
                    defaultextension=".mp4",
                    filetypes=VIDEO_TYPES,
                )
            elif key in {"import_plan", "export_plan"}:
                if key == "import_plan":
                    selected = filedialog.askopenfilename(
                        title=label,
                        filetypes=(("Schedule plans", "*.json"), ("All files", "*.*")),
                    )
                else:
                    selected = filedialog.asksaveasfilename(
                        title=label,
                        defaultextension=".json",
                        filetypes=(("Schedule plans", "*.json"), ("All files", "*.*")),
                    )
            elif key == "audio_track":
                selected = filedialog.askopenfilename(
                    title=label,
                    filetypes=(
                        ("Audio files", "*.mp3 *.wav *.aac *.m4a *.flac *.ogg"),
                        ("All files", "*.*"),
                    ),
                )
            elif key == "log_file":
                selected = filedialog.asksaveasfilename(
                    title=label,
                    defaultextension=".log",
                    filetypes=(("Log files", "*.log *.txt"), ("All files", "*.*")),
                )
            else:
                selected = filedialog.askopenfilename(title=label)
            if selected:
                variable.set(selected)

        ttk.Button(line, text="Browse", command=browse).pack(side="left", padx=(5, 0))

    def _populate_defaults(self) -> None:
        for key, value in DEFAULT_STATE.items():
            variable = self.variables.get(key)
            if variable is not None:
                variable.set(value)

    def _state(self) -> dict[str, Any]:
        state: dict[str, Any] = {
            key: variable.get() for key, variable in self.variables.items()
        }
        for key in ("no_audio", "preview", "overwrite"):
            state[key] = self.variables[key].get() in (True, 1, "1", "true", "True")
        return state

    def _apply_state(self, state: dict[str, Any]) -> None:
        for key, variable in self.variables.items():
            if key in state:
                variable.set(state[key])

    def _add_files(self) -> None:
        selected = filedialog.askopenfilenames(
            title="Add input videos",
            filetypes=VIDEO_TYPES,
        )
        if selected:
            self._add_input_paths([Path(item) for item in selected])

    def _add_folder(self) -> None:
        selected = filedialog.askdirectory(title="Add videos from folder")
        if not selected:
            return
        try:
            paths = sorted(
                (
                    path
                    for path in Path(selected).iterdir()
                    if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS
                ),
                key=lambda path: path.name.casefold(),
            )
        except OSError as exc:
            messagebox.showerror("Add folder", str(exc))
            return
        self._add_input_paths(paths)

    def _add_input_paths(self, paths: list[Path]) -> None:
        current = set(self.inputs)
        added: list[Path] = []
        for path in paths:
            resolved = path.expanduser().resolve()
            if resolved in current:
                continue
            current.add(resolved)
            self.inputs.append(resolved)
            self.file_settings[str(resolved)] = dict(DEFAULT_FILE_SETTINGS)
            added.append(resolved)
        self._refresh_inputs()
        for path in added:
            threading.Thread(
                target=self._probe_input,
                args=(path, self._state()["ffprobe"]),
                daemon=True,
            ).start()
        if added and self.selected_path is None:
            self.input_tree.selection_set(str(added[0]))
            self.input_tree.focus(str(added[0]))
            self._selection_changed()

    def _probe_input(self, path: Path, ffprobe: str) -> None:
        try:
            info = probe_video(path, ffprobe)
        except MediaError as exc:
            self.events.put(("probe_error", str(path), str(exc)))
        else:
            self.events.put(("probe", str(path), info))

    def _remove_selected(self) -> None:
        path = self._selected_path()
        if path is None:
            return
        self.inputs.remove(path)
        self.file_settings.pop(str(path), None)
        self.video_info.pop(str(path), None)
        self.probe_errors.pop(str(path), None)
        self.selected_path = None
        self._refresh_inputs()
        if self.inputs:
            self.input_tree.selection_set(str(self.inputs[0]))
            self._selection_changed()
        else:
            self._show_empty_preview()

    def _selected_path(self) -> Path | None:
        selection = self.input_tree.selection()
        if not selection:
            return None
        path = Path(selection[0])
        return path if path in self.inputs else None

    def _drag_start(self, event: Any) -> None:
        item = self.input_tree.identify_row(event.y)
        self.drag_index = (
            self.inputs.index(Path(item)) if item and Path(item) in self.inputs else None
        )

    def _drag_finish(self, event: Any) -> None:
        if self.drag_index is None:
            return
        target_item = self.input_tree.identify_row(event.y)
        source_index, self.drag_index = self.drag_index, None
        if not target_item:
            return
        target_path = Path(target_item)
        if target_path not in self.inputs:
            return
        target_index = self.inputs.index(target_path)
        if source_index == target_index:
            return
        moved = self.inputs.pop(source_index)
        self.inputs.insert(target_index, moved)
        self._refresh_inputs()
        self.input_tree.selection_set(str(moved))
        self._update_input_order_hint()

    def _refresh_inputs(self) -> None:
        selected = self._selected_path()
        self.input_tree.delete(*self.input_tree.get_children())
        for index, path in enumerate(self.inputs, start=1):
            info = self.video_info.get(str(path))
            settings = self.file_settings.get(str(path), DEFAULT_FILE_SETTINGS)
            trim_label = self._trim_summary(settings.get("trim", ""))
            if info is None:
                error = str(path) in self.probe_errors or not path.is_file()
                values = (
                    index,
                    path.name,
                    "Unreadable" if error else "Reading…",
                    trim_label or "Full clip",
                    "",
                )
                tags = ("bad",) if error else ()
            else:
                values = (
                    index,
                    path.name,
                    self._format_duration(info.duration),
                    trim_label or "Full clip",
                    f"{info.width}×{info.height}",
                )
                tags = ()
            self.input_tree.insert(
                "",
                END,
                iid=str(path),
                values=values,
                tags=tags,
            )
        self.audio_video_combo.configure(values=("", *(str(path) for path in self.inputs)))
        self._sync_pip_input_choices()
        self._ensure_layout_previews()
        if selected is not None and selected in self.inputs:
            self.input_tree.selection_set(str(selected))
        if (
            self.variables["mode"].get() == "split"
            and self.variables["resolution_preset"].get() == "Auto"
            and self.variables["orientation"].get() != "Source"
        ):
            self._apply_resolution_selection()
        self._sync_layout_controls()
        self._render_layout()
        self._render_trim_timeline()
        self._render_interleave_timeline()

    def _selection_changed(self, _event: Any = None) -> None:
        path = self._selected_path()
        if path is None:
            return
        if path == self.selected_path:
            return
        self._save_selected_settings()
        self.selected_path = path
        self._switching_selection = True
        settings = {
            **DEFAULT_FILE_SETTINGS,
            **self.file_settings.get(str(path), {}),
        }
        for key in ("interval", "speed", "weight", "position"):
            self.file_variables[key].set(settings[key])
        for name in COLOR_FIELDS:
            key = f"color_{name}"
            value = settings[key]
            self.color_overrides[key].set(bool(value.strip()))
            effective = value if value.strip() else self.variables[name].get()
            self.file_variables[key].set(effective)
            self.color_scales[key].configure(
                state="normal" if value.strip() else "disabled"
            )
            self.color_value_labels[key].set(effective)
        self._populate_trim_ranges(settings.get("trim", ""))
        self.settings_context.set(path.name)
        self.preview_title.set(path.name)
        info = self.video_info.get(str(path))
        self.seek_scale.configure(to=max(info.duration if info else 1, 0.001))
        self.seek_scale.set(0)
        self.playhead.set("00:00.000")
        if info is None:
            error = self.probe_errors.get(str(path))
            self.media_summary.set(error or "Reading video metadata…")
            self._show_preview_message(error or "Reading video…")
        else:
            self._set_media_summary(path, info)
            self._request_preview(path, 0)
        self._switching_selection = False
        self._update_input_order_hint()
        self._render_layout()
        self._render_trim_timeline()

    def _save_selected_field(self) -> None:
        if not self._switching_selection:
            self._save_selected_settings()
            self._refresh_inputs()

    def _save_selected_settings(self) -> None:
        path = self.selected_path
        if path is None:
            return
        settings = self.file_settings.setdefault(str(path), dict(DEFAULT_FILE_SETTINGS))
        for key in ("interval", "speed", "weight", "position"):
            settings[key] = self.file_variables[key].get().strip()
        for name in COLOR_FIELDS:
            key = f"color_{name}"
            settings[key] = (
                self.file_variables[key].get().strip()
                if self.color_overrides[key].get()
                else ""
            )
        ranges = [
            (float(self.trim_tree.item(item, "values")[0]),
             float(self.trim_tree.item(item, "values")[1]))
            for item in self.trim_tree.get_children()
        ]
        settings["trim"] = ";".join(
            f"{start:g}:{end:g}" for start, end in ranges
        )
        self._render_trim_timeline()

    def _set_media_summary(self, path: Path, info: VideoInfo) -> None:
        audio = info.audio_codec if info.has_audio else "none"
        fps = f"{info.fps:.3g} fps" if info.fps is not None else "frame rate unknown"
        self.media_summary.set(
            f"{path}   ·   {self._format_duration(info.duration)}   ·   "
            f"{info.width}×{info.height}   ·   {fps}   ·   "
            f"{info.video_codec}   ·   audio: {audio}"
        )

    def _show_empty_preview(self) -> None:
        self.preview_photo = None
        self.preview_image.configure(
            image="",
            text="Add videos, then select one to inspect a frame.",
        )
        self.preview_title.set("Select a video to preview")
        self.media_summary.set("Select a video. Use the timeline to find precise trim points.")
        self.settings_context.set("Select a video to edit its clip settings")

    def _show_preview_message(self, message: str) -> None:
        self.preview_photo = None
        self.preview_image.configure(image="", text=message)

    def _seek_changed(self, value: str) -> None:
        seconds = float(value)
        self.playhead.set(f"{seconds:.3f}")
        if self.preview_timer is not None:
            self.after_cancel(self.preview_timer)
        self.preview_timer = self.after(
            450,
            lambda seconds=seconds: self._request_preview(self.selected_path, seconds),
        )

    def _seek_released(self, _event: Any) -> None:
        if self.preview_timer is not None:
            self.after_cancel(self.preview_timer)
            self.preview_timer = None
        self._request_preview(self.selected_path, float(self.seek_scale.get()))

    def _go_to_time(self) -> None:
        try:
            seconds = parse_time(self.playhead.get())
        except ValueError as exc:
            messagebox.showerror("Preview time", str(exc))
            return
        info = self.video_info.get(str(self.selected_path)) if self.selected_path else None
        if info is None:
            return
        if not 0 <= seconds < info.duration:
            messagebox.showerror(
                "Preview time",
                f"Enter a time between 0 and {info.duration:.3f} seconds.",
            )
            return
        self.seek_scale.set(seconds)
        self.playhead.set(f"{seconds:.3f}")
        self._request_preview(self.selected_path, seconds)

    def _step_preview(self, frames: int) -> None:
        if self.selected_path is None:
            return
        info = self.video_info.get(str(self.selected_path))
        if info is None:
            return
        current = float(self.seek_scale.get())
        frame_duration = 1 / info.fps if info.fps else 1 / 30
        seconds = min(max(0.0, current + frames * frame_duration), info.duration - 0.001)
        self.seek_scale.set(seconds)
        self.playhead.set(f"{seconds:.3f}")
        self._request_preview(self.selected_path, seconds)

    def _request_preview(self, path: Path | None, seconds: float) -> None:
        if path is None or path not in self.inputs:
            return
        self.preview_request_id += 1
        request_id = self.preview_request_id
        self._show_preview_message(f"Loading frame at {seconds:.3f} seconds…")
        if self.preview_inflight:
            self.pending_preview = (path, seconds, request_id)
            return
        self._launch_preview(path, seconds, request_id)

    def _launch_preview(self, path: Path, seconds: float, request_id: int) -> None:
        self.preview_inflight = True
        ffmpeg = str(self._state().get("ffmpeg", "ffmpeg"))
        threading.Thread(
            target=self._extract_preview,
            args=(path, seconds, ffmpeg, request_id),
            daemon=True,
        ).start()

    def _extract_preview(
        self,
        path: Path,
        seconds: float,
        ffmpeg: str,
        request_id: int,
    ) -> None:
        command = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{seconds:.6f}",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            "scale=1000:420:force_original_aspect_ratio=decrease",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "pipe:1",
        ]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                timeout=25,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.events.put(("preview_error", str(path), request_id, str(exc)))
            return
        if result.returncode or not result.stdout:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            self.events.put(
                (
                    "preview_error",
                    str(path),
                    request_id,
                    detail or "FFmpeg could not decode a preview frame.",
                )
            )
            return
        self.events.put(
            (
                "preview",
                str(path),
                request_id,
                base64.b64encode(result.stdout).decode("ascii"),
            )
        )

    def _set_trim_start_from_playhead(self) -> None:
        self.trim_start.set(f"{float(self.seek_scale.get()):.3f}")
        self._render_trim_timeline()

    def _set_trim_end_from_playhead(self) -> None:
        self.trim_end.set(f"{float(self.seek_scale.get()):.3f}")
        self._render_trim_timeline()

    def _add_trim_range(self) -> None:
        if self.selected_path is None:
            messagebox.showinfo("Clip timing", "Select a video first.")
            return
        try:
            start = parse_time(self.trim_start.get())
            end = parse_time(self.trim_end.get())
        except ValueError as exc:
            messagebox.showerror("Clip timing", str(exc))
            return
        info = self.video_info.get(str(self.selected_path))
        if info is None:
            messagebox.showinfo("Clip timing", "Wait for this video's metadata to finish loading.")
            return
        if start < 0 or end <= start:
            messagebox.showerror("Clip timing", "The end time must be after the start time.")
            return
        if end > info.duration:
            messagebox.showerror(
                "Clip timing",
                f"End time cannot exceed the clip length ({info.duration:.3f} seconds).",
            )
            return
        self.trim_tree.insert(
            "",
            END,
            values=(f"{start:.3f}", f"{end:.3f}", f"{end - start:.3f}"),
        )
        self._save_selected_settings()
        self._refresh_inputs()
        self._render_trim_timeline()

    def _populate_trim_ranges(self, value: str) -> None:
        self.trim_tree.delete(*self.trim_tree.get_children())
        if not value:
            return
        for selection in value.split(";"):
            try:
                start_text, end_text = selection.split(":", maxsplit=1)
                start, end = float(start_text), float(end_text)
            except ValueError:
                continue
            self.trim_tree.insert(
                "",
                END,
                values=(f"{start:.3f}", f"{end:.3f}", f"{end - start:.3f}"),
            )

    def _remove_trim_range(self) -> None:
        for item in self.trim_tree.selection():
            self.trim_tree.delete(item)
        self._save_selected_settings()
        self._refresh_inputs()
        self._render_trim_timeline()

    def _clear_trim_ranges(self) -> None:
        self.trim_tree.delete(*self.trim_tree.get_children())
        self._save_selected_settings()
        self._refresh_inputs()
        self._render_trim_timeline()

    @staticmethod
    def _trim_summary(value: str) -> str:
        if not value:
            return ""
        ranges = value.split(";")
        return f"{len(ranges)} range" + ("s" if len(ranges) != 1 else "")

    @staticmethod
    def _format_duration(seconds: float) -> str:
        total_milliseconds = max(0, int(seconds * 1000))
        hours, remainder = divmod(total_milliseconds, 3_600_000)
        minutes, remainder = divmod(remainder, 60_000)
        whole_seconds, milliseconds = divmod(remainder, 1000)
        if hours:
            return f"{hours:02}:{minutes:02}:{whole_seconds:02}.{milliseconds:03}"
        return f"{minutes:02}:{whole_seconds:02}.{milliseconds:03}"

    def _update_input_order_hint(self) -> None:
        if self.selected_path in self.inputs:
            index = self.inputs.index(self.selected_path) + 1
            self.settings_context.set(f"{index}. {self.selected_path.name}")

    def _save_profile(self) -> None:
        self._save_selected_settings()
        name = simpledialog.askstring(
            "Save desktop profile",
            "Profile name:",
            parent=self,
        )
        if not name:
            return
        try:
            destination = save_desktop_profile(
                name,
                self.inputs,
                self._state(),
                self.file_settings,
            )
        except MergeError as exc:
            messagebox.showerror("Save profile", str(exc))
            return
        self._append_log(f"Saved profile: {destination}")
        self.status.set(f"Saved profile {name}")

    def _load_profile_dialog(self) -> None:
        profile_path = filedialog.askopenfilename(
            title="Load desktop profile",
            initialdir="config/desktop_profiles",
            filetypes=(("Desktop profiles", "*.json"), ("All files", "*.*")),
        )
        if profile_path:
            self._load_profile(Path(profile_path))

    def _load_profile(self, path: Path) -> None:
        try:
            inputs, state, file_settings = load_desktop_profile(path)
        except MergeError as exc:
            messagebox.showerror("Load profile", str(exc))
            return
        self.inputs = [item.expanduser().resolve() for item in inputs]
        self.file_settings = {
            str(Path(item).expanduser().resolve()): {
                **DEFAULT_FILE_SETTINGS,
                **settings,
            }
            for item, settings in file_settings.items()
        }
        for item in self.inputs:
            self.file_settings.setdefault(str(item), dict(DEFAULT_FILE_SETTINGS))
        self.video_info.clear()
        self.probe_errors.clear()
        self.selected_path = None
        self._apply_state(state)
        self._refresh_inputs()
        for input_path in self.inputs:
            threading.Thread(
                target=self._probe_input,
                args=(input_path, str(self._state()["ffprobe"])),
                daemon=True,
            ).start()
        if self.inputs:
            self.input_tree.selection_set(str(self.inputs[0]))
            self._selection_changed()
        self._append_log(f"Loaded profile: {path}")

    def _options_and_paths(
        self,
    ) -> tuple[MergeOptions, list[Path], Path, Path | None, Path | None]:
        self._save_selected_settings()
        state = self._state()
        merge_inputs = (
            self._pip_input_paths()
            if state["mode"] == "pip"
            else list(self.inputs)
        )
        option_state = dict(state)
        option_file_settings = {
            path: dict(settings)
            for path, settings in self.file_settings.items()
            if Path(path) in merge_inputs
        }
        if state["mode"] != "split":
            for settings in option_file_settings.values():
                settings["position"] = ""
            option_state.update({"split_grid": "", "split_gap": "0"})
        if state["mode"] in {"split", "pip"}:
            for settings in option_file_settings.values():
                settings["interval"] = ""
                settings["weight"] = ""
                settings["trim"] = ""
        if state["mode"] == "pip":
            option_state["input_order"] = ""
        if state["mode"] == "interleave":
            option_state["split_grid"] = ""
            option_state["split_gap"] = "0"
            option_state["input_order"] = ""
        if state["mode"] != "pip":
            option_state.update(
                {
                    "pip_position": "",
                    "pip_size": "",
                    "pip_margin": "",
                    "pip_opacity": "1",
                    "pip_border": "",
                    "pip_border_width": "",
                }
            )
        options = options_from_state(
            merge_inputs,
            option_state,
            option_file_settings,
        )
        output_text = str(state["output"]).strip()
        if not output_text:
            raise MergeError("Choose an output file.")
        output = Path(output_text).expanduser()
        import_path = (
            Path(state["import_plan"]).expanduser()
            if str(state["import_plan"]).strip()
            else None
        )
        export_path = (
            Path(state["export_plan"]).expanduser()
            if str(state["export_plan"]).strip()
            else None
        )
        if import_path is not None and str(state["input_order"]).strip():
            raise MergeError("Clear custom input order to use an imported schedule plan.")
        if import_path is not None and (options.split_screen or options.pip_mode):
            raise MergeError("Schedule plans apply only to regular interleave mode.")
        if options.pip_mode and len(merge_inputs) != 2:
            raise MergeError("Picture-in-picture mode requires exactly two input videos.")
        return options, merge_inputs, output, import_path, export_path

    def _show_merge_info(self) -> None:
        try:
            options, merge_inputs, output, import_path, _export_path = (
                self._options_and_paths()
            )
            schedule: tuple[Segment, ...] | None = None
            if import_path is not None:
                plan = load_schedule_plan(import_path)
                if plan.inputs != tuple(path.resolve() for path in merge_inputs):
                    raise MergeError(
                        "Plan inputs must match the current input list and order."
                    )
                schedule = plan.segments
            elif not options.split_screen and not options.pip_mode:
                self._refresh_interleave_schedule()
                schedule = tuple(self.timeline_schedule) or None
        except (MergeError, ValueError, OSError) as exc:
            messagebox.showerror("Merge details (--info)", str(exc))
            return
        self.info_button.configure(state="disabled")
        self.status.set("Inspecting merge settings — no output will be created")
        self._append_log("Inspecting merge plan without rendering.")
        threading.Thread(
            target=self._inspect_worker,
            args=(options, merge_inputs, output, import_path, schedule),
            daemon=True,
        ).start()

    def _inspect_worker(
        self,
        options: MergeOptions,
        inputs: list[Path],
        output: Path,
        import_path: Path | None,
        schedule: tuple[Segment, ...] | None,
    ) -> None:
        args = SimpleNamespace(
            inputs=inputs,
            output=output,
            import_plan=import_path,
            export_plan=None,
            trim=list(options.file_trims.items()),
            weight=list(options.file_weights.items()),
            file_interval=list(options.file_intervals.items()),
            interval=options.default_interval,
            strategy=options.strategy.value,
        )
        try:
            report = _format_merge_info(
                args,
                options,
                dict(options.file_intervals),
                {
                    path: list(ranges)
                    for path, ranges in options.file_trims.items()
                },
                dict(options.file_speeds),
                dict(options.file_weights),
                schedule,
                None,
            )
        except Exception as exc:
            self.events.put(("info_error", str(exc)))
        else:
            self.events.put(("info_done", report))

    def _show_info_dialog(self, report: str) -> None:
        dialog = Toplevel(self)
        dialog.title("Current merge details (--info)")
        dialog.geometry("900x700")
        dialog.minsize(650, 450)
        dialog.transient(self)
        body = ttk.Frame(dialog, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(
            body,
            text="Current merge plan",
            font=("Segoe UI", 13, "bold"),
        ).pack(anchor="w", pady=(0, 8))
        report_box = ScrolledText(body, wrap="word", font=("Consolas", 10))
        report_box.pack(fill="both", expand=True)
        report_box.insert("1.0", report)
        report_box.configure(state="disabled")
        actions = ttk.Frame(body)
        actions.pack(fill="x", pady=(8, 0))

        def save_report() -> None:
            path = filedialog.asksaveasfilename(
                parent=dialog,
                title="Save merge details",
                defaultextension=".txt",
                filetypes=(("Text files", "*.txt"), ("All files", "*.*")),
            )
            if not path:
                return
            try:
                Path(path).write_text(report + "\n", encoding="utf-8")
            except OSError as exc:
                messagebox.showerror("Save merge details", str(exc), parent=dialog)
                return
            messagebox.showinfo("Save merge details", f"Saved:\n{path}", parent=dialog)

        ttk.Button(actions, text="Save report…", command=save_report).pack(side="left")
        ttk.Button(actions, text="Close", command=dialog.destroy).pack(side="right")

    def _validate_settings(self) -> None:
        try:
            options, merge_inputs, output, import_path, export_path = (
                self._options_and_paths()
            )
            if import_path is not None:
                plan = load_schedule_plan(import_path)
                if plan.inputs != tuple(path.resolve() for path in merge_inputs):
                    raise MergeError("Plan inputs must match the current input list and order.")
            for path in merge_inputs:
                if not path.is_file():
                    raise MergeError(f"Input file does not exist: '{path}'.")
            if options.no_audio and (options.audio_track or options.audio_from_video):
                raise MergeError("Audio sources cannot be used while audio is disabled.")
        except (MergeError, ValueError, OSError) as exc:
            self.status.set("Settings need attention")
            messagebox.showerror("Cannot validate", str(exc))
            return
        mode = "PiP" if options.pip_mode else "Split-screen" if options.split_screen else "Interleave"
        self.status.set(f"Ready — {mode}, {len(merge_inputs)} inputs")
        messagebox.showinfo(
            "Settings are valid",
            f"Mode: {mode}\nInputs: {len(merge_inputs)}\nOutput: {output}\n"
            f"Resolution: {options.resolution or 'source / automatic'}\n"
            f"Fit: {options.fit_mode.value}\n"
            f"Audio: {'disabled' if options.no_audio else options.audio_mode.value}\n"
            f"Schedule export: {export_path or 'none'}",
        )

    def _start_merge(self) -> None:
        try:
            options, merge_inputs, output, import_path, export_path = (
                self._options_and_paths()
            )
        except (MergeError, ValueError, OSError) as exc:
            messagebox.showerror("Cannot start merge", str(exc))
            return
        try:
            schedule: tuple[Segment, ...] | None = None
            if import_path is not None:
                plan = load_schedule_plan(import_path)
                if plan.inputs != tuple(path.resolve() for path in merge_inputs):
                    raise MergeError("Plan inputs must match the current input list and order.")
                schedule = plan.segments
            elif not options.split_screen and not options.pip_mode:
                self._refresh_interleave_schedule()
                schedule = tuple(self.timeline_schedule) or None
            log_file = (
                Path(self._state()["log_file"]).expanduser()
                if str(self._state()["log_file"]).strip()
                else None
            )
            if log_file is not None:
                actual_output = (
                    output.with_name(f"{output.stem}_preview{output.suffix}")
                    if options.preview
                    else output
                )
                protected = {
                    path.resolve() for path in merge_inputs
                } | {output.resolve(), actual_output.resolve()}
                protected.update(
                    path.resolve()
                    for path in (import_path, export_path)
                    if path is not None
                )
                if log_file.resolve() in protected:
                    raise MergeError("The log file must be separate from videos and plan files.")
                if not log_file.parent.is_dir():
                    raise MergeError(f"Log directory does not exist: '{log_file.parent}'.")
            for path in merge_inputs:
                if not path.is_file():
                    raise MergeError(f"Input file does not exist: '{path}'.")
        except (MergeError, OSError) as exc:
            messagebox.showerror("Cannot start merge", str(exc))
            return

        self.rendering = True
        self.merge_button.configure(state="disabled")
        self.validate_button.configure(state="disabled")
        self.progress.configure(value=0)
        self.status.set("Preparing merge…")
        self._append_log("Starting render.")
        threading.Thread(
            target=self._render_worker,
            args=(options, merge_inputs, output, schedule, export_path, log_file),
            daemon=True,
        ).start()

    def _render_worker(
        self,
        options: MergeOptions,
        inputs: list[Path],
        output: Path,
        schedule: tuple[Segment, ...] | None,
        export_path: Path | None,
        log_file: Path | None,
    ) -> None:
        try:
            log_handle = log_file.open("w", encoding="utf-8") if log_file else None
            try:
                def log_callback(message: str) -> None:
                    line = message.rstrip()
                    self.events.put(("log", line))
                    if log_handle is not None:
                        log_handle.write(line + "\n")
                        log_handle.flush()

                VideoMerger(options).merge(
                    inputs,
                    output,
                    progress_callback=lambda current, total, message: self.events.put(
                        ("progress", current, total, message)
                    ),
                    log_callback=log_callback,
                    schedule=schedule,
                    export_plan=export_path,
                )
            finally:
                if log_handle is not None:
                    log_handle.close()
        except Exception as exc:
            self.events.put(("render_error", str(exc)))
        else:
            output_path = (
                output.with_name(f"{output.stem}_preview{output.suffix}")
                if options.preview
                else output
            )
            self.events.put(("render_done", str(output_path)))

    def _poll_events(self) -> None:
        self.event_poll_timer = None
        if self._destroying:
            return
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            kind = event[0]
            if kind == "probe":
                _, path, info = event
                self.video_info[path] = info
                self.probe_errors.pop(path, None)
                self._refresh_inputs()
                if str(self.selected_path) == path:
                    self._set_media_summary(Path(path), info)
                    self._request_preview(Path(path), float(self.seek_scale.get()))
            elif kind == "probe_error":
                _, path, detail = event
                self.probe_errors[path] = detail
                self._append_log(f"Could not inspect {path}: {detail}")
                if path in self.input_tree.get_children():
                    self.input_tree.set(path, "duration", "Unreadable")
                    self.input_tree.item(path, tags=("bad",))
                if path == str(self.selected_path):
                    self.media_summary.set(detail)
                    self._show_preview_message(detail)
            elif kind == "preview":
                self._preview_finished()
                _, path, request_id, png_data = event
                if path != str(self.selected_path) or request_id != self.preview_request_id:
                    continue
                try:
                    photo = self.tk.call(
                        "image",
                        "create",
                        "photo",
                        "-data",
                        png_data,
                        "-format",
                        "png",
                    )
                except TclError as exc:
                    self._show_preview_message(f"Could not display preview frame:\n{exc}")
                else:
                    self.preview_photo = photo
                    self.preview_image.configure(image=photo, text="")
            elif kind == "preview_error":
                self._preview_finished()
                _, path, request_id, detail = event
                if path == str(self.selected_path) and request_id == self.preview_request_id:
                    self._show_preview_message(f"Could not preview this frame:\n{detail}")
            elif kind == "layout_preview":
                _, path, png_data = event
                self.layout_preview_pending.discard(path)
                try:
                    image = self.tk.call(
                        "image",
                        "create",
                        "photo",
                        "-data",
                        png_data,
                        "-format",
                        "png",
                    )
                except TclError as exc:
                    self._append_log(f"Could not display layout frame for {path}: {exc}")
                else:
                    self.layout_previews[path] = str(image)
                    self._render_layout()
            elif kind == "layout_preview_error":
                _, path, detail = event
                self.layout_preview_pending.discard(path)
                self._append_log(f"Could not create layout frame for {path}: {detail}")
            elif kind == "progress":
                _, current, total, message = event
                value = max(0, min(100, current / total * 100 if total else 0))
                self.progress.configure(value=value)
                self.status.set(message or f"Rendering… {value:.0f}%")
            elif kind == "info_done":
                self.info_button.configure(state="normal")
                self.status.set("Merge plan inspected — no output was created")
                self._append_log("Merge plan inspection complete; no render started.")
                self._show_info_dialog(event[1])
            elif kind == "info_error":
                self.info_button.configure(state="normal")
                self.status.set("Could not inspect merge settings")
                messagebox.showerror("Merge details (--info)", event[1])
            elif kind == "log":
                self._append_log(event[1])
            elif kind == "render_error":
                self._finish_render()
                self._append_log(f"ERROR: {event[1]}")
                self.status.set("Render failed")
                messagebox.showerror("Render failed", event[1])
            elif kind == "render_done":
                self._finish_render()
                self.progress.configure(value=100)
                self.status.set("Render complete")
                self._append_log(f"Render complete: {event[1]}")
                messagebox.showinfo("Render complete", f"Created:\n{event[1]}")
        if not self._destroying:
            self.event_poll_timer = self.after(100, self._poll_events)

    def _preview_finished(self) -> None:
        self.preview_inflight = False
        pending, self.pending_preview = self.pending_preview, None
        if pending is not None and pending[2] == self.preview_request_id:
            self._launch_preview(*pending)

    def _finish_render(self) -> None:
        self.rendering = False
        self.merge_button.configure(state="normal")
        self.validate_button.configure(state="normal")

    def _append_log(self, message: str) -> None:
        self.log.configure(state="normal")
        self.log.insert(END, message + "\n")
        self.log.see(END)
        self.log.configure(state="disabled")

    def destroy(self) -> None:
        self._destroying = True
        for timer in (self.event_poll_timer, self.preview_timer):
            if timer is not None:
                try:
                    self.after_cancel(timer)
                except TclError:
                    pass
        self.event_poll_timer = None
        self.preview_timer = None
        super().destroy()

    def _close(self) -> None:
        if self.rendering and not messagebox.askyesno(
            "Render in progress",
            "The merger API cannot safely cancel an active render. Close and let it finish?",
        ):
            return
        self.destroy()


def main() -> None:
    VideoMergerApp().mainloop()


if __name__ == "__main__":
    main()
