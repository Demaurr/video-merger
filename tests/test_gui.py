from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from video_merger.desktop.options import DEFAULT_FILE_SETTINGS, DEFAULT_STATE
from video_merger.gui.job import prepare_job, resolution_for
from video_merger.models import MergeError


class JobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.inputs = [Path("a.mp4").resolve(), Path("b.mp4").resolve()]
        self.files = {str(p): dict(DEFAULT_FILE_SETTINGS) for p in self.inputs}

    def job(self, **state):
        return prepare_job(self.inputs, {**DEFAULT_STATE, **state}, self.files)

    def test_interleave_defaults(self) -> None:
        job = self.job()
        self.assertEqual(job.mode, "interleave")
        self.assertEqual(job.inputs, self.inputs)

    def test_requires_two_inputs(self) -> None:
        with self.assertRaises(MergeError):
            prepare_job(self.inputs[:1], DEFAULT_STATE, self.files)

    def test_pip_uses_chosen_roles_and_clears_input_order(self) -> None:
        job = self.job(
            mode="pip",
            pip_main=str(self.inputs[1]),
            pip_overlay=str(self.inputs[0]),
            input_order="2,1",
        )
        self.assertEqual(job.inputs, [self.inputs[1], self.inputs[0]])
        self.assertTrue(job.options.pip_mode)

    def test_split_keeps_input_order(self) -> None:
        job = self.job(mode="split", input_order="2,1")
        self.assertEqual(job.options.input_order, (2, 1))

    def test_pip_settings_ignored_outside_pip_mode(self) -> None:
        self.job(mode="interleave", pip_size="320x180", pip_position="2,2")

    def test_preview_output_name(self) -> None:
        job = self.job(output="out.mp4", preview=True)
        self.assertEqual(job.actual_output.name, "out_preview.mp4")

    def test_empty_output_rejected(self) -> None:
        with self.assertRaises(MergeError):
            self.job(output="  ")

    def test_resolution_helper(self) -> None:
        self.assertEqual(resolution_for("720p", "Landscape", None), "1280x720")
        self.assertEqual(resolution_for("1080p", "Portrait", None), "1080x1920")
        self.assertEqual(resolution_for("Auto", "Square", (1920, 1080)), "1080x1080")
        self.assertEqual(resolution_for("Auto", "Source", (1920, 1080)), "")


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


