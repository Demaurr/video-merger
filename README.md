# Video Merger

A small command-line tool that interleaves sections from two or more videos.
It uses FFmpeg for media probing, decoding, filtering, and encoding; Python
packages are not required.

## Requirements

- Python 3.10 or newer
- FFmpeg and ffprobe available on `PATH`

## Project structure

The project is one Python package in one Git repository, not a monorepo.
Implementation is separated by responsibility: `models.py` holds options and
types, `scheduler.py` builds interleaving schedules, `filters.py` creates the
FFmpeg filter graph, and `engine.py` validates inputs and runs FFmpeg.
`merge.py` keeps the existing import surface available.

## Install

From this directory:

```powershell
python -m pip install .
```

You can also run the project without installing it:

```powershell
python -m video_merger --interval 2 --output merged.mp4 first.mp4 second.mov third.mkv
```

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

Choose how sections are ordered with `--strategy`:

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
```
