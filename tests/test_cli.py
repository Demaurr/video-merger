from __future__ import annotations

import argparse
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from video_merger.cli import (
    _file_interval,
    _file_speed,
    _file_trim,
    _nonnegative_seconds,
    build_parser,
    main,
)
from video_merger.media import VideoInfo
from video_merger.merge import VideoMerger


class CliIntervalTests(unittest.TestCase):
    def test_default_interval_is_used_when_no_file_overrides_are_given(self) -> None:
        args = build_parser().parse_args(["first.mp4", "second.mp4"])

        self.assertEqual(args.interval, 2.0)
        self.assertEqual(args.file_interval, [])
        self.assertEqual(args.speed, 1.0)
        self.assertEqual(args.file_speed, [])
        self.assertEqual(args.trim, [])
        self.assertIsNone(args.audio_track)
        self.assertIsNone(args.audio_from_video)
        self.assertFalse(args.no_audio)
        self.assertEqual(args.volume, 1.0)
        self.assertEqual(args.fade_in, 0.0)
        self.assertEqual(args.fade_out, 0.0)
        self.assertIsNone(args.audio_start)
        self.assertIsNone(args.audio_volume)
        self.assertIsNone(args.audio_fade_in)
        self.assertIsNone(args.audio_fade_out)
        self.assertIsNone(args.audio_delay)
        self.assertFalse(args.preview)
        self.assertEqual(args.audio_mode, "replace")

    def test_preview_flag_is_optional(self) -> None:
        args = build_parser().parse_args(
            ["--preview", "first.mp4", "second.mp4"]
        )

        self.assertTrue(args.preview)

    def test_info_option_does_not_require_merge_inputs(self) -> None:
        info = VideoInfo(
            Path("clip.mp4"),
            65.25,
            1920,
            1080,
            True,
            29.97,
            "h264",
            "aac",
            5_000_000,
            600_000,
        )
        output = io.StringIO()
        with patch("video_merger.cli.probe_video", return_value=info):
            with redirect_stdout(output):
                result = main(["--info", "clip.mp4"])

        self.assertEqual(result, 0)
        self.assertIn("Duration: 01:05.250", output.getvalue())
        self.assertIn("Resolution: 1920x1080", output.getvalue())
        self.assertIn("FPS: 29.970", output.getvalue())
        self.assertIn("Video codec: h264", output.getvalue())
        self.assertIn("Audio codec: aac", output.getvalue())
        self.assertIn("File size: 5.00 MB (5,000,000 bytes)", output.getvalue())
        self.assertIn("Bitrate: 0.60 Mbps (600,000 bit/s)", output.getvalue())

    def test_bare_info_at_end_reports_merge_plan_without_merging(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            output_path = root / "merged.mp4"
            first.touch()
            second.touch()
            infos = [
                VideoInfo(
                    first,
                    9.9,
                    720,
                    1280,
                    True,
                    30,
                    "h264",
                    "aac",
                    1_000_000,
                    800_000,
                ),
                VideoInfo(
                    second,
                    14.9,
                    720,
                    1280,
                    True,
                    29.97,
                    "h264",
                    "aac",
                    2_000_000,
                    1_000_000,
                ),
            ]
            output = io.StringIO()
            argv = [
                "--audio-from-video",
                str(second),
                "--interval",
                "2",
                "--file-interval",
                f"{second}=7",
                "--speed",
                "1.5",
                "--file-speed",
                f"{first}=2",
                "--trim",
                f"{first}=1:8",
                "--trim",
                f"{first}=8:9",
                "--output",
                str(output_path),
                str(first),
                str(second),
                "--overwrite",
                "--info",
            ]
            with (
                patch("video_merger.cli.probe_video", side_effect=infos),
                patch("video_merger.cli.probe_audio"),
                patch("video_merger.cli.shutil.which", return_value="ffmpeg"),
                patch.object(VideoMerger, "merge") as merge,
                redirect_stdout(output),
            ):
                result = main(argv)

            report = output.getvalue()
            self.assertEqual(result, 0)
            self.assertIn("Merge plan (no output will be created)", report)
            self.assertIn(f"Input 1:\nFile: {first}", report)
            self.assertIn(f"Input 2:\nFile: {second}", report)
            self.assertIn("Section interval: 7 seconds", report)
            self.assertIn("Playback speed: 2x", report)
            self.assertIn("Playback speed: 1.5x", report)
            self.assertIn(
                "Included ranges: 1 to 8 seconds; 8 to 9 seconds",
                report,
            )
            self.assertIn("Expected duration:", report)
            self.assertIn("Audio: replace", report)
            self.assertIn(f"Audio source: {second}", report)
            self.assertIn(f"Output file: {output_path}", report)
            self.assertIn("Overwrite existing output: yes", report)
            self.assertFalse(output_path.exists())
            merge.assert_not_called()

    def test_bare_info_requires_merge_inputs(self) -> None:
        with self.assertRaises(SystemExit):
            main(["--info"])

    def test_info_mode_rejects_merge_inputs(self) -> None:
        with self.assertRaises(SystemExit):
            main(["--info", "clip.mp4", "another.mp4"])

    def test_merge_still_requires_two_input_videos(self) -> None:
        with self.assertRaises(SystemExit):
            main(["first.mp4"])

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

    def test_background_audio_controls_accept_values(self) -> None:
        args = build_parser().parse_args(
            [
                "--audio-from",
                "music.mp3",
                "--audio-start",
                "10",
                "--audio-volume",
                "0.7",
                "--audio-fade-in",
                "1.5",
                "--audio-fade-out",
                "2",
                "--audio-delay",
                "0.25",
                "first.mp4",
                "second.mp4",
            ]
        )

        self.assertEqual(args.audio_start, 10)
        self.assertEqual(args.audio_volume, 0.7)
        self.assertEqual(args.audio_fade_in, 1.5)
        self.assertEqual(args.audio_fade_out, 2)
        self.assertEqual(args.audio_delay, 0.25)

    def test_background_audio_times_must_be_finite_and_nonnegative(self) -> None:
        for value in ("-1", "nan", "inf"):
            with self.subTest(value=value), self.assertRaises(
                argparse.ArgumentTypeError
            ):
                _nonnegative_seconds(value)

    def test_background_audio_volume_uses_multiplier_range(self) -> None:
        parser = build_parser()
        self.assertEqual(
            parser.parse_args(
                ["--audio-from", "music.mp3", "--audio-volume", "0", "a.mp4", "b.mp4"]
            ).audio_volume,
            0,
        )
        with self.assertRaises(SystemExit):
            parser.parse_args(
                [
                    "--audio-from",
                    "music.mp3",
                    "--audio-volume",
                    "2.1",
                    "a.mp4",
                    "b.mp4",
                ]
            )

    def test_background_audio_controls_require_an_audio_source(self) -> None:
        with self.assertRaises(SystemExit):
            main(
                [
                    "--audio-delay",
                    "0",
                    "first.mp4",
                    "second.mp4",
                ]
            )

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

    def test_file_speed_splits_on_the_final_equals_sign(self) -> None:
        path, speed = _file_speed("clips=final.mp4=1.5")

        self.assertEqual(path, Path("clips=final.mp4"))
        self.assertEqual(speed, 1.5)

    def test_speed_defaults_to_one_and_accepts_per_file_overrides(self) -> None:
        args = build_parser().parse_args(
            [
                "--speed",
                "1.25",
                "--file-speed",
                "first.mp4=0.5",
                "first.mp4",
                "second.mp4",
            ]
        )

        self.assertEqual(args.speed, 1.25)
        self.assertEqual(args.file_speed, [(Path("first.mp4"), 0.5)])

    def test_speed_must_be_finite_and_greater_than_zero(self) -> None:
        parser = build_parser()
        for value in ("0", "-1", "nan", "inf"):
            with self.subTest(value=value), self.assertRaises(SystemExit):
                parser.parse_args(["--speed", value, "first.mp4", "second.mp4"])
        for value in ("clip.mp4=0", "clip.mp4=-1", "clip.mp4=nan"):
            with self.subTest(value=value), self.assertRaises(
                argparse.ArgumentTypeError
            ):
                _file_speed(value)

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

    def test_trim_option_accepts_multiple_ranges_for_one_input(self) -> None:
        args = build_parser().parse_args(
            [
                "--trim",
                "first.mp4=0:5",
                "--trim",
                "first.mp4=10:15",
                "first.mp4",
                "second.mp4",
            ]
        )

        self.assertEqual(
            args.trim,
            [
                (Path("first.mp4"), (0.0, 5.0)),
                (Path("first.mp4"), (10.0, 15.0)),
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
