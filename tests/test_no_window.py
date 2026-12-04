"""Every FFmpeg/ffprobe child process must be started without a console window.

On Windows a GUI host that runs ``subprocess`` without ``CREATE_NO_WINDOW``
flashes a console for each call. The flag lives in exactly one place,
``video_merger/process.py``; this walks the package source so a module that
starts a process itself (and so might forget the flag) fails here instead of
in somebody's app.
"""

from __future__ import annotations

import ast
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import video_merger
from video_merger import process
from video_merger.media import NO_WINDOW

PACKAGE = Path(video_merger.__file__).parent
SPAWNERS = {"run", "Popen", "check_output", "check_call", "call", "getoutput", "getstatusoutput"}
OS_SPAWNERS = {"system", "popen", "startfile", "spawnl", "spawnv", "execv", "execl"}


def _spawn_calls(tree: ast.AST):
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        owner = node.func.value
        if isinstance(owner, ast.Name) and (
            (owner.id == "subprocess" and node.func.attr in SPAWNERS)
            or (owner.id == "os" and node.func.attr in OS_SPAWNERS)
        ):
            yield node


class NoWindowTests(unittest.TestCase):
    def test_only_the_process_module_starts_processes(self) -> None:
        offenders = []
        for path in sorted(PACKAGE.rglob("*.py")):
            if path.name == "process.py" and path.parent == PACKAGE:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            offenders += [f"{path.relative_to(PACKAGE)}:{call.lineno}" for call in _spawn_calls(tree)]
        self.assertEqual(offenders, [], "start processes through video_merger.process")

    def test_the_process_module_always_passes_the_flag(self) -> None:
        tree = ast.parse(Path(process.__file__).read_text(encoding="utf-8"))
        calls = list(_spawn_calls(tree))
        self.assertGreaterEqual(len(calls), 2)  # run + Popen
        for call in calls:
            flag = next((k for k in call.keywords if k.arg == "creationflags"), None)
            self.assertIsNotNone(flag, f"process.py:{call.lineno} has no creationflags")
            self.assertEqual(getattr(flag.value, "id", None), "NO_WINDOW")

    def test_flag_is_zero_off_windows_and_set_on_it(self) -> None:
        if sys.platform == "win32":
            self.assertEqual(NO_WINDOW, subprocess.CREATE_NO_WINDOW)
        else:
            self.assertEqual(NO_WINDOW, 0)

    def test_helpers_hand_the_flag_to_subprocess(self) -> None:
        with mock.patch.object(subprocess, "run") as run:
            process.run_ffmpeg(["ffmpeg", "-version"])
            process.run_ffprobe(["ffprobe", "-version"])
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["creationflags"], NO_WINDOW)
            self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
        with mock.patch.object(subprocess, "Popen") as popen:
            process.start_ffmpeg(["ffmpeg", "-version"])
        self.assertEqual(popen.call_args.kwargs["creationflags"], NO_WINDOW)

    def test_a_real_library_call_uses_the_helper(self) -> None:
        """probing a file goes through run_ffprobe, whatever module asks."""
        seen = []
        real = process.run_ffmpeg

        def spy(command, **kwargs):
            seen.append(command[0])
            return real(command, **kwargs)

        from tests.media_tools import HAVE_FFMPEG

        if not HAVE_FFMPEG:
            self.skipTest("needs FFmpeg")
        import video_merger.media as media

        with mock.patch.object(media, "run_ffprobe", spy):
            with self.assertRaises(media.MediaError):
                media.probe_video(Path("definitely-missing.mp4"))
        self.assertEqual(seen, ["ffprobe"])


class HelperBehaviourTests(unittest.TestCase):
    def test_missing_program_is_a_media_error(self) -> None:
        with self.assertRaisesRegex(process.MediaError, "Could not run"):
            process.run_ffmpeg(["definitely-not-a-real-program-xyz"])

    def test_timeout_is_a_media_error(self) -> None:
        with mock.patch.object(
            subprocess, "run", side_effect=subprocess.TimeoutExpired("ffmpeg", 2)
        ):
            with self.assertRaisesRegex(process.MediaError, "did not finish within 2 seconds"):
                process.run_ffmpeg(["ffmpeg"], timeout=2)

    def test_text_and_binary_modes(self) -> None:
        text = process.run_ffmpeg([sys.executable, "-X", "utf8", "-c", "print('héllo')"])
        self.assertEqual(text.stdout.strip(), "héllo")
        binary = process.run_ffmpeg([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\x00\\xff')"], text=False)
        self.assertEqual(binary.stdout, b"\x00\xff")

    def test_stdin_is_not_inherited(self) -> None:
        result = process.run_ffmpeg([sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"], timeout=20)
        self.assertEqual(result.stdout.strip(), "''")

    def test_failing_exit_status_is_returned_not_raised(self) -> None:
        result = process.run_ffmpeg([sys.executable, "-c", "import sys; sys.exit(3)"])
        self.assertEqual(result.returncode, 3)


if __name__ == "__main__":
    unittest.main()
