from __future__ import annotations

import argparse
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from video_merger.cli import _clip, main
from video_merger.models import MergeError
from video_merger.schedule_plan import plan_from_clips


class ClipParsingTests(unittest.TestCase):
    def test_parses_range_and_speed(self) -> None:
        self.assertEqual(_clip("a.mp4=10:23"), (Path("a.mp4"), 10.0, 23.0, 1.0))
        self.assertEqual(_clip("a.mp4=1.5:2@2"), (Path("a.mp4"), 1.5, 2.0, 2.0))

    def test_rejects_bad_values(self) -> None:
        for bad in ("a.mp4", "a.mp4=10", "a.mp4=5:5", "a.mp4=-1:3", "a.mp4=1:2@0", "a.mp4=x:y"):
            with self.assertRaises(argparse.ArgumentTypeError, msg=bad):
                _clip(bad)


class PlanFromClipsTests(unittest.TestCase):
    def test_preserves_order_and_reuses_sources(self) -> None:
        a, b = Path("a.mp4"), Path("b.mp4")
        plan = plan_from_clips([(a, 0, 10), (b, 10, 23, 2.0), (a, 30, 31)])
        self.assertEqual(plan.inputs, (a.resolve(), b.resolve()))
        self.assertEqual(
            [(s.source_index, s.start, s.duration, s.speed) for s in plan.segments],
            [(0, 0.0, 10.0, 1.0), (1, 10.0, 13.0, 2.0), (0, 30.0, 1.0, 1.0)],
        )

    def test_requires_two_distinct_videos(self) -> None:
        with self.assertRaises(MergeError):
            plan_from_clips([(Path("a.mp4"), 0, 1), (Path("a.mp4"), 2, 3)])

    def test_rejects_invalid_range(self) -> None:
        with self.assertRaises(MergeError):
            plan_from_clips([(Path("a.mp4"), 3, 2), (Path("b.mp4"), 0, 1)])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs FFmpeg")
class ClipRenderTests(unittest.TestCase):
    def test_cli_renders_cut_list_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            clips = []
            for name, source in (("a", "testsrc"), ("b", "smptebars")):
                path = root / f"{name}.mp4"
                subprocess.run(
                    ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi",
                     "-i", f"{source}=size=160x90:rate=30", "-f", "lavfi",
                     "-i", "sine=duration=6", "-t", "6", "-pix_fmt", "yuv420p", str(path)],
                    check=True,
                )
                clips.append(path)
            output = root / "out.mp4"
            code = main([
                "--clip", f"{clips[0]}=1:3",
                "--clip", f"{clips[1]}=2:3",
                "--clip", f"{clips[0]}=4:5",
                "--output", str(output),
            ])
            self.assertEqual(code, 0)
            duration = float(subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", str(output)],
                capture_output=True, text=True, check=True,
            ).stdout)
            self.assertAlmostEqual(duration, 4.0, delta=0.2)

    def test_clip_conflicts_with_import_plan(self) -> None:
        with self.assertRaises(SystemExit):
            main(["--clip", "a.mp4=0:1", "--clip", "b.mp4=0:1",
                  "--import-plan", "plan.json", "--output", "o.mp4"])


if __name__ == "__main__":
    unittest.main()
