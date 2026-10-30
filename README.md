# Video Merger

A small command-line tool that interleaves sections from two or more videos.
It uses FFmpeg for media probing, decoding, filtering, and encoding; Python
packages are not required.

## Requirements

- Python 3.10 or newer
- FFmpeg and ffprobe available on `PATH`

## Install

From this directory:

```powershell
python -m pip install .
```

You can also run the project without installing it:

```powershell
python -m video_merger --interval 2 --output merged.mp4 first.mp4 second.mov third.mkv
```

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

Use repeatable `--trim "VIDEO=START:END"` options to include only a portion of
an input video. Times are in seconds, measured from the beginning of that
video; the end must be later than the start and no later than the video end.
Any input without a trim uses its full duration:

```powershell
python -m video_merger `
  --trim "first.mp4=10:40" `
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

Inputs are normalized to the first video's dimensions (preserving aspect ratio
with padding), 30 fps, H.264 video, and AAC stereo audio. Inputs without audio
receive silence so the output has a continuous audio stream. The output is
re-encoded once, allowing different input formats, dimensions, and audio
layouts to be combined consistently.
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
duration.

Use `--ffmpeg` or `--ffprobe` to specify executable paths when they are not on
`PATH`.

## Tests

```powershell
python -m unittest discover -s tests -v
```
