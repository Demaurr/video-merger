"""Real FFmpeg renders of the advanced features, checked on the output itself.

Pictures are checked by reading pixels, sound by measuring levels, sizes by
looking at the file, so a feature that silently does nothing fails here.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.media_tools import (
    HAVE_FFMPEG,
    band_level,
    frame_rgb,
    frames_differ,
    loudness_of,
    make_color_clip,
    pixel,
    probe,
    run,
    stream_durations,
)
from video_merger import (
    AudioMode,
    Ducking,
    HwAccel,
    MergeError,
    MergeOptions,
    TextStyle,
    TitleCard,
    Transition,
    VideoCodec,
    VideoMerger,
    Watermark,
)
from video_merger import encoding
from video_merger.encoding import EncoderChoice


def near(actual: tuple[int, int, int], expected: tuple[int, int, int], tolerance: int = 40) -> bool:
    return all(abs(a - e) <= tolerance for a, e in zip(actual, expected))


@unittest.skipUnless(HAVE_FFMPEG, "needs FFmpeg")
class AdvancedRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls._tmp.name)
        cls.red = make_color_clip(cls.dir / "red.mp4", 8, "red", size="320x180", tone=440)
        cls.blue = make_color_clip(cls.dir / "blue.mp4", 8, "blue", size="320x180", tone=660)
        cls.music = cls.dir / "music.wav"
        run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
             "sine=frequency=220:duration=30", "-af", "volume=0.4", str(cls.music)])
        cls.logo = cls.dir / "logo.png"
        run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
             "color=c=lime:s=64x32", "-frames:v", "1", str(cls.logo)])

    @classmethod
    def tearDownClass(cls) -> None:
        encoding.clear_encoder_cache()
        cls._tmp.cleanup()

    def merge(self, name: str, inputs=None, ext: str = "mp4", logs=None, **options) -> Path:
        out = self.dir / f"{name}.{ext}"
        VideoMerger(MergeOptions(overwrite=True, **options)).merge(
            inputs or [self.red, self.blue], out,
            log_callback=logs.append if logs is not None else None,
        )
        self.assertTrue(out.is_file() and out.stat().st_size > 0)
        return out

    def video_stream(self, path: Path) -> dict:
        return next(s for s in probe(path)["streams"] if s["codec_type"] == "video")

    # ---- 14: codecs ------------------------------------------------------
    def test_each_codec_produces_that_codec(self) -> None:
        for codec, expected, ext in (
            ("h264", "h264", "mp4"),
            ("h265", "hevc", "mp4"),
            ("av1", "av1", "mp4"),
            ("vp9", "vp9", "webm"),
        ):
            with self.subTest(codec):
                out = self.merge(f"codec_{codec}", codec=codec, encoder_preset="ultrafast", ext=ext)
                self.assertEqual(self.video_stream(out)["codec_name"], expected)
                video, audio = stream_durations(out)
                self.assertAlmostEqual(video, audio, delta=0.2)

    def test_h265_in_mp4_is_tagged_for_apple_players(self) -> None:
        out = self.merge("hvc1", codec="h265", encoder_preset="ultrafast")
        self.assertEqual(self.video_stream(out)["codec_tag_string"], "hvc1")

    def test_webm_gets_opus_audio_and_rejects_h264(self) -> None:
        out = self.merge("opus", codec="vp9", encoder_preset="ultrafast", ext="webm")
        audio = next(s for s in probe(out)["streams"] if s["codec_type"] == "audio")
        self.assertEqual(audio["codec_name"], "opus")
        with self.assertRaisesRegex(MergeError, "webm"):
            self.merge("bad", codec="h264", ext="webm")

    def test_crf_changes_the_file_size(self) -> None:
        noisy = make_color_clip(self.dir / "grain.mp4", 4, "gray", size="320x180", noise=40, tone=300)
        small = self.merge("crf_high", [noisy, noisy], crf=38, encoder_preset="ultrafast")
        big = self.merge("crf_low", [noisy, noisy], crf=12, encoder_preset="ultrafast")
        self.assertGreater(big.stat().st_size, small.stat().st_size * 2)

    # ---- 13: hardware ----------------------------------------------------
    def test_auto_hardware_always_produces_a_playable_file(self) -> None:
        logs: list[str] = []
        out = self.merge("hw_auto", hw_accel="auto", logs=logs)
        self.assertEqual(self.video_stream(out)["codec_name"], "h264")
        choice = encoding.resolve_encoder(MergeOptions(hw_accel="auto"))
        # Whatever this machine has, the note and the encoder agree.
        self.assertEqual(bool(choice.note), not choice.is_hardware)
        self.assertEqual(any("using the CPU" in line for line in logs), not choice.is_hardware)

    def test_detection_only_reports_encoders_that_really_work(self) -> None:
        found = encoding.detect_hardware_encoders("ffmpeg")
        for family, codecs in found.items():
            for codec in codecs:
                name = encoding.HARDWARE_ENCODERS[family][codec]
                self.assertTrue(encoding.encoder_works("ffmpeg", name), name)
        self.assertFalse(encoding.encoder_works("ffmpeg", "no_such_encoder"))

    def test_runtime_hardware_failure_retries_on_the_cpu(self) -> None:
        broken = EncoderChoice("h264_not_a_real_encoder", VideoCodec.H264, HwAccel.NVENC)
        logs: list[str] = []
        from unittest import mock
        with mock.patch("video_merger.engine.resolve_encoder", return_value=broken):
            out = self.merge("hw_broken", logs=logs)
        self.assertEqual(self.video_stream(out)["codec_name"], "h264")
        self.assertTrue(any("retrying on the CPU" in line for line in logs), logs)

    # ---- 15: target size / two pass -------------------------------------
    def test_target_size_is_hit_and_not_exceeded(self) -> None:
        noisy = make_color_clip(self.dir / "grain2.mp4", 10, "gray", size="640x360", noise=30, tone=300)
        for target in (0.6, 1.5):
            with self.subTest(target):
                out = self.merge(f"size_{target}", [noisy, noisy], target_size_mb=target, encoder_preset="veryfast")
                size_mb = out.stat().st_size / 1024 / 1024
                self.assertLessEqual(size_mb, target * 1.02, f"{size_mb:.2f} MB > {target}")
                self.assertGreaterEqual(size_mb, target * 0.7, f"{size_mb:.2f} MB far below {target}")

    def test_two_pass_runs_both_passes_and_cleans_up(self) -> None:
        noisy = make_color_clip(self.dir / "grain3.mp4", 4, "gray", size="320x180", noise=30, tone=300)
        logs: list[str] = []
        before = set(Path(tempfile.gettempdir()).glob("video-merger-pass-*"))
        progress: list[float] = []
        out = self.dir / "two_pass.mp4"
        VideoMerger(MergeOptions(bitrate="400k", two_pass=True, overwrite=True,
                                 encoder_preset="ultrafast")).merge(
            [noisy, noisy], out,
            progress_callback=lambda cur, total, _speed: progress.append(cur / total),
            log_callback=logs.append,
        )
        self.assertTrue(out.is_file())
        # one 0..1 range across both passes: it climbs to ~0.5 then to 1
        self.assertAlmostEqual(max(progress), 1.0, delta=0.01)
        self.assertTrue(any(0.45 < value < 0.55 for value in progress) or max(progress[: len(progress) // 2]) <= 0.55)
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("video-merger-pass-*")), before)
        self.assertEqual(list(self.dir.glob("*.partial*")), [])

    def test_two_pass_bitrate_lands_near_the_request(self) -> None:
        noisy = make_color_clip(self.dir / "grain4.mp4", 6, "gray", size="640x360", noise=30)
        for two_pass in (True, False):
            with self.subTest(two_pass=two_pass):
                out = self.merge(f"rate_{two_pass}", [noisy, noisy], bitrate="1500k", two_pass=two_pass,
                                 no_audio=True, encoder_preset="veryfast")
                want = 1_500_000 * 12 / 8
                self.assertLess(abs(out.stat().st_size - want) / want, 0.15)

    def test_target_size_too_small_is_an_error_not_a_bad_file(self) -> None:
        with self.assertRaisesRegex(MergeError, "too small"):
            self.merge("tiny", target_size_mb=0.001)
        self.assertFalse((self.dir / "tiny.mp4").exists())

    # ---- 22: transitions -------------------------------------------------
    def test_crossfade_shortens_output_by_the_overlaps_and_blends_colors(self) -> None:
        out = self.merge("xfade", default_interval=2.0, transition=Transition("crossfade", 1.0))
        # 8 sections of 2 s, 7 one-second overlaps
        video, audio = stream_durations(out)
        self.assertAlmostEqual(video, 16 - 7, delta=0.15)
        self.assertAlmostEqual(audio, video, delta=0.2)
        # first boundary is at 2 s: the blend runs 1.0 .. 2.0 - mid-blend is purple
        mid = pixel(frame_rgb(out, 1.5), 160, 90)
        self.assertTrue(mid[0] > 60 and mid[2] > 60, f"not blended: {mid}")
        self.assertTrue(near(pixel(frame_rgb(out, 0.2), 160, 90), (255, 0, 0)))

    def test_wipe_splits_the_picture(self) -> None:
        out = self.merge("wipe", default_interval=2.0, transition=Transition("wipe-left", 1.0))
        frame = frame_rgb(out, 1.5)
        left, right = pixel(frame, 10, 90), pixel(frame, 310, 90)
        self.assertNotEqual(max(range(3), key=lambda i: left[i]), max(range(3), key=lambda i: right[i]))

    def test_dip_to_black_goes_dark_in_the_middle(self) -> None:
        out = self.merge("dip", default_interval=2.0, transition=Transition("dip-to-black", 1.0))
        self.assertLess(sum(pixel(frame_rgb(out, 1.5), 160, 90)), 120)

    def test_transitions_survive_speed_changes_and_uneven_sections(self) -> None:
        out = self.merge(
            "xfade_speed", default_interval=1.5, default_speed=2.0,
            transition=Transition("slide-left", 0.4),
            file_trims={self.red: [(0.0, 3.3)], self.blue: [(1.0, 7.5)]},
        )
        video, audio = stream_durations(out)
        self.assertAlmostEqual(audio, video, delta=0.25)

    def test_sliver_sections_do_not_break_a_transition(self) -> None:
        out = self.merge("sliver", default_interval=1.0, transition=Transition("crossfade", 0.5),
                         file_trims={self.red: [(0.0, 2.02)]})
        self.assertGreater(float(probe(out)["format"]["duration"]), 1.0)

    def test_too_many_sections_for_transitions_is_a_clear_error(self) -> None:
        with self.assertRaisesRegex(MergeError, "at most 300 sections"):
            self.merge("many", default_interval=0.01, transition=Transition())

    def test_audio_crossfade_renders_with_unchanged_length(self) -> None:
        plain = self.merge("acf_off", default_interval=1.0)
        faded = self.merge("acf_on", default_interval=1.0, audio_crossfade=0.04)
        self.assertAlmostEqual(
            float(probe(faded)["format"]["duration"]), float(probe(plain)["format"]["duration"]), delta=0.1
        )

    def test_audio_crossfade_dips_the_level_at_each_cut(self) -> None:
        """A tone cut at a boundary is full-level at the cut; with the fade it dips."""
        tone = self.dir / "tone.mp4"
        make_color_clip(tone, 6, "gray", size="320x180", tone=500, volume=0.8)
        plain = self.merge("cut_plain", [tone, tone], default_interval=1.0)
        faded = self.merge("cut_faded", [tone, tone], default_interval=1.0, audio_crossfade=0.1)
        # 80 ms window centred on the first cut at t = 1 s, and a mid-section one
        at_cut = (band_level(plain, 0.96, 0.08, 500), band_level(faded, 0.96, 0.08, 500))
        inside = (band_level(plain, 0.4, 0.2, 500), band_level(faded, 0.4, 0.2, 500))
        self.assertLess(at_cut[1], at_cut[0] - 6, "the fade should dip the level at the cut")
        self.assertAlmostEqual(inside[1], inside[0], delta=1.5)  # and leave the rest alone

    # ---- 23: text --------------------------------------------------------
    def test_title_shows_then_disappears(self) -> None:
        plain = self.merge("notitle", [self.red, self.red])
        titled = self.merge(
            "title", [self.red, self.red],
            title=TitleCard("HELLO", duration=1.0, style=TextStyle(font_size=48, position="center", color="white")),
        )
        self.assertGreater(frames_differ(frame_rgb(plain, 0.4), frame_rgb(titled, 0.4)), 300)
        self.assertEqual(frames_differ(frame_rgb(plain, 3.0), frame_rgb(titled, 3.0)), 0)

    def test_caption_uses_file_name_and_custom_text_overrides_it(self) -> None:
        plain = self.merge("nocap", default_interval=2.0)
        named = self.merge("cap_names", default_interval=2.0, captions=True)
        custom = self.merge("cap_custom", default_interval=2.0,
                            file_captions={self.red: "A custom label for red"})
        # caption sits at the bottom
        bottom = lambda a, b, t: frames_differ(frame_rgb(a, t), frame_rgb(b, t))
        self.assertGreater(bottom(plain, named, 0.5), 100)   # red section, named "red"
        self.assertGreater(bottom(plain, named, 2.5), 100)   # blue section, named "blue"
        self.assertGreater(bottom(plain, custom, 0.5), 100)  # custom text on red
        self.assertEqual(bottom(plain, custom, 2.5), 0)      # blue untouched
        self.assertGreater(bottom(named, custom, 0.5), 50)   # different text than the name

    def test_caption_position_moves_the_text(self) -> None:
        plain = self.merge("pos_plain")
        top = self.merge("pos_top", captions=True, caption_style=TextStyle(position="top"))
        frame_plain, frame_top = frame_rgb(plain, 0.5), frame_rgb(top, 0.5)
        width, height, _ = frame_plain
        top_half = [p for y in range(0, height // 2) for p in [(y,)]]
        differ_top = sum(
            1 for y in range(height // 2) for x in range(0, width, 2)
            if pixel(frame_plain, x, y) != pixel(frame_top, x, y)
        )
        differ_bottom = sum(
            1 for y in range(height // 2, height) for x in range(0, width, 2)
            if pixel(frame_plain, x, y) != pixel(frame_top, x, y)
        )
        self.assertGreater(differ_top, 50)
        self.assertEqual(differ_bottom, 0)

    def test_awkward_text_renders(self) -> None:
        for text in ("it's 50% done: [ok], a;b\\c", "日本語のタイトル", "100%%", "%{pts}", "a=b'c\"d"):
            with self.subTest(text):
                self.merge("awkward", title=TitleCard(text, duration=0.5))

    def test_missing_font_is_reported(self) -> None:
        with self.assertRaisesRegex(MergeError, "Font file does not exist"):
            self.merge("nofont", title=TitleCard("x", style=TextStyle(font_file=self.dir / "nope.ttf")))

    def test_captions_work_in_pip_and_split(self) -> None:
        for mode in ({"pip_mode": True}, {"split_screen": True}):
            with self.subTest(mode):
                plain = self.merge("m_plain", **mode)
                captioned = self.merge("m_cap", captions=True, **mode)
                self.assertGreater(frames_differ(frame_rgb(plain, 0.5), frame_rgb(captioned, 0.5)), 50)

    # ---- 24: watermark ---------------------------------------------------
    def test_watermark_lands_in_the_chosen_corner(self) -> None:
        corners = {
            "top-left": (10, 10, 310, 170),
            "bottom-right": (310, 170, 10, 10),
        }
        for position, (on_x, on_y, off_x, off_y) in corners.items():
            with self.subTest(position):
                out = self.merge(
                    f"wm_{position}", [self.red, self.red],
                    watermark=Watermark(self.logo, position, 0.2, 1.0, 4),
                )
                frame = frame_rgb(out, 1.0)
                self.assertTrue(near(pixel(frame, on_x, on_y), (0, 255, 0), 60), pixel(frame, on_x, on_y))
                self.assertTrue(near(pixel(frame, off_x, off_y), (255, 0, 0), 60))

    def test_watermark_opacity_blends_with_the_picture(self) -> None:
        out = self.merge("wm_half", [self.red, self.red],
                         watermark=Watermark(self.logo, "center", 0.3, 0.5, 0))
        r, g, b = pixel(frame_rgb(out, 1.0), 160, 90)
        self.assertTrue(100 < r < 200 and 100 < g < 200, (r, g, b))

    def test_watermark_size_scales_with_the_output(self) -> None:
        out = self.merge("wm_size", [self.red, self.red],
                         watermark=Watermark(self.logo, "top-left", 0.5, 1.0, 0))
        frame = frame_rgb(out, 1.0)
        self.assertTrue(near(pixel(frame, 150, 4), (0, 255, 0), 60))      # inside 160 px wide logo
        self.assertTrue(near(pixel(frame, 170, 4), (255, 0, 0), 60))      # beyond it

    def test_watermark_with_title_and_fades_together(self) -> None:
        out = self.merge("wm_all", watermark=Watermark(self.logo), title=TitleCard("T"),
                         fade_in=0.5, fade_out=0.5, captions=True)
        self.assertGreater(float(probe(out)["format"]["duration"]), 15)

    def test_missing_watermark_file_is_reported(self) -> None:
        with self.assertRaisesRegex(MergeError, "Watermark image does not exist"):
            self.merge("nowm", watermark=Watermark(self.dir / "ghost.png"))

    def test_watermark_with_audio_track_uses_the_right_input_index(self) -> None:
        out = self.merge("wm_audio", [self.red, self.red], watermark=Watermark(self.logo, "top-left", 0.2, 1, 0),
                         audio_track=self.music, audio_mode=AudioMode.REPLACE)
        self.assertTrue(near(pixel(frame_rgb(out, 1.0), 5, 5), (0, 255, 0), 60))
        # the soundtrack (220 Hz) plays and the clips' own 440 Hz tone is replaced
        self.assertGreater(band_level(out, 1.0, 1.0, 220), band_level(out, 1.0, 1.0, 440) + 15)

    # ---- 36: loudness ----------------------------------------------------
    def test_normalize_evens_out_clips_of_different_loudness(self) -> None:
        loud = make_color_clip(self.dir / "loud.mp4", 6, "red", size="160x90", tone=400, volume=0.8)
        quiet = make_color_clip(self.dir / "quiet.mp4", 6, "blue", size="160x90", tone=400, volume=0.04)
        raw = self.merge("loud_off", [loud, quiet], default_interval=3.0)
        fixed = self.merge("loud_on", [loud, quiet], default_interval=3.0, loudness_target=-18)
        # sections: 0-3 loud, 3-6 quiet
        gap_raw = abs(loudness_of(raw, 0.3, 2.4) - loudness_of(raw, 3.3, 2.4))
        gap_fixed = abs(loudness_of(fixed, 0.3, 2.4) - loudness_of(fixed, 3.3, 2.4))
        self.assertGreater(gap_raw, 15)
        self.assertLess(gap_fixed, 2.0)
        self.assertAlmostEqual(loudness_of(fixed, 0.3, 2.4), -18, delta=2.0)

    def test_normalize_leaves_silent_and_audioless_clips_alone(self) -> None:
        silent = make_color_clip(self.dir / "silent.mp4", 4, "green", size="160x90", silent_audio=True)
        mute = make_color_clip(self.dir / "mute.mp4", 4, "gray", size="160x90")
        logs: list[str] = []
        out = self.merge("loud_edge", [silent, mute, self.red], loudness_target=-16, logs=logs)
        self.assertGreater(float(probe(out)["format"]["duration"]), 10)
        self.assertFalse(any("silent.mp4" in line and "gain" in line for line in logs))

    def test_normalize_in_split_and_pip_modes(self) -> None:
        for mode in ({"split_screen": True}, {"pip_mode": True}):
            with self.subTest(mode):
                out = self.merge("loud_mode", loudness_target=-16, **mode)
                self.assertGreater(band_level(out, 0.5, 1.0, 440), -40)

    # ---- 37: ducking -----------------------------------------------------
    def test_ducking_lowers_the_music_only_while_clips_are_loud(self) -> None:
        speech = make_color_clip(self.dir / "speech.mp4", 6, "red", size="160x90", tone=880, volume=0.7)
        pause = make_color_clip(self.dir / "pause.mp4", 6, "blue", size="160x90", silent_audio=True)
        common = dict(default_interval=3.0, audio_track=self.music, audio_mode=AudioMode.MIX)
        plain = self.merge("duck_off", [speech, pause], **common)
        ducked = self.merge("duck_on", [speech, pause], ducking=Ducking(0.02, 12, 10, 300), **common)
        # timeline: 0-3 loud clip, 3-6 silent clip, 6-9 loud, 9-12 silent
        talking_plain, talking_ducked = band_level(plain, 1.0, 1.5, 220), band_level(ducked, 1.0, 1.5, 220)
        quiet_plain, quiet_ducked = band_level(plain, 4.2, 1.5, 220), band_level(ducked, 4.2, 1.5, 220)
        self.assertLess(talking_ducked, talking_plain - 8, "music should drop under loud clip audio")
        self.assertAlmostEqual(quiet_ducked, quiet_plain, delta=2.5)  # and be untouched in the gaps
        self.assertGreater(quiet_ducked, talking_ducked + 8)

    def test_ducking_music_recovers_after_the_clip_goes_quiet(self) -> None:
        speech = make_color_clip(self.dir / "speech2.mp4", 6, "red", size="160x90", tone=880, volume=0.7)
        pause = make_color_clip(self.dir / "pause2.mp4", 6, "blue", size="160x90", silent_audio=True)
        out = self.merge("duck_recover", [speech, pause], default_interval=3.0, audio_track=self.music,
                         audio_mode=AudioMode.MIX, ducking=Ducking(0.02, 12, 10, 200))
        self.assertGreater(band_level(out, 5.0, 1.0, 220), band_level(out, 1.0, 1.0, 220) + 8)

    # ---- everything at once ---------------------------------------------
    def test_every_feature_together(self) -> None:
        out = self.merge(
            "combo", default_interval=2.0, codec="h265", encoder_preset="ultrafast",
            transition=Transition("crossfade", 0.4), title=TitleCard("All of it", duration=1.0),
            captions=True, watermark=Watermark(self.logo, "top-right", 0.15, 0.8, 8),
            loudness_target=-16, audio_track=self.music, audio_mode=AudioMode.MIX,
            ducking=Ducking(), fade_in=0.3, fade_out=0.3, hw_accel="auto", threads=2,
        )
        stream = self.video_stream(out)
        self.assertIn(stream["codec_name"], {"hevc", "h264"})  # a hardware H.265 would still be hevc
        self.assertEqual((stream["width"], stream["height"]), (320, 180))
        video, audio = stream_durations(out)
        self.assertAlmostEqual(video, audio, delta=0.25)

    def test_preview_ignores_slow_rate_control_but_keeps_looks(self) -> None:
        out = self.dir / "prev.mp4"
        VideoMerger(MergeOptions(
            overwrite=True, preview=True, target_size_mb=0.001, captions=True,
            transition=Transition("crossfade", 0.3), default_interval=2.0,
        )).merge([self.red, self.blue], out)
        self.assertTrue((self.dir / "prev_preview.mp4").is_file())


if __name__ == "__main__":
    unittest.main()
