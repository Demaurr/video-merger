from __future__ import annotations

import tempfile
import unittest
from tkinter import TclError
from pathlib import Path
from unittest.mock import patch

from video_merger.desktop.main import VideoMergerApp
from video_merger.desktop.options import (
    DEFAULT_FILE_SETTINGS,
    DEFAULT_STATE,
    load_desktop_profile,
    options_from_state,
    parse_time,
    save_desktop_profile,
)
from video_merger.media import VideoInfo
from video_merger.models import ColorAdjustment, MergeError


class DesktopOptionsTests(unittest.TestCase):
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


class DesktopTimestampTests(unittest.TestCase):
    def test_parses_seconds_and_clock_timestamps(self) -> None:
        self.assertEqual(parse_time("12.5"), 12.5)
        self.assertEqual(parse_time("02:03.5"), 123.5)
        self.assertEqual(parse_time("01:02:03.250"), 3723.25)

    def test_rejects_nonfinite_and_malformed_timestamps(self) -> None:
        for value in ("nan", "inf", "1:2:3:4", "not a time"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_time(value)


class DesktopLayoutUITests(unittest.TestCase):
    def setUp(self) -> None:
        try:
            self.app = VideoMergerApp()
        except TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")
        self.addCleanup(self.app.destroy)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.inputs = [root / f"video-{index}.mp4" for index in range(1, 5)]
        for path in self.inputs:
            path.touch()
        self.app.inputs = self.inputs.copy()
        self.app.file_settings = {
            str(path): dict(DEFAULT_FILE_SETTINGS) for path in self.inputs
        }
        self.app.video_info = {
            str(path): VideoInfo(path, 8 + index, 640, 360, True)
            for index, path in enumerate(self.inputs)
        }
        preview_patch = patch.object(self.app, "_ensure_layout_previews")
        preview_patch.start()
        self.addCleanup(preview_patch.stop)
        self.app._refresh_inputs()
        self.app.input_tree.selection_set(str(self.inputs[0]))
        self.app.selected_path = self.inputs[0]
        self.app.update()

    def test_split_canvas_swaps_tiles_and_pip_canvas_sets_geometry(self) -> None:
        self.app.variables["mode"].set("split")
        self.app.variables["split_grid"].set("2x2")
        self.app.update()
        self.assertEqual(len(self.app.layout_cells), 4)
        self.assertIn("1 × 4", self.app.grid_combo.cget("values"))
        self.app.grid_choice.set("1 × 4")
        self.app._grid_choice_changed()
        self.assertEqual(self.app.variables["split_grid"].get(), "1x4")
        self.app.variables["split_grid"].set("2x2")
        self.app.variables["split_gap"].set("5")
        self.app.update()
        self.assertEqual(len(self.app.layout_cells), 4)
        self.app.variables["split_gap"].set("0")
        self.app.update()

        source = next(cell for cell in self.app.layout_cells if cell["path"] == self.inputs[0])
        target = next(cell for cell in self.app.layout_cells if cell["row"] == 1 and cell["column"] == 1)
        source_x = int((source["bounds"][0] + source["bounds"][2]) / 2)
        source_y = int((source["bounds"][1] + source["bounds"][3]) / 2)
        target_x = int((target["bounds"][0] + target["bounds"][2]) / 2)
        target_y = int((target["bounds"][1] + target["bounds"][3]) / 2)
        self.app._layout_press(type("MouseEvent", (), {"x": source_x, "y": source_y})())
        self.app._layout_release(type("MouseEvent", (), {"x": target_x, "y": target_y})())
        self.assertEqual(self.app.file_settings[str(self.inputs[0])]["position"], "2,2")
        self.assertEqual(self.app.file_settings[str(self.inputs[3])]["position"], "1,1")

        self.app.inputs = self.inputs[:2]
        self.app.file_settings = {
            str(path): self.app.file_settings[str(path)] for path in self.app.inputs
        }
        self.app.video_info = {
            str(path): self.app.video_info[str(path)] for path in self.app.inputs
        }
        self.app._refresh_inputs()
        self.app.variables["mode"].set("pip")
        self.app.variables["pip_size"].set("160x90")
        self.app.variables["pip_position"].set("")
        self.app.update()
        overlay = self.app.layout_tiles[0]
        left, top, right, bottom = overlay["bounds"]
        event = lambda x, y: type("MouseEvent", (), {"x": x, "y": y})()
        self.app._layout_press(event(int((left + right) / 2), int((top + bottom) / 2)))
        self.app._layout_release(event(int((left + right) / 2 - 40), int((top + bottom) / 2 - 20)))
        position = self.app.variables["pip_position"].get()
        self.assertTrue(position)
        self.assertTrue(all(int(value) % 2 == 0 for value in position.split(",")))

        self.app.update()
        overlay = self.app.layout_tiles[0]
        _left, _top, right, bottom = overlay["bounds"]
        self.app._layout_press(event(int(right - 1), int(bottom - 1)))
        self.app._layout_release(event(int(right + 20), int(bottom + 10)))
        size = self.app.variables["pip_size"].get()
        self.assertTrue(all(int(value) % 2 == 0 for value in size.split("x")))

        self.app.variables["pip_main"].set(str(self.inputs[1]))
        self.app.variables["pip_overlay"].set(str(self.inputs[0]))
        options, merge_inputs, _output, _import_plan, _export_plan = (
            self.app._options_and_paths()
        )
        self.assertTrue(options.pip_mode)
        self.assertEqual(merge_inputs, [self.inputs[1], self.inputs[0]])
        self.assertEqual(options.split_positions, {})
        self.assertEqual(options.pip_position, tuple(map(int, position.split(","))))
        self.assertEqual(options.pip_size, tuple(map(int, size.split("x"))))

    def test_split_resolution_orientation_presets(self) -> None:
        self.app.variables["mode"].set("split")
        self.app.resolution_preset.set("Auto")
        self.app.orientation_choice.set("Source")
        self.app._apply_resolution_selection()
        self.assertEqual(self.app.variables["resolution"].get(), "")

        self.app.orientation_choice.set("Portrait")
        self.app._orientation_choice_changed()
        self.assertEqual(self.app.variables["resolution"].get(), "360x640")

        self.app.resolution_preset.set("720p")
        self.app._resolution_choice_changed()
        self.assertEqual(self.app.variables["resolution"].get(), "720x1280")

        self.app.orientation_choice.set("Square")
        self.app._orientation_choice_changed()
        self.assertEqual(self.app.variables["resolution"].get(), "720x720")

    def test_interleave_timeline_uses_multi_trim_and_refreshes(self) -> None:
        first_settings = self.app.file_settings[str(self.inputs[0])]
        first_settings["trim"] = "1:3;5:7"
        self.app._populate_trim_ranges(first_settings["trim"])
        self.app._save_selected_settings()
        self.app.variables["mode"].set("interleave")
        self.app.update()

        options, _inputs, _output, _import_plan, _export_plan = (
            self.app._options_and_paths()
        )
        self.assertEqual(
            options.file_trims[self.inputs[0].resolve()],
            ((1.0, 3.0), (5.0, 7.0)),
        )
        self.assertTrue(self.app.timeline_schedule)
        original_order = [
            segment.source_index for segment in self.app.timeline_schedule
        ]
        self.assertGreater(len(original_order), 1)

        self.app._render_interleave_timeline()
        first_left, first_right, _ = self.app.timeline_segment_bounds[0]
        last_left, last_right, _ = self.app.timeline_segment_bounds[-1]
        event = lambda x: type("MouseEvent", (), {"x": x})()
        self.app._timeline_press(event(int((first_left + first_right) / 2)))
        self.app._timeline_motion(event(int((last_left + last_right) / 2)))
        self.app._timeline_release(event(int((last_left + last_right) / 2)))
        self.assertTrue(self.app.timeline_manual)
        self.assertNotEqual(
            [segment.source_index for segment in self.app.timeline_schedule],
            original_order,
        )

        options, inputs, output, import_plan, _export_plan = (
            self.app._options_and_paths()
        )
        schedule = tuple(self.app.timeline_schedule)
        with patch(
            "video_merger.desktop.main._format_merge_info",
            return_value="Resolved schedule details",
        ) as format_info:
            self.app._inspect_worker(
                options,
                inputs,
                output,
                import_plan,
                schedule,
            )
        format_info.assert_called_once()
        self.assertIs(format_info.call_args.args[6], schedule)
        kind, report = self.app.events.get_nowait()
        self.assertEqual(kind, "info_done")
        self.assertEqual(report, "Resolved schedule details")

        old_signature = self.app.timeline_signature
        self.app.variables["interval"].set("4")
        self.app.update()
        self.assertNotEqual(self.app.timeline_signature, old_signature)
        self.assertFalse(self.app.timeline_manual)


if __name__ == "__main__":
    unittest.main()
