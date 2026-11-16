# Changelog

All notable changes to Video Merger are listed here, newest first.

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
