"""Regression tests for logic errors found in review.

Each test names the behaviour it protects; the ones that render need FFmpeg.
"""

from __future__ import annotations

import contextlib
import io
import os
import random
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.media_tools import make_clip
from video_merger import MergeOptions, VideoInfo, VideoMerger, build_schedule, probe_video
from video_merger.cli import main
from video_merger.gui.options import DEFAULT_FILE_SETTINGS, DEFAULT_STATE
from video_merger.gui.cli_profile import build_cli_argv
from video_merger.gui.job import CutClip, prepare_job
from video_merger.models import MIN_SECTION_SECONDS, InterleaveStrategy
from video_merger.schedule_plan import _publish_file

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _videos(*durations: float) -> list[VideoInfo]:
    return [
        VideoInfo(Path(f"v{index}.mp4"), duration, 640, 360, True)
        for index, duration in enumerate(durations)
    ]


class SectionCountTests(unittest.TestCase):
    """A length that is an exact multiple of the interval must not leave a
    zero-length section behind (2.1 / 0.7 is 3.0000000000000004 in floats)."""

    def test_exact_multiples_do_not_create_sliver_sections(self) -> None:
        for duration, interval in ((2.1, 0.7), (0.9, 0.3), (140.4, 0.6), (375.519, 1.763)):
            with self.subTest(duration=duration, interval=interval):
                segments = build_schedule(_videos(duration, duration), interval)
                self.assertEqual(len(segments), 2 * round(duration / interval))
                self.assertGreater(
                    min(segment.duration for segment in segments), interval / 2
                )
                self.assertAlmostEqual(
                    sum(segment.duration for segment in segments), 2 * duration, places=6
                )

    def test_a_real_remainder_is_still_kept(self) -> None:
        segments = build_schedule(_videos(2.5, 2.5), 1.0)
        self.assertEqual(len(segments), 6)
        self.assertAlmostEqual(segments[-1].duration, 0.5)

    def test_every_strategy_avoids_slivers(self) -> None:
        generator = random.Random(7)
        for strategy in InterleaveStrategy:
            for _ in range(300):
                interval = round(generator.uniform(0.2, 4), 1)
                videos = _videos(
                    round(generator.randint(1, 60) * interval, 6),
                    round(generator.uniform(3, 90), 1),
                )
                segments = build_schedule(videos, interval, strategy=strategy)
                self.assertGreaterEqual(
                    min(segment.duration for segment in segments),
                    MIN_SECTION_SECONDS,
                    (strategy, interval, [video.duration for video in videos]),
                )

    @unittest.skipUnless(HAVE_FFMPEG, "needs FFmpeg")
    def test_trim_that_is_a_multiple_of_the_interval_renders(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            first = make_clip(Path(folder, "a.mp4"), 6)
            second = make_clip(Path(folder, "b.mp4"), 6)
            output = Path(folder, "out.mp4")
            options = MergeOptions(
                default_interval=0.7,
                file_trims={first: (0, 2.1), second: (0, 2.1)},
            )
            VideoMerger(options).merge([first, second], output)
            self.assertAlmostEqual(probe_video(output).duration, 4.2, delta=0.1)


class PublishFileTests(unittest.TestCase):
    """Drives that cannot hard-link (FAT/exFAT) must still receive the output."""

    def test_falls_back_to_a_move_when_hard_links_are_unsupported(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            temporary, destination = Path(folder, "t.tmp"), Path(folder, "out.mp4")
            temporary.write_text("data")
            with patch("os.link", side_effect=OSError("hard links not supported")):
                _publish_file(temporary, destination, overwrite=False)
            self.assertEqual(destination.read_text(), "data")
            self.assertFalse(temporary.exists())

    def test_fallback_never_replaces_an_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            temporary, destination = Path(folder, "t.tmp"), Path(folder, "out.mp4")
            temporary.write_text("new")
            destination.write_text("old")
            with patch("os.link", side_effect=OSError("hard links not supported")):
                with self.assertRaises(FileExistsError):
                    _publish_file(temporary, destination, overwrite=False)
            self.assertEqual(destination.read_text(), "old")


class PreviewLayoutTests(unittest.TestCase):
    """Pixel settings are given for the full-size output; a preview shrinks the
    canvas, so they have to shrink with it."""

    def test_pixel_measurements_scale_with_the_preview(self) -> None:
        options = MergeOptions(
            pip_mode=True,
            pip_position=(1420, 790),
            pip_size=(480, 270),
            pip_margin=20,
            pip_border_width=8,
        )
        scaled = options.scaled_layout(0.25)
        self.assertEqual(scaled.pip_position, (354, 196))
        self.assertEqual(scaled.pip_size, (120, 66))
        self.assertEqual(scaled.pip_margin, 4)
        self.assertEqual(scaled.pip_border_width, 2)
        self.assertIs(options.scaled_layout(1), options)
        self.assertEqual(
            MergeOptions(split_screen=True, split_gap=40).scaled_layout(0.25).split_gap, 10
        )

    @unittest.skipUnless(HAVE_FFMPEG, "needs FFmpeg")
    def test_pip_preview_with_full_size_geometry_renders(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            background = make_clip(Path(folder, "a.mp4"), 2, size="1280x720")
            overlay = make_clip(Path(folder, "b.mp4"), 2)
            options = MergeOptions(
                pip_mode=True,
                pip_position=(900, 500),
                pip_size=(320, 180),
                preview=True,
            )
            VideoMerger(options).merge([background, overlay], Path(folder, "out.mp4"))
            preview = probe_video(Path(folder, "out_preview.mp4"))
            self.assertEqual((preview.width, preview.height), (480, 270))


class ProfileOverrideTests(unittest.TestCase):
    """Options typed on the command line win over the loaded profile."""

    def setUp(self) -> None:
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self) -> None:
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def save(self, name: str, *arguments: str) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["a.mp4", "b.mp4", *arguments, "--save-profile", name]), 0)

    def resave(self, profile: str, *arguments: str) -> dict:
        """Apply ``arguments`` on top of ``profile`` and return the effective settings."""
        import json

        errors = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
            code = main(["--profile", profile, *arguments, "--save-profile", "result"])
        self.assertEqual(code, 0, errors.getvalue())
        return json.loads(Path("config", "result.json").read_text(encoding="utf-8"))

    def test_no_audio_overrides_a_profile_audio_track(self) -> None:
        self.save("music", "--audio-from", "song.mp3", "--audio-volume", "0.5")
        result = self.resave("music", "--no-audio")
        self.assertTrue(result["no_audio"])
        self.assertIsNone(result["audio_track"])
        self.assertIsNone(result["audio_volume"])

    def test_audio_source_overrides_a_profile_no_audio(self) -> None:
        self.save("silent", "--no-audio")
        result = self.resave("silent", "--audio-from", "song.mp3")
        self.assertFalse(result["no_audio"])
        self.assertEqual(result["audio_track"], "song.mp3")

    def test_one_audio_source_replaces_the_other(self) -> None:
        self.save("music", "--audio-from", "song.mp3")
        result = self.resave("music", "--audio-from-video", "a.mp4")
        self.assertIsNone(result["audio_track"])
        self.assertEqual(result["audio_from_video"], "a.mp4")

    def test_no_split_drops_the_profile_split_layout(self) -> None:
        self.save("grid", "--grid", "2x1", "--gap", "4", "--position", "a.mp4=1,2")
        result = self.resave("grid", "--no-split")
        self.assertFalse(result["split_screen"])
        self.assertEqual(result["split_gap"], 0)
        self.assertEqual(result["split_positions"], [])


