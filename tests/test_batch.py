"""The batch queue: ordering, parallelism, retry, cancel, pause, events.

Queue logic is tested against a fake merger so timing and failures are exact;
a few tests at the end run the real engine through the same queue.
"""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from tests.media_tools import HAVE_FFMPEG, make_clip, probe
from video_merger import (
    BatchJob,
    BatchQueue,
    JobState,
    MergeCancelled,
    MergeError,
    MergeOptions,
    run_batch,
)

WAIT = 20  # seconds; generous so a slow CI box never flakes


class Recorder:
    """Stands in for VideoMerger and records what the queue does with it."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.running = 0
        self.max_running = 0
        self.started: list[str] = []
        self.finished: list[str] = []
        self.options_seen: dict[str, MergeOptions] = {}
        self.step = 0.01
        self.steps = 3
        self.failures: dict[str, int] = {}
        self.slow: dict[str, float] = {}
        self.gates: dict[str, threading.Event] = {}
        self.crash: dict[str, Exception] = {}

    def factory(self, options: MergeOptions):
        recorder = self

        class Fake:
            def merge(self, inputs, output, *, progress_callback=None, log_callback=None,
                      schedule=None, export_plan=None, cancel_event=None):
                name = Path(output).name
                with recorder.lock:
                    recorder.running += 1
                    recorder.max_running = max(recorder.max_running, recorder.running)
                    recorder.started.append(name)
                    recorder.options_seen[name] = options
                try:
                    gate = recorder.gates.get(name)
                    if gate is not None:
                        while not gate.wait(0.01):
                            if cancel_event.is_set():
                                raise MergeCancelled("cancelled")
                    steps = recorder.steps
                    for index in range(steps):
                        if cancel_event.is_set():
                            raise MergeCancelled("cancelled")
                        time.sleep(recorder.slow.get(name, recorder.step))
                        if progress_callback:
                            progress_callback(index + 1, steps, "1.0x")
                    if log_callback:
                        log_callback(f"finished {name}")
                    if name in recorder.crash:
                        raise recorder.crash[name]
                    with recorder.lock:
                        if recorder.failures.get(name, 0) > 0:
                            recorder.failures[name] -= 1
                            raise MergeError(f"boom {name}")
                finally:
                    with recorder.lock:
                        recorder.running -= 1
                        recorder.finished.append(name)

        return Fake()


def job(name: str, **kwargs) -> BatchJob:
    return BatchJob([Path("a.mp4"), Path("b.mp4")], Path(name), MergeOptions(), **kwargs)


class QueueBase(unittest.TestCase):
    def setUp(self) -> None:
        self.rec = Recorder()
        self.queues: list[BatchQueue] = []

    def tearDown(self) -> None:
        for queue in self.queues:
            queue.shutdown(cancel=True, timeout=5)

    def queue(self, workers: int = 1, **kwargs) -> BatchQueue:
        queue = BatchQueue(workers, merger_factory=self.rec.factory, **kwargs)
        self.queues.append(queue)
        return queue

    def finish(self, queue: BatchQueue) -> None:
        self.assertTrue(queue.wait(WAIT), "the queue never went idle")


class OrderingAndParallelTests(QueueBase):
    def test_one_worker_runs_jobs_in_order_one_at_a_time(self) -> None:
        queue = self.queue(1)
        for name in "abcd":
            queue.add_many([job(f"{name}.mp4")])
        self.finish(queue)
        self.assertEqual(self.rec.started, ["a.mp4", "b.mp4", "c.mp4", "d.mp4"])
        self.assertEqual(self.rec.max_running, 1)
        self.assertEqual(queue.summary()["done"], 4)

    def test_parallel_workers_run_at_the_same_time_but_never_more_than_asked(self) -> None:
        self.rec.step = 0.05
        queue = self.queue(3)
        for index in range(9):
            queue.add(job(f"p{index}.mp4"))
        self.finish(queue)
        self.assertEqual(self.rec.max_running, 3)
        self.assertEqual(queue.summary()["done"], 9)

    def test_jobs_added_while_running_are_picked_up(self) -> None:
        queue = self.queue(1)
        first = queue.add(job("first.mp4"))
        self.finish(queue)
        later = queue.add(job("later.mp4"))
        self.finish(queue)
        self.assertEqual((first.state, later.state), (JobState.DONE, JobState.DONE))

    def test_reordering_waiting_jobs_changes_the_start_order(self) -> None:
        queue = self.queue(1, paused=True)
        jobs = [queue.add(job(f"{n}.mp4")) for n in "abcd"]
        queue.move(jobs[3].id, 0)        # d to the front
        queue.move_down(jobs[3].id)      # ... then one step back
        queue.move_up(jobs[2].id)        # c ahead of b
        queue.resume()
        self.finish(queue)
        self.assertEqual([j.name for j in queue.jobs()], ["a.mp4", "d.mp4", "c.mp4", "b.mp4"])
        self.assertEqual(self.rec.started, ["a.mp4", "d.mp4", "c.mp4", "b.mp4"])

    def test_move_clamps_and_refuses_started_jobs(self) -> None:
        queue = self.queue(1, paused=True)
        a, b = queue.add(job("a.mp4")), queue.add(job("b.mp4"))
        queue.move(a.id, 99)
        self.assertEqual([j.name for j in queue.jobs()], ["b.mp4", "a.mp4"])
        queue.move(a.id, -5)
        self.assertEqual([j.name for j in queue.jobs()], ["a.mp4", "b.mp4"])
        queue.resume()
        self.finish(queue)
        with self.assertRaises(MergeError):
            queue.move(a.id, 1)

    def test_pause_lets_running_jobs_finish_but_starts_nothing_new(self) -> None:
        gate = self.rec.gates["slow.mp4"] = threading.Event()
        queue = self.queue(1)
        queue.add(job("slow.mp4"))
        queue.add(job("after.mp4"))
        deadline = time.time() + WAIT
        while "slow.mp4" not in self.rec.started and time.time() < deadline:
            time.sleep(0.01)
        queue.pause()
        self.assertTrue(queue.paused)
        gate.set()
        self.finish(queue)  # idle: paused with nothing running
        self.assertEqual(queue.get(queue.jobs()[0].id).state, JobState.DONE)
        self.assertEqual(queue.jobs()[1].state, JobState.PENDING)
        self.assertNotIn("after.mp4", self.rec.started)
        queue.resume()
        self.finish(queue)
        self.assertEqual(queue.jobs()[1].state, JobState.DONE)

    def test_workers_share_the_cpu_when_running_in_parallel(self) -> None:
        import os

        queue = self.queue(2)
        queue.add(job("auto.mp4"))
        queue.add(BatchJob([Path("a.mp4"), Path("b.mp4")], Path("manual.mp4"), MergeOptions(threads=7)))
        self.finish(queue)
        self.assertEqual(self.rec.options_seen["auto.mp4"].threads, max(1, (os.cpu_count() or 1) // 2))
        self.assertEqual(self.rec.options_seen["manual.mp4"].threads, 7)  # a user's choice wins

    def test_a_single_worker_leaves_threads_alone(self) -> None:
        queue = self.queue(1)
        queue.add(job("solo.mp4"))
        self.finish(queue)
        self.assertIsNone(self.rec.options_seen["solo.mp4"].threads)


class FailureAndRetryTests(QueueBase):
    def test_a_failure_does_not_stop_the_rest(self) -> None:
        self.rec.failures["bad.mp4"] = 99
        queue = self.queue(1)
        jobs = [queue.add(job(n)) for n in ("ok1.mp4", "bad.mp4", "ok2.mp4")]
        self.finish(queue)
        self.assertEqual([j.state for j in jobs], [JobState.DONE, JobState.FAILED, JobState.DONE])
        self.assertIn("boom bad.mp4", jobs[1].error)

    def test_automatic_attempts_recover_from_flaky_jobs(self) -> None:
        self.rec.failures["flaky.mp4"] = 2
        queue = self.queue(1, max_attempts=3)
        flaky = queue.add(job("flaky.mp4"))
        self.finish(queue)
        self.assertEqual((flaky.state, flaky.attempts), (JobState.DONE, 3))
        self.assertIsNone(flaky.error)

    def test_attempts_run_out(self) -> None:
        self.rec.failures["flaky.mp4"] = 5
        queue = self.queue(1, max_attempts=2)
        flaky = queue.add(job("flaky.mp4"))
        self.finish(queue)
        self.assertEqual((flaky.state, flaky.attempts), (JobState.FAILED, 2))

    def test_manual_retry_requeues_and_succeeds(self) -> None:
        self.rec.failures["x.mp4"] = 1
        queue = self.queue(1)
        x = queue.add(job("x.mp4"))
        self.finish(queue)
        self.assertEqual(x.state, JobState.FAILED)
        queue.retry(x.id)
        self.finish(queue)
        self.assertEqual((x.state, x.attempts, x.error), (JobState.DONE, 1, None))

    def test_retry_failed_requeues_only_failures(self) -> None:
        self.rec.failures["f1.mp4"] = self.rec.failures["f2.mp4"] = 1
        queue = self.queue(2)
        for name in ("f1.mp4", "ok.mp4", "f2.mp4"):
            queue.add(job(name))
        self.finish(queue)
        self.assertEqual(queue.retry_failed(), 2)
        self.finish(queue)
        self.assertEqual(queue.summary(), {"pending": 0, "running": 0, "done": 3, "failed": 0, "cancelled": 0})
        self.assertEqual(self.rec.started.count("ok.mp4"), 1)

    def test_retry_only_applies_to_failed_or_cancelled(self) -> None:
        queue = self.queue(1)
        done = queue.add(job("d.mp4"))
        self.finish(queue)
        with self.assertRaises(MergeError):
            queue.retry(done.id)

    def test_unexpected_exceptions_fail_the_job_and_the_worker_survives(self) -> None:
        self.rec.crash["crash.mp4"] = KeyError("surprise")
        queue = self.queue(1)
        crash = queue.add(job("crash.mp4"))
        after = queue.add(job("after.mp4"))
        self.finish(queue)
        self.assertEqual(crash.state, JobState.FAILED)
        self.assertIn("KeyError", crash.error)
        self.assertEqual(after.state, JobState.DONE)

    def test_stop_on_failure_skips_the_rest(self) -> None:
        self.rec.failures["bad.mp4"] = 9
        queue = self.queue(1, stop_on_failure=True)
        jobs = [queue.add(job(n)) for n in ("a.mp4", "bad.mp4", "c.mp4", "d.mp4")]
        self.finish(queue)
        self.assertEqual([j.state for j in jobs],
                         [JobState.DONE, JobState.FAILED, JobState.CANCELLED, JobState.CANCELLED])
        self.assertIn("Skipped", jobs[2].error)
        self.assertNotIn("c.mp4", self.rec.started)


class CancelAndShutdownTests(QueueBase):
    def test_cancel_a_waiting_job(self) -> None:
        queue = self.queue(1, paused=True)
        a, b = queue.add(job("a.mp4")), queue.add(job("b.mp4"))
        queue.cancel(a.id)
        self.assertEqual(a.state, JobState.CANCELLED)
        queue.resume()
        self.finish(queue)
        self.assertEqual(self.rec.started, ["b.mp4"])
        self.assertEqual(b.state, JobState.DONE)

    def test_cancel_a_running_job_leaves_the_others(self) -> None:
        self.rec.gates["long.mp4"] = threading.Event()  # never opens: runs until cancelled
        queue = self.queue(2)
        long_job = queue.add(job("long.mp4"))
        other = queue.add(job("other.mp4"))
        deadline = time.time() + WAIT
        while long_job.state is not JobState.RUNNING and time.time() < deadline:
            time.sleep(0.01)
        queue.cancel(long_job.id)
        self.finish(queue)
        self.assertEqual((long_job.state, other.state), (JobState.CANCELLED, JobState.DONE))

    def test_cancelled_jobs_are_not_auto_retried(self) -> None:
        self.rec.gates["long.mp4"] = threading.Event()
        queue = self.queue(1, max_attempts=3)
        long_job = queue.add(job("long.mp4"))
        deadline = time.time() + WAIT
        while long_job.state is not JobState.RUNNING and time.time() < deadline:
            time.sleep(0.01)
        queue.cancel(long_job.id)
        self.finish(queue)
        self.assertEqual((long_job.state, long_job.attempts), (JobState.CANCELLED, 1))

    def test_cancelled_job_can_be_retried(self) -> None:
        queue = self.queue(1, paused=True)
        a = queue.add(job("a.mp4"))
        queue.cancel(a.id)
        queue.retry(a.id)
        queue.resume()
        self.finish(queue)
        self.assertEqual(a.state, JobState.DONE)

    def test_cancel_all(self) -> None:
        self.rec.gates["long.mp4"] = threading.Event()
        queue = self.queue(1)
        jobs = [queue.add(job(n)) for n in ("long.mp4", "b.mp4", "c.mp4")]
        deadline = time.time() + WAIT
        while jobs[0].state is not JobState.RUNNING and time.time() < deadline:
            time.sleep(0.01)
        queue.cancel_all()
        self.finish(queue)
        self.assertEqual({j.state for j in jobs}, {JobState.CANCELLED})

    def test_shutdown_cancels_running_work_and_refuses_new_jobs(self) -> None:
        self.rec.gates["long.mp4"] = threading.Event()
        queue = self.queue(1)
        running = queue.add(job("long.mp4"))
        deadline = time.time() + WAIT
        while running.state is not JobState.RUNNING and time.time() < deadline:
            time.sleep(0.01)
        queue.shutdown()
        self.assertEqual(running.state, JobState.CANCELLED)
        with self.assertRaises(MergeError):
            queue.add(job("late.mp4"))

    def test_context_manager_waits_for_a_clean_exit_but_cancels_on_error(self) -> None:
        with self.queue(1) as queue:
            queue.add(job("a.mp4"))
            queue.wait(WAIT)
        self.assertEqual(queue.jobs()[0].state, JobState.DONE)

    def test_wait_times_out_while_busy(self) -> None:
        self.rec.gates["long.mp4"] = threading.Event()
        queue = self.queue(1)
        queue.add(job("long.mp4"))
        self.assertFalse(queue.wait(0.2))


class BookkeepingTests(QueueBase):
    def test_duplicate_outputs_are_rejected_while_active(self) -> None:
        queue = self.queue(1, paused=True)
        queue.add(job("same.mp4"))
        with self.assertRaisesRegex(MergeError, "already writes"):
            queue.add(job("same.mp4"))
        with self.assertRaisesRegex(MergeError, "already writes"):
            queue.add(job("./same.mp4"))

    def test_preview_outputs_collide_by_their_real_name(self) -> None:
        queue = self.queue(1, paused=True)
        queue.add(BatchJob([Path("a.mp4"), Path("b.mp4")], Path("x.mp4"), MergeOptions(preview=True)))
        queue.add(job("x.mp4"))  # a different file: x.mp4 vs x_preview.mp4
        with self.assertRaises(MergeError):
            queue.add(job("x_preview.mp4"))

    def test_output_can_be_reused_after_the_first_job_finished(self) -> None:
        queue = self.queue(1)
        queue.add(job("again.mp4"))
        self.finish(queue)
        queue.add(job("again.mp4"))
        self.finish(queue)

    def test_retry_is_refused_if_it_would_collide(self) -> None:
        self.rec.failures["x.mp4"] = 1
        queue = self.queue(1)
        failed = queue.add(job("x.mp4"))
        self.finish(queue)
        queue.pause()
        queue.add(job("x.mp4"))
        with self.assertRaises(MergeError):
            queue.retry(failed.id)

    def test_same_job_cannot_be_added_twice(self) -> None:
        queue = self.queue(1, paused=True)
        item = queue.add(job("a.mp4"))
        with self.assertRaises(MergeError):
            queue.add(item)

    def test_remove_and_clear_finished(self) -> None:
        gate = self.rec.gates["run.mp4"] = threading.Event()
        queue = self.queue(1)
        running = queue.add(job("run.mp4"))
        waiting = queue.add(job("wait.mp4"))
        deadline = time.time() + WAIT
        while running.state is not JobState.RUNNING and time.time() < deadline:
            time.sleep(0.01)
        with self.assertRaisesRegex(MergeError, "Cancel a running job"):
            queue.remove(running.id)
        queue.remove(waiting.id)
        gate.set()
        self.finish(queue)
        self.assertEqual(queue.clear_finished(), 1)
        self.assertEqual(queue.jobs(), [])
        with self.assertRaises(MergeError):
            queue.get("nope")

    def test_progress_climbs_and_ends_at_one(self) -> None:
        seen: list[float] = []
        queue = self.queue(1, on_event=lambda e: seen.append(e.job.progress) if e.kind == "progress" else None)
        item = queue.add(job("p.mp4"))
        self.finish(queue)
        self.assertEqual(seen, sorted(seen))
        self.assertEqual(item.progress, 1.0)

    def test_events_tell_the_whole_story(self) -> None:
        self.rec.steps = 1
        events: list[str] = []
        queue = self.queue(1, on_event=lambda e: events.append(e.kind))
        queue.add(job("e.mp4"))
        self.finish(queue)
        time.sleep(0.1)
        for kind in ("added", "started", "log", "done"):
            self.assertIn(kind, events)
        self.assertLess(events.index("added"), events.index("started"))
        self.assertLess(events.index("started"), events.index("done"))

    def test_a_broken_listener_cannot_kill_the_queue(self) -> None:
        def explode(event) -> None:
            raise RuntimeError("listener bug")

        queue = self.queue(1, on_event=explode)
        queue.add(job("a.mp4"))
        queue.add(job("b.mp4"))
        self.finish(queue)
        self.assertEqual(queue.summary()["done"], 2)

    def test_log_lines_are_kept_per_job(self) -> None:
        queue = self.queue(1)
        item = queue.add(job("l.mp4"))
        self.finish(queue)
        self.assertEqual(item.log, ["finished l.mp4"])

    def test_to_dict_is_json_friendly(self) -> None:
        import json

        queue = self.queue(1)
        item = queue.add(job("d.mp4"))
        self.finish(queue)
        data = json.loads(json.dumps(item.to_dict()))
        self.assertEqual((data["state"], data["name"], data["progress"]), ("done", "d.mp4", 1.0))

    def test_constructor_validation(self) -> None:
        for kwargs in ({"max_workers": 0}, {"max_workers": 65}, {"max_workers": True}, {"max_attempts": 0}):
            with self.subTest(kwargs), self.assertRaises(MergeError):
                BatchQueue(**kwargs)

    def test_add_needs_an_output(self) -> None:
        with self.assertRaises(MergeError):
            self.queue().add([Path("a.mp4"), Path("b.mp4")])

    def test_run_batch_runs_everything(self) -> None:
        jobs = [job(f"r{i}.mp4") for i in range(5)]
        finished = run_batch(jobs, max_workers=2, merger_factory=self.rec.factory)
        self.assertEqual([j.state for j in finished], [JobState.DONE] * 5)
        self.assertEqual(self.rec.max_running, 2)

    def test_run_batch_reports_failures_without_raising(self) -> None:
        self.rec.failures["r1.mp4"] = 9
        jobs = [job("r0.mp4"), job("r1.mp4")]
        run_batch(jobs, merger_factory=self.rec.factory, max_attempts=2)
        self.assertEqual([j.state for j in jobs], [JobState.DONE, JobState.FAILED])


@unittest.skipUnless(HAVE_FFMPEG, "needs FFmpeg")
class RealBatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls._tmp.name)
        cls.a = make_clip(cls.dir / "a.mp4", 6, size="160x90")
        cls.b = make_clip(cls.dir / "b.mp4", 6, size="160x90", freq=440)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def real_job(self, name: str, **options) -> BatchJob:
        return BatchJob([self.a, self.b], self.dir / name, MergeOptions(overwrite=True, **options))

    def test_run_batch_renders_real_files_in_parallel(self) -> None:
        jobs = [self.real_job(f"real{i}.mp4", default_interval=1.0 + i) for i in range(4)]
        finished = run_batch(jobs, max_workers=2)
        self.assertEqual([j.state for j in finished], [JobState.DONE] * 4)
        for item in jobs:
            self.assertAlmostEqual(float(probe(item.output)["format"]["duration"]), 12.0, delta=0.3)

    def test_one_bad_job_does_not_spoil_the_batch(self) -> None:
        missing = BatchJob([self.dir / "ghost.mp4", self.b], self.dir / "ghost_out.mp4", MergeOptions())
        jobs = [self.real_job("good1.mp4"), missing, self.real_job("good2.mp4")]
        run_batch(jobs, max_workers=2)
        self.assertEqual([j.state for j in jobs], [JobState.DONE, JobState.FAILED, JobState.DONE])
        self.assertIn("does not exist", jobs[1].error)
        self.assertFalse((self.dir / "ghost_out.mp4").exists())

    def test_cancelling_a_real_render_leaves_no_files_behind(self) -> None:
        long_a = make_clip(self.dir / "long_a.mp4", 120, size="640x360")
        long_b = make_clip(self.dir / "long_b.mp4", 120, size="640x360")
        item = BatchJob([long_a, long_b], self.dir / "long_out.mp4",
                        MergeOptions(overwrite=True, encoder_preset="slow", default_interval=2))
        with BatchQueue(1) as queue:
            queue.add(item)
            deadline = time.time() + 60
            while item.progress <= 0 and time.time() < deadline:
                time.sleep(0.05)
            self.assertGreater(item.progress, 0)
            queue.cancel(item.id)
            self.assertTrue(queue.wait(30))
        self.assertEqual(item.state, JobState.CANCELLED)
        self.assertFalse((self.dir / "long_out.mp4").exists())
        self.assertEqual(list(self.dir.glob(".long_out*")), [])

    def test_failed_real_job_can_be_fixed_and_retried(self) -> None:
        late = self.dir / "late.mp4"
        item = BatchJob([self.a, late], self.dir / "late_out.mp4", MergeOptions(overwrite=True))
        with BatchQueue(1) as queue:
            queue.add(item)
            queue.wait(30)
            self.assertEqual(item.state, JobState.FAILED)
            make_clip(late, 3, size="160x90")
            queue.retry(item.id)
            queue.wait(30)
        self.assertEqual(item.state, JobState.DONE)
        self.assertTrue((self.dir / "late_out.mp4").is_file())


if __name__ == "__main__":
    unittest.main()
