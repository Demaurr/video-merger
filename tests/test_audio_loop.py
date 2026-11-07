from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.media_tools import HAVE_FFMPEG, beep_onsets, make_clip, run, stream_durations
from video_merger import engine
from video_merger.cli import main
from video_merger.engine import _audio_loop_count
from video_merger.merge import VideoMerger
from video_merger.models import MergeOptions


class LoopCountTests(unittest.TestCase):
    def test_long_enough_track_is_not_looped(self) -> None:
        self.assertEqual(_audio_loop_count(30.0, 12.0), 0)

    def test_short_track_repeats_just_enough_times(self) -> None:
        self.assertEqual(_audio_loop_count(5.0, 12.0), 3)  # 4 plays = 20 s
        self.assertEqual(_audio_loop_count(12.1, 12.0), 1)  # within the safety margin
        self.assertEqual(_audio_loop_count(0.5, 12.0), 24)

    def test_unknown_length_falls_back_to_endless_loop(self) -> None:
        self.assertEqual(_audio_loop_count(None, 12.0), -1)


@unittest.skipUnless(HAVE_FFMPEG, "needs FFmpeg")
class AudioLoopCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls._tmp.name)
        cls.a = make_clip(cls.dir / "a.mp4", 6, freq=1760)
        cls.b = make_clip(cls.dir / "b.mp4", 6, freq=1320)
        cls.long_track = cls.dir / "long.wav"
        cls.short_track = cls.dir / "short.wav"
        for path, seconds in ((cls.long_track, 30), (cls.short_track, 2.5)):
            run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                 "aevalsrc='0.7*sin(2*PI*220*t)*lt(mod(t,1),0.1)':s=44100:c=mono",
                 "-t", str(seconds), str(path)])

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def captured_command(self, track: Path) -> list[str]:
        seen: list[list[str]] = []

        def spy(command, *args, **kwargs):
            seen.append(list(command))
            raise RuntimeError("stop before encoding")

        options = MergeOptions(default_interval=1.0, audio_track=track, overwrite=True)
        with mock.patch.object(engine, "_run_ffmpeg", spy):
            with self.assertRaises(RuntimeError):
                VideoMerger(options).merge([self.a, self.b], self.dir / "x.mp4")
        return seen[0]

    def test_long_track_adds_no_stream_loop_at_all(self) -> None:
        self.assertNotIn("-stream_loop", self.captured_command(self.long_track))

    def test_short_track_gets_a_finite_loop_count(self) -> None:
        command = self.captured_command(self.short_track)
        loops = command[command.index("-stream_loop") + 1]
        self.assertEqual(loops, "5")  # 12 s needed / 2.5 s track -> ceil(4.8)
        self.assertGreater(int(loops), 0)

    def test_short_track_still_covers_the_whole_video(self) -> None:
        out = self.dir / "looped.mp4"
        code = main(["--audio-from", str(self.short_track), "--audio-mode", "replace",
                     "-i", "1", "--overwrite", "-o", str(out), str(self.a), str(self.b)])
        self.assertEqual(code, 0)
        video, audio = stream_durations(out)
        self.assertAlmostEqual(video, 12.0, delta=0.15)
        self.assertAlmostEqual(audio, 12.0, delta=0.15)
        onsets = beep_onsets(out, 220, -20.0)
        self.assertTrue(any(t > 10.5 for t in onsets), onsets)  # still sounding at the end


if __name__ == "__main__":
    unittest.main()
