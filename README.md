# Video Merger

A small command-line tool that interleaves sections from videos or combines
them into a split-screen layout. It uses FFmpeg for media probing, decoding,
filtering, and encoding; Python packages are not required.

## Requirements

- Python 3.10 or newer
- FFmpeg and ffprobe available on `PATH`

## Project structure

The project is one Python package in one Git repository, not a monorepo.
Implementation is separated by responsibility: `models.py` holds options and
types, `scheduler.py` builds interleaving schedules, `filters.py` creates the
FFmpeg filter graph, and `engine.py` validates inputs and runs FFmpeg.
`encoding.py` picks the codec and hardware encoder, `batch.py` is the job
queue, `process.py` is the single place FFmpeg is started, `tools.py` holds
trim/frame/GIF helpers and `events.py` writes the JSON progress stream.
`merge.py` keeps the existing import surface available. There are no Python
dependencies: everything is the standard library plus FFmpeg.

## Install

From this directory:

```powershell
python -m pip install .            # command line + library
python -m pip install ".[gui]"     # also the PySide6 desktop app
python -m pip install -e ".[dev]"  # editable install with the test tools
```

(`uv pip install ...` works the same way.) Installing adds two commands:

| Command | What it starts |
| --- | --- |
| `video-merger` | the command-line tool (`video-merger --help`, `video-merger --version`) |
| `video-merger-gui` | the desktop app; needs the `gui` extra |

The command line and the library use only the standard library. FFmpeg is not
installed for you: put `ffmpeg` and `ffprobe` on `PATH`, or pass
`--ffmpeg`/`--ffprobe` (`MergeOptions(ffmpeg=..., ffprobe=...)` in code).

You can also run the project without installing it:

```powershell
python -m video_merger --interval 2 --output merged.mp4 first.mp4 second.mov third.mkv
```

To build a wheel and source archive for sharing, run `python -m build` (or
`uv build`); the files land in `dist/`.

## Use as a library

Everything exported from `video_merger` is the public API:

```python
from video_merger import MergeError, MergeOptions, VideoMerger, probe_video

options = MergeOptions(
    default_interval=2.0,                 # seconds per section
    file_trims={"second.mp4": (10, 40)},  # use only 10-40 s of this input
    resolution=(1280, 720),
    overwrite=True,
)
try:
    VideoMerger(options).merge(
        ["first.mp4", "second.mp4"],
        "merged.mp4",
        progress_callback=lambda done, total, speed: print(f"{done / total:.0%}"),
    )
except MergeError as error:
    print(f"Merge failed: {error}")

print(probe_video("merged.mp4").duration)
```

`MergeOptions` carries every setting the command line has: `split_screen=True`
for a grid, `pip_mode=True` for picture-in-picture, `audio_track=...` for
background music, and so on. Other useful pieces:

- `merge_videos(inputs, output, interval, ...)` is a one-call shortcut for a
  plain interleave.
- `build_schedule(...)` returns the list of `Segment`s without rendering, and
  `VideoMerger.merge(..., schedule=segments)` renders exactly that list.
- `plan_from_clips([(video, start, end), ...])` builds an ordered cut list;
  `save_schedule_plan` / `load_schedule_plan` store one as JSON.
- Pass a `threading.Event` as `cancel_event` to stop a merge from another
  thread; it raises `MergeCancelled` and leaves no partial files.

Paths may be `str` or `pathlib.Path`. All failures raise `MergeError`.

## Codecs, size, effects and sound

All of these are options on `MergeOptions` and flags on the command line (the
desktop app has a control for each). Anything left at its default changes
nothing.

```powershell
# H.265 that fits in a chat message, using the graphics card when there is one
video-merger a.mp4 b.mp4 -o chat.mp4 --codec h265 --hw auto --target-size 25MB

# Crossfades, a title, file-name captions, a logo and even loudness
video-merger a.mp4 b.mp4 c.mp4 -o show.mp4 --transition crossfade --title "Summer 2026" `
    --captions --watermark logo.png --watermark-position top-right --normalize