@unittest.skipUnless(HAVE_QT and HAVE_FFMPEG, "needs PySide6 and FFmpeg")
class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        QCoreApplication.setOrganizationName("VideoMergerTests")
        QCoreApplication.setApplicationName("VideoMergerTests")
        cls.app = QApplication.instance() or QApplication([])
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.clips = []
        for name, source in (("a", "testsrc"), ("b", "smptebars")):
            path = cls.dir / f"{name}.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", f"{source}=size=320x180:rate=30", "-t", "4",
                    "-pix_fmt", "yuv420p", str(path),
                ],
                check=True,
            )
            cls.clips.append(path)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def make_window(self):
        from video_merger.gui.window import MainWindow

        from unittest import mock
        from PySide6.QtWidgets import QMessageBox

        # Modal boxes would block an unattended test forever; answer them instead.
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
        for _ in range(60):
            pump(100)
            if len(window.infos) == 2:
                break
        pump(300)
        self.addCleanup(window.close)
        return window

    def test_schedule_and_modes(self) -> None:
        window = self.make_window()
        self.assertEqual(len(window.infos), 2)
        self.assertTrue(window.schedule)
        self.assertTrue(window.render_button.isEnabled())
        for mode in ("split", "pip", "interleave"):
            window._mode_changed(mode)
            self.assertTrue(window.render_button.isEnabled(), mode)

    def test_trim_range_round_trip_and_schedule(self) -> None:
        window = self.make_window()
        before = sum(s.duration for s in window.schedule)
        window._range_added(0.0, 1.0)
        pump(300)
        self.assertEqual(window.file_settings[str(window.selected)]["trim"], "0.000:1.000")
        self.assertLess(sum(s.duration for s in window.schedule), before)
        window._clear_ranges()
        pump(300)
        self.assertEqual(sum(s.duration for s in window.schedule), before)

    def test_reorder_updates_inputs(self) -> None:
        window = self.make_window()
        first = window.inputs[0]
        window._move_selected(1 if window.selected == first else -1)
        self.assertNotEqual(window.inputs[0], first)

    def test_profile_round_trip(self) -> None:
        from video_merger.desktop.options import load_desktop_profile, save_desktop_profile

        window = self.make_window()
        window.state["interval"] = "3"
        path = save_desktop_profile(
            "t", window.inputs, window.state, window.file_settings, self.dir / "profiles"
        )
        inputs, state, files = load_desktop_profile(path)
        other = self.make_window()
        other._load_session(inputs, state, files)
        pump(300)
        self.assertEqual(other.state["interval"], "3")
        self.assertEqual(other.inputs, window.inputs)

    def test_render_and_cancel(self) -> None:
        from video_merger.gui.workers import RenderWorker

        window = self.make_window()
        window.state["output"] = str(self.dir / "out.mp4")
        done = []
        worker = RenderWorker(window._checked_job(), window.schedule)
        worker.succeeded.connect(done.append)
        worker.start()
        for _ in range(300):
            pump(100)
            if done:
                break
        worker.wait()
        self.assertTrue(done and Path(done[0]).is_file())

        cancelled = []
        window.state["overwrite"] = True
        worker = RenderWorker(window._checked_job(), window.schedule)
        worker.cancelled.connect(lambda: cancelled.append(True))
        worker.cancel()  # honoured on the first progress tick
        worker.start()
        worker.wait(30000)
        pump(100)
        self.assertEqual(cancelled, [True])

    def _run_preview(self, window, choice: str):
        """Start a preview with the dialog replaced by a stub that records what it saw."""
        import tempfile as _tempfile
        from unittest import mock

        seen = {}

        class StubDialog:
            def __init__(self, path, target_name, parent=None):
                seen["path"] = Path(path)
                seen["existed"] = Path(path).is_file()
                seen["target"] = target_name
                self.choice = choice

            def exec(self):
                return 0

            def deleteLater(self):
                pass

        with mock.patch("video_merger.gui.window.PreviewDialog", StubDialog):
            window._start_render(preview=True)
            for _ in range(300):
                pump(100)
                if window._render is None and "path" in seen:
                    break
            pump(500)
        self.assertEqual(Path(seen["path"]).parent.parent, Path(_tempfile.gettempdir()))
        return seen

    def test_preview_renders_to_temp_folder_and_discards_it(self) -> None:
        window = self.make_window()
        window.state["output"] = str(self.dir / "never_written.mp4")
        seen = self._run_preview(window, "discard")
        self.assertTrue(seen["existed"])
        self.assertEqual(seen["target"], "never_written.mp4")
        self.assertFalse(seen["path"].exists(), "temporary preview must be deleted")
        self.assertIsNone(window._preview_dir)
        self.assertEqual(list(self.dir.glob("never_written*")), [])

    def test_preview_then_full_quality_writes_the_chosen_output(self) -> None:
        window = self.make_window()
        final = self.dir / "after_preview.mp4"
        window.state["output"] = str(final)
        window.state["overwrite"] = True
        self._run_preview(window, "final")
        for _ in range(300):
            pump(100)
            if final.exists() and window._render is None:
                break
        self.assertTrue(final.is_file())
        self.assertEqual(list(self.dir.glob("after_preview_preview*")), [])

    def test_cancelling_a_preview_leaves_no_temp_folder(self) -> None:
        window = self.make_window()
        window.state["output"] = str(self.dir / "cancelled_preview.mp4")
        window._start_render(preview=True)
        folder = Path(window._preview_dir.name)
        window._cancel_render()
        for _ in range(100):
            pump(100)
            if window._render is None:
                break
        pump(300)
        self.assertFalse(folder.exists())
        self.assertIsNone(window._preview_dir)

    def test_timeline_manual_reorder_is_rendered_and_resets(self) -> None:
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        from video_merger.gui.workers import RenderWorker
        from video_merger.schedule_plan import load_schedule_plan

        window = self.make_window()
        window.state["interval"] = "1"
        window._schedule_key = None
        window._refresh()
        original = list(window.schedule)
        self.assertGreaterEqual(len(original), 4)

        # Drag the first segment to the end with synthetic mouse events.
        bar = window.schedule_bar
        bar.resize(800, 60)
        bar.grab()  # forces a paint so the segment rectangles exist
        first, last = bar._rects[0][0], bar._rects[-1][0]

        def send(kind, x, buttons):
            point = QPointF(x, 10)
            event = QMouseEvent(kind, point, point, Qt.LeftButton, buttons, Qt.NoModifier)
            {QEvent.MouseButtonPress: bar.mousePressEvent,
             QEvent.MouseMove: bar.mouseMoveEvent,
             QEvent.MouseButtonRelease: bar.mouseReleaseEvent}[kind](event)

        send(QEvent.MouseButtonPress, first.center().x(), Qt.LeftButton)
        send(QEvent.MouseMove, last.right() - 1, Qt.LeftButton)
        send(QEvent.MouseButtonRelease, last.right() - 1, Qt.NoButton)
        moved = list(window.schedule)
        self.assertEqual(moved, original[1:] + original[:1])
        self.assertTrue(window.reset_order_button.isVisible() or window._manual_order)

        window.state["brightness"] = "0.1"  # unrelated change keeps the manual order
        window._refresh()
        self.assertEqual(list(window.schedule), moved)

        plan_path = self.dir / "manual-plan.json"
        window.state.update(output=str(self.dir / "manual.mp4"), export_plan=str(plan_path),
                            overwrite=True)
        job = window._checked_job()
        done = []
        worker = RenderWorker(job, window.schedule)
        worker.succeeded.connect(done.append)
        worker.start()
        for _ in range(300):
            pump(100)
            if done:
                break
        worker.wait()
        self.assertTrue(done)
        self.assertEqual(list(load_schedule_plan(plan_path).segments), moved)

        window.state["interval"] = "2"  # a real settings change rebuilds the schedule
        window._refresh()
        self.assertFalse(window._manual_order)

    def test_pip_roles_assign_swap_and_tags(self) -> None:
        window = self.make_window()
        a, b = window.inputs
        window._pip_assign(b, "main")  # b becomes background, a the overlay
        self.assertEqual(window.mode, "pip")
        self.assertEqual((window.state["pip_main"], window.state["pip_overlay"]), (str(b), str(a)))
        pump(300)
        self.assertIn("Background", window.list.item(1).text())
        self.assertIn("Overlay", window.list.item(0).text())
        self.assertEqual(window.pip_main.currentData(), str(b))
        window._pip_assign(None, "swap")
        pump(300)
        self.assertEqual((window.state["pip_main"], window.state["pip_overlay"]), (str(a), str(b)))
        job = window._checked_job()
        self.assertEqual(job.inputs, [a, b])

    def test_split_defaults_to_crop_until_user_chooses(self) -> None:
        window = self.make_window()
        window._mode_changed("split")
        self.assertEqual(window.state["fit"], "crop")
        window._mode_changed("interleave")
        self.assertEqual(window.state["fit"], "pad")
        window._fit_touched = True
        window._mode_changed("split")
        self.assertEqual(window.state["fit"], "pad")

    def test_cli_profile_export_import_round_trip(self) -> None:
        from video_merger.gui.cli_profile import load_cli_profile, save_cli_profile

        cwd = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, cwd)
        window = self.make_window()
        window._range_added(0.5, 2.0)
        window.state["interval"] = "1.5"
        save_cli_profile("gui_rt", window.inputs, window.state, window.file_settings)
        session = load_cli_profile("gui_rt")
        other = self.make_window()
        other._load_session(session.inputs, session.state, session.file_settings)
        pump(300)
        self.assertEqual(other.state["interval"], "1.5")
        self.assertEqual(other.file_settings[str(window.selected)]["trim"], "0.5:2")

    def test_seekbar_drag_selects_and_click_seeks(self) -> None:
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        from video_merger.gui.widgets import SeekBar

        bar = SeekBar()
        bar.resize(420, 36)
        bar.set_state(duration=10.0, position=0.0)
        seeks = []
        bar.seekRequested.connect(seeks.append)

        def send(kind, x, button, buttons):
            point = QPointF(x, 18)
            event = QMouseEvent(kind, point, point, button, buttons, Qt.NoModifier)
            {
                QEvent.MouseButtonPress: bar.mousePressEvent,
                QEvent.MouseMove: bar.mouseMoveEvent,
                QEvent.MouseButtonRelease: bar.mouseReleaseEvent,
            }[kind](event)

        send(QEvent.MouseButtonPress, 110, Qt.LeftButton, Qt.LeftButton)
        send(QEvent.MouseMove, 210, Qt.NoButton, Qt.LeftButton)
        send(QEvent.MouseButtonRelease, 210, Qt.LeftButton, Qt.NoButton)
        a, b = bar.selection()
        self.assertAlmostEqual(a, 2.5, delta=0.1)
        self.assertAlmostEqual(b, 5.0, delta=0.1)
        self.assertFalse(seeks)
        send(QEvent.MouseButtonPress, 320, Qt.LeftButton, Qt.LeftButton)
        send(QEvent.MouseButtonRelease, 320, Qt.LeftButton, Qt.NoButton)
        self.assertTrue(seeks)
        send(QEvent.MouseButtonPress, 10, Qt.RightButton, Qt.RightButton)
        self.assertIsNone(bar.selection())

    def test_cut_list_build_edit_and_render(self) -> None:
        from video_merger.gui.workers import RenderWorker

        window = self.make_window()
        a, b = window.inputs
        window.player.path = a
        window._mode_changed("cuts")
        self.assertFalse(window.render_button.isEnabled())  # nothing in the list yet
        window._add_cut(0.5, 1.5, None)
        window.player.path = b
        window._cut_dropped(1.0, 3.0, 1)  # dropped after the first clip
        window.player.path = a
        window._cut_dropped(2.0, 2.5, 0)  # dropped at the front
        self.assertEqual([c.path for c in window.cuts], [a, a, b])
        window._cut_reorder(0, 2)  # move the first clip to the end
        self.assertEqual([round(c.start, 1) for c in window.cuts], [0.5, 1.0, 2.0])
        window._cut_edge(1, 1.0, 2.5)  # drag a clip's right edge
        window.cuts[0].speed = 2.0
        window._after_cuts_changed()
        pump(300)
        self.assertTrue(window.render_button.isEnabled(), window.status.text())
        job = window._checked_job()
        self.assertEqual(job.mode, "cuts")
        self.assertAlmostEqual(
            sum(s.output_duration for s in job.schedule), 0.5 + 1.5 + 0.5, places=3
        )
        window.state["output"] = str(self.dir / "cuts.mp4")
        done = []
        job = window._checked_job()
        worker = RenderWorker(job, job.schedule)
        worker.succeeded.connect(done.append)
        worker.start()
        for _ in range(300):
            pump(100)
            if done:
                break
        worker.wait()
        self.assertTrue(done and Path(done[0]).is_file())
        window._cut_remove(0)
        self.assertEqual(len(window.cuts), 2)


if __name__ == "__main__":
    unittest.main()
