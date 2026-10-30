from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from video_merger.merge import MergeError, Segment
from video_merger.schedule_plan import (
    PLAN_FORMAT,
    PLAN_VERSION,
    load_schedule_plan,
    save_schedule_plan,
)


class SchedulePlanTests(unittest.TestCase):
    def test_round_trips_absolute_inputs_and_ordered_segments(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inputs = (root / "first.mp4", root / "second.mp4")
            plan_path = root / "schedule.json"
            segments = (
                Segment(1, 0.5, 1.25, 1.5),
                Segment(0, 3, 0.75),
            )

            save_schedule_plan(plan_path, inputs, segments)
            plan = load_schedule_plan(plan_path)

            self.assertEqual(plan.inputs, tuple(path.resolve() for path in inputs))
            self.assertEqual(plan.segments, segments)

    def test_refuses_to_replace_plan_without_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan_path = root / "schedule.json"
            inputs = (root / "first.mp4", root / "second.mp4")
            plan_path.write_text("existing", encoding="utf-8")

            with self.assertRaisesRegex(MergeError, "already exists"):
                save_schedule_plan(plan_path, inputs, (Segment(0, 0, 1),))
            self.assertEqual(plan_path.read_text(encoding="utf-8"), "existing")

    def test_rejects_plan_with_unsupported_version(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            plan_path = Path(directory) / "schedule.json"
            plan_path.write_text(
                json.dumps(
                    {
                        "format": PLAN_FORMAT,
                        "version": PLAN_VERSION + 1,
                        "inputs": ["first.mp4", "second.mp4"],
                        "segments": [{"source_index": 0, "start": 0, "duration": 1, "speed": 1}],
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(MergeError, "Unsupported schedule plan version"):
                load_schedule_plan(plan_path)

    def test_rejects_invalid_plan_segment_values(self) -> None:
        invalid_segments = (
            {"source_index": 2, "start": 0, "duration": 1, "speed": 1},
            {"source_index": 0, "start": -1, "duration": 1, "speed": 1},
            {"source_index": 0, "start": 0, "duration": 0, "speed": 1},
            {"source_index": 0, "start": 0, "duration": 1, "speed": float("inf")},
        )
        with tempfile.TemporaryDirectory() as directory:
            plan_path = Path(directory) / "schedule.json"
            for segment in invalid_segments:
                with self.subTest(segment=segment):
                    plan_path.write_text(
                        json.dumps(
                            {
                                "format": PLAN_FORMAT,
                                "version": PLAN_VERSION,
                                "inputs": ["first.mp4", "second.mp4"],
                                "segments": [segment],
                            }
                        ),
                        encoding="utf-8",
                    )

                    with self.assertRaises(MergeError):
                        load_schedule_plan(plan_path)

    def test_rejects_truncated_or_non_json_plan(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            plan_path = Path(directory) / "schedule.json"
            plan_path.write_text("{", encoding="utf-8")

            with self.assertRaisesRegex(MergeError, "Could not read schedule plan"):
                load_schedule_plan(plan_path)
