from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from video_merger.desktop.options import DEFAULT_FILE_SETTINGS, DEFAULT_STATE
from video_merger.gui.cli_profile import (
    build_cli_argv,
    list_cli_profiles,
    load_cli_profile,
    save_cli_profile,
)
from video_merger.gui.job import CutClip
from video_merger.models import MergeError


class CliProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        root = Path(self._tmp.name)
        self.a, self.b = (root / "a.mp4").resolve(), (root / "b.mp4").resolve()
        self.files = {str(p): dict(DEFAULT_FILE_SETTINGS) for p in (self.a, self.b)}

    def tearDown(self) -> None:
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def state(self, **values):
        return {**DEFAULT_STATE, **values}

    def test_interleave_round_trip(self) -> None:
        self.files[str(self.a)].update(interval="3", trim="1:4;6:8", color_hue="10")
        state = self.state(interval="1.5", strategy="random", speed="1.25", brightness="0.1",
                           fade_out="2", output="out.mp4", encoder_preset="fast")
        save_cli_profile("t1", [self.a, self.b], state, self.files)
        self.assertIn("t1", list_cli_profiles())
        session = load_cli_profile("t1")
        self.assertEqual(session.inputs, [self.a, self.b])
        self.assertEqual(session.state["mode"], "interleave")
        self.assertEqual(session.state["interval"], "1.5")
        self.assertEqual(session.state["strategy"], "random")
        self.assertEqual(session.state["speed"], "1.25")
        self.assertEqual(session.state["encoder_preset"], "fast")
        self.assertEqual(session.file_settings[str(self.a)]["interval"], "3")
        self.assertEqual(session.file_settings[str(self.a)]["trim"], "1:4;6:8")
        self.assertEqual(session.file_settings[str(self.a)]["color_hue"], "10")

    def test_pip_keeps_roles(self) -> None:
        state = self.state(mode="pip", pip_main=str(self.b), pip_overlay=str(self.a),
                           pip_position="10,20", pip_size="160x90", pip_border="#ff0000")
        save_cli_profile("pip", [self.a, self.b], state, self.files)
        session = load_cli_profile("pip")
        self.assertEqual(session.state["mode"], "pip")
        self.assertEqual(session.inputs, [self.b, self.a])
        self.assertEqual(session.state["pip_main"], str(self.b))
        self.assertEqual(session.state["pip_position"], "10,20")
        self.assertEqual(session.state["pip_size"], "160x90")

    def test_split_round_trip(self) -> None:
        self.files[str(self.b)]["position"] = "1,2"
        state = self.state(mode="split", split_grid="2x1", split_gap="4", fit="crop")
        save_cli_profile("sp", [self.a, self.b], state, self.files)
        session = load_cli_profile("sp")
        self.assertEqual(session.state["mode"], "split")
        self.assertEqual(session.state["split_grid"], "2x1")
        self.assertEqual(session.state["split_gap"], "4")
        self.assertEqual(session.file_settings[str(self.b)]["position"], "1,2")

    def test_cut_list_round_trip(self) -> None:
        cuts = [CutClip(self.a, 0, 10), CutClip(self.b, 10, 23, 2.0), CutClip(self.a, 30, 31)]
        save_cli_profile("cuts", [], self.state(), self.files, cuts, cut_mode=True)
        session = load_cli_profile("cuts")
        self.assertEqual([(c.path, c.start, c.end, c.speed) for c in session.cuts],
                         [(self.a, 0.0, 10.0, 1.0), (self.b, 10.0, 23.0, 2.0), (self.a, 30.0, 31.0, 1.0)])

    def test_audio_and_flags(self) -> None:
        music = Path(self._tmp.name) / "m.mp3"
        state = self.state(audio_track=str(music), audio_mode="mix", audio_volume="0.8",
                           background_audio_volume="0.5", audio_start="3", overwrite=True)
        save_cli_profile("au", [self.a, self.b], state, self.files)
        session = load_cli_profile("au")
        self.assertEqual(session.state["audio_track"], str(music))
        self.assertEqual(session.state["audio_mode"], "mix")
        self.assertEqual(session.state["audio_volume"], "0.8")
        self.assertEqual(session.state["background_audio_volume"], "0.5")
        self.assertEqual(session.state["audio_start"], "3")
        self.assertTrue(session.state["overwrite"])

    def test_invalid_profile_name_and_values(self) -> None:
        with self.assertRaises(MergeError):
            save_cli_profile("bad name!", [self.a, self.b], self.state(), self.files)
        with self.assertRaises(MergeError):
            save_cli_profile("x", [self.a, self.b], self.state(interval="-1"), self.files)

    def test_argv_is_minimal_for_defaults(self) -> None:
        argv = build_cli_argv([self.a, self.b], self.state(), self.files)
        self.assertEqual(argv, ["-o", "merged.mp4", str(self.a), str(self.b)])


if __name__ == "__main__":
    unittest.main()