class GuiJobTests(unittest.TestCase):
    """Settings whose controls are hidden in the current state must not break
    the job with an error the user cannot act on."""

    def setUp(self) -> None:
        self.inputs = [Path("a.mp4").resolve(), Path("b.mp4").resolve()]
        self.files = {str(path): dict(DEFAULT_FILE_SETTINGS) for path in self.inputs}

    def job(self, **state):
        return prepare_job(self.inputs, {**DEFAULT_STATE, **state}, self.files)

    def test_stale_weight_is_ignored_outside_the_weighted_strategy(self) -> None:
        self.files[str(self.inputs[0])]["weight"] = "3"
        self.assertEqual(dict(self.job(strategy="round-robin").options.file_weights), {})
        self.assertEqual(
            dict(self.job(strategy="weighted").options.file_weights), {self.inputs[0]: 3.0}
        )

    def test_stale_background_audio_settings_are_ignored_without_a_source(self) -> None:
        options = self.job(background_audio_volume="0.5", audio_delay="2").options
        self.assertEqual(options.background_audio_volume, 1.0)
        self.assertEqual(options.audio_delay, 0.0)

    def test_silent_output_ignores_the_audio_source(self) -> None:
        options = self.job(no_audio=True, audio_track="song.mp3", audio_start="3").options
        self.assertTrue(options.no_audio)
        self.assertIsNone(options.audio_track)

    def test_import_plan_is_ignored_outside_interleave_mode(self) -> None:
        self.assertIsNone(self.job(mode="split", import_plan="plan.json").import_plan)
        self.assertEqual(
            self.job(mode="interleave", import_plan="plan.json").import_plan, Path("plan.json")
        )


