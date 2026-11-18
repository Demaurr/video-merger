"""Qt-free logic that turns the GUI state into a renderable merge job.

Kept separate from the widgets so it can be unit-tested without a display.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from video_merger.gui.options import DEFAULT_STATE, options_from_state
from video_merger.media import VideoInfo
from video_merger.models import MergeError, MergeOptions, Segment
from video_merger.schedule_plan import load_schedule_plan, plan_from_clips
from video_merger.scheduler import build_schedule

MODES = ("interleave", "split", "pip")


@dataclass
class CutClip:
    """One section of a source video in the ordered cut list."""

    path: Path
    start: float
    end: float
    speed: float = 1.0

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def output_duration(self) -> float:
        return self.duration / self.speed


BACKGROUND_AUDIO_KEYS = (
    "background_audio_volume",
    "audio_start",
    "audio_fade_in",
    "audio_fade_out",
    "audio_delay",
)
RESOLUTION_LONG_SIDE = {480: 854, 720: 1280, 1080: 1920, 1440: 2560, 2160: 3840}
PIP_PRESETS = ("Automatic", "Top left", "Top right", "Bottom left", "Bottom right", "Center")


@dataclass(frozen=True)
class Job:
    options: MergeOptions
    inputs: list[Path]
    output: Path
    import_plan: Path | None
    export_plan: Path | None
    log_file: Path | None
    schedule: tuple[Segment, ...] | None = None  # set for cut lists

    @property
    def mode(self) -> str:
        if self.schedule is not None:
            return "cuts"
        if self.options.pip_mode:
            return "pip"
        return "split" if self.options.split_screen else "interleave"

    def as_batch_job(self, name: str = ""):
        """This job as a :class:`~video_merger.batch.BatchJob` for the queue."""
        from video_merger.batch import BatchJob

        return BatchJob(
            list(self.inputs), self.output, self.options,
            schedule=self.schedule, export_plan=self.export_plan, name=name,
        )

    @property
    def actual_output(self) -> Path:
        if self.options.preview:
            return self.output.with_name(f"{self.output.stem}_preview{self.output.suffix}")
        return self.output


def pip_inputs(inputs: Sequence[Path], state: Mapping[str, Any]) -> list[Path]:
    if len(inputs) < 2:
        raise MergeError("Picture-in-picture mode requires two input videos.")
    main_text = str(state.get("pip_main", "")).strip()
    overlay_text = str(state.get("pip_overlay", "")).strip()
    main = Path(main_text) if main_text else inputs[0]
    overlay = Path(overlay_text) if overlay_text else next(p for p in inputs if p != main)
    if main not in inputs or overlay not in inputs or main == overlay:
        raise MergeError("Choose two different videos for PiP main and overlay.")
    return [main, overlay]


def resolution_for(
    preset: str,
    orientation: str,
    source: tuple[int, int] | None,
) -> str:
    """Return a WIDTHxHEIGHT string for a preset/orientation pair ('' = source)."""
    if preset in ("Auto", ""):
        if orientation == "Source" or source is None:
            return ""
        width, height = source
        if orientation == "Portrait" and width > height:
            width, height = height, width
        elif orientation == "Landscape" and height > width:
            width, height = height, width
        elif orientation == "Square":
            width = height = min(width, height)
        return f"{width}x{height}"
    short = int(preset.removesuffix("p"))
    long = RESOLUTION_LONG_SIDE[short]
    if orientation == "Portrait":
        return f"{short}x{long}"
    if orientation == "Square":
        return f"{short}x{short}"
    return f"{long}x{short}"


def prepare_job(
    inputs: Sequence[Path],
    state: Mapping[str, Any],
    file_settings: Mapping[str, Mapping[str, Any]],
) -> Job:
    """Validate the GUI state and build the merge job (mirrors the CLI rules)."""
    inputs = list(inputs)
    mode = str(state["mode"])
    merge_inputs = pip_inputs(inputs, state) if mode == "pip" else inputs
    option_state = dict(state)
    settings = {
        path: dict(values)
        for path, values in file_settings.items()
        if Path(path) in merge_inputs
    }
    if mode != "split":
        for values in settings.values():
            values["position"] = ""
        option_state.update({"split_grid": "", "split_gap": "0"})
    if mode in {"split", "pip"}:
        for values in settings.values():
            values.update({"interval": "", "weight": "", "trim": ""})
    if mode == "pip":
        option_state["input_order"] = ""
    if mode != "pip":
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
    # A setting whose control is hidden or disabled in the current state must
    # not reach the job: it would fail for a reason the user cannot see.
    if mode != "interleave" or str(option_state.get("strategy", "")) != "weighted":
        for values in settings.values():
            values["weight"] = ""
    if option_state.get("no_audio") is True:
        option_state.update({"audio_track": "", "audio_from_video": ""})
    if not any(
        str(option_state.get(key, "")).strip()
        for key in ("audio_track", "audio_from_video")
    ):
        option_state.update({key: DEFAULT_STATE[key] for key in BACKGROUND_AUDIO_KEYS})
    # Polish settings that do not apply to this layout or this audio setup are
    # dropped here, so a hidden control can never fail a render.
    if mode in {"split", "pip"}:
        option_state.update({"transition": "", "smooth_cuts": False})
    if option_state.get("no_audio") is True:
        option_state.update({"normalize": False, "duck": False, "smooth_cuts": False})
    if not any(str(option_state.get(key, "")).strip() for key in ("audio_track", "audio_from_video")):
        option_state["duck"] = False
    if str(option_state.get("transition", "")).strip():
        option_state["smooth_cuts"] = False  # transitions already blend the sound
    options = options_from_state(merge_inputs, option_state, settings)

    output_text = str(state["output"]).strip()
    if not output_text:
        raise MergeError("Choose an output file.")
    output = Path(output_text).expanduser()

    def optional_path(key: str) -> Path | None:
        text = str(state.get(key, "")).strip()
        return Path(text).expanduser() if text else None

    # The plan field only exists in interleave mode; elsewhere it is stale.
    import_plan = optional_path("import_plan") if mode == "interleave" else None
    export_plan = optional_path("export_plan")
    log_file = optional_path("log_file")
    if import_plan is not None and str(state.get("input_order", "")).strip():
        raise MergeError("Clear custom input order to use an imported schedule plan.")
    return Job(options, merge_inputs, output, import_plan, export_plan, log_file)


def prepare_cut_job(
    cuts: Sequence[CutClip],
    state: Mapping[str, Any],
    file_settings: Mapping[str, Mapping[str, Any]],
) -> Job:
    """Build a job that plays ``cuts`` in the order given."""
    plan = plan_from_clips([(c.path, c.start, c.end, c.speed) for c in cuts])
    cut_state = {
        **state,
        "mode": "interleave",
        "input_order": "",
        "import_plan": "",
        "speed": "1",
        "interval": "2",
        "strategy": "round-robin",
    }
    settings = {
        str(path): {
            **dict(file_settings.get(str(path), {})),
            "interval": "", "speed": "", "weight": "", "trim": "", "position": "",
        }
        for path in plan.inputs
    }
    job = prepare_job(list(plan.inputs), cut_state, settings)
    return Job(job.options, job.inputs, job.output, None, job.export_plan,
               job.log_file, plan.segments)


def check_job_files(job: Job) -> None:
    """Checks that touch the filesystem; run right before rendering."""
    for path in job.inputs:
        if not path.is_file():
            raise MergeError(f"Input file does not exist: '{path}'.")
    if job.options.no_audio and (job.options.audio_track or job.options.audio_from_video):
        raise MergeError("Audio sources cannot be used while audio is disabled.")
    if job.log_file is not None:
        protected = {p.resolve() for p in job.inputs} | {
            job.output.resolve(),
            job.actual_output.resolve(),
        }
        protected.update(p.resolve() for p in (job.import_plan, job.export_plan) if p)
        if job.log_file.resolve() in protected:
            raise MergeError("The log file must be separate from videos and plan files.")
        if not job.log_file.parent.is_dir():
            raise MergeError(f"Log directory does not exist: '{job.log_file.parent}'.")


def interleave_schedule(
    job: Job,
    infos: Mapping[Path, VideoInfo],
) -> tuple[Segment, ...]:
    """Segments the engine will render for a regular interleave job."""
    if job.import_plan is not None:
        plan = load_schedule_plan(job.import_plan)
        if plan.inputs != tuple(p.resolve() for p in job.inputs):
            raise MergeError("Plan inputs must match the current input list and order.")
        return tuple(plan.segments)
    missing = [p for p in job.inputs if p not in infos]
    if missing:
        raise MergeError("Waiting for video metadata…")
    options, inputs = job.options, job.inputs
    return tuple(
        build_schedule(
            [infos[p] for p in inputs],
            [options.file_intervals.get(p, options.default_interval) for p in inputs],
            [options.file_trims.get(p) for p in inputs],
            [options.file_speeds.get(p, options.default_speed) for p in inputs],
            options.strategy,
            [options.file_weights.get(p, 1.0) for p in inputs],
            source_order=options.resolved_input_order(len(inputs)),
        )
    )
