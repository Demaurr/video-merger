from __future__ import annotations

import argparse
import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Callable, Sequence
from unittest.mock import patch

from video_merger.cli import (
    _file_interval,
    _file_speed,
    _file_trim,
    _file_weight,
    _nonnegative_seconds,
    _resolution,
    build_parser,
    main,
)
from video_merger.media import VideoInfo
from video_merger.merge import MergeError, Segment, VideoMerger
from video_merger.schedule_plan import load_schedule_plan, save_schedule_plan


class CliIntervalTests(unittest.TestCase):
    def test_default_interval_is_used_when_no_file_overrides_are_given(self) -> None:
        args = build_parser().parse_args(["first.mp4", "second.mp4"])

        self.assertEqual(args.interval, 2.0)
        self.assertEqual(args.file_interval, [])
        self.assertEqual(args.speed, 1.0)
        self.assertEqual(args.file_speed, [])
        self.assertEqual(args.strategy, "round-robin")
        self.assertEqual(args.weight, [])
        self.assertEqual(args.trim, [])
        self.assertIsNone(args.resolution)
        self.assertEqual(args.fit, "pad")
        self.assertIsNone(args.log_file)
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

    def test_resolution_parses_landscape_and_portrait_dimensions(self) -> None:
        self.assertEqual(_resolution("1920x1080"), (1920, 1080))
        self.assertEqual(_resolution("1080X1920"), (1080, 1920))
        args = build_parser().parse_args(
            ["--resolution", "1280x720", "first.mp4", "second.mp4"]
        )
        self.assertEqual(args.resolution, (1280, 720))

    def test_resolution_requires_even_positive_integer_dimensions(self) -> None:
        for value in ("1920", "1920x1080x720", "abcx720", "0x720", "1921x1080"):
            with self.subTest(value=value), self.assertRaises(
                argparse.ArgumentTypeError
            ):
                _resolution(value)

    def test_fit_modes_and_log_file_are_parsed(self) -> None:
        args = build_parser().parse_args(
            [
                "--fit",
                "crop",
                "--log-file",
                "merger.log",
                "first.mp4",
                "second.mp4",
            ]
        )

        self.assertEqual(args.fit, "crop")
        self.assertEqual(args.log_file, Path("merger.log"))

    def test_schedule_plan_options_are_parsed(self) -> None:
        args = build_parser().parse_args(
            [
                "--export-plan",
                "saved.json",
                "--import-plan",
                "source.json",
                "first.mp4",
                "second.mp4",
            ]
        )

        self.assertEqual(args.export_plan, Path("saved.json"))
        self.assertEqual(args.import_plan, Path("source.json"))

    def test_invalid_fit_mode_is_rejected(self) -> None:
        with self.assertRaises(SystemExit):
            build_parser().parse_args(
                ["--fit", "other", "first.mp4", "second.mp4"]
            )

    def test_log_file_records_merge_progress_and_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            output_path = root / "merged.mp4"
            log_path = root / "merger.log"
            first.touch()
            second.touch()

            def fake_merge(
                inputs: Sequence[Path],
                output: Path,
                *,
                progress_callback: Callable[[float, float, str], None],
                log_callback: Callable[[str], None],
                schedule: Sequence[Segment] | None = None,
                export_plan: Path | None = None,
            ) -> None:
                del inputs, output, schedule, export_plan
                progress_callback(0, 10, "")
                progress_callback(10, 10, "2x")
                log_callback("test warning")

            with (
                patch.object(VideoMerger, "merge", side_effect=fake_merge) as merge,
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                result = main(
                    [
                        "--fit",
                        "crop",
                        "--log-file",
                        str(log_path),
                        "--output",
                        str(output_path),
                        str(first),
                        str(second),
                    ]
                )

            self.assertEqual(result, 0)
            merge.assert_called_once()
            log_content = log_path.read_text(encoding="utf-8")
            self.assertIn("Starting full merge.", log_content)
            self.assertIn(f"Input: {first}", log_content)
            self.assertIn("Settings: strategy=round-robin, fit=crop", log_content)
            self.assertIn("Encoding progress: 100.0%", log_content)
            self.assertIn("FFmpeg: test warning", log_content)
            self.assertIn(f"Created output: {output_path}", log_content)

    def test_log_file_records_merge_errors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            log_path = root / "merger.log"
            first.touch()
            second.touch()

            with (
                patch.object(
                    VideoMerger,
                    "merge",
                    side_effect=MergeError("simulated merge failure"),
                ),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                result = main(
                    [
                        "--log-file",
                        str(log_path),
                        "--output",
                        str(root / "merged.mp4"),
                        str(first),
                        str(second),
                    ]
                )

            self.assertEqual(result, 1)
            self.assertIn(
                "Merge failed: simulated merge failure",
                log_path.read_text(encoding="utf-8"),
            )

    def test_log_file_cannot_overwrite_an_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            first.touch()
            second.touch()

            error = io.StringIO()
            with redirect_stderr(error):
                result = main(
                    [
                        "--log-file",
                        str(first),
                        str(first),
                        str(second),
                    ]
                )

            self.assertEqual(result, 1)
            self.assertIn("different from input and output", error.getvalue())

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
            plan_path = root / "schedule.json"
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
                "--strategy",
                "weighted",
                "--weight",
                f"{first}=3",
                "--trim",
                f"{first}=1:8",
                "--trim",
                f"{first}=8:9",
                "--output",
                str(output_path),
                "--resolution",
                "1080x1920",
                "--export-plan",
                str(plan_path),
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
            self.assertIn(
                "Merge plan (video output will not be created; "
                "schedule plan will be exported)",
                report,
            )
            self.assertIn(f"Input 1:\nFile: {first}", report)
            self.assertIn(f"Input 2:\nFile: {second}", report)
            self.assertIn("Section interval: 7 seconds", report)
            self.assertIn("Playback speed: 2x", report)
            self.assertIn("Playback speed: 1.5x", report)
            self.assertIn("Interleaving strategy: weighted", report)
            self.assertIn("Weight: 3", report)
            self.assertIn("Output resolution: 1080x1920", report)
            self.assertIn(
                "Included ranges: 1 to 8 seconds; 8 to 9 seconds",
                report,
            )
            self.assertIn("Expected duration:", report)
            self.assertIn("Audio: replace", report)
            self.assertIn(f"Audio source: {second}", report)
            self.assertIn(f"Output file: {output_path}", report)
            self.assertIn(f"Exported schedule: {plan_path}", report)
            self.assertIn("Overwrite existing output: yes", report)
            self.assertFalse(output_path.exists())
            exported = load_schedule_plan(plan_path)
            self.assertEqual(exported.inputs, (first.resolve(), second.resolve()))
            self.assertGreater(len(exported.segments), 0)
            merge.assert_not_called()

    def test_imported_schedule_uses_plan_inputs_and_exact_segments(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            plan_path = root / "schedule.json"
            first.touch()
            second.touch()
            expected_schedule = (
                Segment(1, 0.5, 1.25, 1.5),
                Segment(0, 3, 0.75),
            )
            save_schedule_plan(
                plan_path,
                (first, second),
                expected_schedule,
            )
            captured: dict[str, object] = {}

            def fake_merge(
                inputs: Sequence[Path],
                output: Path,
                *,
                schedule: Sequence[Segment],
                **kwargs: object,
            ) -> None:
                del output, kwargs
                captured["inputs"] = tuple(inputs)
                captured["schedule"] = tuple(schedule)

            with (
                patch.object(VideoMerger, "merge", side_effect=fake_merge),
                patch("video_merger.cli.probe_video") as probe,
                patch("video_merger.cli.shutil.which", return_value="ffmpeg"),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                probe.side_effect = [
                    VideoInfo(first, 5, 640, 360, False),
                    VideoInfo(second, 5, 640, 360, False),
                ]
                result = main(
                    [
                        "--import-plan",
                        str(plan_path),
                        "--output",
                        str(root / "recreated.mp4"),
                    ]
                )

            self.assertEqual(result, 0)
            self.assertEqual(captured["inputs"], (first.resolve(), second.resolve()))
            self.assertEqual(captured["schedule"], expected_schedule)

    def test_imported_schedule_rejects_mismatched_override_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan_path = root / "schedule.json"
            first = root / "first.mp4"
            second = root / "second.mp4"
            third = root / "third.mp4"
            save_schedule_plan(plan_path, (first, second), (Segment(0, 0, 1),))
            stderr = io.StringIO()

            with redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                main(
                    [
                        "--import-plan",
                        str(plan_path),
                        str(third),
                    ]
                )

            self.assertEqual(raised.exception.code, 2)
            self.assertIn("provide exactly 2 input videos", stderr.getvalue())

    def test_imported_schedule_cannot_be_used_as_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan_path = root / "schedule.json"
            save_schedule_plan(
                plan_path,
                (root / "first.mp4", root / "second.mp4"),
                (Segment(0, 0, 1),),
            )
            stderr = io.StringIO()

            with redirect_stderr(stderr):
                result = main(
                    [
                        "--import-plan",
                        str(plan_path),
                        "--output",
                        str(plan_path),
                    ]
                )

            self.assertEqual(result, 1)
            self.assertIn(
                "output path must be different from the imported schedule plan",
                stderr.getvalue(),
            )
            self.assertEqual(len(load_schedule_plan(plan_path).segments), 1)

    def test_bare_info_requires_merge_inputs(self) -> None:
        with self.assertRaises(SystemExit):
            main(["--info"])

    def test_info_mode_rejects_merge_inputs(self) -> None:
        with self.assertRaises(SystemExit):
            main(["--info", "clip.mp4", "another.mp4"])

    def test_log_file_records_info_mode_argument_errors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "merger.log"
            stderr = io.StringIO()
            with redirect_stderr(stderr), self.assertRaises(SystemExit):
                main(
                    [
                        "--info",
                        "clip.mp4",
                        "--log-file",
                        str(log_path),
                        "another.mp4",
                    ]
                )

            self.assertIn(
                "--info VIDEO cannot be combined with merge inputs",
                log_path.read_text(encoding="utf-8"),
            )
            self.assertIn("--info cannot be combined", stderr.getvalue())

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

    def test_strategy_and_per_video_weights_are_parsed(self) -> None:
        args = build_parser().parse_args(
            [
                "--strategy",
                "weighted",
                "--weight",
                "first.mp4=2.5",
                "first.mp4",
                "second.mp4",
            ]
        )

        self.assertEqual(args.strategy, "weighted")
        self.assertEqual(args.weight, [(Path("first.mp4"), 2.5)])

    def test_weight_requires_finite_positive_value(self) -> None:
        for value in ("clip.mp4=0", "clip.mp4=-1", "clip.mp4=inf"):
            with self.subTest(value=value), self.assertRaises(
                argparse.ArgumentTypeError
            ):
                _file_weight(value)

    def test_invalid_strategy_or_weight_configuration_is_rejected(self) -> None:
        parser = build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(
                ["--strategy", "other", "first.mp4", "second.mp4"]
            )
        error = io.StringIO()
        with redirect_stderr(error):
            result = main(
                [
                    "--weight",
                    "first.mp4=2",
                    "first.mp4",
                    "second.mp4",
                ]
            )
        self.assertEqual(result, 1)
        self.assertIn("require the weighted strategy", error.getvalue())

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
