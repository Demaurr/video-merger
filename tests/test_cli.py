from __future__ import annotations

import argparse
import unittest
from pathlib import Path

from video_merger.cli import _file_interval, _file_trim, build_parser


class CliIntervalTests(unittest.TestCase):
    def test_default_interval_is_used_when_no_file_overrides_are_given(self) -> None:
        args = build_parser().parse_args(["first.mp4", "second.mp4"])

        self.assertEqual(args.interval, 2.0)
        self.assertEqual(args.file_interval, [])
        self.assertEqual(args.trim, [])
        self.assertIsNone(args.audio_track)
        self.assertIsNone(args.audio_from_video)
        self.assertFalse(args.no_audio)
        self.assertEqual(args.volume, 1.0)
        self.assertEqual(args.fade_in, 0.0)
        self.assertEqual(args.fade_out, 0.0)
        self.assertEqual(args.audio_mode, "replace")

    def test_fade_options_accept_duration_in_seconds(self) -> None:
        args = build_parser().parse_args(
            [
                "--fade-in",
                "1.5",
                "--fade-out",
                "2",
                "first.mp4",
                "second.mp4",
            ]
        )

        self.assertEqual(args.fade_in, 1.5)
        self.assertEqual(args.fade_out, 2.0)

    def test_fade_durations_must_be_nonnegative(self) -> None:
        parser = build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["--fade-in", "-1", "first.mp4", "second.mp4"])
        with self.assertRaises(SystemExit):
            parser.parse_args(["--fade-out", "nan", "first.mp4", "second.mp4"])

    def test_audio_volume_and_no_audio_options(self) -> None:
        args = build_parser().parse_args(
            ["--volume", "0.65", "--no-audio", "first.mp4", "second.mp4"]
        )

        self.assertEqual(args.volume, 0.65)
        self.assertTrue(args.no_audio)

    def test_volume_must_be_in_range(self) -> None:
        parser = build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["--volume", "2.1", "first.mp4", "second.mp4"])
        self.assertEqual(
            parser.parse_args(["--volume", "0", "first.mp4", "second.mp4"]).volume,
            0,
        )
        self.assertEqual(
            parser.parse_args(["--volume", "2", "first.mp4", "second.mp4"]).volume,
            2,
        )

    def test_no_audio_cannot_be_combined_with_audio_source(self) -> None:
        parser = build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(
                [
                    "--no-audio",
                    "--audio-from-video",
                    "first.mp4",
                    "first.mp4",
                    "second.mp4",
                ]
            )

    def test_audio_arguments_support_mixing_and_replacing(self) -> None:
        args = build_parser().parse_args(
            [
                "--audio-from-video",
                "music.wav",
                "--audio-mode",
                "replace",
                "first.mp4",
                "second.mp4",
            ]
        )

        self.assertEqual(args.audio_from_video, Path("music.wav"))
        self.assertEqual(args.audio_mode, "replace")

    def test_external_audio_file_option_remains_available(self) -> None:
        args = build_parser().parse_args(
            ["--audio-from", "music.wav", "first.mp4", "second.mp4"]
        )

        self.assertEqual(args.audio_track, Path("music.wav"))
        self.assertIsNone(args.audio_from_video)

    def test_file_interval_splits_on_the_final_equals_sign(self) -> None:
        path, interval = _file_interval("clips=final.mp4=1.5")

        self.assertEqual(path, Path("clips=final.mp4"))
        self.assertEqual(interval, 1.5)

    def test_file_interval_requires_a_positive_duration(self) -> None:
        with self.assertRaisesRegex(argparse.ArgumentTypeError, "greater than zero"):
            _file_interval("clip.mp4=0")

    def test_trim_parses_start_and_end_after_final_equals_sign(self) -> None:
        path, trim = _file_trim("clips=final.mp4=10:40.5")

        self.assertEqual(path, Path("clips=final.mp4"))
        self.assertEqual(trim, (10, 40.5))

    def test_trim_option_accepts_multiple_inputs_and_seconds(self) -> None:
        args = build_parser().parse_args(
            [
                "--trim",
                "first.mp4=10:40",
                "--trim",
                "second.mp4=5:25",
                "first.mp4",
                "second.mp4",
            ]
        )

        self.assertEqual(
            args.trim,
            [
                (Path("first.mp4"), (10.0, 40.0)),
                (Path("second.mp4"), (5.0, 25.0)),
            ],
        )

    def test_trim_requires_finite_increasing_nonnegative_times(self) -> None:
        for value in (
            "clip.mp4=1",
            "clip.mp4=1:2:3",
            "clip.mp4=-1:2",
            "clip.mp4=2:2",
            "clip.mp4=1:inf",
        ):
            with self.subTest(value=value), self.assertRaises(
                argparse.ArgumentTypeError
            ):
                _file_trim(value)


if __name__ == "__main__":
    unittest.main()
