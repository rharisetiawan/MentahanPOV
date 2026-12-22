"""core/state.py — the post history that stops double posts.

state/posts.json is written by several PROCESSES at once (the bot's jobs,
the main.py subprocess, admin /run), so these tests run real processes
against one file. Run with:  python -m unittest discover -s tests -t .
"""

from __future__ import annotations

import json
import multiprocessing
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from core import state

SHARED = Path("/videos/shared.mp4")
A = Path("/videos/a.mp4")
B = Path("/videos/b.mp4")


# --- run in child processes (module level so "spawn" can import them) -------


def _writer(state_file: str, worker: int, count: int, start) -> None:
    """Own videos via update(), plus marks/insights on one shared entry."""
    path = Path(state_file)
    shared_key = state.video_key(SHARED)
    start.wait(timeout=60)
    for i in range(count):
        state.update(
            path, Path(f"/videos/w{worker}_{i}.mp4"), {"caption": f"{worker}-{i}"}
        )
        state.mark_platform(path, SHARED, f"p{worker}_{i}", status="ok", post_id=str(i))
        state.record_insight(path, shared_key, f"p{worker}", f"m{i}", {"views": i})


def _hold_lock(state_file: str, held, release) -> None:
    with state._locked(Path(state_file), exclusive=True):
        held.set()
        release.wait(timeout=60)


# ----------------------------------------------------------------------------


class _TmpStateTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.state_file = self.dir / "posts.json"
        self.bak = self.dir / "posts.json.bak"

    def _temp_leftovers(self) -> list[Path]:
        return list(self.dir.glob(".posts.json*.tmp"))