# Music that gets quieter while the clips are loud
video-merger a.mp4 b.mp4 --audio-from music.mp3 --duck -o out.mp4
```

| Feature | Library | Command line |
| --- | --- | --- |
| Codec / hardware | `codec="h265"`, `hw_accel="auto"` | `--codec`, `--hw` |
| Quality / size | `crf=`, `target_size_mb=`, `two_pass=`, `threads=` | `--crf`, `--target-size`, `--two-pass`, `--threads` |
| Transitions | `transition=Transition("wipe-left", 0.6)` | `--transition`, `--transition-duration` |
| Title / captions | `title=TitleCard(...)`, `captions=True`, `file_captions={...}` | `--title`, `--captions`, `--caption VIDEO=TEXT` |
| Logo | `watermark=Watermark("logo.png", "top-right", 0.15, 0.8)` | `--watermark ...` |
| Loudness | `loudness_target=-16` | `--normalize [LUFS]` |
| Ducking | `ducking=Ducking()` (needs an audio source; implies mix) | `--duck` |
| Click-free cuts | `audio_crossfade=0.03` | `--audio-crossfade` |

Notes:

- Hardware encoders are detected by encoding one test frame, so a build that
  *lists* NVENC on a machine without an NVIDIA card is not fooled. If no
  hardware encoder works, or one fails during the render, the CPU is used and a
  message is logged. `video_merger.detect_hardware_encoders()` reports what
  works.
- A size target is aimed at 96% of the request so the file lands under it.
  Content that cannot be compressed that far (random noise, for example) will
  come out larger; the encoder cannot do better than its quality floor.
- Transitions shorten the video by the overlap and are limited to 300 sections
  (use a longer interval for long timelines). Interleave and cut-list modes only.
- `--normalize` measures each clip once (in parallel) and applies a fixed gain,
  so a section is never "pumped" by a moving target.
- Text needs a font; the system's Arial or DejaVu is used when `--font` is not
  given.

### Batch queue

```python
from video_merger import BatchQueue, MergeOptions

with BatchQueue(max_workers=2, max_attempts=2) as queue:
    queue.add(["a.mp4", "b.mp4"], "ab.mp4", MergeOptions(overwrite=True))
    queue.add(["c.mp4", "d.mp4"], "cd.mp4", MergeOptions(overwrite=True))
    queue.wait()
print(queue.summary())   # {'pending': 0, 'running': 0, 'done': 2, ...}
```

`add`, `move`, `remove`, `cancel`, `retry`, `retry_failed`, `pause`, `resume`
and `subscribe(listener)` are all thread-safe. Parallel jobs split the CPU
between them unless a job sets `threads`. On the command line:

```powershell
video-merger --batch jobs.txt --batch-workers 2 --batch-retries 1 --overwrite
```

`jobs.txt` holds one command line per job (`#` starts a comment); options on
the outer command apply to every job. A `.json` manifest works too:

```json
{"workers": 2, "retries": 1, "defaults": ["--overwrite", "--preset", "veryfast"],
 "jobs": [["a.mp4", "b.mp4", "-o", "ab.mp4"],
          {"args": ["c.mp4", "d.mp4", "-o", "cd.mp4", "--transition", "crossfade"]}]}
```

All jobs are checked before the first one starts; one bad line prevents the
batch and is reported by number. The exit code is 0 when everything worked, 1
when a job failed. `--batch-report out.json` records each job's result.

### Progress for scripts and other programs

`--progress-json` writes one JSON object per line to standard output (all
human-readable messages go to standard error):

```
{"schema":1,"event":"start","inputs":["a.mp4","b.mp4"],"output":"merged.mp4"}
{"schema":1,"event":"progress","percent":42.0,"seconds":5.04,"total_seconds":12.0,"speed":2.1,"eta_seconds":3.4}
{"schema":1,"event":"done","seconds":6.1,"output":"merged.mp4"}
```

