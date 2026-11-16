from __future__ import annotations

import argparse
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Callable, Sequence
from unittest.mock import patch

from video_merger.cli import (
    _file_interval,
    _file_color,
    _file_speed,
    _file_trim,
    _file_weight,
    _grid,
    _split_gap,
    _input_order,
    _split_position,
    _merge_options,
    _nonnegative_seconds,
    _pip_margin,
    _pip_opacity,
    _pip_position,
    _pip_size,
    _resolution,
    build_parser,
    main,
)
from video_merger.media import VideoInfo
from video_merger.merge import MergeError, Segment, VideoMerger
from video_merger.schedule_plan import load_schedule_plan, save_schedule_plan


class CliIntervalTests(unittest.TestCase):
    def test_help_displays_picture_in_picture_dimension_default(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            build_parser().parse_args(["--help"])

        self.assertEqual(raised.exception.code, 0)
        self.assertIn("preserving aspect ratio", output.getvalue())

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
        self.assertIsNone(args.input_order)
        self.assertFalse(args.pip_mode)
        self.assertEqual(args.brightness, 0)
        self.assertEqual(args.contrast, 1)
        self.assertEqual(args.saturation, 1)
        self.assertEqual(args.gamma, 1)
        self.assertEqual(args.hue, 0)
        self.assertEqual(args.file_color, [])
        self.assertIsNone(args.encoder_preset)
        self.assertIsNone(args.bitrate)
        self.assertIsNone(args.metadata_title)

    def test_preview_flag_is_optional(self) -> None:
        args = build_parser().parse_args(
            ["--preview", "first.mp4", "second.mp4"]
        )

        self.assertTrue(args.preview)

    def test_encoding_options_parse_and_validate(self) -> None:
        args = build_parser().parse_args(
            [
                "--preset",
                "fast",
                "--bitrate",
                "5M",
                "--metadata-title",
                "A sample title",
                "first.mp4",
                "second.mp4",
            ]
        )
        self.assertEqual(args.encoder_preset, "fast")
        self.assertEqual(args.bitrate, "5M")
        self.assertEqual(args.metadata_title, "A sample title")

        parser = build_parser()
        for value in ("0", "-1M", "fast", "5 MB"):
            with self.subTest(bitrate=value), self.assertRaises(SystemExit):
                parser.parse_args(
                    ["--bitrate", value, "first.mp4", "second.mp4"]
                )
        with self.assertRaises(SystemExit):
            parser.parse_args(
                ["--preset", "invalid", "first.mp4", "second.mp4"]
            )

    def test_pip_and_color_options_parse_and_validate(self) -> None:
        args = build_parser().parse_args(
            [
                "--pip",
                "--pip-position",
                "20,10",
                "--pip-size",
                "160x90",
                "--pip-margin",
                "12",
                "--pip-opacity",
                "0.5",
                "--pip-border",
                "white",
                "--pip-border-width",
                "4",
                "--brightness",
                "0.2",
                "--contrast",
                "1.5",
                "--saturation",
                "0.8",
                "--gamma",
                "1.1",
                "--hue",
                "-30",
                "--file-color",
                "second.mp4=brightness:-0.2,saturation:1.2",
                "first.mp4",
                "second.mp4",
            ]
        )
        self.assertTrue(args.pip_mode)
        self.assertEqual(args.pip_position, (20, 10))
        self.assertEqual(args.pip_size, (160, 90))
        self.assertEqual(args.pip_margin, 12)
        self.assertEqual(args.pip_opacity, 0.5)
        self.assertEqual(args.pip_border, "white")
        self.assertEqual(args.pip_border_width, 4)
        self.assertEqual(args.brightness, 0.2)
        self.assertEqual(args.file_color[0][0], Path("second.mp4"))
        self.assertEqual(args.file_color[0][1]["saturation"], 1.2)
        self.assertFalse(
            build_parser().parse_args(
                ["--no-pip", "first.mp4", "second.mp4"]
            ).pip_mode
        )
        self.assertEqual(_pip_position("0,0"), (0, 0))
        self.assertEqual(_pip_size("128x72"), (128, 72))
        self.assertEqual(_pip_margin("8"), 8)
        self.assertEqual(_pip_opacity("1"), 1)
        self.assertEqual(
            _file_color("clip.mp4=brightness:0.1,hue:45"),
            (Path("clip.mp4"), {"brightness": 0.1, "hue": 45}),
        )

        for value in ("-2,0", "1,0", "0,abc", "0,2,4"):
            with self.subTest(position=value), self.assertRaises(
                argparse.ArgumentTypeError
            ):
                _pip_position(value)
        for value in ("-0.1", "1.2"):
            with self.subTest(opacity=value), self.assertRaises(
                argparse.ArgumentTypeError
            ):
                _pip_opacity(value)
        for value in ("-2", "3", "nope"):
            with self.subTest(margin=value), self.assertRaises(
                argparse.ArgumentTypeError
            ):
                _pip_margin(value)
        for value in (
            "clip.mp4=brightness:1.1",
            "clip.mp4=unknown:1",
            "clip.mp4=brightness:0,brightness:0.2",
        ):
            with self.subTest(file_color=value), self.assertRaises(
                argparse.ArgumentTypeError
            ):
                _file_color(value)

    def test_split_mode_accepts_explicit_and_automatic_layouts(self) -> None:
        grid_args = build_parser().parse_args(
            ["--grid", "2x2", "first.mp4", "second.mp4"]
        )
        self.assertTrue(grid_args.split_screen)
        self.assertEqual(grid_args.split_grid, (2, 2))

        auto_args = build_parser().parse_args(
            ["--split", "first.mp4", "second.mp4"]
        )
        self.assertTrue(auto_args.split_screen)
        self.assertIsNone(auto_args.split_grid)
        self.assertEqual(_grid("3x2"), (3, 2))
        self.assertEqual(_split_gap("12"), 12)
        self.assertEqual(_input_order("2,3,1"), (2, 3, 1))
        self.assertEqual(
            _split_position("clips=final.mp4=2,3"),
            (Path("clips=final.mp4"), 2, 3),
        )
        for value in ("0x2", "2x0", "2", "badx2"):
            with self.subTest(value=value), self.assertRaises(
                argparse.ArgumentTypeError
            ):
                _grid(value)
        for value in ("-2", "3", "bad"):
            with self.subTest(gap=value), self.assertRaises(
                argparse.ArgumentTypeError
            ):
                _split_gap(value)
        for value in (
            "clip.mp4=0,1",
            "clip.mp4=1,0",
            "clip.mp4=1",
            "clip.mp4=1,2,3",
            "clip.mp4=one,2",
        ):
            with self.subTest(position=value), self.assertRaises(
                argparse.ArgumentTypeError
            ):
                _split_position(value)
        for value in ("", "0,1", "1,-2", "1,one", "1,1"):
            with self.subTest(order=value), self.assertRaises(
                argparse.ArgumentTypeError
            ):
                _input_order(value)

        positioned = build_parser().parse_args(
            ["--position", "first.mp4=2,1", "first.mp4", "second.mp4"]
        )
        self.assertTrue(positioned.split_screen)
        self.assertEqual(
            positioned.split_positions,
            [(Path("first.mp4"), 2, 1)],
        )
        ordered = build_parser().parse_args(
            ["--order", "2,3,1", "first.mp4", "second.mp4", "third.mp4"]
        )
        self.assertFalse(ordered.split_screen)
        self.assertEqual(ordered.input_order, (2, 3, 1))

    def test_split_info_ignores_interleave_only_options(self) -> None:
        first = Path("first.mp4")
        second = Path("second.mp4")
        videos = [
            VideoInfo(first, 5, 640, 360, True),
            VideoInfo(second, 2, 640, 360, False),
        ]
        output = io.StringIO()
        with (
            patch("video_merger.cli.probe_video", side_effect=videos),
            patch("video_merger.cli.shutil.which", return_value="ffmpeg"),
            redirect_stdout(output),
            redirect_stderr(io.StringIO()),
        ):
            result = main(
                [
                    "--split",
                    "--grid",
                    "2x1",
                    "--gap",
                    "8",
                    "--position",
                    f"{first}=1,2",
                    "--interval",
                    "0.5",
                    "--trim",
                    f"{second}=10:11",
                    "--strategy",
                    "weighted",
                    "--preview",
                    "--weight",
                    f"{first}=4",
                    str(first),
                    str(second),
                    "--info",
                ]
            )

        self.assertEqual(result, 0)
        report = output.getvalue()
        self.assertIn("Split-screen merge plan", report)
        self.assertIn("Layout: 2 columns x 1 rows", report)
        self.assertIn("Input 1 (row 1, column 2)", report)
        self.assertIn("Input 2 (row 1, column 1)", report)
        self.assertIn("Expected duration: 00:05.000", report)
        self.assertIn("Output resolution: 480x270", report)
        # The 8px gap is scaled with the 640x360 -> 480x270 preview canvas.
        self.assertIn("gap 6px", report)
        self.assertIn("Fit mode: crop", report)
        self.assertIn("Repeat: yes", report)
        self.assertIn("Position: explicitly selected", report)
        self.assertIn("Encoding preset: ultrafast", report)
        self.assertIn("Color adjustment: brightness=0, contrast=1", report)
        self.assertIn("Audio source: all input audio", report)

    def test_pip_info_reports_resolved_geometry_and_render_settings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            background = root / "background.mp4"
            overlay = root / "overlay.mp4"
            output_path = root / "pip.mp4"
            background.touch()
            overlay.touch()
            output = io.StringIO()
            infos = [
                VideoInfo(background, 10, 1280, 720, True, 30, "h264", "aac"),
                VideoInfo(overlay, 5, 640, 360, True, 30, "h264", "aac"),
            ]
            with (
                patch("video_merger.cli.probe_video", side_effect=infos),
                patch("video_merger.cli.shutil.which", return_value="ffmpeg"),
                redirect_stdout(output),
                redirect_stderr(io.StringIO()),
            ):
                result = main(
                    [
                        "--pip",
                        "--pip-position",
                        "16,18",
                        "--pip-size",
                        "320x240",
                        "--pip-opacity",
                        "0.7",
                        "--pip-border",
                        "white",
                        "--pip-border-width",
                        "4",
                        "--preset",
                        "fast",
                        "--bitrate",
                        "5M",
                        "--metadata-title",
                        "PiP",
                        "--brightness",
                        "0.2",
                        "--output",
                        str(output_path),
                        str(background),
                        str(overlay),
                        "--info",
                    ]
                )

        report = output.getvalue()
        self.assertEqual(result, 0)
        self.assertIn("Background (input 1)", report)
        self.assertIn("Overlay (input 2)", report)
        self.assertIn("Overlay geometry: 320x180 at 16,18", report)
        self.assertIn("Overlay border width: 4px", report)
        self.assertIn("Encoding preset: fast", report)
        self.assertIn("Video quality: target bitrate 5M", report)
        self.assertIn("Metadata title: PiP", report)
        self.assertIn("Color adjustment: brightness=0.2", report)
        self.assertIn("Audio source: input clip audio", report)
        self.assertFalse(output_path.exists())

    def test_info_does_not_require_renderable_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            output_path = root / "existing-output.mp4"
            first.touch()
            second.touch()
            output_path.touch()
            output = io.StringIO()
            infos = [
                VideoInfo(first, 5, 640, 360, True),
                VideoInfo(second, 4, 640, 360, True),
            ]
            with (
                patch("video_merger.cli.probe_video", side_effect=infos),
                patch("video_merger.cli.shutil.which", return_value=None),
                redirect_stdout(output),
                redirect_stderr(io.StringIO()),
            ):
                result = main(
                    [
                        "--output",
                        str(output_path),
                        str(first),
                        str(second),
                        "--info",
                    ]
                )
            output_exists = output_path.exists()

        self.assertEqual(result, 0)
        self.assertIn("Merge plan (no output will be created)", output.getvalue())
        self.assertIn(f"Output file: {output_path}", output.getvalue())
        self.assertTrue(output_exists)

    def test_split_fit_can_be_overridden_to_pad(self) -> None:
        first = Path("first.mp4")
        second = Path("second.mp4")
        videos = [
            VideoInfo(first, 5, 640, 360, False),
            VideoInfo(second, 2, 640, 360, False),
        ]
        output = io.StringIO()
        with (
            patch("video_merger.cli.probe_video", side_effect=videos),
            patch("video_merger.cli.shutil.which", return_value="ffmpeg"),
            redirect_stdout(output),
            redirect_stderr(io.StringIO()),
        ):
            result = main(
                [
                    "--split",
                    "--fit",
                    "pad",
                    str(first),
                    str(second),
                    "--info",
                ]
            )

        self.assertEqual(result, 0)
        self.assertIn("Fit mode: pad", output.getvalue())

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

    def test_profile_settings_are_overridden_by_command_line_options(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile_directory = root / "config"
            profile_directory.mkdir()
            first = root / "first.mp4"
            second = root / "second.mp4"
            first.touch()
            second.touch()
            configured_log = root / "configured.log"
            command_log = root / "command.log"
            (profile_directory / "test.json").write_text(
                json.dumps(
                    {
                        "interval": 4,
                        "file_interval": [f"{first}=8"],
                        "fit": "crop",
                        "preview": True,
                        "log_file": str(configured_log),
                    }
                ),
                encoding="utf-8",
            )
            captured_options = []

            def capture_options(*args: object) -> object:
                options = _merge_options(*args)
                captured_options.append(options)
                return options

            def fake_merge(
                inputs: Sequence[Path],
                output: Path,
                *,
                progress_callback: Callable[[float, float, str], None],
                log_callback: Callable[[str], None],
                schedule: Sequence[Segment] | None = None,
                export_plan: Path | None = None,
            ) -> None:
                del inputs, output, progress_callback, log_callback, schedule, export_plan

            with (
                patch("video_merger.cli._PROFILE_DIRECTORY", profile_directory),
                patch("video_merger.cli._merge_options", side_effect=capture_options),
                patch.object(VideoMerger, "merge", side_effect=fake_merge),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                result = main(
                    [
                        "--profile",
                        "test",
                        "--interval",
                        "1.5",
                        "--file-interval",
                        f"{first}=3",
                        "--fit",
                        "stretch",
                        "--no-preview",
                        "--log-file",
                        str(command_log),
                        "--output",
                        str(root / "merged.mp4"),
                        str(first),
                        str(second),
                    ]
                )

            self.assertEqual(result, 0)
            options = captured_options[0]
            self.assertEqual(options.default_interval, 1.5)
            self.assertEqual(options.file_intervals, {first.resolve(): 3.0})
            self.assertEqual(options.fit_mode.value, "stretch")
            self.assertFalse(options.preview)
            self.assertTrue(command_log.is_file())
            self.assertFalse(configured_log.exists())

    def test_save_profile_writes_effective_settings_to_config_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profile_directory = Path(directory) / "config"
            with (
                patch("video_merger.cli._PROFILE_DIRECTORY", profile_directory),
                redirect_stdout(io.StringIO()),
            ):
                result = main(
                    [
                        "--save-profile",
                        "portrait",
                        "--interval",
                        "3.5",
                        "--fit",
                        "crop",
                        "--resolution",
                        "1080x1920",
                        "--grid",
                        "2x2",
                        "--gap",
                        "8",
                        "--position",
                        "clip.mp4=2,1",
                        "--order",
                        "2,3,1",
                        "--preset",
                        "fast",
                        "--bitrate",
                        "5M",
                        "--metadata-title",
                        "Profile title",
                        "--brightness",
                        "0.1",
                        "--file-color",
                        "clip.mp4=contrast:1.2",
                        "--file-interval",
                        "clip.mp4=2.5",
                        "--file-speed",
                        "clip.mp4=1.25",
                        "--trim",
                        "clip.mp4=1:3",
                        "--strategy",
                        "weighted",
                        "--weight",
                        "clip.mp4=2",
                    ]
                )
                saved_profile = json.loads(
                    (profile_directory / "portrait.json").read_text(
                        encoding="utf-8"
                    )
                )
                round_trip_result = main(
                    [
                        "--profile",
                        "portrait",
                        "--save-profile",
                        "portrait-copy",
                    ]
                )

            self.assertEqual(result, 0)
            self.assertEqual(round_trip_result, 0)
            self.assertEqual(
                saved_profile,
                json.loads(
                    (profile_directory / "portrait-copy.json").read_text(
                        encoding="utf-8"
                    )
                ),
            )
            self.assertEqual(saved_profile["interval"], 3.5)
            self.assertEqual(saved_profile["fit"], "crop")
            self.assertEqual(saved_profile["resolution"], "1080x1920")
            self.assertTrue(saved_profile["split_screen"])
            self.assertEqual(saved_profile["split_grid"], "2x2")
            self.assertEqual(saved_profile["split_gap"], 8)
            self.assertEqual(
                saved_profile["split_positions"],
                ["clip.mp4=2,1"],
            )
            self.assertEqual(saved_profile["input_order"], [2, 3, 1])
            self.assertEqual(saved_profile["encoder_preset"], "fast")
            self.assertEqual(saved_profile["bitrate"], "5M")
            self.assertEqual(saved_profile["metadata_title"], "Profile title")
            self.assertEqual(saved_profile["brightness"], 0.1)
            self.assertEqual(saved_profile["file_color"], ["clip.mp4=contrast:1.2"])

    def test_picture_in_picture_profile_round_trips_and_can_be_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profile_directory = Path(directory) / "config"
            with (
                patch("video_merger.cli._PROFILE_DIRECTORY", profile_directory),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                saved = main(
                    [
                        "--save-profile",
                        "pip",
                        "--pip",
                        "--pip-position",
                        "20,10",
                        "--pip-size",
                        "160x90",
                        "--pip-margin",
                        "12",
                        "--pip-opacity",
                        "0.5",
                        "--pip-border",
                        "white",
                        "--pip-border-width",
                        "6",
                        "--brightness",
                        "0.1",
                        "--contrast",
                        "1.2",
                        "--saturation",
                        "1.4",
                        "--gamma",
                        "0.9",
                        "--hue",
                        "25",
                        "--file-color",
                        "overlay.mp4=brightness:-0.2,saturation:0.8",
                    ]
                )
                restored = main(
                    [
                        "--profile",
                        "pip",
                        "--save-profile",
                        "pip-copy",
                    ]
                )
                disabled = main(
                    [
                        "--profile",
                        "pip",
                        "--no-pip",
                        "--save-profile",
                        "pip-disabled",
                    ]
                )

            self.assertEqual(saved, 0)
            self.assertEqual(restored, 0)
            profile = json.loads(
                (profile_directory / "pip.json").read_text(encoding="utf-8")
            )
            copied = json.loads(
                (profile_directory / "pip-copy.json").read_text(encoding="utf-8")
            )
            self.assertEqual(profile, copied)
            self.assertTrue(profile["pip_mode"])
            self.assertEqual(profile["pip_position"], "20,10")
            self.assertEqual(profile["pip_size"], "160x90")
            self.assertEqual(profile["pip_margin"], 12)
            self.assertEqual(profile["pip_border"], "white")
            self.assertEqual(profile["pip_border_width"], 6)
            self.assertEqual(profile["brightness"], 0.1)
            self.assertEqual(profile["contrast"], 1.2)
            self.assertEqual(profile["saturation"], 1.4)
            self.assertEqual(profile["gamma"], 0.9)
            self.assertEqual(profile["hue"], 25)
            self.assertEqual(
                profile["file_color"],
                ["overlay.mp4=brightness:-0.2,saturation:0.8"],
            )
            self.assertEqual(disabled, 0)
            disabled_profile = json.loads(
                (profile_directory / "pip-disabled.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertFalse(disabled_profile["pip_mode"])
            self.assertIsNone(disabled_profile["pip_margin"])

    def test_invalid_picture_in_picture_values_cannot_be_saved_to_profile(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profile_directory = Path(directory) / "config"
            with (
                patch("video_merger.cli._PROFILE_DIRECTORY", profile_directory),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                result = main(
                    [
                        "--save-profile",
                        "invalid-pip",
                        "--pip",
                        "--pip-border-width",
                        "3",
                    ]
                )

            self.assertEqual(result, 1)
            self.assertFalse((profile_directory / "invalid-pip.json").exists())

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
                "--preset",
                "fast",
                "--bitrate",
                "5M",
                "--metadata-title",
                "Inspection report",
                "--brightness",
                "0.2",
                "--file-color",
                f"{second}=saturation:1.2",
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
            self.assertIn("Encoding preset: fast", report)
            self.assertIn("Video quality: target bitrate 5M", report)
            self.assertIn("Metadata title: Inspection report", report)
            self.assertIn("Color adjustment: brightness=0.2", report)
            self.assertIn(
                "Color adjustment: brightness=0.2, contrast=1, saturation=1.2",
                report,
            )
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
