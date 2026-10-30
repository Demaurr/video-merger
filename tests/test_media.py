from __future__ import annotations

import json
import subprocess
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

from video_merger.media import MediaError, probe_audio, probe_video


class ProbeVideoTests(unittest.TestCase):
    @patch.object(Path, "stat", return_value=SimpleNamespace(st_size=1_234_567))
    @patch("video_merger.media.subprocess.run")
    def test_reads_video_information(self, run: object, stat: object) -> None:
        run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps(
                {
                    "streams": [
                        {
                            "codec_type": "video",
                            "width": 640,
                            "height": 360,
                            "duration": "4.5",
                            "codec_name": "h264",
                            "avg_frame_rate": "30000/1001",
                            "r_frame_rate": "30/1",
                        },
                        {"codec_type": "audio", "codec_name": "aac"},
                    ],
                    "format": {"duration": "4.5", "bit_rate": "1234567"},
                }
            ),
            stderr="",
        )

        info = probe_video(Path("sample.mp4"))

        self.assertEqual(info.duration, 4.5)
        self.assertEqual((info.width, info.height), (640, 360))
        self.assertTrue(info.has_audio)
        self.assertAlmostEqual(info.fps or 0, 29.97002997)
        self.assertEqual(info.video_codec, "h264")
        self.assertEqual(info.audio_codec, "aac")
        self.assertEqual(info.file_size_bytes, 1_234_567)
        self.assertEqual(info.bitrate, 1_234_567)
        stat.assert_called_once_with()

    @patch.object(Path, "stat", return_value=SimpleNamespace(st_size=90_000))
    @patch("video_merger.media.subprocess.run")
    def test_uses_video_frame_rate_and_estimates_bitrate_when_missing(
        self, run: object, stat: object
    ) -> None:
        run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps(
                {
                    "streams": [
                        {
                            "codec_type": "video",
                            "codec_name": "hevc",
                            "width": 1920,
                            "height": 1080,
                            "avg_frame_rate": "0/0",
                            "r_frame_rate": "25/1",
                            "duration": "3",
                        }
                    ],
                    "format": {"duration": "3"},
                }
            ),
            stderr="",
        )

        info = probe_video(Path("sample.mkv"))

        self.assertEqual(info.fps, 25)
        self.assertEqual(info.video_codec, "hevc")
        self.assertIsNone(info.audio_codec)
        self.assertEqual(info.bitrate, 240_000)
        stat.assert_called_once_with()

    @patch("video_merger.media.subprocess.run")
    def test_rejects_files_without_video_stream(self, run: object) -> None:
        run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps({"streams": [{"codec_type": "audio"}]}),
            stderr="",
        )

        with self.assertRaisesRegex(MediaError, "does not contain a video"):
            probe_video(Path("audio-only.mp3"))

    @patch("video_merger.media.subprocess.run")
    def test_reports_ffprobe_failure(self, run: object) -> None:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="invalid data"
        )

        with self.assertRaisesRegex(MediaError, "invalid data"):
            probe_video(Path("broken.mp4"))


class ProbeAudioTests(unittest.TestCase):
    @patch("video_merger.media.subprocess.run")
    def test_accepts_a_file_with_an_audio_stream(self, run: object) -> None:
        run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps({"streams": [{"codec_type": "audio"}]}),
            stderr="",
        )

        probe_audio(Path("music.wav"))

    @patch("video_merger.media.subprocess.run")
    def test_rejects_a_file_without_an_audio_stream(self, run: object) -> None:
        run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps({"streams": [{"codec_type": "video"}]}),
            stderr="",
        )

        with self.assertRaisesRegex(MediaError, "does not contain an audio"):
            probe_audio(Path("silent.mp4"))


if __name__ == "__main__":
    unittest.main()
