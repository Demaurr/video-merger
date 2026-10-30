from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from video_merger.media import MediaError, probe_audio, probe_video


class ProbeVideoTests(unittest.TestCase):
    @patch("video_merger.media.subprocess.run")
    def test_reads_video_dimensions_duration_and_audio(self, run: object) -> None:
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
                        },
                        {"codec_type": "audio"},
                    ],
                    "format": {"duration": "4.5"},
                }
            ),
            stderr="",
        )

        info = probe_video(Path("sample.mp4"))

        self.assertEqual(info.duration, 4.5)
        self.assertEqual((info.width, info.height), (640, 360))
        self.assertTrue(info.has_audio)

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
