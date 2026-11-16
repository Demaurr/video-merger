"""Audio/video synchronisation of rendered output.

Every source clip flashes white and beeps at the same instants, so after a
merge the distance from each flash to its nearest beep is the A/V offset.
Two frames (~67 ms) is the tolerance; the measured values are far below it.
"""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from tests.media_tools import (
    HAVE_FFMPEG,
    beep_onsets,
    flash_onsets,
    make_clip,
    max_sync_error,
    run,
    stream_durations,
)
from video_merger.cli import main

TOLERANCE = 0.07
# Tones are >= 2 octaves apart so a band-pass can tell the sources apart.
FREQ_A, FREQ_B, FREQ_C, FREQ_BG = 1760, 1320, 880, 220


@unittest.skipUnless(HAVE_FFMPEG, "needs FFmpeg")
class AudioVideoSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls._tmp.name)
        cls.a = make_clip(cls.dir / "a.mp4", 6, freq=FREQ_A)
        cls.b = make_clip(cls.dir / "b.mp4", 6, freq=FREQ_B)
        cls.c = make_clip(cls.dir / "c.mp4", 3, freq=FREQ_C)
        cls.bg = cls.dir / "bg.wav"
        run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
             f"aevalsrc='0.7*sin(2*PI*{FREQ_BG}*t)*lt(mod(t,1),0.1)':s=44100:c=mono",
             "-t", "30", str(cls.bg)])

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def render(self, name: str, *args: str) -> Path:
        out = self.dir / f"{name}.mp4"
        sink = io.StringIO()
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            code = main([*args, "--overwrite", "-o", str(out)])
        self.assertEqual(code, 0, sink.getvalue()[-500:])
        return out

    def assert_in_sync(self, out: Path, expected: float, freq: int | None = None) -> None:
        flashes = flash_onsets(out)
        beeps = beep_onsets(out, freq, -20.0 if freq else -30.0)
        self.assertGreaterEqual(len(flashes), 3)
        self.assertLessEqual(abs(len(flashes) - len(beeps)), 1)
        self.assertLessEqual(max_sync_error(flashes, beeps), TOLERANCE)
        video, audio = stream_durations(out)
        self.assertAlmostEqual(video, expected, delta=0.1)
        self.assertAlmostEqual(audio, expected, delta=0.1)

    def test_global_speed_change(self) -> None:
        out = self.render("speed2", "--speed", "2", "-i", "1", str(self.a), str(self.b))
        self.assert_in_sync(out, 6.0)

    def test_per_file_speed_changes(self) -> None:
        out = self.render("filespeed", "--file-speed", f"{self.a}=0.5",
                          "--file-speed", f"{self.b}=2", "-i", "1", str(self.a), str(self.b))
        self.assert_in_sync(out, 6 / 0.5 + 6 / 2)  # 12 s + 3 s

    def test_trim_ranges(self) -> None:
        out = self.render("trims", "--trim", f"{self.a}=0.5:2.5", "--trim", f"{self.a}=3:4",
                          "--trim", f"{self.b}=1:4", "-i", "1", str(self.a), str(self.b))
        self.assert_in_sync(out, 6.0)

    def test_cut_list_with_speeds(self) -> None:
        out = self.render("cuts", "--clip", f"{self.a}=0.5:3@1.5", "--clip", f"{self.b}=2:4@0.5",
                          "--clip", f"{self.a}=4:5")
        self.assert_in_sync(out, 2.5 / 1.5 + 2 / 0.5 + 1)

    def test_mixing_background_track_keeps_clip_audio_in_sync(self) -> None:
        out = self.render("mix", "--audio-from", str(self.bg), "--audio-mode", "mix",
                          "-i", "1", str(self.a), str(self.b))
        flashes = flash_onsets(out)
        beeps = sorted(beep_onsets(out, FREQ_A, -20.0) + beep_onsets(out, FREQ_B, -20.0))
        self.assertLessEqual(max_sync_error(flashes, beeps), TOLERANCE)
        # the background track really is in the mix, starting at t=0
        bg = beep_onsets(out, FREQ_BG, -20.0)
        self.assertAlmostEqual(bg[0], 0.0, delta=TOLERANCE)

    def test_background_track_delay_and_start_offsets(self) -> None:
        delayed = self.render("delay", "--audio-from", str(self.bg), "--audio-mode", "mix",
                              "--audio-delay", "0.5", "-i", "1", str(self.a), str(self.b))
        onsets = beep_onsets(delayed, FREQ_BG, -20.0)
        self.assertAlmostEqual(onsets[0], 0.5, delta=TOLERANCE)
        self.assertAlmostEqual(onsets[1], 1.5, delta=TOLERANCE)
        skipped = self.render("start", "--audio-from", str(self.bg), "--audio-mode", "mix",
                              "--audio-start", "0.3", "-i", "1", str(self.a), str(self.b))
        onsets = beep_onsets(skipped, FREQ_BG, -20.0)
        self.assertAlmostEqual(onsets[0], 0.7, delta=TOLERANCE)

    def test_replacing_audio_drops_clip_audio_and_matches_length(self) -> None:
        out = self.render("replace", "--audio-from", str(self.bg), "--audio-mode", "replace",
                          "-i", "1", str(self.a), str(self.b))
        self.assertEqual(beep_onsets(out, FREQ_A, -20.0), [])
        video, audio = stream_durations(out)
        self.assertAlmostEqual(video, audio, delta=0.1)

    def test_pip_loops_a_short_overlay_without_drift(self) -> None:
        out = self.render("pip", "--pip", "--pip-position", "80,44", "--pip-size", "80x46",
                          str(self.a), str(self.c))
        flashes = flash_onsets(out, "60:30:90:50")  # inside the overlay only
        self.assertEqual(len(flashes), 6)
        for index, time in enumerate(flashes):
            self.assertAlmostEqual(time, float(index), delta=0.05)

    def test_split_loop_seams_stay_aligned_between_picture_and_sound(self) -> None:
        out = self.render("split", "--split", "--grid", "2x1", str(self.a), str(self.c))
        flashes = flash_onsets(out, "80:90:80:0")  # the looping tile only
        beeps = beep_onsets(out, FREQ_C, -20.0)
        self.assertEqual(len(flashes), 6)
        self.assertLessEqual(max_sync_error(flashes, beeps), TOLERANCE)
        # Each loop pass may hold one frame (AAC audio is slightly longer than
        # the picture), but the pattern must not wander further than that.
        for index, time in enumerate(flashes):
            self.assertAlmostEqual(time, float(index), delta=0.1)


if __name__ == "__main__":
    unittest.main()
