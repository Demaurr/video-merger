"""Command-line coverage for the advanced features, --batch and --progress-json."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from tests.media_tools import HAVE_FFMPEG, make_clip, probe
from video_merger.cli import _merge_options, _parse_command_line, _size_mb, build_parser, main
from video_merger.events import JsonEvents, parse_speed
from video_merger.models import (
    AudioMode,
    HwAccel,
    MergeError,
    TransitionKind,
    VideoCodec,
)


def options_for(*argv: str):
    parser = build_parser()
    args = _parse_command_line(parser, ["a.mp4", "b.mp4", *argv])
    return _merge_options(args, {}, {}, {}, {})


def cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(list(argv))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


class FlagParsingTests(unittest.TestCase):
    def test_defaults_are_unchanged(self) -> None:
        options = options_for()
        self.assertIs(options.codec, VideoCodec.H264)
        self.assertIs(options.hw_accel, HwAccel.NONE)
        self.assertIsNone(options.transition)
        self.assertIsNone(options.title)
        self.assertIsNone(options.watermark)
        self.assertIsNone(options.ducking)
        self.assertIsNone(options.loudness_target)
        self.assertFalse(options.captions)

    def test_encoding_flags(self) -> None:
        options = options_for("--codec", "av1", "--hw", "auto", "--crf", "28", "--threads", "4")
        self.assertEqual((options.codec, options.hw_accel, options.crf, options.threads),
                         (VideoCodec.AV1, HwAccel.AUTO, 28, 4))
        options = options_for("--target-size", "25MB", "--no-two-pass")
        self.assertEqual((options.target_size_mb, options.two_pass), (25.0, False))
        self.assertTrue(options_for("--bitrate", "2M", "--two-pass").two_pass)

    def test_size_units(self) -> None:
        for text, megabytes in (("25", 25), ("25MB", 25), ("25m", 25), ("512KB", 0.5),
                                ("1.5GB", 1536), (".5MB", 0.5), (" 8 MB ", 8)):
            with self.subTest(text):
                self.assertAlmostEqual(_size_mb(text), megabytes)
        for bad in ("", "abc", "-5MB", "0", "5TB", "MB"):
            with self.subTest(bad), self.assertRaises(Exception):
                _size_mb(bad)

    def test_look_flags(self) -> None:
        options = options_for(
            "--transition", "wipe-left", "--transition-duration", "0.8",
            "--title", "My trip", "--title-duration", "2", "--title-position", "top",
            "--title-size", "50", "--captions", "--caption-position", "top-right",
            "--text-color", "#ffcc00", "--no-text-box",
            "--watermark", "logo.png", "--watermark-position", "top-left",
            "--watermark-size", "0.2", "--watermark-opacity", "0.7", "--watermark-margin", "30",
            "--audio-crossfade", "0",
        )
        self.assertEqual((options.transition.kind, options.transition.duration),
                         (TransitionKind.WIPE_LEFT, 0.8))
        self.assertEqual((options.title.text, options.title.duration, options.title.style.position,
                          options.title.style.font_size), ("My trip", 2.0, "top", 50))
        self.assertTrue(options.captions)
        self.assertEqual((options.caption_style.position, options.caption_style.color,
                          options.caption_style.box), ("top-right", "#ffcc00", False))
        self.assertEqual((options.watermark.position, options.watermark.width,
                          options.watermark.opacity, options.watermark.margin),
                         ("top-left", 0.2, 0.7, 30))

    def test_custom_captions_may_contain_equals_signs(self) -> None:
        options = options_for("--caption", "a.mp4=Fish = chips", "--caption", "b.mp4=Second")
        self.assertEqual(sorted(options.file_captions.values()), ["Fish = chips", "Second"])

    def test_normalize_with_and_without_a_value(self) -> None:
        self.assertEqual(options_for("--normalize").loudness_target, -16.0)
        self.assertEqual(options_for("--normalize", "-23").loudness_target, -23.0)
        self.assertIsNone(options_for().loudness_target)

    def test_ducking_implies_mixing(self) -> None:
        options = options_for("--audio-from", "music.wav", "--duck", "--duck-ratio", "5")
        self.assertIs(options.audio_mode, AudioMode.MIX)
        self.assertEqual(options.ducking.ratio, 5.0)

    def test_bad_values_are_rejected_by_the_parser(self) -> None:
        for bad in (["--crf", "99"], ["--codec", "divx"], ["--hw", "gpu"], ["--threads", "0"],
                    ["--normalize", "5"], ["--watermark-opacity", "2"], ["--title-size", "3"],
                    ["--transition", "spin"], ["--caption", "no-equals"], ["--batch-workers", "0"],
                    ["--text-color", "red"][:1] + ["--duck-threshold", "0"]):
            with self.subTest(bad), self.assertRaises(SystemExit):
                options_for(*bad)

    def test_incompatible_combinations_are_merge_errors(self) -> None:
        for bad in (["--transition", "crossfade", "--split"], ["--transition", "crossfade", "--pip"],
                    ["--audio-crossfade", "0.1", "--transition", "crossfade"],
                    ["--duck"],  # no soundtrack
                    ["--target-size", "5", "--bitrate", "2M"], ["--crf", "20", "--bitrate", "2M"],
                    ["--two-pass"]):
            with self.subTest(bad), self.assertRaises(MergeError):
                options_for(*bad)


class ProfileAndInfoTests(unittest.TestCase):
    def setUp(self) -> None:
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self) -> None:
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_new_settings_survive_a_profile_round_trip(self) -> None:
        flags = ["--codec", "h265", "--hw", "auto", "--target-size", "12MB", "--transition", "slide-left",
                 "--transition-duration", "0.7", "--title", "Hi there", "--captions",
                 "--caption", "a.mp4=Custom", "--watermark", "logo.png", "--watermark-opacity", "0.5",
                 "--normalize", "-18", "--threads", "3", "--text-color", "#00ff00"]
        code, _, err = cli("a.mp4", "b.mp4", *flags, "--save-profile", "rich")
        self.assertEqual(code, 0, err)
        saved = json.loads(Path("config", "rich.json").read_text(encoding="utf-8"))
        self.assertNotIn("batch", saved)
        self.assertNotIn("progress_json", saved)
        parser = build_parser()
        loaded = _merge_options(_parse_command_line(parser, ["a.mp4", "b.mp4", "--profile", "rich"]),
                                {}, {}, {}, {})
        direct = options_for(*flags)
        for name in ("codec", "hw_accel", "target_size_mb", "transition", "title", "captions",
                     "file_captions", "watermark", "loudness_target", "threads", "caption_style"):
            with self.subTest(name):
                self.assertEqual(getattr(loaded, name), getattr(direct, name))

    def test_command_line_overrides_a_profile(self) -> None:
        cli("a.mp4", "b.mp4", "--codec", "h265", "--normalize", "-20", "--save-profile", "base")
        parser = build_parser()
        args = _parse_command_line(parser, ["a.mp4", "b.mp4", "--profile", "base", "--codec", "vp9"])
        self.assertEqual((args.codec, args.loudness_target), ("vp9", -20.0))

    def test_info_lists_only_the_features_in_use(self) -> None:
        a, b = Path("a.mp4"), Path("b.mp4")
        from unittest.mock import patch
        from video_merger.media import VideoInfo

        infos = [VideoInfo(a.resolve(), 10, 320, 180, True), VideoInfo(b.resolve(), 10, 320, 180, True)]
        with patch("video_merger.cli.probe_video", side_effect=infos):
            code, out, err = cli("a.mp4", "b.mp4", "--info", "--codec", "av1", "--transition", "crossfade",
                                 "--title", "T", "--normalize", "--target-size", "10MB")
        self.assertEqual(code, 0, err)
        for text in ("Codec: av1", "Transition: crossfade", "Title: 'T'", "Loudness normalisation: -16 LUFS",
                     "target size 10 MB"):
            self.assertIn(text, out)
        with patch("video_merger.cli.probe_video", side_effect=infos):
            _, plain, _ = cli("a.mp4", "b.mp4", "--info")
        for text in ("Codec:", "Transition:", "Watermark:", "Loudness"):
            self.assertNotIn(text, plain)


class EventStreamTests(unittest.TestCase):
    def collect(self, **kwargs):
        stream = io.StringIO()
        return stream, JsonEvents(stream, **kwargs)

    def lines(self, stream: io.StringIO) -> list[dict]:
        return [json.loads(line) for line in stream.getvalue().splitlines()]

    def test_parse_speed(self) -> None:
        self.assertEqual(parse_speed("2.1x"), 2.1)
        self.assertEqual(parse_speed(" 10x "), 10.0)
        for bad in ("", "N/A", "fast", "x", None):
            self.assertIsNone(parse_speed(bad))

    def test_every_line_is_json_with_a_schema(self) -> None:
        stream, events = self.collect(min_interval=0)
        events.start(inputs=["a"], output="o")
        events.progress(1.0, 4.0, "2.0x")
        events.log("warn")
        events.done(output="o")
        events.error("bad")
        events.cancelled()
        docs = self.lines(stream)
        self.assertEqual([d["event"] for d in docs], ["start", "progress", "log", "done", "error", "cancelled"])
        self.assertTrue(all(d["schema"] == 1 for d in docs))
        self.assertEqual(docs[1]["percent"], 25.0)
        self.assertEqual(docs[1]["speed"], 2.0)

    def test_progress_is_throttled_but_the_last_update_always_goes_out(self) -> None:
        stream, events = self.collect(min_interval=60)
        for step in range(1, 50):
            events.progress(step, 100, "1x")
        events.progress(100, 100, "1x")
        percents = [d["percent"] for d in self.lines(stream)]
        self.assertEqual(percents[0], 1.0)
        self.assertEqual(percents[-1], 100.0)
        self.assertLessEqual(len(percents), 3)

    def test_unknown_speed_is_null_and_never_nan(self) -> None:
        stream, events = self.collect(min_interval=0)
        events.progress(0, 10, "N/A")
        events.progress(float("nan"), 10, "")
        text = stream.getvalue()
        self.assertNotIn("NaN", text)
        self.assertIsNone(json.loads(text.splitlines()[0])["speed"])

    def test_zero_total_does_not_divide_by_zero(self) -> None:
        stream, events = self.collect(min_interval=0)
        events.progress(0, 0, "")
        self.assertEqual(self.lines(stream)[0]["percent"], 0.0)

    def test_output_is_ascii_even_for_unicode_text(self) -> None:
        stream, events = self.collect()
        events.error("échec — 失敗")
        raw = stream.getvalue()
        self.assertTrue(raw.isascii())
        self.assertEqual(json.loads(raw)["message"], "échec — 失敗")

    def test_a_closed_pipe_does_not_raise(self) -> None:
        stream = io.StringIO()
        events = JsonEvents(stream)
        stream.close()
        events.error("nobody is listening")  # must not raise

    def test_parallel_jobs_never_interleave_inside_a_line(self) -> None:
        stream, events = self.collect(min_interval=0)

        def work(job: int) -> None:
            for step in range(200):
                events.progress(step, 200, "1x", job=job)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(1, 6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        docs = self.lines(stream)  # every line parses
        self.assertEqual({d["job"] for d in docs}, {1, 2, 3, 4, 5})

    def test_eta_appears_once_enough_has_been_done(self) -> None:
        stream, events = self.collect(min_interval=0)
        events.start()
        import time

        time.sleep(0.05)
        events.progress(50, 100, "1x")
        doc = self.lines(stream)[1]
        self.assertGreater(doc["eta_seconds"], 0)


@unittest.skipUnless(HAVE_FFMPEG, "needs FFmpeg")
class CliRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls._tmp.name)
        cls.a = make_clip(cls.dir / "a.mp4", 5, size="160x90")
        cls.b = make_clip(cls.dir / "b.mp4", 5, size="160x90", freq=440)
        cls.logo = cls.dir / "logo.png"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=lime:s=32x32",
                        "-frames:v", "1", str(cls.logo)], check=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def path(self, name: str) -> str:
        return str(self.dir / name)

    # ---- single merge ----------------------------------------------------
    def test_all_new_flags_render_together(self) -> None:
        out = self.path("flags.mp4")
        code, stdout, err = cli(
            str(self.a), str(self.b), "-o", out, "--overwrite", "--codec", "h265", "--preset", "ultrafast",
            "--transition", "crossfade", "--transition-duration", "0.4", "--title", "CLI title",
            "--captions", "--watermark", str(self.logo), "--normalize", "--hw", "auto", "--threads", "2",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("Created", stdout)
        stream = next(s for s in probe(Path(out))["streams"] if s["codec_type"] == "video")
        self.assertIn(stream["codec_name"], {"hevc", "h264"})

    def test_invalid_combination_reports_a_clean_error(self) -> None:
        code, _, err = cli(str(self.a), str(self.b), "-o", self.path("x.mp4"), "--split", "--transition", "wipe-left")
        self.assertEqual(code, 1)
        self.assertIn("Transitions apply", err)

    # ---- --progress-json -------------------------------------------------
    def test_progress_json_keeps_stdout_machine_readable(self) -> None:
        out = self.path("pj.mp4")
        proc = subprocess.run(
            [sys.executable, "-W", "ignore", "-m", "video_merger", str(self.a), str(self.b), "-o", out,
             "--overwrite", "--progress-json"],
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        docs = [json.loads(line) for line in proc.stdout.splitlines()]  # every stdout line is JSON
        events = [d["event"] for d in docs]
        self.assertEqual(events[0], "start")
        self.assertEqual(events[-1], "done")
        self.assertIn("progress", events)
        self.assertEqual(docs[-1]["output"], str(Path(out)))
        self.assertEqual(max(d["percent"] for d in docs if d["event"] == "progress"), 100.0)
        self.assertNotIn("Created", proc.stdout)
        self.assertIn("Preparing", proc.stderr)  # human text went to stderr instead

    def test_progress_json_reports_errors_as_events(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-W", "ignore", "-m", "video_merger", str(self.a), self.path("ghost.mp4"),
             "-o", self.path("e.mp4"), "--overwrite", "--progress-json"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 1)
        docs = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual(docs[-1]["event"], "error")
        self.assertIn("does not exist", docs[-1]["message"])

    # ---- --batch ---------------------------------------------------------
    def batch_file(self, name: str, text: str) -> str:
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_text_batch_with_shared_options(self) -> None:
        o1, o2 = self.path("t1.mp4"), self.path("t2.mp4")
        listing = self.batch_file("jobs.txt", f"""
