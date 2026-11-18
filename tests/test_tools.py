"""Library-owned FFmpeg helpers: trim a section, grab a frame, GIF to MP4."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.media_tools import HAVE_FFMPEG, make_color_clip, make_clip, pixel, probe, run
from video_merger import (
    MediaError,
    extract_frame,
    gif_to_mp4,
    probe_video,
    save_frame,
    trim_section,
)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@unittest.skipUnless(HAVE_FFMPEG, "needs FFmpeg")
class ToolsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls._tmp.name)
        # 4 s red then 4 s blue, with a key frame only at the start (long GOP)
        red = make_color_clip(cls.dir / "r.mp4", 4, "red", size="320x180", tone=440)
        blue = make_color_clip(cls.dir / "b.mp4", 4, "blue", size="320x180", tone=440)
        listing = cls.dir / "list.txt"
        listing.write_text(f"file '{red.as_posix()}'\nfile '{blue.as_posix()}'\n", encoding="utf-8")
        cls.src = cls.dir / "src.mp4"
        run(["ffmpeg", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
             "-c:v", "libx264", "-g", "240", "-pix_fmt", "yuv420p", "-c:a", "aac", str(cls.src)])
        cls.gif = cls.dir / "odd.gif"
        run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
             "testsrc=size=101x75:rate=10:duration=2", str(cls.gif)])

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def no_leftovers(self) -> None:
        self.assertEqual([p.name for p in self.dir.glob(".*partial*")], [])

    # ---- frames ----------------------------------------------------------
    def test_extract_frame_returns_png_bytes_of_the_right_moment(self) -> None:
        early, late = extract_frame(self.src, 1.0), extract_frame(self.src, 6.0)
        self.assertTrue(early.startswith(PNG_MAGIC) and late.startswith(PNG_MAGIC))
        first, second = self.dir / "e.png", self.dir / "l.png"
        first.write_bytes(early)
        second.write_bytes(late)
        from tests.media_tools import frame_rgb

        self.assertGreater(pixel(frame_rgb(first, 0), 160, 90)[0], 200)   # red
        self.assertGreater(pixel(frame_rgb(second, 0), 160, 90)[2], 200)  # blue

    def test_max_width_shrinks_but_never_enlarges(self) -> None:
        small = self.dir / "small.png"
        small.write_bytes(extract_frame(self.src, 1.0, max_width=100))
        stream = probe(small)["streams"][0]
        self.assertEqual((stream["width"], stream["height"]), (100, 56))
        big = self.dir / "big.png"
        big.write_bytes(extract_frame(self.src, 1.0, max_width=2000))
        self.assertEqual(probe(big)["streams"][0]["width"], 320)

    def test_frame_errors_are_clear(self) -> None:
        for call, message in (
            (lambda: extract_frame(self.dir / "nope.mp4"), "does not exist"),
            (lambda: extract_frame(self.src, -1), "finite number"),
            (lambda: extract_frame(self.src, float("nan")), "finite number"),
            (lambda: extract_frame(self.src, 999), "No frame"),
            (lambda: extract_frame(self.src, 1, max_width=1), "at least 2"),
        ):
            with self.subTest(message), self.assertRaisesRegex(MediaError, message):
                call()

    def test_save_frame_writes_a_png_and_respects_overwrite(self) -> None:
        out = save_frame(self.src, self.dir / "frame.png", 1.0, max_width=160)
        self.assertEqual(out.read_bytes()[:8], PNG_MAGIC)
        with self.assertRaisesRegex(MediaError, "already exists"):
            save_frame(self.src, out, 1.0)
        save_frame(self.src, out, 5.0, overwrite=True)
        with self.assertRaisesRegex(MediaError, r"\.png"):
            save_frame(self.src, self.dir / "frame.jpg", 1.0)
        self.no_leftovers()

    # ---- trimming --------------------------------------------------------
    def test_accurate_trim_is_frame_exact_and_keeps_audio(self) -> None:
        out = trim_section(self.src, self.dir / "acc.mp4", 3.0, 5.5)
        info = probe_video(out)
        self.assertAlmostEqual(info.duration, 2.5, delta=0.1)
        self.assertTrue(info.has_audio)
        from tests.media_tools import frame_rgb

        self.assertGreater(pixel(frame_rgb(out, 0.3), 160, 90)[0], 200)   # still red at 3.3 s
        self.assertGreater(pixel(frame_rgb(out, 2.2), 160, 90)[2], 200)   # blue at 5.2 s
        self.no_leftovers()

    def test_fast_trim_copies_streams_without_reencoding(self) -> None:
        out = trim_section(self.src, self.dir / "fast.mp4", 1.0, 3.0, accurate=False)
        info = probe_video(out)
        self.assertEqual(info.video_codec, "h264")
        self.assertGreater(info.duration, 1.5)   # snaps to a key frame, so it can start early
        self.assertLess(info.duration, 4.2)

    def test_trim_of_a_clip_without_audio(self) -> None:
        mute = make_clip(self.dir / "mute.mp4", 3, size="160x90", audio=False)
        out = trim_section(mute, self.dir / "mute_cut.mp4", 0.5, 2.0)
        self.assertFalse(probe_video(out).has_audio)

    def test_trim_validation(self) -> None:
        for args, message in (
            ((self.dir / "none.mp4", self.dir / "o.mp4", 0, 1), "does not exist"),
            ((self.src, self.dir / "o.mp4", 2, 2), "after the start"),
            ((self.src, self.dir / "o.mp4", 3, 1), "after the start"),
            ((self.src, self.dir / "o.mp4", -1, 1), "finite"),
            ((self.src, self.src, 0, 1), "different from the input"),
            ((self.src, self.dir / "missing_dir" / "o.mp4", 0, 1), "directory does not exist"),
            ((self.src, self.dir / "noext", 0, 1), "file extension"),
        ):
            with self.subTest(message), self.assertRaisesRegex(MediaError, message):
                trim_section(*args)
        self.no_leftovers()

    def test_trim_will_not_overwrite_by_default(self) -> None:
        out = trim_section(self.src, self.dir / "keep.mp4", 0, 1)
        before = out.read_bytes()
        with self.assertRaisesRegex(MediaError, "already exists"):
            trim_section(self.src, out, 1, 2)
        self.assertEqual(out.read_bytes(), before)
        trim_section(self.src, out, 1, 2, overwrite=True)
        self.assertNotEqual(out.read_bytes(), before)

    def test_failed_trim_keeps_the_existing_file_and_leaves_nothing(self) -> None:
        bad = self.dir / "not_video.mp4"
        bad.write_bytes(b"this is not a video")
        out = self.dir / "survivor.mp4"
        out.write_bytes(b"precious")
        with self.assertRaisesRegex(MediaError, "Trimming failed"):
            trim_section(bad, out, 0, 1, overwrite=True)
        self.assertEqual(out.read_bytes(), b"precious")
        self.no_leftovers()

    def test_trim_past_the_end_gives_what_is_there_or_a_clear_error(self) -> None:
        try:
            out = trim_section(self.src, self.dir / "tail.mp4", 7.0, 20.0)
        except MediaError as exc:
            self.assertIn("Trimming failed", str(exc))
        else:
            self.assertAlmostEqual(probe_video(out).duration, 1.0, delta=0.3)

    # ---- GIF -------------------------------------------------------------
    def test_gif_to_mp4_makes_a_playable_even_sized_h264_file(self) -> None:
        out = gif_to_mp4(self.gif, self.dir / "anim.mp4")
        info = probe_video(out)
        self.assertEqual(info.video_codec, "h264")
        self.assertEqual((info.width % 2, info.height % 2), (0, 0))
        self.assertEqual((info.width, info.height), (100, 74))
        self.assertAlmostEqual(info.duration, 2.0, delta=0.3)
        pix_fmt = probe(out)["streams"][0]["pix_fmt"]
        self.assertEqual(pix_fmt, "yuv420p")

    def test_gif_validation(self) -> None:
        with self.assertRaisesRegex(MediaError, "does not exist"):
            gif_to_mp4(self.dir / "no.gif", self.dir / "x.mp4")
        with self.assertRaisesRegex(MediaError, "CRF"):
            gif_to_mp4(self.gif, self.dir / "x.mp4", crf=99)
        out = gif_to_mp4(self.gif, self.dir / "twice.mp4")
        with self.assertRaisesRegex(MediaError, "already exists"):
            gif_to_mp4(self.gif, out)

    def test_merging_works_on_a_converted_gif(self) -> None:
        from video_merger import MergeOptions, VideoMerger

        anim = gif_to_mp4(self.gif, self.dir / "for_merge.mp4")
        out = self.dir / "gif_merged.mp4"
        VideoMerger(MergeOptions(overwrite=True, no_audio=True)).merge([anim, self.src], out)
        self.assertTrue(out.is_file())

    def test_a_missing_ffmpeg_is_reported_not_crashed(self) -> None:
        with self.assertRaisesRegex(MediaError, "Could not run"):
            extract_frame(self.src, 1.0, ffmpeg="no-such-ffmpeg-binary")
        with self.assertRaisesRegex(MediaError, "Could not run"):
            trim_section(self.src, self.dir / "never.mp4", 0, 1, ffmpeg="no-such-ffmpeg-binary")
        self.no_leftovers()


if __name__ == "__main__":
    unittest.main()
