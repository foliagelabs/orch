"""`orch watch-events`: event-driven run completion and watch-dir file wakeup (zero tokens)."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from _support import HermeticTestCase

from orch.cli import main as cli_main
from orch.store import Store, utc_now
from orch.watch_events import read_runs_readonly, watch_events


class TestWatchEvents(HermeticTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.db_path = self.orch_home / "state.db"

    def make_run(self, store: Store, run_id: str, *, status: str = "running", ended_at: str = "") -> None:
        store.create_run(
            run_id=run_id,
            repo="app",
            repo_path="/workspace/acme/app",
            workspace_path=str(self.base / f"ws-{run_id}"),
            branch=f"orch/{run_id}",
            title=f"Title {run_id}",
            provider="mock",
            model="mock",
            effort="",
            mode="solo",
            isolation="dev",
            operator="alice",
            host="dev-workstation",
        )
        store.update_run(run_id, status=status, ended_at=ended_at, summary="ok" if status == "done" else "")

    def test_run_completion_wakes_watcher_by_run_id_and_all_runs(self) -> None:
        store = Store(self.orch_home)
        self.make_run(store, "app-old-done", status="done", ended_at="2026-12-20T10:00:00.000Z")
        self.make_run(store, "app-active-1", status="running")

        def finish_later() -> None:
            time.sleep(0.12)
            store.update_run("app-active-1", status="done-unverified", ended_at=utc_now(), summary="finished work")

        # --all-runs without --state-file ignores old finished runs and wakes on the new transition.
        t = threading.Thread(target=finish_later)
        t.start()
        events, interrupted = watch_events(
            db_path=self.db_path,
            all_runs=True,
            interval=0.04,
            timeout=5.0,
        )
        t.join(timeout=5.0)
        self.assertFalse(interrupted)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "run_ended")
        self.assertEqual(events[0]["runId"], "app-active-1")
        self.assertEqual(events[0]["status"], "done-unverified")
        self.assertEqual(events[0]["summary"], "finished work")

        # Explicitly naming an already-finished --run-id returns immediately (no race condition).
        immediate, _ = watch_events(db_path=self.db_path, run_ids=["app-active-1"], interval=5.0, timeout=1.0)
        self.assertEqual([e["runId"] for e in immediate], ["app-active-1"])

    def test_readonly_access_never_creates_or_writes_state_db(self) -> None:
        self.assertFalse(self.db_path.exists())
        events, interrupted = watch_events(db_path=self.db_path, all_runs=True, once=True)
        self.assertEqual((events, interrupted), ([], False))
        self.assertFalse(self.db_path.exists(), "watch-events must never create state.db")

        store = Store(self.orch_home)
        self.make_run(store, "app-ro", status="done", ended_at="2026-12-25T10:00:00.000Z")
        os.chmod(self.db_path, 0o444)
        self.addCleanup(lambda: os.chmod(self.db_path, 0o644) if self.db_path.exists() else None)
        rows = read_runs_readonly(self.db_path, run_ids=["app-ro"])
        self.assertEqual([r["run_id"] for r in rows], ["app-ro"])

    def test_watch_dir_file_arrival_skips_hidden_underscore_and_dirs(self) -> None:
        outbox = self.base / "outbox"
        outbox.mkdir()
        (outbox / "preexisting.json").write_text("old\n", encoding="utf-8")

        def drop_files() -> None:
            time.sleep(0.1)
            (outbox / ".hidden.json").write_text("ignore\n", encoding="utf-8")
            (outbox / "_draft.md").write_text("ignore\n", encoding="utf-8")
            (outbox / "nested").mkdir()
            time.sleep(0.05)
            (outbox / "alert-01.json").write_text('{"ok":true}\n', encoding="utf-8")

        t = threading.Thread(target=drop_files)
        t.start()
        events, interrupted = watch_events(
            db_path=self.db_path,
            watch_dirs=[outbox],
            interval=0.04,
            timeout=5.0,
        )
        t.join(timeout=5.0)
        self.assertFalse(interrupted)
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev["type"], "file_ready")
        self.assertEqual(ev["name"], "alert-01.json")
        self.assertEqual(Path(ev["path"]), (outbox / "alert-01.json").resolve())
        self.assertGreater(ev["sizeBytes"], 0)

    def test_once_mode_exit_codes_and_state_file_persistence(self) -> None:
        store = Store(self.orch_home)
        outbox = self.base / "alerts"
        outbox.mkdir()
        state_file = self.base / "state" / "watch.json"

        # Empty check with --once returns exit 1.
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_main(["watch-events", "--all-runs", "--watch-dir", str(outbox), "--state-file", str(state_file), "--once"])
        self.assertEqual(code, 1, err.getvalue())
        self.assertEqual(out.getvalue(), "")

        # With --json and no events, prints [] and returns exit 1.
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_main(
                ["watch-events", "--all-runs", "--watch-dir", str(outbox), "--state-file", str(state_file), "--once", "--json"]
            )
        self.assertEqual(code, 1, err.getvalue())
        self.assertEqual(json.loads(out.getvalue()), [])

        # Add a finished run and a file -> first --once emits both and saves state.
        self.make_run(store, "app-state-1", status="done", ended_at="2026-12-25T12:00:00.000Z")
        (outbox / "item-1.json").write_text("hello\n", encoding="utf-8")
        (outbox / "_ignored.json").write_text("skip\n", encoding="utf-8")

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_main(
                ["watch-events", "--all-runs", "--watch-dir", str(outbox), "--state-file", str(state_file), "--once", "--json"]
            )
        self.assertEqual(code, 0, err.getvalue())
        batch1 = json.loads(out.getvalue())
        self.assertEqual(sorted(e["type"] for e in batch1), ["file_ready", "run_ended"])
        self.assertTrue(state_file.is_file())

        # Second --once sees nothing new -> exit 1.
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_main(
                ["watch-events", "--all-runs", "--watch-dir", str(outbox), "--state-file", str(state_file), "--once", "--json"]
            )
        self.assertEqual(code, 1, err.getvalue())
        self.assertEqual(json.loads(out.getvalue()), [])

        # After steering produces a new ended_at on the same run_id (and a second file arrives), both emit again.
        store.update_run("app-state-1", status="done", ended_at="2026-12-25T13:30:00.000Z")
        (outbox / "item-2.json").write_text("second\n", encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_main(
                ["watch-events", "--all-runs", "--watch-dir", str(outbox), "--state-file", str(state_file), "--once"]
            )
        self.assertEqual(code, 0, err.getvalue())
        lines = [json.loads(line) for line in out.getvalue().strip().splitlines()]
        self.assertEqual(len(lines), 2)
        run_ev = next(e for e in lines if e["type"] == "run_ended")
        file_ev = next(e for e in lines if e["type"] == "file_ready")
        self.assertEqual(run_ev["runId"], "app-state-1")
        self.assertEqual(run_ev["endedAt"], "2026-12-25T13:30:00.000Z")
        self.assertEqual(file_ev["name"], "item-2.json")

    def test_stream_mode_emits_continuously_until_stopped(self) -> None:
        outbox = self.base / "stream-box"
        outbox.mkdir()
        seen: list[dict] = []
        stop = threading.Event()

        def producer() -> None:
            time.sleep(0.08)
            (outbox / "first.json").write_text("1\n", encoding="utf-8")
            time.sleep(0.12)
            (outbox / "second.json").write_text("2\n", encoding="utf-8")
            until = time.monotonic() + 5.0
            while len(seen) < 2 and time.monotonic() < until:
                time.sleep(0.02)
            stop.set()

        t = threading.Thread(target=producer)
        t.start()
        events, _ = watch_events(
            db_path=self.db_path,
            watch_dirs=[outbox],
            interval=0.04,
            stream=True,
            on_event=seen.append,
            stop_event=stop,
        )
        t.join(timeout=5.0)
        self.assertEqual([e["name"] for e in seen], ["first.json", "second.json"])
        self.assertEqual(len(events), 2)

    def test_sigterm_exits_cleanly_without_resource_warnings(self) -> None:
        outbox = self.base / "sig-box"
        outbox.mkdir()
        pkg_root = str(Path(__file__).resolve().parent.parent)
        env = os.environ.copy()
        env["PYTHONPATH"] = f"{pkg_root}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else pkg_root

        proc = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-W",
                "error::ResourceWarning",
                "-m",
                "orch",
                "watch-events",
                "--watch-dir",
                str(outbox),
                "--interval",
                "5.0",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            time.sleep(0.3)
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=5.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
        self.assertEqual(proc.returncode, 0, stderr)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")

    def test_timeout_exits_with_no_events(self) -> None:
        outbox = self.base / "quiet-box"
        outbox.mkdir()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_main(["watch-events", "--watch-dir", str(outbox), "--interval", "0.02", "--timeout", "0.08", "--json"])
        self.assertEqual(code, 1, err.getvalue())
        self.assertEqual(json.loads(out.getvalue()), [])

    def test_baseline_sqlite_error_is_not_swallowed_and_never_replays_history(self) -> None:
        # Should-fix 5: a failed baseline DB read must retry or propagate, never leave baseline empty.
        store = Store(self.orch_home)
        self.make_run(store, "app-old-1", status="done", ended_at="2026-12-20T10:00:00.000Z")

        # Persistent DB error propagates rather than silently replaying historical runs.
        with mock.patch("orch.watch_events.sqlite3.connect", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(RuntimeError):
                watch_events(db_path=self.db_path, all_runs=True, interval=0.02, timeout=0.06)

        # Transient DB error on first read retries cleanly and builds the baseline without replaying old runs.
        real_connect = sqlite3.connect
        calls = {"n": 0}

        def flaky_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return real_connect(*args, **kwargs)  # type: ignore[arg-type]

        with mock.patch("orch.watch_events.sqlite3.connect", side_effect=flaky_connect):
            events, _ = watch_events(db_path=self.db_path, all_runs=True, interval=0.02, timeout=0.08)
        self.assertEqual(events, [], "retried baseline must not replay historical finished runs")
        self.assertGreaterEqual(calls["n"], 2)

    def test_state_file_is_not_saved_when_output_delivery_fails(self) -> None:
        # Should-fix 6: flush/deliver output BEFORE persisting --state-file so failed writes do not lose events.
        outbox = self.base / "pipe-box"
        outbox.mkdir()
        (outbox / "msg.json").write_text("payload\n", encoding="utf-8")
        state_file = self.base / "state" / "pipe.json"

        def fail_emit(_ev: dict) -> None:
            raise BrokenPipeError("broken pipe")

        with self.assertRaises(BrokenPipeError):
            watch_events(
                db_path=self.db_path,
                watch_dirs=[outbox],
                state_file=state_file,
                once=True,
                stream=True,
                on_event=fail_emit,
            )
        self.assertFalse(state_file.exists(), "state file must not be written when event delivery fails")

        # Non-stream CLI batch delivery also avoids persisting state when stdout fails.
        outbox2 = self.base / "pipe-batch-box"
        outbox2.mkdir()
        (outbox2 / "batch.json").write_text("batch\n", encoding="utf-8")
        state_file2 = self.base / "state" / "pipe-batch.json"

        class _BrokenStdout:
            def write(self, _text: str) -> int:
                raise BrokenPipeError("broken batch pipe")

            def flush(self) -> None:
                return None

        with contextlib.redirect_stdout(_BrokenStdout()), self.assertRaises(BrokenPipeError):  # type: ignore[arg-type]
            cli_main(["watch-events", "--watch-dir", str(outbox2), "--state-file", str(state_file2), "--once", "--json"])
        self.assertFalse(state_file2.exists(), "CLI batch mode must not write state when stdout write fails")

        # Subsequent run still delivers the event cleanly and then persists state.
        delivered: list[dict] = []
        events, _ = watch_events(
            db_path=self.db_path,
            watch_dirs=[outbox],
            state_file=state_file,
            once=True,
            on_event=delivered.append,
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(len(delivered), 1)
        self.assertTrue(state_file.is_file())

    def test_multichunk_writes_fire_once_and_delete_poll_recreate_fires_again(self) -> None:
        # Multi-chunk writes and in-place edits must fire ONCE; delete -> poll -> recreate fires again.
        outbox = self.base / "reuse-box"
        outbox.mkdir()
        state_file = self.base / "state" / "reuse.json"
        target = outbox / "alert.json"

        # Write in 5 chunks with a poll after each chunk: only the initial creation fires.
        emitted_total: list[dict] = []
        for idx in range(5):
            with target.open("a", encoding="utf-8") as fh:
                fh.write(f"chunk-{idx}\n")
            st = target.stat()
            os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + (idx + 1) * 1_000_000))
            batch, _ = watch_events(db_path=self.db_path, watch_dirs=[outbox], state_file=state_file, once=True)
            emitted_total.extend(batch)
        self.assertEqual([e["name"] for e in emitted_total], ["alert.json"])

        # Delete -> poll (prunes absent entry) -> recreate with the exact same filename fires again.
        target.unlink()
        empty_batch, _ = watch_events(db_path=self.db_path, watch_dirs=[outbox], state_file=state_file, once=True)
        self.assertEqual(empty_batch, [])

        target.write_text('{"seq": 2}\n', encoding="utf-8")
        recreated, _ = watch_events(db_path=self.db_path, watch_dirs=[outbox], state_file=state_file, once=True)
        self.assertEqual([e["name"] for e in recreated], ["alert.json"])

        # Appending again to the recreated file does not refire.
        with target.open("a", encoding="utf-8") as fh:
            fh.write("more\n")
        after_append, _ = watch_events(db_path=self.db_path, watch_dirs=[outbox], state_file=state_file, once=True)
        self.assertEqual(after_append, [])

    def test_state_file_inside_watch_dir_never_self_triggers(self) -> None:
        # Placing --state-file inside --watch-dir (or via a symlinked path) must never emit self-events.
        outbox = self.base / "self-watch-box"
        outbox.mkdir()
        link_box = self.base / "self-watch-link"
        link_box.symlink_to(outbox, target_is_directory=True)
        state_file = outbox / "watch-state.json"
        stray_tmp = outbox / "watch-state.json.99999.tmp"
        stray_tmp.write_text("temp\n", encoding="utf-8")
        (outbox / "real-msg.json").write_text('{"ok": true}\n', encoding="utf-8")

        events1, _ = watch_events(
            db_path=self.db_path,
            watch_dirs=[link_box],
            state_file=state_file,
            once=True,
        )
        self.assertEqual([e["name"] for e in events1], ["real-msg.json"])
        self.assertTrue(state_file.is_file())

        # Subsequent polls see watch-state.json and its temp sibling on disk and emit ZERO events.
        events2, _ = watch_events(
            db_path=self.db_path,
            watch_dirs=[outbox],
            state_file=link_box / "watch-state.json",
            once=True,
        )
        self.assertEqual(events2, [])

        # Stream mode with --state-file inside --watch-dir also never self-triggers after saving state.
        seen: list[dict] = []
        stop = threading.Event()

        def drop_and_stop() -> None:
            time.sleep(0.06)
            (outbox / "second-msg.json").write_text("2\n", encoding="utf-8")
            time.sleep(0.15)
            stop.set()

        t = threading.Thread(target=drop_and_stop)
        t.start()
        events3, _ = watch_events(
            db_path=self.db_path,
            watch_dirs=[outbox],
            state_file=state_file,
            interval=0.03,
            stream=True,
            on_event=seen.append,
            stop_event=stop,
        )
        t.join(timeout=5.0)
        self.assertEqual([e["name"] for e in seen], ["second-msg.json"])
        self.assertEqual([e["name"] for e in events3], ["second-msg.json"])

    def test_requires_at_least_one_source(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = cli_main(["watch-events", "--once"])
        self.assertEqual(code, 1)
        self.assertIn("--run-id", err.getvalue())


if __name__ == "__main__":
    unittest.main()
