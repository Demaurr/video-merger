"""The desktop app's side of the advanced features.

The first half needs no display (state -> options, job clean-up, profiles).
The second half drives the real window offscreen: controls react to each
other, the queue window works, and renders started from the UI succeed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from video_merger.cli import _merge_options, build_parser
from video_merger.gui.cli_profile import build_cli_argv, load_cli_profile, save_cli_profile
from video_merger.gui.job import prepare_job
from video_merger.gui.options import (
    DEFAULT_FILE_SETTINGS,
    DEFAULT_STATE,
    load_desktop_session,
    options_from_state,
    save_desktop_profile,
)
from video_merger.models import AudioMode, HwAccel, MergeError, VideoCodec

INPUTS = [Path("a.mp4").resolve(), Path("b.mp4").resolve()]
FILES = {str(p): dict(DEFAULT_FILE_SETTINGS) for p in INPUTS}
MUSIC = str(Path("music.wav").resolve())


def options(**state):
    return options_from_state(INPUTS, {**DEFAULT_STATE, **state}, FILES)


def job(**state):
    return prepare_job(INPUTS, {**DEFAULT_STATE, **state}, FILES)


class StateToOptionsTests(unittest.TestCase):
    def test_defaults_leave_every_new_feature_off(self) -> None:
        o = options()
        self.assertEqual((o.codec, o.hw_accel), (VideoCodec.H264, HwAccel.NONE))
        self.assertTrue(all(value is None for value in (
            o.crf, o.target_size_mb, o.two_pass, o.threads, o.transition, o.title,
            o.watermark, o.loudness_target, o.ducking)))
        self.assertEqual((o.captions, o.audio_crossfade), (False, 0.0))

    def test_size_goals_are_offsets_from_each_codecs_default(self) -> None:
        expected = {
            ("h264", "best"): 16, ("h264", "small"): 26, ("h264", "balanced"): None,
            ("h265", "best"): 20, ("h265", "small"): 30,
            ("av1", "best"): 26, ("vp9", "small"): 37,
        }
        for (codec, goal), crf in expected.items():
            with self.subTest(codec=codec, goal=goal):
                self.assertEqual(options(codec=codec, size_goal=goal).crf, crf)

    def test_explicit_crf_beats_the_goal_and_bitrate_beats_both(self) -> None:
        self.assertEqual(options(size_goal="small", crf="19").crf, 19)
        o = options(size_goal="best", crf="19", bitrate="3M")
        self.assertEqual((o.crf, o.bitrate, o.target_size_mb), (None, "3M", None))
        o = options(size_goal="target", target_size="25", bitrate="3M")
        self.assertIsNone(o.target_size_mb)

    def test_target_size_goal(self) -> None:
        o = options(size_goal="target", target_size="25")
        self.assertEqual(o.target_size_mb, 25.0)
        for bad in ("", "abc"):
            with self.subTest(bad), self.assertRaises(MergeError):
                options(size_goal="target", target_size=bad)

    def test_two_pass_only_matters_with_something_to_aim_for(self) -> None:
        self.assertIsNone(options(two_pass="on").two_pass)
        self.assertTrue(options(two_pass="on", bitrate="2M").two_pass)
        self.assertFalse(options(two_pass="off", size_goal="target", target_size="5").two_pass)
        self.assertIsNone(options(two_pass="auto", bitrate="2M").two_pass)

    def test_look_settings(self) -> None:
        o = options(transition="wipe-left", transition_duration="0.8", title="Hello",
                    title_duration="2", title_position="top", title_size="50", captions=True,
                    caption_position="top-right", text_color="#ffcc00", text_box=False,
                    watermark="logo.png", watermark_position="top-left", watermark_size="20",
                    watermark_opacity="70", watermark_margin="30")
        self.assertEqual((o.transition.kind.value, o.transition.duration), ("wipe-left", 0.8))
        self.assertEqual((o.title.text, o.title.duration, o.title.style.position), ("Hello", 2.0, "top"))
        self.assertEqual((o.caption_style.position, o.caption_style.color, o.caption_style.box),
                         ("top-right", "#ffcc00", False))
        self.assertEqual((o.watermark.width, o.watermark.opacity, o.watermark.margin), (0.2, 0.7, 30))

    def test_per_video_captions(self) -> None:
        files = {**FILES, str(INPUTS[0]): {**DEFAULT_FILE_SETTINGS, "caption": "  Day one  "}}
        o = options_from_state(INPUTS, DEFAULT_STATE, files)
        self.assertEqual(dict(o.file_captions), {INPUTS[0]: "Day one"})

    def test_sound_settings(self) -> None:
        o = options(normalize=True, loudness_target="-14", smooth_cuts=True,
                    audio_track=MUSIC, duck=True, duck_level="strong")
        self.assertEqual(o.loudness_target, -14.0)
        self.assertEqual(o.audio_crossfade, 0.03)
        self.assertEqual(o.ducking.ratio, 14.0)
        self.assertIs(o.audio_mode, AudioMode.MIX)  # ducking only makes sense when mixing

    def test_unknown_choices_get_plain_errors(self) -> None:
        for bad in ({"size_goal": "huge"}, {"codec": "divx"}, {"hw_accel": "gpu"},
                    {"duck_level": "violent"}):
            with self.subTest(bad), self.assertRaises(MergeError):
                options(audio_track=MUSIC, **bad)

    def test_bad_numbers_are_merge_errors_not_crashes(self) -> None:
        for bad in ({"transition": "crossfade", "transition_duration": "abc"},
                    {"title": "x", "title_size": "abc"}, {"watermark": "x.png", "watermark_size": ""},
                    {"normalize": True, "loudness_target": "loud"}, {"threads": "many"}):
            with self.subTest(bad), self.assertRaises(MergeError):
                options(**bad)


class JobCleanUpTests(unittest.TestCase):
    """Hidden or inapplicable controls must never be able to fail a render."""

    def test_transitions_are_dropped_in_split_and_pip(self) -> None:
        for mode in ("split", "pip"):
            with self.subTest(mode):
                j = job(mode=mode, transition="crossfade", smooth_cuts=True)
                self.assertIsNone(j.options.transition)
                self.assertEqual(j.options.audio_crossfade, 0.0)

    def test_transition_wins_over_smooth_cuts(self) -> None:
        o = job(transition="crossfade", smooth_cuts=True).options
        self.assertIsNotNone(o.transition)
        self.assertEqual(o.audio_crossfade, 0.0)

    def test_silent_output_drops_every_sound_polish(self) -> None:
        o = job(no_audio=True, normalize=True, duck=True, smooth_cuts=True).options
        self.assertEqual((o.loudness_target, o.ducking, o.audio_crossfade), (None, None, 0.0))

    def test_ducking_without_a_soundtrack_is_dropped_quietly(self) -> None:
        self.assertIsNone(job(duck=True).options.ducking)
        self.assertIsNotNone(job(duck=True, audio_track=MUSIC).options.ducking)

    def test_cut_list_jobs_keep_transitions(self) -> None:
        from video_merger.gui.job import CutClip, prepare_cut_job

        cuts = [CutClip(INPUTS[0], 0, 3), CutClip(INPUTS[1], 1, 4)]
        files = {str(p): dict(DEFAULT_FILE_SETTINGS) for p in INPUTS}
        j = prepare_cut_job(cuts, {**DEFAULT_STATE, "transition": "dip-to-black"}, files)
        self.assertEqual(j.options.transition.kind.value, "dip-to-black")
        self.assertIsNotNone(j.schedule)

    def test_job_converts_to_a_batch_job(self) -> None:
        j = job(output="x.mp4", title="Hi")
        batch = j.as_batch_job("my job")
        self.assertEqual((batch.name, batch.inputs, batch.output), ("my job", j.inputs, j.output))
        self.assertIs(batch.options, j.options)


class ProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self) -> None:
        os.chdir(self._cwd)
        self._tmp.cleanup()

    RICH = dict(
        codec="h265", hw_accel="auto", size_goal="target", target_size="25", two_pass="on",
        threads="3", transition="slide-left", transition_duration="0.7", title="My trip",
        title_duration="2", title_position="top", title_size="50", captions=True,
        caption_position="top-right", caption_size="30", text_color="#ffcc00", text_box=False,
        watermark="logo.png", watermark_position="top-left", watermark_size="20",
        watermark_opacity="70", watermark_margin="30", normalize=True, loudness_target="-14",
        audio_track=MUSIC, audio_mode="mix", duck=True, duck_level="strong",
    )

    def test_desktop_profile_round_trip(self) -> None:
        state = {**DEFAULT_STATE, **self.RICH}
        files = {str(INPUTS[0]): {**DEFAULT_FILE_SETTINGS, "caption": "First"}, str(INPUTS[1]): dict(DEFAULT_FILE_SETTINGS)}
        path = save_desktop_profile("rich", INPUTS, state, files, Path("."))
        session = load_desktop_session(path)
        self.assertEqual(session.state, state)
        self.assertEqual(session.file_settings[str(INPUTS[0])]["caption"], "First")

    def test_old_desktop_profiles_load_with_defaults_for_new_settings(self) -> None:
        import json

        old = {key: value for key, value in DEFAULT_STATE.items() if key in {
            "mode", "interval", "output", "no_audio", "preview", "overwrite"}}
        Path("old.json").write_text(json.dumps({
            "format": "video-merger-desktop-profile", "version": 2, "inputs": [],
            "state": old, "file_settings": {}}), encoding="utf-8")
        session = load_desktop_session(Path("old.json"))
        self.assertEqual(session.state["codec"], "h264")
        self.assertFalse(session.state["normalize"])

    def test_wrongly_typed_new_booleans_are_rejected(self) -> None:
        import json

        Path("bad.json").write_text(json.dumps({
            "format": "video-merger-desktop-profile", "version": 2, "inputs": [],
            "state": {"captions": "yes"}, "file_settings": {}}), encoding="utf-8")
        with self.assertRaises(MergeError):
            load_desktop_session(Path("bad.json"))

    def test_gui_settings_and_cli_arguments_mean_the_same(self) -> None:
        state = {**DEFAULT_STATE, **self.RICH}
        files = {str(INPUTS[0]): {**DEFAULT_FILE_SETTINGS, "caption": "First = best"},
                 str(INPUTS[1]): dict(DEFAULT_FILE_SETTINGS)}
        argv = build_cli_argv(INPUTS, state, files)
        args = build_parser().parse_args(argv)
        from_cli = _merge_options(args, {}, {}, {}, {})
        from_gui = options_from_state(INPUTS, state, files)
        for name in ("codec", "hw_accel", "crf", "target_size_mb", "two_pass", "threads", "transition",
                     "title", "captions", "file_captions", "caption_style", "watermark",
                     "loudness_target", "ducking", "audio_crossfade", "audio_mode"):
            with self.subTest(name):
                self.assertEqual(getattr(from_cli, name), getattr(from_gui, name))

    def test_defaults_add_nothing_to_the_command_line(self) -> None:
        argv = build_cli_argv(INPUTS, DEFAULT_STATE, FILES)
        for flag in ("--codec", "--hw", "--crf", "--target-size", "--transition", "--title",
                     "--watermark", "--normalize", "--duck", "--captions", "--audio-crossfade",
                     "--text-color", "--no-text-box"):
            self.assertNotIn(flag, argv)

    def test_size_goals_export_as_crf(self) -> None:
        argv = build_cli_argv(INPUTS, {**DEFAULT_STATE, "size_goal": "small", "codec": "h265"}, FILES)
        self.assertEqual(argv[argv.index("--crf") + 1], "30")

    def test_cli_profile_round_trip_through_the_files(self) -> None:
        state = {**DEFAULT_STATE, **self.RICH, "output": "out.mp4"}
        files = {str(INPUTS[0]): {**DEFAULT_FILE_SETTINGS, "caption": "First"}, str(INPUTS[1]): dict(DEFAULT_FILE_SETTINGS)}
        save_cli_profile("roundtrip", INPUTS, state, files)
        back = load_cli_profile("roundtrip")
        for key, wanted in {**self.RICH, "output": "out.mp4"}.items():
            with self.subTest(key):
                actual = back.state[key]
                if isinstance(wanted, bool):
                    self.assertEqual(actual, wanted)
                else:
                    try:
                        self.assertEqual(float(actual), float(wanted))
                    except ValueError:
                        self.assertEqual(Path(str(actual)).name if key in {"watermark", "audio_track"} else str(actual),
                                         Path(wanted).name if key in {"watermark", "audio_track"} else wanted)
        self.assertEqual(back.file_settings[str(INPUTS[0])]["caption"], "First")

    def test_recognised_quality_goals_survive_the_cli_round_trip(self) -> None:
        for goal in ("best", "small"):
            with self.subTest(goal):
                save_cli_profile(f"g_{goal}", INPUTS, {**DEFAULT_STATE, "size_goal": goal, "codec": "av1"}, FILES)
                back = load_cli_profile(f"g_{goal}")
                self.assertEqual((back.state["size_goal"], back.state["crf"]), (goal, ""))

    def test_custom_crf_is_kept_as_a_number(self) -> None:
        save_cli_profile("crf", INPUTS, {**DEFAULT_STATE, "crf": "23"}, FILES)
        self.assertEqual(load_cli_profile("crf").state["crf"], "23")


try:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication

    HAVE_QT = True
except ImportError:  # pragma: no cover
    HAVE_QT = False

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def pump(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def pump_until(condition, seconds: float = 60.0) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        pump(50)
    return condition()


@unittest.skipUnless(HAVE_QT and HAVE_FFMPEG, "needs PySide6 and FFmpeg")
class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        QCoreApplication.setOrganizationName("VideoMergerTests")
        QCoreApplication.setApplicationName("VideoMergerTestsAdvanced")
        cls.app = QApplication.instance() or QApplication([])
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.clips = []
        for name, source in (("a", "testsrc"), ("b", "smptebars")):
            path = cls.dir / f"{name}.mp4"
            subprocess.run(
                ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"{source}=size=320x180:rate=30",
                 "-f", "lavfi", "-i", "sine=frequency=500", "-t", "4", "-pix_fmt", "yuv420p",
                 "-c:a", "aac", str(path)], check=True)
            cls.clips.append(path)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def make_window(self):
        from unittest import mock

        from PySide6.QtWidgets import QMessageBox

        from video_merger.gui.window import MainWindow

        for name, answer in (("warning", QMessageBox.Ok), ("critical", QMessageBox.Ok),
                             ("information", QMessageBox.Ok), ("question", QMessageBox.Yes)):
            patcher = mock.patch.object(QMessageBox, name, return_value=answer)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(QMessageBox, "exec", return_value=0)
        patcher.start()
        self.addCleanup(patcher.stop)
        window = MainWindow()
        window.settings.clear()
        window._add_paths(list(self.clips))
        pump_until(lambda: len(window.infos) == 2, 20)
        pump(300)
        self.addCleanup(window.close)
        return window

    def set_state(self, window, **values) -> None:
        for key, value in values.items():
            window.state[key] = value
            window._quiet(lambda k=key, v=value: window._quiet_set(k, v))
        window._refresh()

    def choose(self, combo, data) -> None:
        combo.setCurrentIndex(combo.findData(data))

    # ---- controls ------------------------------------------------------
    def test_new_controls_exist_and_write_to_the_state(self) -> None:
        window = self.make_window()
        names = [window.tabs.tabText(i) for i in range(window.tabs.count())]
        self.assertIn("Effects", names)
        effects = window.tabs.widget(names.index("Effects")).widget()
        combos = {c.itemData(0): c for c in effects.findChildren(type(window.res_preset))}
        transition = next(c for c in effects.findChildren(type(window.res_preset)) if c.findData("dip-to-black") >= 0)
        self.choose(transition, "dip-to-black")
        self.assertEqual(window.state["transition"], "dip-to-black")
        self.assertTrue(combos)

    def test_transition_controls_follow_the_mode(self) -> None:
        window = self.make_window()
        self.set_state(window, transition="crossfade")
        self.assertTrue(window.transition_box.isEnabled())
        self.assertTrue(window.transition_length.isEnabled())
        self.assertFalse(window.smooth_check.isEnabled())  # a transition already smooths the sound
        window._mode_changed("split")
        pump(200)
        self.assertFalse(window.transition_box.isEnabled())
        window._mode_changed("interleave")
        pump(200)
        self.set_state(window, transition="")
        self.assertTrue(window.smooth_check.isEnabled())
        self.assertFalse(window.transition_length.isEnabled())

    def test_size_controls_appear_only_when_needed(self) -> None:
        window = self.make_window()
        self.assertTrue(window.target_size_row.isHidden())
        self.set_state(window, size_goal="target")
        self.assertFalse(window.target_size_row.isHidden())
        window._use_size_preset(25)
        self.assertEqual((window.state["size_goal"], window.state["target_size"]), ("target", "25"))
        self.set_state(window, size_goal="balanced")
        self.assertTrue(window.target_size_row.isHidden())

    def test_ducking_is_offered_only_with_a_music_source(self) -> None:
        window = self.make_window()
        self.assertTrue(all(w.isHidden() for w in window.duck_widgets))
        self.assertFalse(window.duck_hint.isHidden())
        window.audio_source.setCurrentIndex(window.audio_source.findData("video"))
        pump(200)
        self.assertTrue(all(not w.isHidden() for w in window.duck_widgets))
        self.assertTrue(window.duck_hint.isHidden())

    def test_a_mismatched_format_and_file_type_is_explained(self) -> None:
        window = self.make_window()
        self.set_state(window, output="clip.webm", codec="h264")
        self.assertFalse(window.codec_note.isHidden())
        self.assertIn("VP9", window.codec_note.text())
        self.set_state(window, codec="vp9")
        self.assertTrue(window.codec_note.isHidden())

    def test_clip_caption_box_stores_per_video_text(self) -> None:
        window = self.make_window()
        window._select(self.clips[0])
        window.clip_caption.setText("  Opening shot ")
        self.assertEqual(window.file_settings[str(self.clips[0])]["caption"], "Opening shot")
        window._select(self.clips[1])
        self.assertEqual(window.clip_caption.text(), "")
        window._select(self.clips[0])
        self.assertEqual(window.clip_caption.text(), "Opening shot")

    def test_loading_a_state_updates_the_widgets(self) -> None:
        window = self.make_window()
        window._apply_state({**DEFAULT_STATE, "codec": "av1", "hw_accel": "auto", "size_goal": "small",
                             "transition": "wipe-left", "normalize": True, "captions": True,
                             "duck_level": "strong", "title": "Hi"})
        self.assertEqual(window.state["codec"], "av1")
        for key, widget_data in (("codec", "av1"), ("transition", "wipe-left"), ("size_goal", "small")):
            combo = next(c for c in window.findChildren(type(window.res_preset)) if c.findData(widget_data) >= 0)
            self.assertEqual(combo.currentData(), widget_data, key)
        self.assertTrue(window.normalize_check.isChecked())

    def test_hardware_check_reports_without_freezing(self) -> None:
        window = self.make_window()
        window._detect_hardware()
        self.assertFalse(window.detect_button.isEnabled())
        self.assertTrue(pump_until(lambda: window.detect_button.isEnabled(), 120))
        text = window.hardware_label.text()
        self.assertTrue(text.startswith("Works here") or "processor" in text, text)

    # ---- rendering from the window ----------------------------------------
    def test_a_render_with_effects_started_from_the_window_succeeds(self) -> None:
        window = self.make_window()
        out = self.dir / "ui_effects.mp4"
        self.set_state(window, output=str(out), overwrite=True, transition="crossfade", title="UI title",
                       captions=True, normalize=True, codec="h265", encoder_preset="ultrafast",
                       interval="1")
        window._start_render(False)
        self.assertTrue(pump_until(lambda: window._render is None, 120))
        self.assertTrue(out.is_file() and out.stat().st_size > 0)
        info = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of",
                               "csv=p=0", str(out)], capture_output=True, text=True).stdout
        self.assertIn("hevc", info)

    # ---- queue ---------------------------------------------------------
    def test_add_to_queue_then_run(self) -> None:
        window = self.make_window()
        out = self.dir / "queued.mp4"
        self.set_state(window, output=str(out), overwrite=True, interval="1", encoder_preset="ultrafast")
        window._add_to_queue()
        dialog = window._queue_dialog
        self.assertIsNotNone(dialog)
        self.assertTrue(pump_until(lambda: dialog.tree.topLevelItemCount() == 1, 5))
        self.assertEqual(window.queue_button.text(), "Queue (1)")
        self.assertEqual(dialog.tree.topLevelItem(0).text(2), "Waiting")
        self.assertFalse(out.exists())  # nothing runs until Start
        dialog.start_button.click()
        self.assertTrue(pump_until(lambda: out.is_file() and dialog.pending_count() == 0, 90))
        self.assertTrue(pump_until(lambda: dialog.tree.topLevelItem(0).text(2) == "Done", 10))
        self.assertEqual(window.queue_button.text(), "Queue")

    def test_queue_window_reorders_removes_and_changes_workers(self) -> None:
        window = self.make_window()
        names = ["q1", "q2", "q3"]
        for name in names:
            self.set_state(window, output=str(self.dir / f"{name}.mp4"), overwrite=True, interval="1",
                           encoder_preset="ultrafast")
            window._add_to_queue()
        dialog = window._queue_dialog
        self.assertTrue(pump_until(lambda: dialog.tree.topLevelItemCount() == 3, 5))

        def order() -> list[str]:
            return [dialog.tree.topLevelItem(i).text(1) for i in range(dialog.tree.topLevelItemCount())]

        self.assertEqual(order(), ["q1.mp4", "q2.mp4", "q3.mp4"])
        dialog.tree.setCurrentItem(dialog.tree.topLevelItem(2))
        dialog.up_button.click()
        self.assertTrue(pump_until(lambda: order() == ["q1.mp4", "q3.mp4", "q2.mp4"], 5), order())
        dialog.tree.setCurrentItem(dialog.tree.topLevelItem(0))
        dialog.remove_button.click()
        self.assertTrue(pump_until(lambda: order() == ["q3.mp4", "q2.mp4"], 5), order())
        dialog.workers_spin.setValue(2)  # swaps in a two-worker queue, keeping the jobs
        self.assertEqual(dialog.queue.max_workers, 2)
        self.assertEqual([job.name for job in dialog.queue.jobs()], ["q3.mp4", "q2.mp4"])
        dialog.start_button.click()
        self.assertTrue(pump_until(lambda: dialog.queue.summary()["done"] == 2, 120))
        self.assertTrue((self.dir / "q3.mp4").is_file() and (self.dir / "q2.mp4").is_file())
        self.assertFalse((self.dir / "q1.mp4").exists())  # removed before it ran
        dialog.clear_button.click()
        self.assertTrue(pump_until(lambda: dialog.tree.topLevelItemCount() == 0, 5))

    def test_a_failed_job_shows_its_reason_and_can_be_retried(self) -> None:
        window = self.make_window()
        out = self.dir / "will_fail.mp4"
        self.set_state(window, output=str(out), overwrite=True, interval="1", encoder_preset="ultrafast")
        window._add_to_queue()
        dialog = window._queue_dialog
        pump_until(lambda: dialog.tree.topLevelItemCount() == 1, 5)
        hidden = self.dir / "a_moved.mp4"
        self.clips[0].rename(hidden)  # the input vanishes before the job runs
        try:
            dialog.start_button.click()
            self.assertTrue(pump_until(lambda: dialog.queue.summary()["failed"] == 1, 60))
            self.assertIn("does not exist", dialog.tree.topLevelItem(0).text(4))
        finally:
            hidden.rename(self.clips[0])
        dialog.tree.setCurrentItem(dialog.tree.topLevelItem(0))
        self.assertTrue(dialog.retry_button.isEnabled())
        dialog.retry_button.click()
        self.assertTrue(pump_until(lambda: dialog.queue.summary()["done"] == 1, 90))
        self.assertTrue(out.is_file())

    def test_the_same_output_cannot_be_queued_twice(self) -> None:
        from PySide6.QtWidgets import QMessageBox

        window = self.make_window()
        self.set_state(window, output=str(self.dir / "dupe.mp4"), overwrite=True)
        window._add_to_queue()
        warned: list[str] = []
        from unittest import mock

        with mock.patch.object(QMessageBox, "warning", side_effect=lambda *a, **k: warned.append(a[2])):
            window._add_to_queue()
        self.assertTrue(warned and "already writes" in warned[0])
        self.assertEqual(window._queue_dialog.queue.summary()["pending"], 1)

    def test_closing_the_window_stops_a_running_queue(self) -> None:
        window = self.make_window()
        self.set_state(window, output=str(self.dir / "close_me.mp4"), overwrite=True, interval="1")
        window._add_to_queue()
        dialog = window._queue_dialog
        pump_until(lambda: dialog.tree.topLevelItemCount() == 1, 5)
        dialog.start_button.click()
        pump_until(lambda: dialog.is_busy(), 10)
        window.close()
        pump(300)
        self.assertEqual(dialog.queue.summary()["running"], 0)


if __name__ == "__main__":
    unittest.main()