class CrossProcessTests(_TmpStateTest):
    WORKERS = 4
    PER_WORKER = 12

    def test_concurrent_processes_lose_no_entries(self) -> None:
        state.update(self.state_file, SHARED, {"caption": "shared"})
        ctx = multiprocessing.get_context("spawn")
        start = ctx.Event()
        procs = [
            ctx.Process(
                target=_writer, args=(str(self.state_file), w, self.PER_WORKER, start)
            )
            for w in range(self.WORKERS)
        ]
        for p in procs:
            p.start()
        try:
            start.set()
            for p in procs:
                p.join(180)
        finally:
            for p in procs:
                if p.is_alive():
                    p.terminate()
        self.assertEqual([p.exitcode for p in procs], [0] * self.WORKERS)

        data = state.load_all(self.state_file)
        self.assertEqual(len(data), self.WORKERS * self.PER_WORKER + 1)
        for w in range(self.WORKERS):
            for i in range(self.PER_WORKER):
                entry = data[state.video_key(Path(f"/videos/w{w}_{i}.mp4"))]
                self.assertEqual(entry["caption"], f"{w}-{i}")

        shared = data[state.video_key(SHARED)]
        self.assertEqual(shared["caption"], "shared")
        expected_marks = {
            f"p{w}_{i}" for w in range(self.WORKERS) for i in range(self.PER_WORKER)
        }
        self.assertEqual(set(shared["platforms"]), expected_marks)
        self.assertEqual(
            {p: set(windows) for p, windows in shared["insights"].items()},
            {
                f"p{w}": {f"m{i}" for i in range(self.PER_WORKER)}
                for w in range(self.WORKERS)
            },
        )
        self.assertEqual(self._temp_leftovers(), [])

    def test_threads_in_one_process(self) -> None:
        def run(n: int) -> None:
            for i in range(10):
                state.mark_platform(self.state_file, SHARED, f"t{n}_{i}", status="ok")

        threads = [threading.Thread(target=run, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        platforms = state.get(self.state_file, SHARED)["platforms"]
        self.assertEqual(len(platforms), 40)

    def test_lock_held_by_another_process(self) -> None:
        """Writer gives up with a clear error; reader degrades to unlocked."""
        state.update(self.state_file, A, {"caption": "hi"})
        ctx = multiprocessing.get_context("spawn")
        held, release = ctx.Event(), ctx.Event()
        proc = ctx.Process(
            target=_hold_lock, args=(str(self.state_file), held, release)
        )
        proc.start()
        try:
            self.assertTrue(held.wait(60))
            with mock.patch.object(state, "LOCK_TIMEOUT_S", 0.3):
                with self.assertRaises(state.StateLockTimeout):
                    state.update(self.state_file, B, {"caption": "x"})
                with self.assertLogs("core.state", "WARNING"):
                    self.assertEqual(state.get(self.state_file, A)["caption"], "hi")
        finally:
            release.set()
            proc.join(60)
        self.assertEqual(proc.exitcode, 0)
        state.update(self.state_file, B, {"caption": "x"})
        self.assertEqual(len(state.load_all(self.state_file)), 2)


class CorruptStateTests(_TmpStateTest):
    def test_corrupt_file_is_kept_and_writes_refused(self) -> None:
        state.mark_platform(self.state_file, A, "youtube", status="ok")
        state.update(self.state_file, B, {"caption": "b"})
        good = self.state_file.read_bytes()
        broken = good[: len(good) // 2]  # e.g. a write cut off mid-way
        self.state_file.write_bytes(broken)

        with self.assertLogs("core.state", "ERROR"):
            with self.assertRaises(state.StateCorruptError) as ctx:
                state.update(self.state_file, Path("/videos/c.mp4"), {"caption": "c"})
        self.assertIn("posts.json.bak", str(ctx.exception))
        # History not replaced by a one-entry state.
        self.assertEqual(self.state_file.read_bytes(), broken)
        copies = list(self.dir.glob("posts.json.corrupt-*"))
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0].read_bytes(), broken)

        # Every writer refuses, and the same bad bytes aren't copied again.
        with self.assertLogs("core.state", "ERROR"):
            with self.assertRaises(state.StateCorruptError):
                state.mark_platform(self.state_file, A, "tiktok", status="ok")
            with self.assertRaises(state.StateCorruptError):
                state.record_insight(
                    self.state_file, state.video_key(A), "youtube", "24h", {}
                )
        self.assertEqual(len(list(self.dir.glob("posts.json.corrupt-*"))), 1)
        self.assertEqual(self.state_file.read_bytes(), broken)

        # The rolling backup still holds the "already posted" marker.
        restored = json.loads(self.bak.read_text(encoding="utf-8"))
        self.assertEqual(
            restored[state.video_key(A)]["platforms"]["youtube"]["status"], "ok"
        )

    def test_reads_of_corrupt_file_return_empty_and_log_once(self) -> None:
        self.state_file.write_text("{not json", encoding="utf-8")
        with self.assertLogs("core.state", "ERROR"):
            self.assertEqual(state.load_all(self.state_file), {})
        with self.assertNoLogs("core.state", "ERROR"):
            self.assertEqual(state.get(self.state_file, A), {})
            self.assertEqual(state.scheduled_entries(self.state_file), [])
            self.assertFalse(state.already_succeeded(self.state_file, A, "youtube"))

    def test_non_object_json_counts_as_corrupt(self) -> None:
        self.state_file.write_text("[]", encoding="utf-8")
        with self.assertLogs("core.state", "ERROR"):
            with self.assertRaises(state.StateCorruptError):
                state.update(self.state_file, A, {"caption": "a"})
        self.assertEqual(self.state_file.read_text(encoding="utf-8"), "[]")

    def test_missing_file_is_a_fresh_start(self) -> None:
        self.assertEqual(state.load_all(self.state_file), {})
        state.update(self.state_file, A, {"caption": "a"})
        self.assertEqual(state.get(self.state_file, A)["caption"], "a")
        self.assertFalse(self.bak.exists())


class WriteTests(_TmpStateTest):
    def test_each_write_keeps_previous_version_as_bak(self) -> None:
        state.update(self.state_file, A, {"caption": "a"})
        first = self.state_file.read_bytes()
        state.update(self.state_file, B, {"caption": "b"})
        self.assertEqual(self.bak.read_bytes(), first)
        self.assertEqual(self._temp_leftovers(), [])

    def test_failed_write_keeps_old_file_and_no_temp(self) -> None:
        state.update(self.state_file, A, {"caption": "a"})
        before = self.state_file.read_bytes()
        real_replace = os.replace

        def fail_on_state(src, dst):
            if Path(dst) == self.state_file:
                raise OSError(28, "No space left on device")
            return real_replace(src, dst)

        with mock.patch.object(state.os, "replace", side_effect=fail_on_state):
            with self.assertRaises(OSError):
                state.update(self.state_file, B, {"caption": "b"})
        self.assertEqual(self.state_file.read_bytes(), before)
        self.assertEqual(self._temp_leftovers(), [])

    def test_record_insight_keeps_other_snapshots(self) -> None:
        state.update(self.state_file, A, {"caption": "a"})
        before = state.get(self.state_file, A)["updated_at"]
        key = state.video_key(A)
        state.record_insight(self.state_file, key, "youtube", "24h", {"v": 1})
        state.record_insight(self.state_file, key, "youtube", "72h", {"v": 2})
        state.record_insight(self.state_file, "missing", "youtube", "24h", {"v": 3})
        entry = state.get(self.state_file, A)
        self.assertEqual(
            entry["insights"]["youtube"], {"24h": {"v": 1}, "72h": {"v": 2}}
        )
        self.assertEqual(entry["updated_at"], before)
        self.assertNotIn("missing", state.load_all(self.state_file))


class ReadOnlyMountTests(_TmpStateTest):
    """The dashboard mounts ./state read-only and must still be able to read."""

    def setUp(self) -> None:
        super().setUp()
        state.update(self.state_file, A, {"caption": "a"})
        self._real_open = os.open

    def _patched_open(self, *, allow_readonly: bool):
        def fake(path, flags, *args, **kwargs):
            if str(path).endswith(".lock"):
                wants_write = flags & (os.O_RDWR | os.O_WRONLY | os.O_CREAT)
                if wants_write or not allow_readonly:
                    raise OSError(30, "Read-only file system", str(path))
            return self._real_open(path, flags, *args, **kwargs)

        return mock.patch.object(state.os, "open", side_effect=fake)

    def test_reads_with_readonly_lock_file(self) -> None:
        with self._patched_open(allow_readonly=True):
            self.assertEqual(state.get(self.state_file, A)["caption"], "a")
            self.assertEqual(len(state.load_all(self.state_file)), 1)

    def test_reads_without_any_lock_file(self) -> None:
        with self._patched_open(allow_readonly=False):
            self.assertEqual(state.get(self.state_file, A)["caption"], "a")
            self.assertEqual(state.video_path_for_key(self.state_file, "nope"), None)

    def test_writer_never_writes_unlocked(self) -> None:
        with self._patched_open(allow_readonly=True):
            with self.assertRaises(OSError):
                state.update(self.state_file, B, {"caption": "b"})
        self.assertNotIn(state.video_key(B), state.load_all(self.state_file))


if __name__ == "__main__":
    unittest.main()