# two quick jobs
"{self.a}" "{self.b}" -o "{o1}" --interval 1

"{self.b}" "{self.a}" -o "{o2}" --interval 2
""")
        code, out, err = cli("--batch", listing, "--overwrite", "--preset", "ultrafast", "--codec", "h265")
        self.assertEqual(code, 0, err)
        self.assertIn("Batch finished: 2 done, 0 failed", err)
        for path in (o1, o2):
            stream = next(s for s in probe(Path(path))["streams"] if s["codec_type"] == "video")
            self.assertEqual(stream["codec_name"], "hevc")  # the shared --codec reached every job

    def test_json_manifest_workers_retries_and_report(self) -> None:
        outputs = [self.path(f"m{i}.mp4") for i in range(3)]
        manifest = {
            "workers": 2, "retries": 1, "defaults": ["--overwrite", "--preset", "ultrafast"],
            "jobs": [
                [str(self.a), str(self.b), "-o", outputs[0]],
                {"args": [str(self.b), str(self.a), "-o", outputs[1], "--interval", "1"]},
                f'"{self.a}" "{self.b}" -o "{outputs[2]}" --fade-in 0.5',
            ],
        }
        report = self.path("report.json")
        code, _, err = cli("--batch", self.batch_file("m.json", json.dumps(manifest)), "--batch-report", report)
        self.assertEqual(code, 0, err)
        self.assertIn("2 worker(s)", err)
        data = json.loads(Path(report).read_text(encoding="utf-8"))
        self.assertEqual(data["summary"]["done"], 3)
        self.assertEqual([j["state"] for j in data["jobs"]], ["done"] * 3)
        self.assertTrue(all(Path(o).is_file() for o in outputs))

    def test_cli_workers_override_the_manifest(self) -> None:
        manifest = {"workers": 1, "jobs": [[str(self.a), str(self.b), "-o", self.path("w.mp4"), "--overwrite"]]}
        code, _, err = cli("--batch", self.batch_file("w.json", json.dumps(manifest)), "--batch-workers", "3")
        self.assertEqual(code, 0, err)
        self.assertIn("3 worker(s)", err)

    def test_a_failing_job_gives_exit_code_one_but_the_rest_finish(self) -> None:
        good, bad = self.path("g.mp4"), self.path("bad.mp4")
        listing = self.batch_file("mixed.txt", f"""
