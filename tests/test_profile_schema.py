from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from video_merger.cli import PROFILE_SCHEMA_VERSION, _load_profile, build_parser, main
from video_merger.models import MergeError


class ProfileSchemaTests(unittest.TestCase):
    def setUp(self) -> None:
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        Path("config").mkdir()

    def tearDown(self) -> None:
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def write(self, name: str, document: dict) -> None:
        Path("config", f"{name}.json").write_text(json.dumps(document), encoding="utf-8")

    def load(self, name: str) -> dict:
        return _load_profile(build_parser(), name)

    def test_saved_profiles_carry_the_schema_version(self) -> None:
        self.assertEqual(main(["--interval", "3", "--save-profile", "fresh", "a.mp4", "b.mp4"]), 0)
        saved = json.loads(Path("config", "fresh.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["schema_version"], PROFILE_SCHEMA_VERSION)
        self.assertEqual(self.load("fresh")["interval"], 3.0)

    def test_profiles_saved_before_versioning_still_load(self) -> None:
        self.write("legacy", {"interval": 4.0, "split_order": [2, 1]})  # no schema_version
        loaded = self.load("legacy")
        self.assertEqual(loaded["interval"], 4.0)
        self.assertEqual(loaded["input_order"], (2, 1))

    def test_newer_profiles_are_rejected_with_a_clear_message(self) -> None:
        self.write("future", {"schema_version": PROFILE_SCHEMA_VERSION + 1, "interval": 2.0,
                              "some_new_setting": True})
        with self.assertRaises(MergeError) as caught:
            self.load("future")
        message = str(caught.exception)
        self.assertIn("schema version", message)
        self.assertIn("Update video-merger", message)
        self.assertNotIn("Unknown profile setting", message)

    def test_invalid_schema_versions_are_rejected(self) -> None:
        for bad in ("1", True, -1, 1.0, None):
            with self.subTest(version=bad):
                self.write("bad", {"schema_version": bad, "interval": 2.0})
                with self.assertRaises(MergeError):
                    self.load("bad")

    def test_unknown_settings_in_current_version_are_still_rejected(self) -> None:
        self.write("typo", {"schema_version": PROFILE_SCHEMA_VERSION, "intervall": 2.0})
        with self.assertRaises(MergeError):
            self.load("typo")


if __name__ == "__main__":
    unittest.main()
