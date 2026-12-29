"""`turn_started_at`: honest per-turn duration alongside total run span on `orch steer`."""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import sqlite3
import sys
import unittest
from unittest import mock

from _support import HermeticTestCase

from orch.cli import main as cli_main
from orch.cli import render_terminal_table
from orch.store import Store
from orch.supervisor import steer_run

OLD_SCHEMA_WITHOUT_TURN_STARTED = """
CREATE TABLE runs (
    run_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL UNIQUE,
    operator TEXT NOT NULL,
    host TEXT NOT NULL,
    repo TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    workspace_path TEXT NOT NULL,
    branch TEXT NOT NULL,
    title TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    effort TEXT NOT NULL,
    mode TEXT NOT NULL,
    isolation TEXT NOT NULL,
    dispatched_by TEXT NOT NULL DEFAULT '',
    prompt TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    current_step TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    scope_unit TEXT NOT NULL DEFAULT '',
    pid INTEGER,
    pgid INTEGER,
    error TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    subagents_json TEXT NOT NULL DEFAULT '[]',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    gate_json TEXT NOT NULL DEFAULT '{}',
    drill_in_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    ended_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL
);
"""

FAKE_CLI = """
import json, sys
for ev in json.loads(sys.argv[1]):
    print(json.dumps(ev), flush=True)
"""


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class TestTurnStartedAt(HermeticTestCase):
    def test_fresh_run_initializes_turn_started_at_and_serializes_fields(self) -> None:
        store = Store(self.orch_home)
        run = store.create_run(
            run_id="app-fresh-1",
            repo="app",
            repo_path="/workspace/acme/app",
            workspace_path=str(self.base / "ws-fresh"),
            branch="orch/app-fresh-1",
            title="Fresh task",
            provider="mock",
            model="mock",
            effort="",
            mode="solo",
            isolation="dev",
            operator="alice",
            host="dev-workstation",
        )
        self.assertEqual(run["turn_started_at"], run["started_at"])

        active_doc = store.to_dashboard_doc(run)
        self.assertEqual(active_doc["startedAt"], run["started_at"])
        self.assertEqual(active_doc["turnStartedAt"], run["started_at"])
        self.assertIn("turnElapsedSec", active_doc["metrics"])
        self.assertIn("elapsedSec", active_doc["metrics"])

        finished = store.update_run("app-fresh-1", status="done", ended_at=_iso(datetime.now(timezone.utc)))
        assert finished is not None
        done_doc = store.to_dashboard_doc(finished)
        self.assertEqual(done_doc["startedAt"], run["started_at"])
        self.assertEqual(done_doc["turnStartedAt"], run["started_at"])
        self.assertNotIn("turnElapsedSec", done_doc["metrics"])

    def test_migration_backfills_turn_started_at_from_older_schema(self) -> None:
        self.orch_home.mkdir(parents=True, exist_ok=True)
        db_path = self.orch_home / "state.db"
        conn = sqlite3.connect(db_path)
        try:
            with conn:
                conn.executescript(OLD_SCHEMA_WITHOUT_TURN_STARTED)
                conn.execute(
                    """
                    INSERT INTO runs (
                        run_id, doc_id, operator, host, repo, repo_path, workspace_path,
                        branch, title, provider, model, effort, mode, isolation,
                        status, started_at, heartbeat_at, ended_at, updated_at
                    ) VALUES (
                        'app-legacy-1', 'alice@dev-workstation:app-legacy-1', 'alice', 'dev-workstation',
                        'app', '/workspace/acme/app', '/workspace/acme/ws', 'orch/app-legacy-1',
                        'Legacy run', 'claude', 'test-model', 'high', 'solo', 'dev',
                        'done', '2026-12-20T10:00:00.000Z', '2026-12-20T10:05:00.000Z',
                        '2026-12-20T10:05:00.000Z', '2026-12-20T10:05:00.000Z'
                    )
                    """
                )
        finally:
            conn.close()

        store = Store(self.orch_home)
        migrated = store.get_run("app-legacy-1")
        assert migrated is not None
        self.assertEqual(migrated["turn_started_at"], "2026-12-20T10:00:00.000Z")
        doc = store.to_dashboard_doc(migrated)
        self.assertEqual(doc["startedAt"], "2026-12-20T10:00:00.000Z")
        self.assertEqual(doc["turnStartedAt"], "2026-12-20T10:00:00.000Z")
        self.assertNotIn("turnElapsedSec", doc["metrics"])

    def test_steer_updates_turn_started_at_and_exposes_active_turn_elapsed(self) -> None:
        store = Store(self.orch_home)
        workspace = self.base / "ws-steer"
        workspace.mkdir()
        run_id = "app-steer-1"
        old_start = _iso(datetime.now(timezone.utc) - timedelta(hours=3))
        old_end = _iso(datetime.now(timezone.utc) - timedelta(hours=2, minutes=50))
        store.create_run(
            run_id=run_id,
            repo="app",
            repo_path="/workspace/acme/app",
            workspace_path=str(workspace),
            branch=f"orch/{run_id}",
            title="Long span task",
            provider="claude",
            model="test-model",
            effort="high",
            mode="solo",
            isolation="dev",
            operator="alice",
            host="dev-workstation",
        )
        store.update_run(run_id, status="done", session_id="s-1", summary="initial", ended_at=old_end)
        with store._connect() as conn:
            conn.execute(
                "UPDATE runs SET started_at = ?, turn_started_at = ? WHERE run_id = ?",
                (old_start, old_start, run_id),
            )
        spec_path = self.orch_home / "runs" / run_id / "spec.json"
        spec_path.parent.mkdir(parents=True)
        spec_path.write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "provider": "claude",
                    "mode": "solo",
                    "prompt": "initial prompt",
                    "workspace_path": str(workspace),
                    "timeout_sec": 30,
                    "auto_push": True,
                    "auto_push_explicit": True,
                }
            ),
            encoding="utf-8",
        )

        events = [
            {"type": "system", "subtype": "init", "session_id": "s-1", "model": "claude-test"},
            {"type": "result", "subtype": "success", "is_error": False, "result": "Steered answer", "session_id": "s-1"},
        ]
        argv = [sys.executable, "-c", FAKE_CLI, json.dumps(events)]
        live_docs: list[dict] = []

        def capture_push(s: Store, rid: str, **_kwargs: object) -> bool:
            r = s.get_run(rid)
            if r is not None:
                live_docs.append(s.to_dashboard_doc(r))
            return True

        with mock.patch("orch.supervisor.shutil.which", return_value=None), mock.patch(
            "orch.supervisor.build_command", return_value=(argv, {})
        ), mock.patch("orch.supervisor.push_run_best_effort", side_effect=capture_push), mock.patch(
            "orch.supervisor.push_usage_best_effort"
        ):
            updated = steer_run(store, run_id, "Fix remaining edge case")

        self.assertEqual(updated["status"], "done-unverified")
        self.assertEqual(updated["started_at"], old_start)
        self.assertNotEqual(updated["turn_started_at"], old_start)
        self.assertGreater(updated["turn_started_at"], old_start)

        # While the steer turn was active, turnElapsedSec was small while elapsedSec showed the 3h span.
        active_snapshots = [doc for doc in live_docs if doc["status"] == "running"]
        self.assertTrue(active_snapshots)
        first_active = active_snapshots[0]
        self.assertEqual(first_active["startedAt"], old_start)
        self.assertEqual(first_active["turnStartedAt"], updated["turn_started_at"])
        self.assertIn("turnElapsedSec", first_active["metrics"])
        self.assertLess(first_active["metrics"]["turnElapsedSec"], 30.0)
        self.assertGreater(first_active["metrics"]["elapsedSec"], 10000.0)

        # Once finished, turnElapsedSec is omitted while turnStartedAt remains.
        final_doc = store.to_dashboard_doc(updated)
        self.assertEqual(final_doc["turnStartedAt"], updated["turn_started_at"])
        self.assertNotIn("turnElapsedSec", final_doc["metrics"])

    def test_status_displays_turn_elapsed_and_total_span(self) -> None:
        store = Store(self.orch_home)
        now = datetime.now(timezone.utc)
        start_21h = _iso(now - timedelta(hours=21, seconds=10))
        turn_6m = _iso(now - timedelta(minutes=6, seconds=5))
        start_45s = _iso(now - timedelta(seconds=45))

        store.create_run(
            run_id="app-steered-active",
            repo="app",
            repo_path="/workspace/acme/app",
            workspace_path=str(self.base / "ws-1"),
            branch="orch/app-steered-active",
            title="Steered active run",
            provider="claude",
            model="test-model",
            effort="high",
            mode="solo",
            isolation="dev",
            operator="alice",
            host="dev-workstation",
        )
        store.update_run(
            "app-steered-active",
            status="running",
            turn_started_at=turn_6m,
            heartbeat_at=_iso(now),
        )
        with store._connect() as conn:
            conn.execute("UPDATE runs SET started_at = ? WHERE run_id = ?", (start_21h, "app-steered-active"))

        store.create_run(
            run_id="app-steered-done",
            repo="app",
            repo_path="/workspace/acme/app",
            workspace_path=str(self.base / "ws-2"),
            branch="orch/app-steered-done",
            title="Steered done run",
            provider="codex",
            model="test-model",
            effort="high",
            mode="solo",
            isolation="dev",
            operator="alice",
            host="dev-workstation",
        )
        store.update_run(
            "app-steered-done",
            status="done",
            turn_started_at=turn_6m,
            heartbeat_at=_iso(now),
            ended_at=_iso(now),
        )
        with store._connect() as conn:
            conn.execute("UPDATE runs SET started_at = ? WHERE run_id = ?", (start_21h, "app-steered-done"))

        store.create_run(
            run_id="app-plain",
            repo="app",
            repo_path="/workspace/acme/app",
            workspace_path=str(self.base / "ws-3"),
            branch="orch/app-plain",
            title="Unsteered run",
            provider="agy",
            model="test-model",
            effort="high",
            mode="solo",
            isolation="dev",
            operator="alice",
            host="dev-workstation",
        )
        store.update_run("app-plain", status="running", turn_started_at=start_45s, heartbeat_at=_iso(now))
        with store._connect() as conn:
            conn.execute("UPDATE runs SET started_at = ? WHERE run_id = ?", (start_45s, "app-plain"))

        rendered = render_terminal_table(store.grouped_snapshot())
        self.assertIn("6m (span 21h)", rendered)
        plain_line = next(line for line in rendered.splitlines() if "Unsteered run" in line)
        self.assertNotIn("span", plain_line)

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_main(["status", "--json"])
        self.assertEqual(code, 0, err.getvalue())
        snap = json.loads(out.getvalue())
        by_id = {doc["runId"]: doc for doc in snap["docs"]}
        self.assertIn("turnElapsedSec", by_id["app-steered-active"]["metrics"])
        self.assertNotIn("turnElapsedSec", by_id["app-steered-done"]["metrics"])
        self.assertEqual(by_id["app-steered-active"]["turnStartedAt"], turn_6m)
        self.assertEqual(by_id["app-steered-active"]["startedAt"], start_21h)


if __name__ == "__main__":
    unittest.main()