"{self.a}" "{self.b}" -o "{good}" --overwrite --preset ultrafast
"{self.a}" "{self.dir / 'ghost.mp4'}" -o "{bad}" --overwrite
""")
        report = self.path("mixed.json")
        code, _, err = cli("--batch", listing, "--batch-report", report)
        self.assertEqual(code, 1)
        self.assertIn("FAILED", err)
        data = json.loads(Path(report).read_text(encoding="utf-8"))
        self.assertEqual([j["state"] for j in data["jobs"]], ["done", "failed"])
        self.assertIn("does not exist", data["jobs"][1]["error"])
        self.assertTrue(Path(good).is_file())
        self.assertFalse(Path(bad).exists())

    def test_stop_on_error_skips_the_rest(self) -> None:
        listing = self.batch_file("stop.txt", f"""
"{self.a}" "{self.dir / 'ghost.mp4'}" -o "{self.path('s1.mp4')}" --overwrite
"{self.a}" "{self.b}" -o "{self.path('s2.mp4')}" --overwrite --preset ultrafast
""")
        report = self.path("stop.json")
        code, _, _ = cli("--batch", listing, "--stop-on-error", "--batch-report", report)
        self.assertEqual(code, 1)
        data = json.loads(Path(report).read_text(encoding="utf-8"))
        self.assertEqual([j["state"] for j in data["jobs"]], ["failed", "cancelled"])
        self.assertFalse(Path(self.path("s2.mp4")).exists())

    def test_one_invalid_line_stops_the_whole_batch_before_it_starts(self) -> None:
        ok = self.path("never.mp4")
        listing = self.batch_file("invalid.txt", f"""