Events are `start`, `progress`, `log`, `retry`, `done`, `error`, `cancelled`,
plus `batch_start` / `batch_done`; in a batch each carries `job` and `id`. The
same writer is available as `video_merger.events.JsonEvents`.

### Trimming, frames and GIFs without running FFmpeg yourself

```python
from video_merger import trim_section, extract_frame, save_frame, gif_to_mp4

trim_section("long.mp4", "part.mp4", 12.5, 20)                   # frame exact
trim_section("long.mp4", "part.mp4", 12.5, 20, accurate=False)   # instant, keyframe-snapped
png_bytes = extract_frame("long.mp4", 3.0, max_width=480)
save_frame("long.mp4", "thumb.png", 3.0)
gif_to_mp4("funny.gif", "funny.mp4")
```

They raise `MediaError` on failure and never leave partial files. Every FFmpeg
and ffprobe process in the library is started by `video_merger.process`
(`run_ffmpeg`, `run_ffprobe`), which hides the console window on Windows; use
those helpers if your application needs to run FFmpeg too.

## Desktop app (PySide6)

The desktop app lives in `video_merger.gui`. It needs PySide6 and
FFmpeg/ffprobe on `PATH`:

```powershell
pip install -e ".[gui]"
video-merger-gui          # or: py -m video_merger.gui
```

The layout adapts to the window: wide windows show the video list, the stage
and the settings side by side; narrower ones fold the video list (and, when
very narrow, the settings) behind **Videos** / **Settings** buttons in the
header, and the mode switch shortens to *Cuts / Split / PiP*.

Add videos by dropping them anywhere in the window, then pick **Interleave**,
**Split screen**, or **Picture in picture** at the top. The centre shows a real
video player (Space play/pause, Left/Right frame step, `I`/`O` mark in/out, then
*Keep range* to trim) and, below it, either the merge timeline or a layout
canvas where the PiP overlay can be dragged. Settings are grouped into Merge,
Clip (per video), Audio, Look, and Output tabs; rarely used options are tucked
into collapsible *Advanced* sections. The footer reports problems live,
**Details** shows the exact merge plan without rendering, and **Render** can be
cancelled while running. Profiles are saved under `config/desktop_profiles/`.

The **Effects** tab adds transitions, a title, captions (per-video text goes in
the Clip tab) and a logo. **Output** offers a video format, a graphics-card
option with a *Check what my computer supports* button, and a file-size choice
(*Balanced*, *Best quality*, *Smaller file*, or *No bigger than...* with email,
chat and share presets); bit rate, CRF, two-pass and threads sit under
*Fine-tune*. The **Audio** tab gains loudness evening, click-free cuts and
music lowering. **Add to queue** (`Ctrl+Shift+Enter`) lines a render up for
the **Queue** window (`Ctrl+Shift+Q`), where jobs can be reordered, stopped,
retried and run several at a time.
`Ctrl+Enter` renders and `Ctrl+L` toggles the log.

In interleave mode the merge timeline is editable: drag any segment sideways to
move it, and the render uses exactly that order (it is passed to the merger as an
explicit schedule, so `Export plan` saves it too). The order resets when you
change settings that affect the schedule, or press *Reset order*.

In picture-in-picture mode the Merge tab picks which two videos are the
background and the overlay from the whole list. You can also right-click any
video to use it as the background or overlay, swap the two (button above the
canvas), and drag the overlay to position it. File > Export as CLI profile
writes `config/NAME.json` for `video-merger --profile NAME`, and Import CLI
profile loads one back into the app.

### Preview before saving

**Preview** (`Ctrl+P`) renders a quick, low-resolution draft into a temporary
folder and plays it in a window. Nothing is written to your output location
until you choose *Render full quality*; *Save draft copy* keeps the draft and
*Discard* deletes it. The preview uses the same schedule and settings as the
final render, including a hand-edited timeline.

## Engine behaviour

- **Cancellation.** `VideoMerger.merge(..., cancel_event=threading.Event())`
  (also accepted by `merge_videos`) stops a render promptly when the event is
  set: FFmpeg is terminated, temporary files are removed, an existing output is
  left untouched, and `MergeCancelled` (a `MergeError`) is raised. The CLI turns
  Ctrl+C into exit code 130 with the same cleanup.
