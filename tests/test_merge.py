from __future__ import annotations

import json
import math
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_merger.media import VideoInfo, probe_video
from video_merger.merge import (
    AudioMode,
    FitMode,
    InterleaveStrategy,
    MergeError,
    MergeOptions,
    Segment,
    VideoMerger,
    _filter_graph,
    build_schedule,
    merge_videos,
)


def video(path: str, duration: float, has_audio: bool = True) -> VideoInfo:
    return VideoInfo(Path(path), duration, 640, 360, has_audio)


class BuildScheduleTests(unittest.TestCase):
    def test_round_robins_partial_sections_and_skips_finished_inputs(self) -> None:
        schedule = build_schedule(
            [video("first.mp4", 5), video("second.mp4", 3.5), video("third.mp4", 1)],
            2,
        )

        self.assertEqual(
            schedule,
            [
                Segment(0, 0, 2),
                Segment(1, 0, 2),
                Segment(2, 0, 1),
                Segment(0, 2, 2),
                Segment(1, 2, 1.5),
                Segment(0, 4, 1),
            ],
        )

    def test_sequential_strategy_finishes_each_video_in_input_order(self) -> None:
        schedule = build_schedule(
            [video("first.mp4", 2), video("second.mp4", 2)],
            1,
            strategy=InterleaveStrategy.SEQUENTIAL,
        )

        self.assertEqual(
            [segment.source_index for segment in schedule],
            [0, 0, 1, 1],
        )

    def test_random_strategy_randomizes_video_selection_but_uses_all_sections(
        self,
    ) -> None:
        with patch(
            "video_merger.scheduler.random.choice",
            side_effect=[2, 0, 1, 0],
        ):
            schedule = build_schedule(
                [
                    video("first.mp4", 2),
                    video("second.mp4", 1),
                    video("third.mp4", 1),
                ],
                1,
                strategy=InterleaveStrategy.RANDOM,
            )

        self.assertEqual(
            [(segment.source_index, segment.start) for segment in schedule],
            [(2, 0), (0, 0), (1, 0), (0, 1)],
        )

    def test_weighted_strategy_reuses_ranges_and_preserves_total_duration(self) -> None:
        with patch(
            "video_merger.scheduler.random.choices",
            side_effect=[(0,), (0,), (1,), (1,), (0,)],
        ) as choose_source:
            schedule = build_schedule(
                [video("first.mp4", 2), video("second.mp4", 2)],
                1,
                speeds=[1, 2],
                strategy=InterleaveStrategy.WEIGHTED,
                weights=[3, 1],
            )

        self.assertEqual(
            [(segment.source_index, segment.start) for segment in schedule],
            [(0, 0), (0, 1), (1, 0), (1, 1), (0, 0)],
        )
        self.assertEqual(
            sum(segment.output_duration for segment in schedule),
            3,
        )
        self.assertAlmostEqual(
            sum(segment.output_duration for segment in schedule if segment.source_index == 0),
            2.25,
        )
        self.assertAlmostEqual(
            sum(segment.output_duration for segment in schedule if segment.source_index == 1),
            0.75,
        )
        self.assertAlmostEqual(schedule[-1].duration, 0.25)
        self.assertEqual(
            choose_source.call_args_list[0].kwargs["weights"],
            [1.0, 1 / 3],
        )

    def test_rejects_invalid_interval_or_too_few_inputs(self) -> None:
        with self.assertRaisesRegex(MergeError, "greater than zero"):
            build_schedule([video("a", 1), video("b", 1)], 0)
        with self.assertRaisesRegex(MergeError, "at least two"):
            build_schedule([video("a", 1)], 1)
        with self.assertRaisesRegex(MergeError, "finite"):
            build_schedule([video("a", 1), video("b", 1)], math.inf)

    def test_supports_a_different_interval_for_each_input(self) -> None:
        schedule = build_schedule(
            [video("first.mp4", 2.5), video("second.mp4", 2.5)],
            [1, 0.75],
        )

        self.assertEqual(
            schedule,
            [
                Segment(0, 0, 1),
                Segment(1, 0, 0.75),
                Segment(0, 1, 1),
                Segment(1, 0.75, 0.75),
                Segment(0, 2, 0.5),
                Segment(1, 1.5, 0.75),
                Segment(1, 2.25, 0.25),
            ],
        )

    def test_each_input_can_use_the_default_interval(self) -> None:
        videos = [video("first.mp4", 2.5), video("second.mp4", 1.5)]

        self.assertEqual(build_schedule(videos, 1), build_schedule(videos, [1, 1]))

    def test_speeds_change_playback_duration_without_changing_source_sections(self) -> None:
        schedule = build_schedule(
            [video("first.mp4", 2), video("second.mp4", 1.5)],
            [1, 1],
            speeds=[2, 0.5],
        )

        self.assertEqual(
            schedule,
            [
                Segment(0, 0, 1, 2),
                Segment(1, 0, 1, 0.5),
                Segment(0, 1, 1, 2),
                Segment(1, 1, 0.5, 0.5),
            ],
        )
        self.assertEqual(
            sum(segment.output_duration for segment in schedule),
            4,
        )

    def test_speed_filter_graph_keeps_video_and_audio_in_sync(self) -> None:
        videos = [video("first.mp4", 1), video("second.mp4", 1)]
        schedule = build_schedule(videos, 1, speeds=[4, 0.25])

        graph = _filter_graph(
            videos,
            schedule,
            640,
            360,
            total_duration=sum(segment.output_duration for segment in schedule),
        )

        self.assertIn("setpts=(PTS-STARTPTS)/4", graph)
        self.assertIn("atempo=2,atempo=2", graph)
        self.assertIn("setpts=(PTS-STARTPTS)/0.25", graph)
        self.assertIn("atempo=0.5,atempo=0.5", graph)
        self.assertIn("atrim=duration=4.000000000", graph)

    def test_fit_modes_generate_padding_crop_and_stretch_filters(self) -> None:
        videos = [video("first.mp4", 1), video("second.mp4", 1)]
        schedule = build_schedule(videos, 1)

        pad_graph = _filter_graph(videos, schedule, 1280, 720)
        crop_graph = _filter_graph(
            videos,
            schedule,
            1280,
            720,
            fit_mode=FitMode.CROP,
        )
        stretch_graph = _filter_graph(
            videos,
            schedule,
            1280,
            720,
            fit_mode=FitMode.STRETCH,
        )

        self.assertIn("scale=1280:720:force_original_aspect_ratio=decrease", pad_graph)
        self.assertIn("pad=1280:720:(ow-iw)/2:(oh-ih)/2", pad_graph)
        self.assertIn("scale=1280:720:force_original_aspect_ratio=increase", crop_graph)
        self.assertIn("crop=1280:720", crop_graph)
        self.assertIn("scale=1280:720,setsar=1", stretch_graph)
        self.assertNotIn("force_original_aspect_ratio", stretch_graph)

    def test_rejects_missing_or_invalid_per_input_intervals(self) -> None:
        videos = [video("first.mp4", 1), video("second.mp4", 1)]
        with self.assertRaisesRegex(MergeError, "one interval for each"):
            build_schedule(videos, [1])
        with self.assertRaisesRegex(MergeError, "greater than zero"):
            build_schedule(videos, [1, 0])

    def test_schedules_only_the_selected_ranges(self) -> None:
        schedule = build_schedule(
            [video("first.mp4", 5), video("second.mp4", 4)],
            [1, 1.5],
            [(1, 3.25), (0.5, 2)],
        )

        self.assertEqual(
            schedule,
            [
                Segment(0, 1, 1),
                Segment(1, 0.5, 1.5),
                Segment(0, 2, 1),
                Segment(0, 3, 0.25),
            ],
        )

    def test_multiple_trim_ranges_remain_one_round_robin_participant(self) -> None:
        schedule = build_schedule(
            [video("first.mp4", 2), video("second.mp4", 1)],
            0.5,
            [
                [(0, 0.5), (1, 1.5)],
                None,
            ],
        )

        self.assertEqual(
            schedule,
            [
                Segment(0, 0, 0.5),
                Segment(1, 0, 0.5),
                Segment(0, 1, 0.5),
                Segment(1, 0.5, 0.5),
            ],
        )

    def test_untrimmed_inputs_use_the_full_duration(self) -> None:
        videos = [video("first.mp4", 2.5), video("second.mp4", 1.5)]

        self.assertEqual(
            build_schedule(videos, 1, [None, None]),
            build_schedule(videos, 1),
        )

    def test_rejects_invalid_or_out_of_bounds_trims(self) -> None:
        videos = [video("first.mp4", 2), video("second.mp4", 2)]

        with self.assertRaisesRegex(MergeError, "one trim range for each"):
            build_schedule(videos, 1, [(0, 1)])
        with self.assertRaisesRegex(MergeError, "start >= 0"):
            build_schedule(videos, 1, [(-1, 1), None])
        with self.assertRaisesRegex(MergeError, "end > start"):
            build_schedule(videos, 1, [(1, 1), None])
        with self.assertRaisesRegex(MergeError, "exceeds the duration"):
            build_schedule(videos, 1, [(0, 3), None])

    def test_audio_track_graph_mixes_or_replaces_audio(self) -> None:
        videos = [video("first.mp4", 1), video("second.mp4", 1)]
        segments = build_schedule(videos, 1)

        mixed = _filter_graph(
            videos,
            segments,
            640,
            360,
            audio_track_index=2,
            total_duration=2,
        )
        replaced = _filter_graph(
            videos,
            segments,
            640,
            360,
            audio_track_index=2,
            audio_mode=AudioMode.REPLACE,
            total_duration=2,
        )

        self.assertIn("[basea][track]amix=inputs=2", mixed)
        self.assertIn("[track]anull[mixeda]", replaced)
        self.assertIn("atrim=duration=2.000000000", mixed)

    def test_audio_filter_graph_applies_volume_with_or_without_track(self) -> None:
        videos = [video("first.mp4", 1), video("second.mp4", 1)]
        segments = build_schedule(videos, 1)
        clip_audio_graph = _filter_graph(
            videos,
            segments,
            640,
            360,
            audio_volume=0.5,
        )
        selected_track_graph = _filter_graph(
            videos,
            segments,
            640,
            360,
            audio_track_index=2,
            audio_mode=AudioMode.REPLACE,
            total_duration=2,
            audio_volume=0.5,
        )

        self.assertIn("[basea]volume=0.5:precision=float[avolume]", clip_audio_graph)
        self.assertIn("[mixeda]volume=0.5:precision=float[avolume]", selected_track_graph)

    def test_background_audio_filter_graph_applies_track_controls(self) -> None:
        videos = [video("first.mp4", 2), video("second.mp4", 2)]
        graph = _filter_graph(
            videos,
            build_schedule(videos, 2),
            640,
            360,
            audio_track_index=2,
            audio_mode=AudioMode.REPLACE,
            total_duration=4,
            background_audio_volume=0.7,
            audio_start=10,
            audio_fade_in=1.5,
            audio_fade_out=2,
            audio_delay=0.25,
        )

        self.assertIn("atrim=start=10.000000000", graph)
        self.assertIn("volume=0.7:precision=float", graph)
        self.assertIn("afade=t=in:st=0:d=1.500000000", graph)
        self.assertIn("afade=t=out:st=1.750000000:d=2.000000000", graph)
        self.assertIn("adelay=delays=250.000000000:all=1", graph)
        self.assertIn("atrim=duration=3.750000000", graph)

    def test_audio_delay_longer_than_output_produces_silence_track(self) -> None:
        videos = [video("first.mp4", 1), video("second.mp4", 1)]
        graph = _filter_graph(
            videos,
            build_schedule(videos, 1),
            640,
            360,
            audio_track_index=2,
            audio_mode=AudioMode.REPLACE,
            total_duration=2,
            audio_delay=3,
        )

        self.assertIn("anullsrc=r=48000:cl=stereo", graph)
        self.assertIn("atrim=duration=2.000000000", graph)
        self.assertNotIn("adelay=", graph)

    def test_no_audio_filter_graph_only_concatenates_video(self) -> None:
        graph = _filter_graph(
            [video("first.mp4", 1), video("second.mp4", 1)],
            build_schedule(
                [video("first.mp4", 1), video("second.mp4", 1)],
                1,
            ),
            640,
            360,
            include_audio=False,
        )

        self.assertIn("concat=n=2:v=1:a=0[joinedv]", graph)
        self.assertNotIn(":a:0", graph)

    def test_fade_graph_applies_video_and_audio_fades_to_output(self) -> None:
        videos = [video("first.mp4", 2), video("second.mp4", 2)]
        graph = _filter_graph(
            videos,
            build_schedule(videos, 2),
            640,
            360,
            total_duration=4,
            fade_in=1.5,
            fade_out=2,
        )

        self.assertIn("fade=t=in:st=0:d=1.500000000", graph)
        self.assertIn("fade=t=out:st=2.000000000:d=2.000000000", graph)
        self.assertIn("afade=t=in:st=0:d=1.500000000", graph)
        self.assertIn("afade=t=out:st=2.000000000:d=2.000000000", graph)


