# Changelog

All notable changes to Video Merger are listed here, newest first.

## [0.4.0] - Unreleased

### Added
- **Codecs and hardware encoding** (`--codec h264|h265|av1|vp9`,
  `--hw auto|nvenc|qsv|amf|videotoolbox`). Hardware encoders are found by
  trying each one on a real frame, not just by reading the build's encoder
  list; if none works, or one fails mid-render, the CPU takes over and the log
  says so. Each codec has its own CRF default (h264 20, h265 24, av1 30,
  vp9 31). `.webm` gets Opus audio and H.265 in MP4 is tagged `hvc1`.
- **Target file size and two-pass** (`--target-size 25MB`, `--two-pass`,
  `--crf`, `--threads`). A size target computes the video bit rate from the
  output length and uses two-pass where the encoder supports it.
- **Batch queue**: `video_merger.BatchQueue` / `run_batch` (library) and
  `--batch FILE` with `--batch-workers`, `--batch-retries`, `--stop-on-error`
  and `--batch-report` (CLI). Jobs run in order or in parallel, can be
  reordered, cancelled, paused and retried, and parallel jobs split the CPU
  between them. A batch file is either a `.json` manifest or one command line
  per line; every job is validated before anything starts.
- **Transitions** (`--transition crossfade|dip-to-black|dip-to-white|wipe-left|
  wipe-right|slide-left|slide-right`, `--transition-duration`) with matching
  audio cross-fades. Blends shrink automatically around short sections.
- **Text**: `--title`, `--captions` (file names), `--caption VIDEO=TEXT`, with
  font, size, colour, position and an optional box. Works in all three layouts.
- **Logo**: `--watermark IMAGE` with corner, size, opacity and margin.
- **Sound**: `--normalize [LUFS]` (EBU R128, measured per clip in parallel and
  applied as a static gain with a limiter), `--duck` (lower the soundtrack
  under clip audio) and `--audio-crossfade` (click-free cuts).
- **`--progress-json`**: one JSON object per line on stdout for scripts and
  front ends, documented in `video_merger/events.py` (`JsonEvents` is reusable
  from Python).
- **Library tools**: `trim_section` (fast or frame-exact), `extract_frame` /
  `save_frame` (PNG) and `gif_to_mp4`, so applications need not run FFmpeg
  themselves.
- **Desktop app**: an *Effects* tab, plain-language *Format and size* controls
  (with email / chat / share size presets and a graphics-card check), sound
  polish options, a per-video caption box, and a **render queue** window.
  Everything is saved in profiles and exported to CLI profiles.

### Changed
- All FFmpeg and ffprobe processes now start through one helper,
  `video_merger.process` (`run_ffmpeg`, `run_ffprobe`, `start_ffmpeg`), which
  owns the no-console-window flag, stdin handling, UTF-8 decoding and
  timeouts. The desktop app's thumbnail code uses `extract_frame` instead of
  running FFmpeg itself. A test fails if any other module starts a process.
- `--info` lists the optional features that are in use.

## [0.3.1] - 2026-11-16

### Fixed
- Windows: ffmpeg and ffprobe no longer flash a console window. Every
  subprocess the merger starts (the per-clip ffprobe calls, the
  `-/filter_complex` capability probe and the main render) now uses
  `CREATE_NO_WINDOW`. This was most visible when merging many videos.

## [0.3.0] - 2026-11-13

### Added
- Installable package: `video-merger` command and optional `video-merger-gui`
  (extra `gui`), plus a `dev` extra for the test tools. The version is read
  from `video_merger.__version__`.
- Public library API exported from `video_merger`, a `py.typed` marker and
  `--version`.
- Redesigned PySide6 desktop app (theme, widgets, window, player). It reports
  a missing PySide6 instead of crashing.
- Desktop profiles use format v2 (v1 still loads) and keep the cut list and a
  hand-ordered timeline.
- README: install, library usage and GUI notes.

### Changed
- The Tkinter desktop app was removed; the PySide6 app is the only GUI.
- Output is published by moving the file when the drive cannot hard-link.
- `--info` reports the even output size the render actually uses.
- FFmpeg's `-/filter_complex` is used when supported, with a fallback to
  `-filter_complex_script` for older builds.

### Fixed
- Scheduler no longer emits zero-length sections when a length is an exact
  multiple of the interval (float residue); same for the weighted strategy.
- Command-line audio and `--no-split` options now override a loaded profile.
- Preview scales PiP size, position, margin and border and the split gap with
  the canvas.
- GUI: a custom input order no longer makes every interleave render fail.
- GUI: hidden or stale settings (weights, background audio, import plan,
  silent output) no longer block a job.
- GUI: PiP border-width spinner, volume slider ranges, audio-source selection
  and fit mode after loading a profile.
- GUI: PiP pixel settings and Auto/orientation size follow resolution and
  main video changes.
- Exported CLI profiles are accepted by the CLI and keep full time precision.

## Before 0.3.0 (2026-10-31 to 2026-11-07, unversioned)

### Added
- Per-video trim ranges, multiple trim ranges and per-file playback speeds.
- Soundtrack controls (background audio, volume, fades, delay, mix/replace)
  and preview rendering.
- CLI render controls, media reports (`--info`) and schedule plans
  (`--export-plan` / `--import-plan`).
- Profiles (`--profile`, `--save-profile`), configurable render modes, file
  logging and split-screen, encoding, picture-in-picture and colour controls.
- Picture-in-picture overlay keeps its aspect ratio, scales border and margin
  to the image and has an explicit `--pip-margin`.
- Ordered cut lists (`--clip VIDEO=START:END[@SPEED]`) and an interactive GUI
  timeline; drag segments to reorder the interleave timeline.
- PySide6 desktop app (with a short-lived Tkinter app), PiP role shortcuts,
  CLI profile import/export in the GUI and richer clip info.
- Engine cancellation (`cancel_event`, `MergeCancelled`; Ctrl+C exits 130)
  with cleanup of temporary files, preview support and profile schema version.

### Changed
- Merge pipeline split into focused modules (models, scheduler, filters,
  engine).
- The FFmpeg filter script is written to the system temp folder instead of
  the output folder; FFmpeg runs with `-nostdin` and its pipes are closed
  explicitly.

### Fixed
- A stall watchdog with one automatic retry guards against FFmpeg deadlocking
  under heavy CPU load when looping an audio track. An audio track is only
  looped when shorter than the video, with a finite count.
