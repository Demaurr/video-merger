"""Engine-level cancellation and resource cleanup.

After a cancel, a failure or a Ctrl+C there must be no FFmpeg process left,
no temporary filter script, no partially written output, and an existing
output file must be untouched.
"""

from __future__ import annotations

import hashlib
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import psutil

from tests.media_tools import HAVE_FFMPEG, make_clip
from video_merger import engine
from video_merger.cli import main
from video_merger.merge import VideoMerger
from video_merger.models import MergeCancelled, MergeError, MergeOptions


def temp_scripts() -> set[str]:
    return {p.name for p in Path(tempfile.gettempdir()).glob("video-merger-*.txt")}


def ffmpeg_processes_for(folder: Path) -> list[psutil.Process]:
    found = []
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            if "ffmpeg" in (proc.info["name"] or "").lower() and any(
                str(folder) in part for part in proc.info["cmdline"] or []
            ):
                found.append(proc)
        except psutil.Error:
            pass
    return found


@unittest.skipUnless(HAVE_FFMPEG, "needs FFmpeg")
class CancelAndCleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.src = Path(cls._tmp.name)
        # Long enough that a slow-preset render is still running when we cancel.
        cls.a = make_clip(cls.src / "a.mp4", 40, size="1280x720")
        cls.b = make_clip(cls.src / "b.mp4", 40, size="1280x720", freq=660)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def setUp(self) -> None:
        self._out = tempfile.TemporaryDirectory()
        self.out_dir = Path(self._out.name)
        self.output = self.out_dir / "merged.mp4"
        self.scripts_before = temp_scripts()

    def tearDown(self) -> None:
        self._out.cleanup()

    def merger(self, **overrides) -> VideoMerger:
        values = dict(default_interval=2.0, encoder_preset="veryslow", overwrite=True)
        values.update(overrides)
        return VideoMerger(MergeOptions(**values))

    def assert_clean(self) -> None:
        self.assertEqual(sorted(p.name for p in self.out_dir.iterdir()), self._expected_files)
        self.assertEqual(temp_scripts() - self.scripts_before, set())
        self.assertEqual(ffmpeg_processes_for(self.out_dir), [])

    _expected_files: list[str] = []

    def test_cancel_during_render_stops_ffmpeg_and_cleans_everything(self) -> None:
        cancel = threading.Event()
        started = threading.Event()
        outcome: list[BaseException | None] = []

        def progress(current: float, total: float, _msg: str) -> None:
            if current > 0:
                started.set()

        def work() -> None:
            try:
                self.merger().merge([self.a, self.b], self.output,
                                    progress_callback=progress, cancel_event=cancel)
                outcome.append(None)
            except BaseException as exc:  # noqa: BLE001 - reported below
                outcome.append(exc)

        thread = threading.Thread(target=work)
        thread.start()
        self.assertTrue(started.wait(60), "render never started")
        self.assertTrue(ffmpeg_processes_for(self.out_dir), "ffmpeg should be running")
        began = time.monotonic()
        cancel.set()
        thread.join(15)
        self.assertFalse(thread.is_alive(), "cancel did not stop the merge")
        self.assertLess(time.monotonic() - began, 8)
        self.assertIsInstance(outcome[0], MergeCancelled)
        self.assertFalse(self.output.exists())
        self._expected_files = []
        self.assert_clean()

    def test_cancel_keeps_an_existing_output_untouched(self) -> None:
        self.output.write_bytes(b"precious existing file")
        digest = hashlib.sha256(self.output.read_bytes()).hexdigest()
        cancel = threading.Event()

        def progress(current: float, _total: float, _msg: str) -> None:
            if current > 0:
                cancel.set()

        with self.assertRaises(MergeCancelled):
            self.merger().merge([self.a, self.b], self.output,
                                progress_callback=progress, cancel_event=cancel)
        self.assertEqual(hashlib.sha256(self.output.read_bytes()).hexdigest(), digest)
        self._expected_files = ["merged.mp4"]
        self.assert_clean()

    def test_cancelled_before_start_never_launches_ffmpeg(self) -> None:
        cancel = threading.Event()
        cancel.set()
        with mock.patch.object(engine.subprocess, "Popen") as popen:
            with self.assertRaises(MergeCancelled):
                self.merger().merge([self.a, self.b], self.output, cancel_event=cancel)
        popen.assert_not_called()
        self._expected_files = []
        self.assert_clean()

    def test_ffmpeg_failure_removes_partial_output_and_script(self) -> None:
        real = engine._run_ffmpeg

        def broken(command, *args, **kwargs):
            return real([*command[:-1], "-definitely_not_an_option", "1", command[-1]],
                        *args, **kwargs)

        with mock.patch.object(engine, "_run_ffmpeg", broken):
            with self.assertRaises(MergeError):
                self.merger(encoder_preset="ultrafast").merge([self.a, self.b], self.output)
        self._expected_files = []
        self.assert_clean()

    def test_keyboard_interrupt_in_callback_kills_ffmpeg_and_cleans_up(self) -> None:
        def progress(current: float, _total: float, _msg: str) -> None:
            if current > 0:
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.merger().merge([self.a, self.b], self.output, progress_callback=progress)
        self._expected_files = []
        self.assert_clean()

    def test_wedged_ffmpeg_is_stopped_by_the_stall_watchdog(self) -> None:
        # A process that stays alive and keeps reporting progress, but whose output
        # time never advances: the failure mode of a deadlocked FFmpeg.
        wedged = (
            "import sys, time\n"
            "while True:\n"
            "    print('out_time_us=0'); print('progress=continue'); sys.stdout.flush()\n"
            "    time.sleep(0.2)\n"
        )
        real = engine._run_ffmpeg
        attempts: list[int] = []
        messages: list[str] = []

        def fake(command, *args, **kwargs):
            attempts.append(1)
            return real([sys.executable, "-c", wedged], *args, **kwargs)

        with mock.patch.object(engine, "_run_ffmpeg", fake), \
                mock.patch.object(engine, "STARTUP_STALL_TIMEOUT_SECONDS", 1.5):
            began = time.monotonic()
            with self.assertRaises(MergeError) as caught:
                self.merger(encoder_preset="ultrafast").merge(
                    [self.a, self.b], self.output, log_callback=messages.append)
        self.assertIn("stopped making progress", str(caught.exception))
        self.assertEqual(len(attempts), 2, "one automatic retry, then give up")
        self.assertIn("FFmpeg stopped responding; retrying once.", messages)
        self.assertLess(time.monotonic() - began, 30)
        self.assertEqual(psutil.Process().children(recursive=True), [])
        self._expected_files = []
        self.assert_clean()

    def test_a_single_stall_is_retried_and_the_render_succeeds(self) -> None:
        wedged = (
            "import sys, time\n"
            "while True:\n"
            "    print('out_time_us=0'); print('progress=continue'); sys.stdout.flush()\n"
            "    time.sleep(0.2)\n"
        )
        real = engine._run_ffmpeg
        calls: list[int] = []
        messages: list[str] = []

        def flaky(command, *args, **kwargs):
            calls.append(1)
            if len(calls) == 1:  # first attempt hangs, the retry runs the real FFmpeg
                return real([sys.executable, "-c", wedged], *args, **kwargs)
            return real(command, *args, **kwargs)

        with mock.patch.object(engine, "_run_ffmpeg", flaky), \
                mock.patch.object(engine, "STARTUP_STALL_TIMEOUT_SECONDS", 1.5):
            self.merger(encoder_preset="ultrafast", default_interval=20.0).merge(
                [self.a, self.b], self.output, log_callback=messages.append)
        self.assertEqual(len(calls), 2)
        self.assertIn("FFmpeg stopped responding; retrying once.", messages)
        self.assertTrue(self.output.is_file() and self.output.stat().st_size > 0)
        self._expected_files = ["merged.mp4"]
        self.assert_clean()

    def test_cli_ctrl_c_exits_130(self) -> None:
        with mock.patch("video_merger.cli.VideoMerger.merge", side_effect=KeyboardInterrupt):
            code = main([str(self.a), str(self.b), "-o", str(self.output)])
        self.assertEqual(code, 130)

    def test_filter_script_is_not_written_next_to_the_output(self) -> None:
        seen: list[Path] = []
        real = engine._run_ffmpeg

        def spy(command, *args, **kwargs):
            option = "-/filter_complex" if "-/filter_complex" in command else "-filter_complex_script"
            seen.append(Path(command[command.index(option) + 1]))
            self.assertEqual(
                sorted(p.name for p in self.out_dir.iterdir() if p.suffix == ".txt"), [])
            return real(command, *args, **kwargs)

        with mock.patch.object(engine, "_run_ffmpeg", spy):
            self.merger(encoder_preset="ultrafast", default_interval=20.0).merge(
                [self.a, self.b], self.output)
        self.assertEqual(seen[0].parent, Path(tempfile.gettempdir()))
        self.assertFalse(seen[0].exists())
        self.assertTrue(self.output.is_file())


if __name__ == "__main__":
    unittest.main()
