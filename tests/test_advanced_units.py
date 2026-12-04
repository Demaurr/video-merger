"""Pure-Python checks for the advanced features: validation, graph text, encoder choice.

No FFmpeg is run here, so these are fast and exact.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from video_merger import encoding
from video_merger.encoding import (
    EncoderChoice,
    check_container,
    quality_arguments,
    resolve_encoder,
    video_bitrate_for_size,
    wants_two_pass,
)
from video_merger.filters import (
    GraphExtras,
    _drawtext,
    _escape_filter_value,
    _filter_graph,
    transition_durations,
    transitioned_duration,
)
from video_merger.media import VideoInfo
from video_merger.models import (
    AudioMode,
    Ducking,
    HwAccel,
    MergeError,
    MergeOptions,
    Segment,
    TextStyle,
    TitleCard,
    Transition,
    VideoCodec,
    Watermark,
)


def info(index: int, duration: float = 10.0, audio: bool = True) -> VideoInfo:
    return VideoInfo(Path(f"v{index}.mp4"), duration, 320, 180, audio)


def segments(*lengths: float) -> list[Segment]:
    return [Segment(i % 2, 0.0, length) for i, length in enumerate(lengths)]


class ValidationTests(unittest.TestCase):
    def test_defaults_change_nothing(self) -> None:
        options = MergeOptions()
        self.assertIs(options.codec, VideoCodec.H264)
        self.assertIs(options.hw_accel, HwAccel.NONE)
        self.assertIsNone(options.transition)
        self.assertIsNone(options.watermark)
        self.assertEqual(options.audio_crossfade, 0.0)

    def test_enums_accept_strings_and_reject_junk(self) -> None:
        self.assertIs(MergeOptions(codec="av1").codec, VideoCodec.AV1)
        self.assertIs(MergeOptions(hw_accel="auto").hw_accel, HwAccel.AUTO)
        for bad in ({"codec": "divx"}, {"hw_accel": "gpu"}):
            with self.assertRaises(MergeError):
                MergeOptions(**bad)

    def test_rate_control_combinations(self) -> None:
        MergeOptions(crf=18)
        MergeOptions(bitrate="3M", two_pass=True)
        MergeOptions(target_size_mb=25)
        for bad in (
            {"crf": 64},
            {"crf": -1},
            {"crf": True},
            {"crf": 20, "bitrate": "3M"},
            {"crf": 20, "target_size_mb": 5},
            {"bitrate": "3M", "target_size_mb": 5},
            {"target_size_mb": 0},
            {"target_size_mb": float("nan")},
            {"two_pass": True},  # nothing to aim for
            {"threads": 0},
            {"threads": 1000},
        ):
            with self.subTest(bad), self.assertRaises(MergeError):
                MergeOptions(**bad)

    def test_transition_rules(self) -> None:
        self.assertEqual(Transition("wipe-left", 1).duration, 1)
        for bad in (("spin", 0.5), ("crossfade", 0), ("crossfade", 11), ("crossfade", float("inf"))):
            with self.subTest(bad), self.assertRaises(MergeError):
                Transition(*bad)
        with self.assertRaises(MergeError):
            MergeOptions(transition=Transition(), split_screen=True)
        with self.assertRaises(MergeError):
            MergeOptions(transition=Transition(), pip_mode=True)
        with self.assertRaises(MergeError):
            MergeOptions(transition=Transition(), audio_crossfade=0.1)
        with self.assertRaises(MergeError):
            MergeOptions(audio_crossfade=9)

    def test_text_and_watermark_rules(self) -> None:
        TextStyle(color="#ff8800", box_color="black@0.4", position="top-left")
        for bad in (
            {"font_size": 4},
            {"font_size": True},
            {"color": "red;drawbox"},
            {"box_color": "$(x)"},
            {"position": "middle"},
            {"margin": -3},
        ):
            with self.subTest(bad), self.assertRaises(MergeError):
                TextStyle(**bad)
        for text in ("", "   ", "two\nlines"):
            with self.subTest(text), self.assertRaises(MergeError):
                TitleCard(text)
        with self.assertRaises(MergeError):
            TitleCard("hi", duration=0)
        with self.assertRaises(MergeError):
            MergeOptions(file_captions={Path("a.mp4"): "x\ty\n"})
        for bad in ({"position": "nowhere"}, {"width": 0}, {"width": 1.5}, {"opacity": 0}):
            with self.subTest(bad), self.assertRaises(MergeError):
                Watermark(Path("logo.png"), **bad)

    def test_loudness_and_ducking_rules(self) -> None:
        MergeOptions(loudness_target=-14)
        for target in (-80, 0, float("nan")):
            with self.assertRaises(MergeError):
                MergeOptions(loudness_target=target)
        track = Path("music.wav")
        MergeOptions(audio_track=track, audio_mode=AudioMode.MIX, ducking=Ducking())
        with self.assertRaises(MergeError):  # needs a soundtrack
            MergeOptions(ducking=Ducking(), audio_mode=AudioMode.MIX)
        with self.assertRaises(MergeError):  # needs mix mode
            MergeOptions(audio_track=track, audio_mode=AudioMode.REPLACE, ducking=Ducking())
        with self.assertRaises(MergeError):
            Ducking(ratio=0.5)

    def test_preview_scaling_keeps_advanced_settings(self) -> None:
        options = MergeOptions(
            pip_mode=True, pip_size=(200, 100), codec="h265",
            title=TitleCard("hi"), captions=True,
        )
        scaled = options.scaled_layout(0.5)
        self.assertIs(scaled.codec, VideoCodec.H265)
        self.assertEqual(scaled.title.text, "hi")


class TransitionMathTests(unittest.TestCase):
    def test_full_length_blends_between_long_sections(self) -> None:
        segs = segments(2, 2, 2)
        self.assertEqual(transition_durations(segs, Transition(duration=0.5)), [0.5, 0.5])
        self.assertAlmostEqual(transitioned_duration(segs, Transition(duration=0.5)), 5.0)

    def test_short_sections_get_shorter_blends(self) -> None:
        durations = transition_durations(segments(2, 0.4, 2), Transition(duration=1.0))
        self.assertEqual(durations, [0.2, 0.2])  # a section gives at most half to each side
        # the two blends touching the short section never overlap each other
        self.assertLessEqual(durations[0] + durations[1], 0.4 + 1e-9)

    def test_no_transition_means_no_change(self) -> None:
        self.assertEqual(transition_durations(segments(2, 2), None), [])
        self.assertEqual(transitioned_duration(segments(2, 2), None), 4)
        self.assertEqual(transition_durations(segments(2), Transition()), [])

    def test_speed_is_counted_in_output_time(self) -> None:
        segs = [Segment(0, 0, 4, 2.0), Segment(1, 0, 4, 2.0)]  # 2 s each
        self.assertAlmostEqual(transitioned_duration(segs, Transition(duration=0.5)), 3.5)


class GraphTests(unittest.TestCase):
    def graph(self, segs, extras=None, **kwargs) -> str:
        videos = [info(0), info(1)]
        return _filter_graph(videos, segs, 320, 180, extras=extras, **kwargs)

    def test_transition_chain_offsets(self) -> None:
        graph = self.graph(
            segments(2, 2, 2), GraphExtras(transition=Transition("wipe-left", 0.5))
        )
        self.assertIn("[v0][v1]xfade=transition=wipeleft:duration=0.500000000:offset=1.500000000[xv1]", graph)
        # the second blend starts 0.5 s before the merged length so far (3.5 s) ends
        self.assertIn("[xv1][v2]xfade=transition=wipeleft:duration=0.500000000:offset=3.000000000[xv2]", graph)
        self.assertIn("[a0][a1]acrossfade=d=0.500000000", graph)
        self.assertNotIn("concat=", graph)
        self.assertTrue(graph.rstrip().endswith("[outa]"))

    def test_every_transition_kind_maps_to_an_xfade_name(self) -> None:
        names = {
            "crossfade": "fade", "dip-to-black": "fadeblack", "dip-to-white": "fadewhite",
            "wipe-left": "wipeleft", "wipe-right": "wiperight",
            "slide-left": "slideleft", "slide-right": "slideright",
        }
        for kind, xfade in names.items():
            with self.subTest(kind):
                graph = self.graph(segments(2, 2), GraphExtras(transition=Transition(kind)))
                self.assertIn(f"xfade=transition={xfade}:", graph)

    def test_no_audio_graph_has_no_acrossfade(self) -> None:
        graph = self.graph(
            segments(2, 2), GraphExtras(transition=Transition()), include_audio=False
        )
        self.assertNotIn("acrossfade", graph)
        self.assertNotIn("[outa]", graph)

    def test_audio_crossfade_touches_only_inner_edges(self) -> None:
        graph = self.graph(segments(2, 2, 2), GraphExtras(audio_crossfade=0.05))
        lines = graph.split(";\n")
        a0 = next(line for line in lines if line.endswith("[a0]"))
        a1 = next(line for line in lines if line.endswith("[a1]"))
        a2 = next(line for line in lines if line.endswith("[a2]"))
        self.assertNotIn("afade=t=in", a0)
        self.assertIn("afade=t=out", a0)
        self.assertIn("afade=t=in", a1)
        self.assertIn("afade=t=out", a1)
        self.assertIn("afade=t=in", a2)
        self.assertNotIn("afade=t=out", a2)

    def test_audio_crossfade_never_exceeds_half_a_section(self) -> None:
        graph = self.graph(segments(0.2, 0.2), GraphExtras(audio_crossfade=1.0))
        self.assertIn("afade=t=out:st=0.100000000:d=0.100000000", graph)

    def test_captions_title_and_watermark_are_wired(self) -> None:
        extras = GraphExtras(
            captions={0: "first", 1: "second"},
            title=TitleCard("Hello", duration=2.5),
            watermark=Watermark(Path("logo.png"), "top-left", 0.2, 0.5, 10),
            watermark_index=2,
        )
        graph = self.graph(segments(2, 2), extras)
        self.assertEqual(graph.count("drawtext=text=first"), 1)
        self.assertEqual(graph.count("drawtext=text=second"), 1)
        self.assertIn("text=Hello", graph)
        self.assertIn("between(t,0,2.500000000)", graph)
        self.assertIn("[2:v:0]scale=64:-2,format=rgba,colorchannelmixer=aa=0.5[wmark]", graph)
        self.assertIn("overlay=x=10:y=10", graph)

    def test_title_and_watermark_come_before_the_final_fade(self) -> None:
        graph = self.graph(
            segments(2, 2),
            GraphExtras(title=TitleCard("T")),
            fade_in=0.5,
        )
        self.assertLess(graph.index("drawtext"), graph.index("fade=t=in"))

    def test_loudness_gain_applies_per_source_and_limits(self) -> None:
        graph = self.graph(
            segments(2, 2), GraphExtras(audio_gains=[-6.0, 3.5], loudness_limiter=True)
        )
        a0 = next(line for line in graph.split(";\n") if line.endswith("[a0]"))
        a1 = next(line for line in graph.split(";\n") if line.endswith("[a1]"))
        self.assertIn("volume=-6.0000dB", a0)
        self.assertIn("volume=3.5000dB", a1)
        self.assertIn("alimiter=limit=0.97[outa]", graph)

    def test_tiny_gain_is_skipped(self) -> None:
        graph = self.graph(segments(2, 2), GraphExtras(audio_gains=[0.001, 0.0]))
        self.assertNotIn("volume=", graph)

    def test_ducking_graph_splits_the_clip_audio(self) -> None:
        graph = self.graph(
            segments(2, 2),
            GraphExtras(ducking=Ducking(0.05, 6, 10, 250)),
            audio_track_index=2,
            audio_mode=AudioMode.MIX,
            total_duration=4.0,
        )
        self.assertIn("[basea]asplit=2[basekey][basemix]", graph)
        self.assertIn(
            "[track][basekey]sidechaincompress=threshold=0.05:ratio=6:attack=10:release=250[ducked]",
            graph,
        )
        self.assertIn("[basemix][ducked]amix=inputs=2", graph)

    def test_plain_mix_and_replace_graphs_are_unchanged(self) -> None:
        mix = self.graph(segments(2, 2), audio_track_index=2, audio_mode=AudioMode.MIX, total_duration=4.0)
        self.assertIn("[basea][track]amix=inputs=2:duration=first:dropout_transition=0[mixeda]", mix)
        replace = self.graph(segments(2, 2), audio_track_index=2, audio_mode=AudioMode.REPLACE, total_duration=4.0)
        self.assertIn("[basea]anullsink", replace)

    def test_pip_and_split_carry_captions(self) -> None:
        extras = GraphExtras(captions={0: "main", 1: "inset"})
        pip = _filter_graph(
            [info(0), info(1)], [], 320, 180, pip_mode=True,
            video_speeds=[1.0, 1.0], total_duration=10, extras=extras,
        )
        self.assertIn("text=main", pip)
        self.assertIn("text=inset", pip)
        split = _filter_graph(
            [info(0), info(1)], [], 320, 180, split_grid=(2, 1),
            video_speeds=[1.0, 1.0], total_duration=10, extras=extras,
        )
        self.assertIn("text=main", split)
        self.assertIn("text=inset", split)


class EscapingTests(unittest.TestCase):
    def test_special_characters_are_escaped_for_both_levels(self) -> None:
        escaped = _escape_filter_value("it's: a,b;c[d]\\e")
        for raw in ("'", ",", ";", "[", "]"):
            index = escaped.find(raw)
            self.assertGreater(index, 0)
            self.assertEqual(escaped[index - 1], "\\", f"{raw!r} is not escaped in {escaped!r}")

    def test_drawtext_positions(self) -> None:
        for position, x, y in (
            ("top-left", "x=20", "y=20"),
            ("top-right", "x=w-text_w-20", "y=20"),
            ("bottom", "x=(w-text_w)/2", "y=h-text_h-20"),
            ("center", "x=(w-text_w)/2", "y=(h-text_h)/2"),
        ):
            with self.subTest(position):
                text = _drawtext("hi", TextStyle(position=position))
                self.assertIn(x, text)
                self.assertIn(y, text)

    def test_text_box_can_be_switched_off(self) -> None:
        self.assertIn("box=1", _drawtext("x", TextStyle(box=True)))
        self.assertNotIn("box=1", _drawtext("x", TextStyle(box=False)))

    def test_expansion_is_disabled_so_percent_is_literal(self) -> None:
        self.assertIn("expansion=none", _drawtext("100% %{pts}", TextStyle()))


class EncoderChoiceTests(unittest.TestCase):
    def setUp(self) -> None:
        encoding.clear_encoder_cache()
        self.addCleanup(encoding.clear_encoder_cache)

    def patch_encoders(self, listed: set[str], working: set[str]):
        stack = mock.patch.object(encoding, "listed_encoders", lambda ffmpeg: frozenset(listed))
        probe = mock.patch.object(encoding, "encoder_works", lambda ffmpeg, name: name in working)
        return stack, probe

    def resolve(self, listed, working, **options):
        listing, probe = self.patch_encoders(listed, working)
        with listing, probe:
            return resolve_encoder(MergeOptions(**options))

    def test_software_defaults(self) -> None:
        for codec, name in (("h264", "libx264"), ("h265", "libx265"), ("vp9", "libvpx-vp9"), ("av1", "libsvtav1")):
            with self.subTest(codec):
                choice = self.resolve({name}, set(), codec=codec)
                self.assertEqual(choice.name, name)
                self.assertFalse(choice.is_hardware)

    def test_av1_falls_back_through_the_software_list(self) -> None:
        self.assertEqual(self.resolve({"libaom-av1"}, set(), codec="av1").name, "libaom-av1")

    def test_missing_software_encoder_is_a_clear_error(self) -> None:
        with self.assertRaisesRegex(MergeError, "no AV1 encoder"):
            self.resolve({"libx264"}, set(), codec="av1")

    def test_auto_prefers_nvenc_then_qsv_then_amf(self) -> None:
        listed = {"libx264", "h264_nvenc", "h264_qsv", "h264_amf"}
        self.assertEqual(self.resolve(listed, listed, hw_accel="auto").name, "h264_nvenc")
        self.assertEqual(self.resolve(listed, listed - {"h264_nvenc"}, hw_accel="auto").name, "h264_qsv")
        self.assertEqual(self.resolve(listed, {"libx264", "h264_amf"}, hw_accel="auto").name, "h264_amf")

    def test_listed_but_not_working_falls_back_to_cpu(self) -> None:
        listed = {"libx264", "h264_nvenc"}
        choice = self.resolve(listed, {"libx264"}, hw_accel="auto")
        self.assertEqual(choice.name, "libx264")
        self.assertIn("using the CPU", choice.note)

    def test_named_family_that_is_unavailable_falls_back_with_a_note(self) -> None:
        choice = self.resolve({"libx264"}, set(), hw_accel="qsv")
        self.assertEqual(choice.name, "libx264")
        self.assertIn("qsv", choice.note)

    def test_named_family_is_used_when_it_works(self) -> None:
        choice = self.resolve({"libx265", "hevc_qsv", "hevc_nvenc"}, {"hevc_qsv", "hevc_nvenc"}, codec="h265", hw_accel="qsv")
        self.assertEqual(choice.name, "hevc_qsv")
        self.assertIs(choice.hw, HwAccel.QSV)

    def test_hardware_not_requested_means_hardware_not_used(self) -> None:
        listed = {"libx264", "h264_nvenc"}
        self.assertEqual(self.resolve(listed, listed).name, "libx264")

    def test_codec_without_hardware_support_uses_cpu(self) -> None:
        listed = {"libvpx-vp9", "h264_nvenc"}
        choice = self.resolve(listed, listed, codec="vp9", hw_accel="nvenc")
        self.assertEqual(choice.name, "libvpx-vp9")


class QualityArgumentTests(unittest.TestCase):
    def args(self, name: str, codec: str, hw=HwAccel.NONE, bitrate=None, **options) -> list[str]:
        opts = MergeOptions(codec=codec, **options)
        choice = EncoderChoice(name, VideoCodec(codec), hw)
        return quality_arguments(opts, choice, bitrate=bitrate)

    def test_default_crf_per_codec(self) -> None:
        self.assertEqual(self.args("libx264", "h264")[-2:], ["-crf", "20"])
        self.assertEqual(self.args("libx265", "h265")[-2:], ["-crf", "24"])
        self.assertEqual(self.args("libsvtav1", "av1")[-2:], ["-crf", "30"])
        vp9 = self.args("libvpx-vp9", "vp9")
        self.assertEqual(vp9[vp9.index("-crf") + 1], "31")
        self.assertEqual(vp9[vp9.index("-b:v") + 1], "0")  # pure constant quality

    def test_preview_uses_a_smaller_faster_setting(self) -> None:
        args = self.args("libx264", "h264", preview=True)
        self.assertEqual(args[args.index("-crf") + 1], "32")
        self.assertEqual(args[args.index("-preset") + 1], "ultrafast")

    def test_explicit_crf_and_preset(self) -> None:
        args = self.args("libx264", "h264", crf=17, encoder_preset="slow")
        self.assertEqual(args[args.index("-crf") + 1], "17")
        self.assertEqual(args[args.index("-preset") + 1], "slow")

    def test_bitrate_replaces_crf(self) -> None:
        args = self.args("libx264", "h264", bitrate="2M")
        self.assertNotIn("-crf", args)

        args = self.args("libx264", "h264", bitrate="900k")
        self.assertEqual(args[args.index("-b:v") + 1], "900k")

    def test_presets_translate_to_each_encoders_scale(self) -> None:
        self.assertEqual(self.args("libsvtav1", "av1", encoder_preset="placebo")[3], "2")
        self.assertEqual(self.args("libsvtav1", "av1", encoder_preset="ultrafast")[3], "12")
        nvenc = self.args("h264_nvenc", "h264", HwAccel.NVENC, encoder_preset="slow")
        self.assertEqual(nvenc[nvenc.index("-preset") + 1], "p5")
        amf = self.args("h264_amf", "h264", HwAccel.AMF, encoder_preset="veryslow")
        self.assertEqual(amf[amf.index("-quality") + 1], "quality")

    def test_hardware_quality_flags(self) -> None:
        nvenc = self.args("hevc_nvenc", "h265", HwAccel.NVENC)
        self.assertIn("-cq", nvenc)
        qsv = self.args("h264_qsv", "h264", HwAccel.QSV)
        self.assertIn("-global_quality", qsv)
        amf = self.args("h264_amf", "h264", HwAccel.AMF)
        self.assertEqual(amf[amf.index("-qp_i") + 1], "20")
        vtb = self.args("h264_videotoolbox", "h264", HwAccel.VIDEOTOOLBOX)
        self.assertIn("-q:v", vtb)

    def test_threads_are_not_part_of_the_quality_arguments(self) -> None:
        self.assertNotIn("-threads", self.args("libx264", "h264", threads=2))


class SizeAndContainerTests(unittest.TestCase):
    def test_bitrate_for_size_leaves_room_for_audio_and_overhead(self) -> None:
        rate = video_bitrate_for_size(25, 60, audio_kbps=192, include_audio=True)
        total_bits = (rate + 192_000) * 60
        self.assertLess(total_bits / 8, 25 * 1024 * 1024)  # lands under the target
        self.assertGreater(total_bits / 8, 25 * 1024 * 1024 * 0.9)  # but close to it

    def test_no_audio_gives_the_whole_budget_to_video(self) -> None:
        with_audio = video_bitrate_for_size(10, 30, audio_kbps=192, include_audio=True)
        without = video_bitrate_for_size(10, 30, audio_kbps=192, include_audio=False)
        self.assertGreater(without, with_audio)

    def test_impossible_sizes_are_reported(self) -> None:
        with self.assertRaisesRegex(MergeError, "too small"):
            video_bitrate_for_size(0.1, 600, audio_kbps=192, include_audio=True)
        with self.assertRaises(MergeError):
            video_bitrate_for_size(5, 0, audio_kbps=192, include_audio=True)

    def test_container_rules(self) -> None:
        check_container(VideoCodec.VP9, Path("out.webm"))
        check_container(VideoCodec.AV1, Path("out.webm"))
        check_container(VideoCodec.H264, Path("out.mp4"))
        with self.assertRaises(MergeError):
            check_container(VideoCodec.H264, Path("out.webm"))
        with self.assertRaises(MergeError):
            check_container(VideoCodec.VP9, Path("out.avi"))

    def test_two_pass_policy(self) -> None:
        cpu = EncoderChoice("libx264", VideoCodec.H264, HwAccel.NONE, supports_two_pass=True)
        gpu = EncoderChoice("h264_nvenc", VideoCodec.H264, HwAccel.NVENC, supports_two_pass=False)
        self.assertFalse(wants_two_pass(MergeOptions(), cpu))  # plain CRF: one pass
        self.assertTrue(wants_two_pass(MergeOptions(target_size_mb=5), cpu))  # automatic
        self.assertFalse(wants_two_pass(MergeOptions(target_size_mb=5, two_pass=False), cpu))
        self.assertFalse(wants_two_pass(MergeOptions(target_size_mb=5), gpu))  # quietly single pass
        with self.assertRaisesRegex(MergeError, "does not support two-pass"):
            wants_two_pass(MergeOptions(bitrate="2M", two_pass=True), gpu)


if __name__ == "__main__":
    unittest.main()