- **Stall protection.** FFmpeg is watched while it renders. If its output time
  stops advancing (60 s once frames are flowing, 5 min while a large graph is
  still starting up) it is stopped and the render is retried once, then fails
  with a clear error instead of hanging forever. This exists because FFmpeg was
  observed to deadlock in about 5% of renders under heavy CPU load when it had to
  loop an audio track. Audio tracks that are already long enough are no longer
  looped at all, and shorter ones are repeated a finite number of times.
- **Temporary files.** FFmpeg writes to a hidden `.NAME.XXXX.partial.EXT` file
  next to the output and only moves it into place on success, so a failed or
  cancelled render never leaves a half-written file or clobbers an existing
  one. The filter script lives in the system temp folder
  (`video-merger-*.txt`) and is always deleted. Only a hard kill of the Python
  process (power loss, `taskkill /f`) can leave these behind; they are safe to
  delete.
- **Profile compatibility.** CLI profiles (`config/NAME.json`) store a
  `schema_version`. Profiles written before versioning load unchanged, and a
  profile from a newer release is refused with a message to update instead of
  failing on unknown settings. Desktop profiles and schedule plans carry their
  own version fields.
- **Known limitation.** In split-screen mode a looped short clip can hold one
  frame at each loop point when its AAC audio track is slightly longer than its
  video; picture and sound stay together, but the loop is not frame-exact.

## Command-line recipes

Build an ordered cut list with repeatable `--clip "VIDEO=START:END[@SPEED]"`
options. The merged video plays the clips exactly in the order given, so a
10-23 second section of one video can sit between sections of another. The same
video may appear several times, at least two different videos are required, and
`--clip` cannot be combined with `--import-plan`, `--split`, or `--pip`:

```powershell
video-merger --clip "a.mp4=0:10" --clip "b.mp4=10:23" --clip "a.mp4=10:30@2" -o cut.mp4
```

In the PySide6 app this is the **Cut list** mode: drag across a video's
timeline to select a section, drop it into the strip under the player, then
drag clips to reorder them or drag their edges to trim. Cut lists can be saved
as schedule plans, and a desktop profile (File > Save profile) keeps the cut
list and a hand-ordered merge timeline, so reopening it restores both.

Inspect one video without merging it:

```powershell
video-merger --info first.mp4
```

`--info VIDEO` reports duration, resolution, frame rate, video and audio
codecs, file size, and bitrate. A missing audio stream is reported as `None`;
unavailable frame-rate metadata is reported as `Unknown`. If the container
does not provide an overall bitrate, the command estimates it from file size
and duration.

Append bare `--info` to a merge command to print the complete merge plan and
input metadata without creating the output. This includes effective
per-video intervals and trims, expected output duration and resolution, audio
and fade settings, playback speeds, preview mode, and output path:

```powershell
python -m video_merger `
  --audio-from-video tests\videos\DCrSsLtKIFW.mp4 `
  --interval 2 `
  --file-interval "tests\videos\DCrSsLtKIFW.mp4=7" `
  --output tests\videos\merged.mp4 `
  tests\videos\DCrdzShMDGd.mp4 tests\videos\DCrSsLtKIFW.mp4 `
  --overwrite --info
```

Export the generated section order to a JSON schedule plan, then import it to
replay the exact same source sections and ordering:

```powershell
python -m video_merger --strategy random `
  --export-plan schedule.json `
  --output first-render.mp4 first.mp4 second.mp4
python -m video_merger --import-plan schedule.json `
  --output replay.mp4
