from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from video_merger.gui.options import (
    DEFAULT_FILE_SETTINGS,
    DEFAULT_STATE,
    load_desktop_profile,
    options_from_state,
    parse_time,
    save_desktop_profile,
)
from video_merger.models import ColorAdjustment, MergeError


class OptionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.inputs = [Path("first.mp4"), Path("second.mp4")]
        self.paths = [path.resolve() for path in self.inputs]

    def test_builds_interleave_options_with_per_video_settings(self) -> None:
        first_settings = {
            **DEFAULT_FILE_SETTINGS,
            "interval": "1.5",
            "speed": "1.25",
            "weight": "",
            "trim": "0:5;10:15",
            "position": "",
            "color_brightness": "0.2",
        }
        state = {
            **DEFAULT_STATE,
            "strategy": "round-robin",
            "input_order": "2,1",
            "metadata_title": "My render",
        }
        options = options_from_state(
            self.inputs,
            state,
            {str(self.paths[0]): first_settings},
        )

        self.assertEqual(options.input_order, (2, 1))
        self.assertEqual(options.file_intervals[self.paths[0]], 1.5)
        self.assertEqual(options.file_speeds[self.paths[0]], 1.25)
        self.assertEqual(
            options.file_trims[self.paths[0]],
            ((0.0, 5.0), (10.0, 15.0)),
        )
        self.assertEqual(
            options.file_color_adjustments[self.paths[0]],
            {"brightness": 0.2},
        )
        self.assertEqual(options.metadata_title, "My render")

    def test_builds_split_and_pip_options(self) -> None:
        split_state = {
            **DEFAULT_STATE,
            "mode": "split",
            "split_grid": "2x1",
            "split_gap": "8",
        }
        per_video = {
            str(self.paths[1]): {
                **DEFAULT_FILE_SETTINGS,
                "position": "1,2",
            }
        }
        split = options_from_state(self.inputs, split_state, per_video)
        self.assertTrue(split.split_screen)
        self.assertEqual(split.split_grid, (2, 1))
        self.assertEqual(split.split_gap, 8)
        self.assertEqual(split.split_positions[self.paths[1]], (1, 2))

        pip = options_from_state(
            self.inputs,
            {
                **DEFAULT_STATE,
                "mode": "pip",
                "pip_position": "16,24",
                "pip_size": "320x180",
                "pip_opacity": "0.7",
                "pip_border": "white",
                "pip_border_width": "4",
            },
        )
        self.assertTrue(pip.pip_mode)
        self.assertEqual(pip.pip_position, (16, 24))
        self.assertEqual(pip.pip_size, (320, 180))
        self.assertEqual(pip.pip_opacity, 0.7)
        self.assertEqual(pip.pip_border_color, "white")
        self.assertEqual(pip.pip_border_width, 4)

    def test_global_color_adjustments_and_audio_options_are_preserved(self) -> None:
        options = options_from_state(
            self.inputs,
            {
                **DEFAULT_STATE,
                "brightness": "0.1",
                "contrast": "1.2",
                "saturation": "0.8",
                "gamma": "1.1",
                "hue": "15",
                "audio_volume": "0.75",
                "background_audio_volume": "0.4",
                "audio_start": "3",
                "audio_delay": "0.5",
                "fade_in": "1",
                "audio_fade_out": "2",
                "audio_mode": "mix",
                "audio_track": "music.wav",
            },
        )
        self.assertEqual(
            options.color_adjustment,
            ColorAdjustment(0.1, 1.2, 0.8, 1.1, 15),
        )
        self.assertEqual(options.audio_volume, 0.75)
        self.assertEqual(options.background_audio_volume, 0.4)
        self.assertEqual(options.audio_start, 3)
        self.assertEqual(options.audio_delay, 0.5)
        self.assertEqual(options.fade_in, 1)
        self.assertEqual(options.audio_fade_out, 2)
        self.assertEqual(options.audio_mode.value, "mix")

    def test_rejects_invalid_mode_combinations_and_order(self) -> None:
        with self.assertRaisesRegex(MergeError, "weights require"):
            options_from_state(
                self.inputs,
                {**DEFAULT_STATE, "strategy": "round-robin"},
                {
                    str(self.paths[0]): {
                        **DEFAULT_FILE_SETTINGS,
                        "weight": "2",
                    }
                },
            )
        with self.assertRaisesRegex(MergeError, "PiP settings require"):
            options_from_state(
                self.inputs,
                {**DEFAULT_STATE, "pip_position": "2,2"},
            )
        with self.assertRaises(MergeError):
            options_from_state(
                self.inputs,
                {**DEFAULT_STATE, "input_order": "1,1"},
            )
        with self.assertRaisesRegex(MergeError, "either an external audio track"):
            options_from_state(
                self.inputs,
                {
                    **DEFAULT_STATE,
                    "audio_track": "music.wav",
                    "audio_from_video": str(self.inputs[0]),
                },
            )

    def test_desktop_profile_round_trips_inputs_and_every_setting(self) -> None:
        state = {
            **DEFAULT_STATE,
            "mode": "pip",
            "pip_position": "20,30",
            "pip_opacity": "0.85",
            "audio_volume": "0.6",
            "metadata_title": "Reusable",
            "preview": True,
        }
        file_settings = {
            str(self.paths[0]): {
                **DEFAULT_FILE_SETTINGS,
                "speed": "1.5",
                "color_hue": "25",
            }
        }
        with tempfile.TemporaryDirectory() as temporary:
            profile_path = save_desktop_profile(
                "test-profile",
                self.inputs,
                state,
                file_settings,
                Path(temporary),
            )
            inputs, loaded_state, loaded_file_settings = load_desktop_profile(
                profile_path
            )

        self.assertEqual(inputs, self.inputs)
        self.assertEqual(loaded_state, state)
        self.assertEqual(loaded_file_settings, file_settings)

    def test_rejects_unknown_profile_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "bad.json"
            path.write_text(
                '{"format":"video-merger-desktop-profile","version":1,'
                '"inputs":[],"state":{"unexpected":true},"file_settings":{}}',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(MergeError, "unknown settings"):
                load_desktop_profile(path)

    def test_legacy_profile_marks_saved_resolution_as_custom(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "legacy.json"
            path.write_text(
                '{"format":"video-merger-desktop-profile","version":1,'
                '"inputs":[],"state":{"resolution":"1920x1080"},'
                '"file_settings":{}}',
                encoding="utf-8",
            )
            _inputs, state, _file_settings = load_desktop_profile(path)

        self.assertEqual(state["resolution_preset"], "Custom")


class TimestampTests(unittest.TestCase):
    def test_parses_seconds_and_clock_timestamps(self) -> None:
        self.assertEqual(parse_time("12.5"), 12.5)
        self.assertEqual(parse_time("02:03.5"), 123.5)
        self.assertEqual(parse_time("01:02:03.250"), 3723.25)

    def test_rejects_nonfinite_and_malformed_timestamps(self) -> None:
        for value in ("nan", "inf", "1:2:3:4", "not a time"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_time(value)