"{self.a}" "{self.b}" -o "{ok}" --overwrite
"{self.a}" "{self.b}" -o "{self.path('x.mp4')}" --crf 999
"{self.a}" -o "{self.path('y.mp4')}"
"{self.a}" "{self.b}" -o "{self.path('z.mp4')}" --split --transition crossfade
""")
        code, _, err = cli("--batch", listing)
        self.assertEqual(code, 2)
        self.assertIn("not started", err)
        for number in (2, 3, 4):
            self.assertIn(f"job {number}", err)
        self.assertNotIn("job 1:", err)
        self.assertFalse(Path(ok).exists())

    def test_duplicate_outputs_in_a_batch_are_refused_up_front(self) -> None:
        same = self.path("same.mp4")
        listing = self.batch_file("dupe.txt", f'"{self.a}" "{self.b}" -o "{same}" --overwrite\n'
                                              f'"{self.b}" "{self.a}" -o "{same}" --overwrite\n')
        code, _, err = cli("--batch", listing)
        self.assertEqual(code, 2)
        self.assertIn("already writes", err)

    def test_batch_file_problems(self) -> None:
        for name, text, message in (
            ("empty.txt", "# nothing here\n\n", "no jobs"),
            ("bad.json", "{not json", "Could not parse"),
            ("nojobs.json", json.dumps({"workers": 2}), "needs a"),
            ("unknown.json", json.dumps({"jobs": [["a"]], "speed": 2}), "Unknown batch manifest"),
            ("badjob.json", json.dumps({"jobs": [42]}), "command line"),
        ):
            with self.subTest(name):
                code, _, err = cli("--batch", self.batch_file(name, text))
                self.assertEqual(code, 1, err)
                self.assertIn(message, err)
        code, _, err = cli("--batch", self.path("does_not_exist.txt"))
        self.assertEqual(code, 1)
        self.assertIn("Could not read", err)

    def test_inputs_on_the_command_line_are_refused_in_batch_mode(self) -> None:
        listing = self.batch_file("x.txt", f'"{self.a}" "{self.b}" -o "{self.path("q.mp4")}"\n')
        code, _, err = cli(str(self.a), "--batch", listing)
        self.assertEqual(code, 2)
        self.assertIn("inside the batch file", err)

    def test_a_job_cannot_start_a_nested_batch(self) -> None:
        listing = self.batch_file("nest.txt", f'--batch other.txt "{self.a}" "{self.b}"\n')
        code, _, err = cli("--batch", listing)
        self.assertEqual(code, 2)
        self.assertIn("another batch", err)

    def test_batch_progress_json_has_per_job_events(self) -> None:
        outs = [self.path(f"bj{i}.mp4") for i in range(2)]
        listing = self.batch_file("bj.txt", "\n".join(
            f'"{self.a}" "{self.b}" -o "{o}" --overwrite --preset ultrafast' for o in outs) + "\n")
        proc = subprocess.run(
            [sys.executable, "-W", "ignore", "-m", "video_merger", "--batch", listing,
             "--batch-workers", "2", "--progress-json"],
            capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        docs = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual(docs[0], {"schema": 1, "event": "batch_start", "jobs": 2, "workers": 2})
        self.assertEqual(docs[-1]["event"], "batch_done")
        self.assertEqual(docs[-1]["summary"]["done"], 2)
        for job in (1, 2):
            kinds = [d["event"] for d in docs if d.get("job") == job]
            self.assertEqual(kinds[0], "start")
            self.assertEqual(kinds[-1], "done")
        self.assertNotIn("Created", proc.stdout)


if __name__ == "__main__":
    unittest.main()