```

Plans store the ordered source indexes, trim starts, section durations, speeds,
and resolved input paths. An imported plan uses its saved input paths by
default; provide positional paths to replace them, keeping the same number and
order of inputs. Use `--overwrite` to replace an existing plan. The plan fixes
the interleaving schedule, but rendering options such as output path,
resolution, fit mode, preview, and audio can still be selected. To inspect the
schedule and export it without rendering a video, combine `--info` and
`--export-plan FILE`.

Intervals are in seconds. Each section is taken from each input in turn, in
the order the files are listed. If a video ends first, it is skipped for later
rounds. A final partial section is included. `--interval` defaults to 2
seconds and applies to inputs without a file-specific override. Override it
for individual files with repeatable `--file-interval VIDEO=SECONDS` options:

```powershell
python -m video_merger --interval 2 `
  --file-interval "first.mp4=1" `
  --file-interval "second.mov=3.5" `
  --output merged.mp4 first.mp4 second.mov third.mkv
```

In this example, `third.mkv` uses the default 2-second interval. File names
with spaces or `=` characters can be provided in quotes; the interval is
separated from the file name by the final `=`.

Use split-screen mode to show all inputs at once instead of interleaving
sections:

```powershell
python -m video_merger --split --output split.mp4 first.mp4 second.mp4 third.mp4
python -m video_merger --grid 2x2 --output split.mp4 `
  first.mp4 second.mp4 third.mp4 fourth.mp4
```

Without `--grid`, the tool chooses a compact grid based on the output shape
and number of videos. Videos fill positions left-to-right, then top-to-bottom;
unused cells remain black. `--grid COLUMNSxROWS` selects a custom grid and
also enables split-screen mode. The grid must have enough cells for every
input. Each video keeps playing in its own tile. Shorter videos repeat from
the beginning until the longest effective video duration ends the output;
`--speed` and `--file-speed` affect those effective durations. `--fit`,
`--resolution`, and `--preview` apply to the tiles and final output.
Split-screen mode defaults to `--fit crop` so tiles fill their cells without
black letterboxing; specify `--fit pad` to preserve the entire source image
with letterboxing, or `--fit stretch` to fill each tile without preserving
aspect ratio. Regular interleaving mode continues to default to `pad`.

There is no gap between tiles by default. Set an even-numbered pixel gutter
with `--gap`:

```powershell
python -m video_merger --grid 3x1 --gap 8 --output split.mp4 `
  first.mp4 second.mp4 third.mp4
```

Choose a video's one-based row and column with repeatable `--position` options.
Any videos without an explicit position are placed in input order into the
remaining cells:

```powershell
python -m video_merger --grid 2x2 `
  --position "third.mp4=1,1" `
  --position "first.mp4=2,2" `
  --output split.mp4 first.mp4 second.mp4 third.mp4 fourth.mp4
```

Use `--order` to choose the order of inputs for a regular merge, or which input
fills each unassigned split-screen cell. The list uses one-based input numbers
and must include every input exactly once. For example, `--order 2,3,1` puts
the second input first, then the third, then the first. Explicit `--position`
values keep their assigned cells; the order controls placement of the remaining
videos:

```powershell
python -m video_merger --grid 3x1 --order 2,3,1 `
  --output split.mp4 first.mp4 second.mp4 third.mp4
```

Positions must refer to input videos, fit within the selected grid, and not
overlap. If no grid is supplied, explicit positions expand the automatically
chosen grid when necessary. Repeated input paths cannot be explicitly
positioned because a path-based position would be ambiguous. The gap must be
a nonnegative even number of pixels; values that leave less than a two-pixel
tile are rejected.

For regular merges, `--order` controls the input traversal order used by the
selected section strategy. It cannot be combined with `--import-plan`, which
already fixes the source ordering.

Split-screen output mixes audio from every input that has an audio stream by
default. `--audio-from-video` selects one input video's audio instead of that
mix by default; `--audio-mode mix` mixes the selected audio source on top of
all input audio. Use `--no-audio` to disable audio entirely. Existing volume
and fade options continue to apply. Section intervals, trims, interleaving
strategies, weights, and schedule-plan import or export options do not apply
in split-screen mode and are ignored.

## Picture-in-picture and color correction