class MergeValidationTests(unittest.TestCase):
    def test_merge_options_validate_fit_mode(self) -> None:
        self.assertEqual(MergeOptions(fit_mode="crop").fit_mode, FitMode.CROP)
        with self.assertRaisesRegex(MergeError, "Fit mode must be one of"):
            MergeOptions(fit_mode="unknown")

    def test_merge_options_validate_custom_resolution(self) -> None:
        self.assertEqual(MergeOptions(resolution=(1920, 1080)).resolution, (1920, 1080))
        for resolution in ((0, 720), (1921, 1080), (1920, 1081), (True, 720)):
            with self.subTest(resolution=resolution), self.assertRaisesRegex(
                MergeError, "positive even width and height"
            ):
                MergeOptions(resolution=resolution)

    def test_merge_options_validate_strategy_and_weight_configuration(self) -> None:
        with self.assertRaisesRegex(MergeError, "Strategy must be one of"):
            MergeOptions(strategy="unknown")
        for weight in (0, -1, math.inf, math.nan, True):
            with self.subTest(weight=weight), self.assertRaisesRegex(
                MergeError, "weight.*finite.*greater than zero"
            ):
                MergeOptions(
                    strategy=InterleaveStrategy.WEIGHTED,
                    file_weights={Path("first.mp4"): weight},
                )
        with self.assertRaisesRegex(MergeError, "require the weighted strategy"):
            MergeOptions(file_weights={Path("first.mp4"): 2})

    def test_rejects_output_matching_an_input(self) -> None:
        with self.assertRaisesRegex(MergeError, "different from every input"):
            merge_videos(
                [Path("first.mp4"), Path("second.mp4")],
                Path("first.mp4"),
                1,
            )

    def test_does_not_replace_existing_output_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            output = root / "existing.mp4"
            first.touch()
            second.touch()
            output.touch()
            with patch("video_merger.engine.shutil.which", return_value="ffmpeg"):
                with self.assertRaisesRegex(MergeError, "already exists"):
                    merge_videos([first, second], output, 1)

    def test_rejects_an_unreasonably_large_schedule(self) -> None:
        with self.assertRaisesRegex(MergeError, "too many sections"):
            build_schedule(
                [video("first.mp4", 100), video("second.mp4", 100)],
                0.001,
            )

    def test_rejects_an_interval_override_for_an_unprovided_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            unused = root / "unused.mp4"
            output = root / "merged.mp4"
            first.touch()
            second.touch()
            with patch("video_merger.engine.shutil.which", return_value="ffmpeg"):
                with self.assertRaisesRegex(MergeError, "input not provided"):
                    VideoMerger(
                        MergeOptions(1, file_intervals={unused: 0.5})
                    ).merge([first, second], output)

    def test_rejects_a_trim_for_an_unprovided_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            unused = root / "unused.mp4"
            output = root / "merged.mp4"
            first.touch()
            second.touch()
            with patch("video_merger.engine.shutil.which", return_value="ffmpeg"):
                with self.assertRaisesRegex(MergeError, "Trim specified.*input not provided"):
                    VideoMerger(
                        MergeOptions(file_trims={unused: (0.5, 1.5)})
                    ).merge([first, second], output)

    def test_merge_options_reject_invalid_trim_ranges(self) -> None:
        with self.assertRaisesRegex(MergeError, "start >= 0"):
            MergeOptions(file_trims={Path("first.mp4"): (-1, 2)})
        with self.assertRaisesRegex(MergeError, "start and end time"):
            MergeOptions(file_trims={Path("first.mp4"): (1,)})

    def test_merge_options_reject_invalid_speeds(self) -> None:
        for value in (0, -1, math.inf, math.nan, True):
            with self.subTest(value=value), self.assertRaisesRegex(
                MergeError, "speed.*finite.*greater than zero"
            ):
                MergeOptions(default_speed=value)
        with self.assertRaisesRegex(MergeError, "speed.*finite.*greater than zero"):
            MergeOptions(file_speeds={Path("first.mp4"): math.inf})

    def test_rejects_invalid_background_audio_settings(self) -> None:
        invalid_options = (
            {"background_audio_volume": 2.1},
            {"audio_start": -1},
            {"audio_fade_in": math.inf},
            {"audio_fade_out": -1},
            {"audio_delay": math.nan},
        )
        for options in invalid_options:
            with self.subTest(options=options), self.assertRaises(MergeError):
                MergeOptions(**options)

    def test_background_audio_settings_require_a_source(self) -> None:
        with self.assertRaisesRegex(MergeError, "require an audio source"):
            MergeOptions(audio_delay=0.5)

    def test_replace_is_the_default_audio_mode(self) -> None:
        self.assertEqual(MergeOptions().audio_mode, AudioMode.REPLACE)

    def test_accepts_audio_volume_range_from_zero_to_two(self) -> None:
        self.assertEqual(MergeOptions(audio_volume=0).audio_volume, 0)
        self.assertEqual(MergeOptions(audio_volume=2).audio_volume, 2)

    def test_rejects_audio_volume_outside_multiplier_range(self) -> None:
        with self.assertRaisesRegex(MergeError, "between 0 and 2"):
            MergeOptions(audio_volume=2.1)

    def test_rejects_negative_fade_duration(self) -> None:
        with self.assertRaisesRegex(MergeError, "Fade-in duration"):
            MergeOptions(fade_in=-0.1)

    def test_rejects_nonfinite_fade_duration(self) -> None:
        with self.assertRaisesRegex(MergeError, "Fade-out duration"):
            MergeOptions(fade_out=math.inf)


class MergeIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "FFmpeg and ffprobe are required for integration tests",
    )
    def test_repeated_trim_ranges_from_one_video_are_interleaved_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            output = root / "multi-range-trim.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=red:s=64x48:r=30:d=0.5",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=white:s=64x48:r=30:d=0.5",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=blue:s=64x48:r=30:d=0.5",
                    "-filter_complex",
                    "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
                    "-map",
                    "[v]",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(first),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=green:s=64x48:r=30:d=1",
                    "-an",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(second),
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "video_merger",
                    "--interval",
                    "0.5",
                    "--trim",
                    f"{first}=0:0.5",
                    "--trim",
                    f"{first}=1:1.5",
                    "--trim",
                    f"{second}=0:1",
                    "--no-audio",
                    "--output",
                    str(output),
                    str(first),
                    str(second),
                ],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertAlmostEqual(probe_video(output).duration, 2, delta=0.15)

            def sample_rgb(timestamp: str) -> tuple[int, int, int]:
                frame = subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-i",
                        str(output),
                        "-ss",
                        timestamp,
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale=1:1:flags=area,format=rgb24",
                        "-f",
                        "rawvideo",
                        "-",
                    ],
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(len(frame.stdout), 3)
                return frame.stdout[0], frame.stdout[1], frame.stdout[2]

            first_range = sample_rgb("0.2")
            other_video = sample_rgb("0.7")
            second_range = sample_rgb("1.2")
            other_video_again = sample_rgb("1.7")
            self.assertGreater(first_range[0], first_range[2] + 50)
            self.assertGreater(other_video[1], other_video[0] + 50)
            self.assertGreater(second_range[2], second_range[0] + 50)
            self.assertGreater(other_video_again[1], other_video_again[0] + 50)

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "FFmpeg and ffprobe are required for integration tests",
    )
    def test_global_and_per_file_speeds_change_playback_duration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            output = root / "speed-adjusted.mp4"
            for path, color in ((first, "red"), (second, "blue")):
                subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"color=c={color}:s=64x48:r=30:d=0.8",
                        "-f",
                        "lavfi",
                        "-i",
                        "sine=frequency=440:duration=0.8",
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-shortest",
                        str(path),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )

            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "video_merger",
                    "--interval",
                    "0.4",
                    "--speed",
                    "0.5",
                    "--file-speed",
                    f"{second}=2",
                    "--output",
                    str(output),
                    str(first),
                    str(second),
                ],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

            merged = probe_video(output)
            self.assertTrue(merged.has_audio)
            self.assertAlmostEqual(merged.duration, 2, delta=0.15)

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "FFmpeg and ffprobe are required for integration tests",
    )
    def test_preview_scales_default_and_custom_resolutions_without_full_output(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            output = root / "merged.mp4"
            preview = root / "merged_preview.mp4"
            for path, color in ((first, "red"), (second, "blue")):
                subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"color=c={color}:s=640x360:r=30:d=0.5",
                        "-an",
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        str(path),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )

            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "video_merger",
                    "--preview",
                    "--interval",
                    "0.25",
                    "--output",
                    str(output),
                    str(first),
                    str(second),
                ],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(str(preview), result.stdout)
            self.assertTrue(preview.is_file())
            self.assertFalse(output.exists())

            preview_info = probe_video(preview)
            self.assertEqual((preview_info.width, preview_info.height), (480, 270))
            self.assertTrue(preview_info.has_audio)
            self.assertAlmostEqual(preview_info.duration, 1, delta=0.15)

            for name, resolution, expected_size in (
                ("full_hd", "1920x1080", (480, 270)),
                ("hd", "1280x720", (480, 270)),
                ("portrait", "1080x1920", (270, 480)),
            ):
                with self.subTest(resolution=resolution):
                    custom_output = root / f"{name}.mp4"
                    custom_preview = root / f"{name}_preview.mp4"
                    result = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "video_merger",
                            "--preview",
                            "--resolution",
                            resolution,
                            "--interval",
                            "0.25",
                            "--output",
                            str(custom_output),
                            str(first),
                            str(second),
                        ],
                        cwd=Path(__file__).resolve().parents[1],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(custom_preview.is_file())
                    self.assertFalse(custom_output.exists())
                    custom_info = probe_video(custom_preview)
                    self.assertEqual(
                        (custom_info.width, custom_info.height),
                        expected_size,
                    )

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "FFmpeg and ffprobe are required for integration tests",
    )
    def test_cli_renders_each_fit_mode_at_custom_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "landscape.mp4"
            second = root / "portrait.mp4"
            for path, color, size in (
                (first, "red", "640x360"),
                (second, "blue", "360x640"),
            ):
                subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"color=c={color}:s={size}:r=30:d=0.5",
                        "-an",
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        str(path),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )

            for fit_mode in ("pad", "crop", "stretch"):
                with self.subTest(fit_mode=fit_mode):
                    output = root / f"{fit_mode}.mp4"
                    result = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "video_merger",
                            "--fit",
                            fit_mode,
                            "--resolution",
                            "320x240",
                            "--interval",
                            "0.25",
                            "--no-audio",
                            "--output",
                            str(output),
                            str(first),
                            str(second),
                        ],
                        cwd=Path(__file__).resolve().parents[1],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    output_info = probe_video(output)
                    self.assertEqual(
                        (output_info.width, output_info.height),
                        (320, 240),
                    )

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "FFmpeg and ffprobe are required for integration tests",
    )
    def test_background_audio_offset_delay_fades_volume_and_looping(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            soundtrack = root / "soundtrack.wav"
            output = root / "audio-controls.mp4"
            for path, color in ((first, "red"), (second, "blue")):
                subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"color=c={color}:s=64x48:r=30:d=0.8",
                        "-an",
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        str(path),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=0.5",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=880:duration=0.5",
                    "-filter_complex",
                    "[0:a][1:a]concat=n=2:v=0:a=1[a]",
                    "-map",
                    "[a]",
                    "-c:a",
                    "pcm_s16le",
                    str(soundtrack),
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "video_merger",
                    "--interval",
                    "0.4",
                    "--audio-from",
                    str(soundtrack),
                    "--audio-mode",
                    "replace",
                    "--audio-start",
                    "0.5",
                    "--audio-delay",
                    "0.2",
                    "--audio-volume",
                    "0.5",
                    "--audio-fade-in",
                    "0.2",
                    "--audio-fade-out",
                    "0.5",
                    "--output",
                    str(output),
                    str(first),
                    str(second),
                ],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertAlmostEqual(probe_video(output).duration, 1.6, delta=0.15)

            decoded_audio = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(output),
                    "-vn",
                    "-ac",
                    "1",
                    "-ar",
                    "8000",
                    "-f",
                    "s16le",
                    "-",
                ],
                capture_output=True,
                check=True,
            )
            sample_count = len(decoded_audio.stdout) // 2
            all_samples = struct.unpack(
                f"<{sample_count}h",
                decoded_audio.stdout,
            )

            def read_audio(timestamp: float, duration: float = 0.1) -> tuple[int, ...]:
                start = round(timestamp * 8000)
                end = round((timestamp + duration) * 8000)
                return all_samples[start:end]

            def rms(samples: tuple[int, ...]) -> float:
                return math.sqrt(
                    sum(sample * sample for sample in samples) / len(samples)
                )

            delayed_audio = rms(read_audio(0.05))
            fade_in_audio = rms(read_audio(0.22))
            steady_audio = read_audio(0.6)
            fade_out_audio = rms(read_audio(1.4))
            self.assertLess(delayed_audio, 10)
            steady_level = rms(steady_audio)
            self.assertGreater(steady_level, fade_in_audio * 2)
            self.assertGreater(steady_level, fade_out_audio * 2)
            source_audio = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(soundtrack),
                    "-af",
                    "atrim=start=0.6:duration=0.1,asetpts=PTS-STARTPTS",
                    "-ac",
                    "1",
                    "-ar",
                    "8000",
                    "-f",
                    "s16le",
                    "-",
                ],
                capture_output=True,
                check=True,
            )
            source_sample_count = len(source_audio.stdout) // 2
            source_samples = struct.unpack(
                f"<{source_sample_count}h",
                source_audio.stdout,
            )
            source_level = rms(source_samples)
            self.assertGreater(steady_level, source_level * 0.25)
            self.assertLess(steady_level, source_level * 0.65)
            zero_crossings = sum(
                first_sample * second_sample < 0
                for first_sample, second_sample in zip(
                    steady_audio,
                    steady_audio[1:],
                )
            )
            self.assertGreater(zero_crossings, 130)
            repeated_audio = read_audio(1.0)
            repeated_zero_crossings = sum(
                first_sample * second_sample < 0
                for first_sample, second_sample in zip(
                    repeated_audio,
                    repeated_audio[1:],
                )
            )
            self.assertLess(repeated_zero_crossings, 130)

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "FFmpeg and ffprobe are required for integration tests",
    )
    def test_trim_options_limit_each_input_to_the_selected_range(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            output = root / "trimmed.mp4"
            for path, base_color, trimmed_color in (
                (first, "red", "blue"),
                (second, "green", "yellow"),
            ):
                subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"color=c={base_color}:s=64x48:r=30:d=1",
                        "-f",
                        "lavfi",
                        "-i",
                        "sine=frequency=440:duration=1",
                        "-vf",
                        "drawbox=x=0:y=0:w=iw:h=ih:"
                        f"color={trimmed_color}:t=fill:enable='gte(t,0.5)'",
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-shortest",
                        str(path),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )

            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "video_merger",
                    "--interval",
                    "0.4",
                    "--trim",
                    f"{first}=0.5:1",
                    "--trim",
                    f"{second}=0.5:1",
                    "--output",
                    str(output),
                    str(first),
                    str(second),
                ],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

            merged = probe_video(output)
            self.assertAlmostEqual(merged.duration, 1, delta=0.15)
            self.assertTrue(merged.has_audio)

            def sample_rgb(timestamp: str) -> tuple[int, int, int]:
                frame = subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-i",
                        str(output),
                        "-ss",
                        timestamp,
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale=1:1:flags=area,format=rgb24",
                        "-f",
                        "rawvideo",
                        "-",
                    ],
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(len(frame.stdout), 3)
                return frame.stdout[0], frame.stdout[1], frame.stdout[2]

            first_section = sample_rgb("0.2")
            second_section = sample_rgb("0.7")
            self.assertGreater(first_section[2], first_section[0] + 50)
            self.assertGreater(second_section[0], second_section[2] + 50)
            self.assertGreater(second_section[1], second_section[2] + 50)

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "FFmpeg and ffprobe are required for integration tests",
    )
    def test_merges_different_lengths_and_audio_presence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            silent_video = root / "silent.mp4"
            video_with_audio = root / "with-audio.mov"
            output = root / "merged.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=red:s=64x48:r=30:d=1.2",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-an",
                    str(silent_video),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=80x60:rate=24:duration=0.7",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=880:duration=0.7",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-shortest",
                    str(video_with_audio),
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "video_merger",
                    "--interval",
                    "0.4",
                    "--file-interval",
                    f"{silent_video}=0.3",
                    "--output",
                    str(output),
                    str(silent_video),
                    str(video_with_audio),
                ],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Preparing to merge 2 videos", result.stderr)
            self.assertIn("Progress:", result.stderr)
            self.assertGreaterEqual(result.stderr.count("Progress:"), 2)
            self.assertIn("speed", result.stderr)

            merged = probe_video(output)
            self.assertTrue(merged.has_audio)
            self.assertEqual((merged.width, merged.height), (64, 48))
            self.assertAlmostEqual(merged.duration, 1.9, delta=0.15)

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "FFmpeg and ffprobe are required for integration tests",
    )
    def test_no_audio_option_creates_output_without_audio_stream(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            output = root / "silent-output.mp4"
            for path, color in ((first, "red"), (second, "blue")):
                subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"color=c={color}:s=64x48:r=30:d=0.5",
                        "-f",
                        "lavfi",
                        "-i",
                        "sine=frequency=440:duration=0.5",
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-shortest",
                        str(path),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )

            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "video_merger",
                    "--interval",
                    "0.25",
                    "--no-audio",
                    "--output",
                    str(output),
                    str(first),
                    str(second),
                ],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "stream=codec_type",
                    "-of",
                    "json",
                    str(output),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            stream_types = [
                stream["codec_type"] for stream in json.loads(probe.stdout)["streams"]
            ]
            self.assertEqual(stream_types, ["video"])

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "FFmpeg and ffprobe are required for integration tests",
    )
    def test_fades_generated_video_and_audio_at_both_ends(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.mp4"
            second = root / "second.mp4"
            output = root / "faded-output.mp4"
            for path, color in ((first, "white"), (second, "white")):
                subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"color=c={color}:s=64x48:r=30:d=1",
                        "-f",
                        "lavfi",
                        "-i",
                        "sine=frequency=440:duration=1",
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-shortest",
                        str(path),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )

            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "video_merger",
                    "--interval",
                    "1",
                    "--fade-in",
                    "0.5",
                    "--fade-out",
                    "0.5",
                    "--output",
                    str(output),
                    str(first),
                    str(second),
                ],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

            def sample_luma(timestamp: str) -> int:
                frame = subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-ss",
                        timestamp,
                        "-i",
                        str(output),
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale=1:1:flags=area,format=gray",
                        "-f",
                        "rawvideo",
                        "-",
                    ],
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(len(frame.stdout), 1)
                return frame.stdout[0]

            beginning_luma = sample_luma("0.1")
            middle_luma = sample_luma("1")
            ending_luma = sample_luma("1.9")
            self.assertLess(beginning_luma, middle_luma)
            self.assertLess(ending_luma, middle_luma)

            def sample_audio_level(timestamp: str) -> float:
                audio = subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-nostats",
                        "-ss",
                        timestamp,
                        "-t",
                        "0.1",
                        "-i",
                        str(output),
                        "-vn",
                        "-af",
                        "volumedetect",
                        "-f",
                        "null",
                        "-",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                match = re.search(
                    r"mean_volume:\s*(-?\d+(?:\.\d+)?) dB",
                    audio.stderr,
                )
                if match is None:
                    self.fail(audio.stderr)
                return float(match.group(1))

            beginning_audio = sample_audio_level("0.1")
            middle_audio = sample_audio_level("0.9")
            ending_audio = sample_audio_level("1.9")
            self.assertGreater(middle_audio, beginning_audio + 5)
            self.assertGreater(middle_audio, ending_audio + 5)

            merged = probe_video(output)
            self.assertTrue(merged.has_audio)
            self.assertAlmostEqual(merged.duration, 2, delta=0.15)

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "FFmpeg and ffprobe are required for integration tests",
    )
    def test_loops_audio_from_a_video_input_across_the_merged_video(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            silent_video = root / "silent.mp4"
            video_with_audio = root / "with-audio.mp4"
            soundtrack = root / "short-track.wav"
            mixed_output = root / "mixed.mp4"
            replaced_output = root / "replaced.mp4"
            external_output = root / "external.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=red:s=64x48:r=30:d=1.2",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-an",
                    str(silent_video),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=64x48:rate=30:duration=0.7",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=880:duration=0.7",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-shortest",
                    str(video_with_audio),
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=0.2",
                    "-c:a",
                    "pcm_s16le",
                    str(soundtrack),
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            for output, mode, audio_source_option, audio_source in (
                (mixed_output, "mix", "--audio-from-video", video_with_audio),
                (replaced_output, "replace", "--audio-from-video", video_with_audio),
                (external_output, "replace", "--audio-from", soundtrack),
            ):
                command = [
                    sys.executable,
                    "-m",
                    "video_merger",
                    "--interval",
                    "0.4",
                    "--volume",
                    "0.5",
                    audio_source_option,
                    str(audio_source),
                    "--audio-mode",
                    mode,
                    "--output",
                    str(output),
                    str(silent_video),
                    str(video_with_audio),
                ]
                result = subprocess.run(
                    command,
                    cwd=Path(__file__).resolve().parents[1],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                merged = probe_video(output)
                self.assertTrue(merged.has_audio)
                self.assertAlmostEqual(merged.duration, 1.9, delta=0.15)
                audio_probe = subprocess.run(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_entries",
                        "stream=codec_type,duration",
                        "-of",
                        "json",
                        str(output),
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                audio_streams = [
                    stream
                    for stream in json.loads(audio_probe.stdout)["streams"]
                    if stream["codec_type"] == "audio"
                ]
                self.assertEqual(len(audio_streams), 1)
                self.assertAlmostEqual(
                    float(audio_streams[0]["duration"]),
                    merged.duration,
                    delta=0.15,
                )


if __name__ == "__main__":
    unittest.main()
