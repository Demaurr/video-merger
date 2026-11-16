"""Manual memory/scale benchmark (not collected by unittest).

    python -m tests.stress_memory [workdir] [case ...]

Generates large synthetic inputs, renders them through the real CLI and
reports wall time and peak resident memory of FFmpeg and of this process.
"""

from __future__ import annotations

import contextlib
import io
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import psutil

from tests.media_tools import make_clip, probe, run
from video_merger.cli import main


def gen(path: Path, seconds: int, size: str) -> Path:
    if not path.exists():
        run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
             f"testsrc2=s={size}:r=30", "-f", "lavfi", "-i", "sine=frequency=440",
             "-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
             "-c:a", "aac", str(path)])
    return path


def measure(name: str, argv: list[str], out: Path) -> dict:
    me = psutil.Process()
    peak = {"ffmpeg": 0, "python": 0}
    done = threading.Event()

    def sample() -> None:
        while not done.is_set():
            try:
                kids = [p for p in me.children(recursive=True) if "ffmpeg" in p.name().lower()]
                peak["ffmpeg"] = max(peak["ffmpeg"], sum(p.memory_info().rss for p in kids))
                peak["python"] = max(peak["python"], me.memory_info().rss)
            except psutil.Error:
                pass
            time.sleep(0.15)

    watcher = threading.Thread(target=sample, daemon=True)
    watcher.start()
    started = time.monotonic()
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        try:
            code = main([*argv, "--overwrite", "-o", str(out)])
        except SystemExit as exc:
            code = exc.code
    elapsed = time.monotonic() - started
    done.set()
    watcher.join()
    info = {}
    if code == 0 and out.exists():
        v = next(s for s in probe(out)["streams"] if s["codec_type"] == "video")
        info = {"size": f'{v["width"]}x{v["height"]}', "dur": float(probe(out)["format"]["duration"])}
    return {"case": name, "exit": code, "seconds": round(elapsed, 1),
            "ffmpeg_peak_MB": round(peak["ffmpeg"] / 2**20), "python_peak_MB": round(peak["python"] / 2**20),
            **info, **({} if code == 0 else {"error": sink.getvalue()[-300:]})}


def main_cli() -> None:
    work = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="vm-stress-"))
    work.mkdir(parents=True, exist_ok=True)
    wanted = set(sys.argv[2:])
    out = work / "out.mp4"

    def case(name: str) -> bool:
        return not wanted or name in wanted

    def report(result: dict) -> None:
        print(result, flush=True)

    if case("4k-interleave"):
        clips = [gen(work / f"4k{i}.mp4", 8, "3840x2160") for i in range(3)]
        report(measure("4k-interleave", ["-i", "2", *map(str, clips)], out))
    if case("4k-pip"):
        clips = [gen(work / f"4k{i}.mp4", 8, "3840x2160") for i in range(2)]
        report(measure("4k-pip", ["--pip", "--brightness", "0.1", *map(str, clips)], out))
    if case("split-16"):
        base = gen(work / "hd.mp4", 6, "1280x720")
        clips = []
        for i in range(16):
            copy = work / f"hd{i}.mp4"
            shutil.copy(base, copy)
            clips.append(copy)
        report(measure("split-16x720p", ["--split", *map(str, clips)], out))
    if case("split-25"):
        base = gen(work / "sd.mp4", 5, "640x360")
        clips = []
        for i in range(25):
            copy = work / f"sd{i}.mp4"
            shutil.copy(base, copy)
            clips.append(copy)
        report(measure("split-25-to-1080p", ["--split", "--resolution", "1920x1080", *map(str, clips)], out))
    if case("many-segments"):
        clips = [gen(work / f"long{i}.mp4", 600, "320x180") for i in range(2)]
        report(measure("2400-segments", ["-i", "0.5", "--preset", "ultrafast", *map(str, clips)], out))
    if case("long-inputs"):
        clips = [gen(work / f"hour{i}.mp4", 900, "640x360") for i in range(2)]
        report(measure("2x15min-inputs", ["-i", "10", "--preset", "ultrafast", *map(str, clips)], out))


if __name__ == "__main__":
    main_cli()