Use `--pip` with exactly two videos to place the second video over the first.
The first video is the background and determines the output duration; the
second loops as needed. By default, the overlay fits inside a box one quarter
of the output width and height while preserving the overlay video's aspect
ratio. It is placed in the bottom-right with a margin proportional to the
overlay size:

```powershell
python -m video_merger --pip `
  --pip-position 24,24 `
  --pip-size 320x180 `
  --pip-margin 12 `
  --pip-opacity 0.8 `
  --pip-border white `
  --pip-border-width 4 `
  --output pip.mp4 background.mp4 overlay.mp4
```

Position, size, margin, and an explicitly set border width are in output
pixels. `--pip-size WIDTHxHEIGHT` is a maximum bounding box: the actual overlay
and its border follow the source video's aspect ratio, without letterboxing.
Coordinates and dimensions must be nonnegative/positive even pixel values, and
the overlay must fit within the output. If position or margin is omitted, the
bottom-right placement and margin are derived from the rendered overlay size.
Opacity ranges from 0 (transparent) to 1 (opaque); the optional border accepts
a color name or a six/eight-digit hex color. By default, border thickness also
scales with the overlay size; set `--pip-border-width` to override it.

All PiP settings, including position, bounding-box size, margin, opacity,
border color and width, are saved in reusable profiles along with global and
per-video color adjustments. For example, save a complete PiP preset with
`--save-profile pip-style` and reuse it with `--profile pip-style`; command-line
settings override profile values. Use `--no-pip` to turn off PiP loaded from a
profile. Picture-in-picture cannot be combined with split-screen or schedule
plan options. The normal audio controls still apply; by default, the first
video's audio is used, and the overlay's audio is not mixed automatically.

Adjust brightness, contrast, saturation, gamma, and hue globally with
`--brightness`, `--contrast`, `--saturation`, `--gamma`, and `--hue`.
Brightness ranges from -1 to 1; contrast and saturation from 0 to 3; gamma
from 0.1 to 10; hue from -180 to 180 degrees. Repeat `--file-color` to override
individual values for specific videos. Unspecified per-video values inherit
the global setting:

```powershell
python -m video_merger --brightness 0.05 --contrast 1.1 `
  --file-color "first.mp4=saturation:0.8,hue:15" `
  --file-color "second.mp4=gamma:1.2" `
  --output corrected.mp4 first.mp4 second.mp4
```

Color adjustments apply to each source before composition, including in
picture-in-picture and split-screen modes. All settings are range-checked;
unknown adjustment names, duplicate keys, and per-video paths not included in
the inputs are rejected.

## Encoding and metadata

The output uses the H.264 `veryfast` preset and CRF quality 20 by default.
Choose an encoder speed/efficiency tradeoff with `--preset`; faster presets
encode more quickly, while slower presets can improve compression. Available
presets range from `ultrafast` to `placebo`:

```powershell
python -m video_merger --preset fast --output merged.mp4 first.mp4 second.mp4
```

Set a target video bitrate with `--bitrate`, using FFmpeg-style values such as
`5M` or `5000k`. When set, bitrate encoding replaces CRF quality encoding:
the selected bitrate is a target, so actual output bitrate and file size can
vary with content and container overhead.

```powershell
python -m video_merger --bitrate 5M --output merged.mp4 first.mp4 second.mp4
```

Add a title to the output container metadata with `--metadata-title`:

```powershell
python -m video_merger --metadata-title "Holiday highlights" `
  --output merged.mp4 first.mp4 second.mp4
```

Preview output continues to use the `ultrafast` preset and CRF 32 by default;
an explicitly selected preset is honored, and `--bitrate` replaces its CRF
setting as well.

Choose how sections are selected with `--strategy`:

- `round-robin` (default) alternates sections between inputs.
- `random` randomly chooses the next input while using every input section once.
- `sequential` finishes all selected sections from each input in command-line
  order before moving to the next.
- `weighted` randomly orders input sections while allocating screen time in
  proportion to their weights. Set
  per-input weights with repeatable `--weight VIDEO=VALUE`; unspecified inputs
  use weight `1`. For example:

```powershell
python -m video_merger --strategy weighted `
  --weight "first.mp4=3" `
  --weight "second.mp4=1" `
  --output merged.mp4 first.mp4 second.mp4
```