class GuiCliExportTests(unittest.TestCase):
    """The exported command line must be one the CLI accepts and renders alike."""

    def setUp(self) -> None:
        self.paths = [Path(name).resolve() for name in ("a.mp4", "b.mp4", "c.mp4")]
        self.files = {str(path): dict(DEFAULT_FILE_SETTINGS) for path in self.paths}

    def argv(self, cuts=None, cut_mode=False, **state) -> list[str]:
        return build_cli_argv(
            self.paths, {**DEFAULT_STATE, **state}, self.files, cuts, cut_mode
        )

    def test_videos_outside_the_pip_pair_carry_no_options(self) -> None:
        self.files[str(self.paths[2])]["speed"] = "2"
        argv = self.argv(
            mode="pip", pip_main=str(self.paths[0]), pip_overlay=str(self.paths[1]),
            export_plan="plan.json",
        )
        self.assertNotIn("--file-speed", argv)
        self.assertNotIn("--export-plan", argv)

    def test_schedule_options_are_left_out_next_to_an_imported_plan(self) -> None:
        self.files[str(self.paths[0])].update(interval="3", trim="1:2", speed="2")
        argv = self.argv(import_plan="plan.json", interval="5", speed="1.5", strategy="random")
        self.assertIn("--import-plan", argv)
        for flag in ("-i", "--speed", "--strategy", "--file-interval", "--trim", "--file-speed"):
            self.assertNotIn(flag, argv)

    def test_background_audio_settings_follow_a_video_source(self) -> None:
        argv = self.argv(audio_from_video=str(self.paths[0]), audio_delay="2")
        self.assertEqual(argv[argv.index("--audio-delay") + 1], "2")

    def test_clip_times_keep_their_precision(self) -> None:
        cuts = [
            CutClip(self.paths[0], 1234.5678, 3725.4375),
            CutClip(self.paths[1], 0.0, 2.0),
        ]
        argv = self.argv(cuts, cut_mode=True)
        self.assertIn(f"{self.paths[0]}=1234.5678:3725.4375@1", argv)
        self.assertIn(f"{self.paths[1]}=0:2@1", argv)


@unittest.skipUnless(HAVE_FFMPEG, "needs FFmpeg")
class GuiRenderWorkerTests(unittest.TestCase):
    def test_custom_input_order_renders_with_the_timeline_schedule(self) -> None:
        """The GUI always renders interleave jobs from its timeline schedule;
        a custom input order used to make the engine reject every render."""
        try:
            from PySide6.QtCore import QCoreApplication

            from video_merger.gui.job import interleave_schedule
            from video_merger.gui.workers import RenderWorker
        except ImportError:
            self.skipTest("needs PySide6")
        app = QCoreApplication.instance() or QCoreApplication([])
        with tempfile.TemporaryDirectory() as folder:
            first = make_clip(Path(folder, "a.mp4"), 2).resolve()
            second = make_clip(Path(folder, "b.mp4"), 2).resolve()
            files = {str(path): dict(DEFAULT_FILE_SETTINGS) for path in (first, second)}
            state = {
                **DEFAULT_STATE,
                "input_order": "2,1",
                "interval": "1",
                "output": str(Path(folder, "out.mp4")),
            }
            job = prepare_job([first, second], state, files)
            schedule = interleave_schedule(
                job, {path: probe_video(path) for path in (first, second)}
            )
            self.assertEqual(schedule[0].source_index, 1)
            failures: list[str] = []
            worker = RenderWorker(job, schedule)
            worker.failed.connect(failures.append)
            worker.run()
            app.processEvents()
            self.assertEqual(failures, [])
            self.assertAlmostEqual(probe_video(job.output).duration, 4.0, delta=0.1)


class DesktopProfileFormatTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.folder = Path(self._tmp.name)

    def test_cut_list_and_timeline_order_round_trip(self) -> None:
        from video_merger.gui.options import load_desktop_session, save_desktop_profile

        a, b = Path("a.mp4"), Path("b.mp4")
        path = save_desktop_profile(
            "full", [a, b], DEFAULT_STATE, {}, self.folder,
            cut_mode=True,
            cuts=[(a, 1234.5678, 3725.4375, 1.0), (b, 0.0, 2.0, 2.0)],
            schedule=[(1, 0.0, 2.0, 1.0), (0, 2.0, 1.5, 1.0)],
        )
        session = load_desktop_session(path)
        self.assertTrue(session.cut_mode)
        self.assertEqual(session.cuts, [(a, 1234.5678, 3725.4375, 1.0), (b, 0.0, 2.0, 2.0)])
        self.assertEqual(session.schedule, [(1, 0.0, 2.0, 1.0), (0, 2.0, 1.5, 1.0)])

    def test_profiles_written_by_version_one_still_load(self) -> None:
        from video_merger.gui.options import load_desktop_profile

        path = self.folder / "old.json"
        path.write_text(
            '{"format":"video-merger-desktop-profile","version":1,'
            '"inputs":["a.mp4","b.mp4"],"state":{"interval":"3"},"file_settings":{}}',
            encoding="utf-8",
        )
        inputs, state, _ = load_desktop_profile(path)
        self.assertEqual(inputs, [Path("a.mp4"), Path("b.mp4")])
        self.assertEqual(state["interval"], "3")

    def test_invalid_cuts_and_timeline_are_rejected(self) -> None:
        from video_merger.gui.options import load_desktop_session
        from video_merger.models import MergeError

        head = '{"format":"video-merger-desktop-profile","version":2,"inputs":["a.mp4","b.mp4"],'
        tail = '"state":{},"file_settings":{}}'
        for extra in (
            '"cuts":[{"path":"a.mp4","start":3,"end":1}],',
            '"cuts":[{"path":"a.mp4","start":0,"end":"x"}],',
            '"schedule":[{"source_index":5,"start":0,"duration":1}],',
            '"schedule":[{"source_index":0,"start":0,"duration":0}],',
        ):
            with self.subTest(extra=extra):
                path = self.folder / "bad.json"
                path.write_text(head + extra + tail, encoding="utf-8")
                with self.assertRaises(MergeError):
                    load_desktop_session(path)


class FilterScriptOptionTests(unittest.TestCase):
    """FFmpeg 7 deprecates -filter_complex_script in favour of -/filter_complex."""

    def probe(self, **run_result):
        from video_merger.engine import _filter_script_option

        _filter_script_option.cache_clear()
        with patch("video_merger.engine.subprocess.run", **run_result):
            return _filter_script_option("ffmpeg")

    def test_new_builds_use_the_non_deprecated_option(self) -> None:
        from types import SimpleNamespace

        result = SimpleNamespace(stderr="Error reading the value for option 'filter_complex'")
        self.assertEqual(self.probe(return_value=result), ("-/filter_complex",))

    def test_old_builds_keep_the_legacy_option(self) -> None:
        from types import SimpleNamespace

        result = SimpleNamespace(stderr="Unrecognized option '/filter_complex'.")
        self.assertEqual(self.probe(return_value=result), ("-filter_complex_script",))

    def test_an_unrunnable_ffmpeg_falls_back_to_the_legacy_option(self) -> None:
        self.assertEqual(self.probe(side_effect=OSError("nope")), ("-filter_complex_script",))

    @unittest.skipUnless(HAVE_FFMPEG, "needs FFmpeg")
    def test_the_installed_ffmpeg_accepts_the_chosen_option(self) -> None:
        # test_merge and the other render tests already prove the full pipeline;
        # this one only checks the choice is stable and one of the two spellings.
        from video_merger.engine import _filter_script_option

        _filter_script_option.cache_clear()
        self.assertIn(
            _filter_script_option("ffmpeg"), (("-/filter_complex",), ("-filter_complex_script",))
        )


if __name__ == "__main__":
    unittest.main()
