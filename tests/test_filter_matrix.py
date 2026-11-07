"""Filter-graph stress: many features combined in one render.

Every case must render, produce the expected frame size, and keep audio and
video lengths in agreement.
"""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from tests.media_tools import HAVE_FFMPEG, make_clip, probe, run, stream_durations
from video_merger.cli import main

COLOR = ["--brightness", "0.1", "--contrast", "1.2", "--saturation", "1.3",
         "--gamma", "1.1", "--hue", "15"]


def mean_luma(path: Path) -> float:
    proc = run(["ffmpeg", "-v", "error", "-i", str(path), "-an", "-vf",
                "signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-",
                "-f", "null", "-"])
    values = [float(line.split("=")[1]) for line in proc.stdout.splitlines() if "YAVG=" in line]
    return sum(values) / len(values)


@unittest.skipUnless(HAVE_FFMPEG, "needs FFmpeg")
class FilterMatrixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls._tmp.name)
        sizes = ["320x180", "180x320", "256x256", "320x180"]  # mixed aspect ratios
        cls.clips = [
            make_clip(cls.dir / f"c{i}.mp4", 4 + i, size=size, freq=440 * (i + 1),
                      background="0x303030")
            for i, size in enumerate(sizes)
        ]
        cls.music = cls.dir / "music.wav"
        run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
             "sine=frequency=220:duration=30", str(cls.music)])

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def render(self, name: str, *args: str) -> Path:
        out = self.dir / f"{name}.mp4"
        sink = io.StringIO()
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            try:
                code = main([*args, "--overwrite", "-o", str(out)])
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(code, 0, f"{name}: {sink.getvalue()[-600:]}")
        return out

    def check(self, out: Path, size: tuple[int, int] | None, has_audio: bool = True) -> None:
        streams = {s["codec_type"]: s for s in probe(out)["streams"]}
        self.assertIn("video", streams)
        if size is not None:
            self.assertEqual((streams["video"]["width"], streams["video"]["height"]), size)
        self.assertEqual("audio" in streams, has_audio)
        if has_audio:
            video, audio = stream_durations(out)
            self.assertAlmostEqual(video, audio, delta=0.15)

    def paths(self, count: int) -> list[str]:
        return [str(p) for p in self.clips[:count]]

    # ---- picture in picture ------------------------------------------------
    def test_pip_everything_at_once(self) -> None:
        out = self.render(
            "pip_all", "--pip", "--pip-position", "300,200", "--pip-size", "240x134",
            "--pip-opacity", "0.6", "--pip-border", "#ff8800", "--pip-border-width", "4",
            *COLOR, "--file-color", f"{self.clips[1]}=saturation:0.2,hue:-30",
            "--audio-from", str(self.music), "--audio-mode", "mix", "--audio-volume", "0.5",
            "--audio-fade-in", "0.5", "--audio-fade-out", "0.5", "--audio-delay", "0.25",
            "--volume", "0.9", "--fade-in", "0.3", "--fade-out", "0.3",
            "--resolution", "640x360", "--fit", "crop", "--file-speed", f"{self.clips[1]}=1.5",
            *self.paths(2))
        self.check(out, (640, 360))

    def test_pip_portrait_overlay_on_square_output_with_replacement_audio(self) -> None:
        out = self.render(
            "pip_square", "--pip", "--pip-margin", "10", *COLOR,
            "--audio-from-video", str(self.clips[1]), "--audio-mode", "replace",
            "--resolution", "480x480", "--fit", "pad", self.paths(2)[0], self.paths(2)[1])
        self.check(out, (480, 480))

    def test_pip_preview_mode_scales_down(self) -> None:
        out = self.render("pip_prev", "--pip", "--preview", "--resolution", "1280x720",
                          *COLOR, *self.paths(2))
        preview = out.with_name(f"{out.stem}_preview{out.suffix}")
        self.check(preview, (480, 270))

    # ---- split screen ------------------------------------------------------
    def test_split_four_sources_with_gap_colours_and_audio(self) -> None:
        out = self.render(
            "split4", "--split", "--grid", "2x2", "--gap", "6", *COLOR,
            "--file-color", f"{self.clips[0]}=brightness:-0.2",
            "--file-color", f"{self.clips[3]}=contrast:0.7,gamma:1.5",
            "--file-speed", f"{self.clips[2]}=2", "--file-speed", f"{self.clips[1]}=0.75",
            "--position", f"{self.clips[3]}=1,1", "--resolution", "1280x720", "--fit", "pad",
            "--audio-from", str(self.music), "--audio-mode", "mix", "--audio-volume", "0.4",
            "--fade-in", "0.5", "--fade-out", "0.5", *self.paths(4))
        self.check(out, (1280, 720))

    def test_split_stretch_portrait_output_silent(self) -> None:
        out = self.render("split_silent", "--split", "--no-audio", "--resolution", "360x640",
                          "--fit", "stretch", *COLOR, *self.paths(3))
        self.check(out, (360, 640), has_audio=False)

    # ---- interleave ----------------------------------------------------------
    def test_interleave_trims_speeds_weights_colour_and_music(self) -> None:
        out = self.render(
            "inter_all", "--strategy", "weighted", "--weight", f"{self.clips[0]}=3",
            "--weight", f"{self.clips[2]}=1", "-i", "1", "--trim", f"{self.clips[0]}=0.5:3",
            "--trim", f"{self.clips[0]}=3.5:4", "--trim", f"{self.clips[2]}=1:5",
            "--file-speed", f"{self.clips[1]}=1.25", "--speed", "1.1", *COLOR,
            "--file-color", f"{self.clips[1]}=hue:45",
            "--audio-from", str(self.music), "--audio-mode", "replace", "--audio-start", "1",
            "--audio-delay", "0.2", "--audio-fade-in", "0.5", "--audio-fade-out", "0.5",
            "--resolution", "360x640", "--fit", "crop", "--fade-in", "0.4", "--fade-out", "0.4",
            "--order", "3,1,2", *self.paths(3))
        self.check(out, (360, 640))

    def test_interleave_all_fit_modes_and_odd_resolution_rounding(self) -> None:
        for fit in ("pad", "crop", "stretch"):
            with self.subTest(fit=fit):
                out = self.render(f"fit_{fit}", "--fit", fit, "--resolution", "642x362",
                                  "-i", "1.5", *self.paths(3))
                self.check(out, (642, 362))

    def test_cut_list_with_colour_audio_effects_and_resolution(self) -> None:
        out = self.render(
            "cuts_all", "--clip", f"{self.clips[0]}=0.2:2@1.25",
            "--clip", f"{self.clips[2]}=1:3@0.8", "--clip", f"{self.clips[1]}=0:1.5",
            *COLOR, "--file-color", f"{self.clips[2]}=saturation:0",
            "--audio-from", str(self.music), "--audio-mode", "mix",
            "--audio-fade-out", "1", "--fade-out", "0.5", "--resolution", "640x360")
        self.check(out, (640, 360))

    def test_many_segments_in_one_graph(self) -> None:
        out = self.render("many", "-i", "0.25", "--preset", "ultrafast", *self.paths(4))
        self.check(out, None)

    # ---- the filters really change the picture -------------------------------
    def test_colour_adjustments_visibly_change_the_output(self) -> None:
        base = self.render("plain", "-i", "1", *self.paths(2))
        bright = self.render("bright", "--brightness", "0.3", "-i", "1", *self.paths(2))
        dark = self.render("dark", "--brightness", "-0.3", "-i", "1", *self.paths(2))
        self.assertGreater(mean_luma(bright), mean_luma(base) + 10)
        self.assertLess(mean_luma(dark), mean_luma(base) - 10)


if __name__ == "__main__":
    unittest.main()