Weights must be finite and greater than zero. The weighted strategy keeps the
same total output duration as using each selected range once, looping a video's
selected ranges as needed and shortening the final section to meet its screen
time allocation. Weights can only be used with `--strategy weighted`.

Use `--speed RATE` to change the playback speed of all input videos; it defaults
to `1` (normal speed). Override individual files with repeatable
`--file-speed VIDEO=RATE` options:

```powershell
python -m video_merger --speed 1.5 `
  --file-speed "first.mp4=2" `
  --file-speed "second.mov=0.75" `
  --output merged.mp4 first.mp4 second.mov third.mkv
```

Rates must be finite and greater than zero. A rate above `1` speeds up playback;
a rate below `1` slows it down. Intervals and trim ranges remain measured in
the original input's seconds, while the merged output duration reflects each
file's speed. The audio in each video section is adjusted to stay synchronized
with its video. A separately selected looped background audio track keeps its
own timing and is not changed by input video speeds.

Use repeatable `--trim "VIDEO=START:END"` options to include one or more
portions of an input video. Times are in seconds, measured from the beginning
of that video; the end must be later than the start and no later than the video
end. Repeat `--trim` for the same file to select multiple ranges. Those ranges
form one interleave participant and are used in the order specified; each range
is split into sections independently. Any input without a trim uses its full
duration:

```powershell
python -m video_merger `
  --trim "first.mp4=10:40" `
  --trim "first.mp4=50:60" `
  --trim "second.mp4=5:25" `
  --output merged.mp4 first.mp4 second.mp4
```

File names containing `=` are supported; the final `=` separates the path
from the trim range.

The output defaults to `merged.mp4`. Existing outputs are not replaced unless
`--overwrite` is supplied:

```powershell
video-merger --interval 1.5 --output merged.mp4 --overwrite first.mp4 second.mp4
```

Use `--preview` to generate a quick, lower-quality version for checking the
interleaving sequence before rendering the full output:

```powershell
python -m video_merger --preview --output merged.mp4 first.mp4 second.mp4
```

Preview mode writes `merged_preview.mp4` (using the requested output name and
extension), scales the longest dimension to at most 480 pixels, and uses faster
encoding. It creates only the preview; rerun the command without `--preview`
to create the full-resolution output. The same trim, interval, and audio
options apply to the preview. Use `--resolution WIDTHxHEIGHT` to set the
dimensions of the full output; previews scale that requested frame to at most
480 pixels on its longest side while preserving its aspect ratio:

```powershell
python -m video_merger --preview --resolution 1920x1080 `
  --output landscape.mp4 first.mp4 second.mp4
python -m video_merger --preview --resolution 1280x720 `
  --output hd.mp4 first.mp4 second.mp4
python -m video_merger --preview --resolution 1080x1920 `
  --output portrait.mp4 first.mp4 second.mp4
```

Width and height must be even integers of at least 2 pixels. Without
`--resolution`, the output uses the first video's dimensions. By default,
inputs are scaled to fit the output frame with their aspect ratio preserved
and padded where necessary. Choose another fit mode with `--fit`:

- `pad` preserves the full image and fills unused space (default).
- `crop` preserves the aspect ratio and trims the edges to fill the frame.
- `stretch` fills the frame exactly and may distort the image.

For example, `--resolution 1080x1920 --fit crop` creates a cropped portrait
output. All outputs use 30 fps, H.264 video, and AAC stereo audio.
Inputs without audio receive silence so the output has a continuous audio
stream. The output is re-encoded once, allowing different input formats,
dimensions, and audio layouts to be combined consistently.

Use `--log-file merger.log` to append processing details, periodic encoding
progress, FFmpeg warnings, and handled merge errors to a log file. Command-line
syntax errors that happen before the log path is safely initialized, failures
to open the log itself, and unexpected programming exceptions may only appear
on stderr or as a traceback. The log file's directory must already exist, and
the log path must not match an input or output file.

Save frequently used options as a named JSON profile in `config/`, then load
them with `--profile`:

```powershell
python -m video_merger --save-profile portrait `
  --interval 1.5 --resolution 1080x1920 --fit crop
python -m video_merger --profile portrait first.mp4 second.mp4
```

Saving a profile creates `config/` if needed and exits without starting a
merge. Profiles store the effective settings, including input paths and an
optional `log_file`. You can edit the JSON file directly; for example:

```json
{
  "interval": 1.5,
  "fit": "crop",
  "resolution": "1080x1920",
  "log_file": "merger.log"
}
```

Options explicitly supplied on the command line override the profile. Use
`--no-preview`, `--no-overwrite`, or `--with-audio` to turn off those profile
settings. A command-line `--log-file FILE` replaces the profile's log file
destination; logging continues to append to the selected file. Profile names
may contain letters, numbers, underscores, and hyphens.

The tool rejects schedules that would create more than 10,000 sections.
During encoding, the CLI reports progress, elapsed output time, and FFmpeg's
encoding speed in the terminal.

Use `--fade-in` and `--fade-out` to fade the final video from/to black and
fade its audio in/out over the same specified durations:

```powershell
python -m video_merger --fade-in 1.5 --fade-out 2 `
  --output merged.mp4 first.mp4 second.mp4
```

Fade durations are in seconds, default to 0 (disabled), and are capped at the
merged video duration.

Use `--volume` to set the audio level with a multiplier from 0 to 2 (default
1): `0` is mute, `1` is unchanged volume, and `2` is double volume. For example,
`--volume 0.5` halves the audio after the selected track is mixed or replaces
the clip audio. Use `--no-audio` to create a video with no audio stream; it
cannot be combined with an audio source.

## Audio track

Use `--audio-from-video` to choose one of the input videos and loop its audio
from the beginning over the entire merged video. The source video must contain
an audio stream. By default, its looped audio replaces the audio from the
video sections:

```powershell
python -m video_merger --interval 2 `
  --audio-from-video second.mp4 `
  --output merged.mp4 first.mp4 second.mp4
```

Use `--audio-mode mix` to mix the looped track with the clip audio. Use
`--audio-from` when you want to loop a separate audio file (or a video file
not included among the inputs). Longer tracks are trimmed to the merged video
duration. Both selected audio sources loop to fill the output.

Control the background track independently with `--audio-start`,
`--audio-volume`, `--audio-fade-in`, `--audio-fade-out`, and `--audio-delay`:

```powershell
python -m video_merger `
  --audio-from music.mp3 `
  --audio-start 10 `
  --audio-volume 0.7 `
  --audio-fade-in 2 `
  --audio-fade-out 3 `
  --audio-delay 0.5 `
  --audio-mode mix `
  --output merged.mp4 first.mp4 second.mp4
```

Audio times are in seconds. `--audio-start` chooses where playback begins in
the source; the track then loops until the merged video ends. `--audio-delay`
inserts silence at the beginning of the merged timeline. The soundtrack fades
apply to the selected background track, while `--fade-in` and `--fade-out`
continue to fade the final output audio (and video). `--audio-volume` sets the
selected track's level; `--volume` remains the master volume applied to the
final audio mix. All volume multipliers range from 0 to 2. These
background-track options require `--audio-from` or `--audio-from-video`.

Use `--ffmpeg` or `--ffprobe` to specify executable paths when they are not on
`PATH`.

## Tests

```powershell
python -m unittest discover -s tests -v
# or, with the dev extra installed (pip install -e ".[dev,gui]"):
python -m pytest -q
```

The suite renders real videos with FFmpeg and checks the output itself:
pixels for transitions, text and logos, measured loudness and music level for
normalisation and ducking, file size for size targets, and the JSON stream and
exit codes for `--batch`. Tests that need FFmpeg or PySide6 skip when it is
missing.
