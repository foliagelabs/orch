"""`orch reap`: dead local-host runs are marked failed; remote-host runs stay untouched by default."""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest import mock

from _support import HermeticTestCase

from orch.cli import main as cli_main
from orch.reap import REAPED_ERROR, format_reap_report, pid_is_alive, reap_runs, scope_is_active
from orch.store import Store


class _HookReceiver(BaseHTTPRequestHandler):
    received: list[tuple[str, dict[str, str], list[dict]]] = []

    def log_message(self, fmt, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        type(self).received.append((self.path, dict(self.headers.items()), body))
        resp = json.dumps({"written": len(body)}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=10)
    return proc.pid


class TestReap(HermeticTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store = Store(self.orch_home)
        self.now = datetime.now(timezone.utc)

    def add_run(
        self,
        run_id: str,
        *,
        status: str = "running",
        host: str = "dev-workstation",
        pid: int | None = None,
        scope_unit: str = "",
        age_sec: float = 120.0,
        turn_age_sec: float | None = None,
        heartbeat_age_sec: float | None = None,
        subagents: list[dict] | None = None,
    ) -> None:
        self.store.create_run(
            run_id=run_id,
            repo="app",
            repo_path="/workspace/acme/app",
            workspace_path=str(self.base / f"ws-{run_id}"),
            branch=f"orch/{run_id}",
            title=run_id,
            provider="mock",
            model="mock",
            effort="",
            mode="swarm" if subagents else "solo",
            isolation="dev",
            operator="alice",
            host=host,
        )
        started_iso = _iso(self.now - timedelta(seconds=age_sec))
        turn_iso = _iso(self.now - timedelta(seconds=age_sec if turn_age_sec is None else turn_age_sec))
        hb_iso = _iso(self.now - timedelta(seconds=age_sec if heartbeat_age_sec is None else heartbeat_age_sec))
        self.store.update_run(
            run_id,
            status=status,
            pid=pid,
            pgid=pid,
            scope_unit=scope_unit,
            turn_started_at=turn_iso,
            heartbeat_at=hb_iso,
            subagents=subagents or [],
        )
        with self.store._connect() as conn:
            conn.execute("UPDATE runs SET started_at = ? WHERE run_id = ?", (started_iso, run_id))

    def test_reaps_dead_local_pids_and_all_active_statuses(self) -> None:
        dead = _dead_pid()
        self.add_run(
            "app-dead-running",
            status="running",
            pid=dead,
            subagents=[{"id": "w-1", "name": "worker", "state": "running", "step": "testing"}],
        )
        self.add_run("app-dead-queued", status="queued", pid=None)
        self.add_run("app-dead-pending", status="pending", pid=None)
        self.add_run("app-dead-starting", status="starting", pid=None)
        self.add_run("app-already-done", status="done", pid=dead)

        report = reap_runs(self.store, local_host="dev-workstation", now=self.now)
        self.assertEqual(
            sorted(item["runId"] for item in report["reaped"]),
            ["app-dead-pending", "app-dead-queued", "app-dead-running", "app-dead-starting"],
        )
        for rid in ("app-dead-running", "app-dead-queued", "app-dead-pending", "app-dead-starting"):
            run = self.store.get_run(rid)
            assert run is not None
            self.assertEqual(run["status"], "failed")
            self.assertEqual(run["error"], REAPED_ERROR)
            self.assertTrue(run["ended_at"])
            self.assertTrue(run["updated_at"])
            events = self.store.list_events(rid)
            self.assertEqual(events[-1]["kind"], "reaped")
            self.assertEqual(events[-1]["message"], REAPED_ERROR)

        # Running subagent was also marked failed.
        running_run = self.store.get_run("app-dead-running")
        assert running_run is not None
        self.assertEqual(running_run["subagents"][0]["state"], "failed")

        # Already-done run was untouched.
        done_run = self.store.get_run("app-already-done")
        assert done_run is not None
        self.assertEqual(done_run["status"], "done")

    def test_pid_is_alive_treats_zombie_stat_as_dead(self) -> None:
        with mock.patch("orch.reap.os.kill", return_value=None), mock.patch.object(
            Path, "read_text", return_value="12345 (worker (sub)) Z 1 1 1 0\n"
        ):
            self.assertFalse(pid_is_alive(12345))
        with mock.patch("orch.reap.os.kill", return_value=None), mock.patch.object(
            Path, "read_text", return_value="12345 (worker) S 1 1 1 0\n"
        ):
            self.assertTrue(pid_is_alive(12345))
        with mock.patch("orch.reap.os.kill", side_effect=PermissionError):
            self.assertTrue(pid_is_alive(12345))
        with mock.patch("orch.reap.os.kill", side_effect=ProcessLookupError):
            self.assertFalse(pid_is_alive(12345))
        self.assertFalse(pid_is_alive(None))
        self.assertFalse(pid_is_alive(0))

    def test_live_pid_and_active_scope_unit_are_not_reaped(self) -> None:
        dead = _dead_pid()
        self.add_run("app-live-pid", status="running", pid=os.getpid())
        self.add_run("app-live-scope", status="running", pid=dead, scope_unit="orch-live-scope")
        self.add_run("app-dead-scope", status="running", pid=dead, scope_unit="orch-dead-scope")

        def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            unit = argv[-1]
            state = "active\n" if unit == "orch-live-scope.scope" else "inactive\n"
            return subprocess.CompletedProcess(argv, 0, stdout=state, stderr="")

        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.base)}), mock.patch(
            "orch.reap.shutil.which", return_value="/usr/bin/systemctl"
        ), mock.patch("orch.reap.subprocess.run", side_effect=fake_run):
            self.assertTrue(scope_is_active("orch-live-scope"))
            self.assertFalse(scope_is_active("orch-dead-scope"))
            report = reap_runs(self.store, local_host="dev-workstation", now=self.now)

        self.assertEqual(sorted(item["runId"] for item in report["alive"]), ["app-live-pid", "app-live-scope"])
        self.assertEqual([item["runId"] for item in report["reaped"]], ["app-dead-scope"])
        self.assertEqual(self.store.get_run("app-live-pid")["status"], "running")  # type: ignore[index]
        self.assertEqual(self.store.get_run("app-live-scope")["status"], "running")  # type: ignore[index]
        self.assertEqual(self.store.get_run("app-dead-scope")["status"], "failed")  # type: ignore[index]

    def test_grace_window_protects_fresh_dispatch_and_fresh_steer(self) -> None:
        dead = _dead_pid()
        self.add_run("app-fresh-dispatch", status="starting", pid=None, age_sec=5.0)
        self.add_run("app-fresh-steer", status="running", pid=dead, age_sec=3600.0, turn_age_sec=8.0)
        self.add_run("app-old-dead", status="running", pid=dead, age_sec=120.0)

        report = reap_runs(self.store, grace_sec=30.0, local_host="dev-workstation", now=self.now)
        self.assertEqual(sorted(item["runId"] for item in report["grace"]), ["app-fresh-dispatch", "app-fresh-steer"])
        self.assertEqual([item["runId"] for item in report["reaped"]], ["app-old-dead"])
        self.assertEqual(self.store.get_run("app-fresh-dispatch")["status"], "starting")  # type: ignore[index]
        self.assertEqual(self.store.get_run("app-fresh-steer")["status"], "running")  # type: ignore[index]

        # Disabling --grace-sec alone reaps the stale-heartbeat steer, while fresh-heartbeat dispatch stays protected.
        report_zero_grace = reap_runs(self.store, grace_sec=0.0, local_host="dev-workstation", now=self.now)
        self.assertEqual([item["runId"] for item in report_zero_grace["reaped"]], ["app-fresh-steer"])
        self.assertEqual([item["runId"] for item in report_zero_grace["alive"]], ["app-fresh-dispatch"])

        # Disabling both --grace-sec and --heartbeat-grace-sec reaps the fresh-heartbeat dispatch too.
        report_zero_both = reap_runs(
            self.store, grace_sec=0.0, heartbeat_grace_sec=0.0, local_host="dev-workstation", now=self.now
        )
        self.assertEqual([item["runId"] for item in report_zero_both["reaped"]], ["app-fresh-dispatch"])

    def test_heartbeat_grace_window_is_independent_of_grace_sec(self) -> None:
        # --grace-sec 0 and --grace-sec 5 must still protect live runs whose heartbeat is fresh.
        os.environ["ORCH_HOST"] = "dev-workstation"
        dead = _dead_pid()
        self.add_run("app-hb-8s", status="running", pid=dead, age_sec=600.0, heartbeat_age_sec=8.0)
        self.add_run("app-hb-60s", status="running", pid=dead, age_sec=600.0, heartbeat_age_sec=60.0)
        self.add_run("app-hb-180s", status="running", pid=dead, age_sec=600.0, heartbeat_age_sec=180.0)

        for grace_val in (0.0, 5.0):
            with self.subTest(grace_sec=grace_val):
                report = reap_runs(self.store, grace_sec=grace_val, dry_run=True, local_host="dev-workstation", now=self.now)
                self.assertEqual(sorted(item["runId"] for item in report["alive"]), ["app-hb-60s", "app-hb-8s"])
                self.assertEqual([item["runId"] for item in report["reaped"]], ["app-hb-180s"])

        # Verify via CLI with --grace-sec 0 and --grace-sec 5.
        for cli_grace in ("0", "5"):
            with self.subTest(cli_grace=cli_grace):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = cli_main(["reap", "--dry-run", "--json", "--grace-sec", cli_grace, "--no-push"])
                self.assertEqual(code, 0, err.getvalue())
                payload = json.loads(out.getvalue())
                self.assertEqual(payload["heartbeatGraceSec"], 120.0)
                self.assertEqual(sorted(item["runId"] for item in payload["alive"]), ["app-hb-60s", "app-hb-8s"])
                self.assertEqual([item["runId"] for item in payload["reaped"]], ["app-hb-180s"])

        # Explicit --heartbeat-grace-sec 0 overrides heartbeat protection when desired.
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_main(
                ["reap", "--dry-run", "--json", "--grace-sec", "0", "--heartbeat-grace-sec", "0", "--no-push"]
            )
        self.assertEqual(code, 0, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(sorted(item["runId"] for item in payload["reaped"]), ["app-hb-180s", "app-hb-60s", "app-hb-8s"])

    def test_remote_host_runs_are_never_reaped(self) -> None:
        dead = _dead_pid()
        self.add_run("app-remote-stale", status="running", host="mac-studio", pid=dead, age_sec=7200.0, heartbeat_age_sec=7200.0)
        self.add_run("app-remote-fresh", status="running", host="mac-studio", pid=dead, age_sec=120.0, heartbeat_age_sec=60.0)

        report = reap_runs(self.store, stale_sec=3600.0, local_host="dev-workstation", now=self.now)
        self.assertEqual(report["reaped"], [])
        self.assertEqual([item["runId"] for item in report["remoteStale"]], ["app-remote-stale"])
        self.assertEqual(report["remoteStale"][0]["classification"], "remote-stale")
        self.assertEqual([item["runId"] for item in report["remoteActive"]], ["app-remote-fresh"])
        self.assertIn("remote-stale", format_reap_report(report))

        # Neither remote run was mutated, and --reap-remote is not accepted by CLI.
        self.assertEqual(self.store.get_run("app-remote-stale")["status"], "running")  # type: ignore[index]
        self.assertEqual(self.store.get_run("app-remote-fresh")["status"], "running")  # type: ignore[index]
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            cli_main(["reap", "--reap-remote"])
        self.assertEqual(ctx.exception.code, 2)

    def test_race_finishing_run_mid_scan_is_never_overwritten(self) -> None:
        # Blocker 1: a run that transitions to done between scan and update must never be overwritten as failed.
        _HookReceiver.received = []
        srv = HTTPServer(("127.0.0.1", 0), _HookReceiver)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.write_config({"auto_push": True})
        os.environ["ORCH_STATUS_URL"] = f"http://127.0.0.1:{port}"
        os.environ["ORCH_STATUS_TOKEN"] = "test-token"

        dead = _dead_pid()
        self.add_run("app-race-done", status="running", pid=dead, age_sec=180.0, heartbeat_age_sec=180.0)

        def finish_during_liveness(_pid: int | None) -> bool:
            self.store.update_run(
                "app-race-done",
                status="done",
                summary="completed cleanly",
                ended_at=_iso(self.now),
            )
            return False

        with mock.patch("orch.reap.pid_is_alive", side_effect=finish_during_liveness):
            report = reap_runs(self.store, local_host="dev-workstation", now=self.now)

        self.assertEqual(report["reaped"], [])
        self.assertEqual(report["pushed"], 0)
        self.assertEqual(_HookReceiver.received, [])
        run = self.store.get_run("app-race-done")
        assert run is not None
        self.assertEqual(run["status"], "done")
        self.assertEqual(run["summary"], "completed cleanly")
        self.assertEqual(run["error"], "")
        self.assertFalse(any(ev["kind"] == "reaped" for ev in self.store.list_events("app-race-done")))

    def test_fresh_local_heartbeat_prevents_reaping_live_process_group_run(self) -> None:
        # Blocker 2: never reap a local run whose heartbeat is still fresh.
        dead = _dead_pid()
        self.add_run("app-fresh-hb-pg", status="running", pid=dead, age_sec=600.0, heartbeat_age_sec=8.0)
        self.add_run("app-fresh-hb-nopid", status="running", pid=None, age_sec=600.0, heartbeat_age_sec=60.0)
        self.add_run("app-stale-hb-dead", status="running", pid=dead, age_sec=600.0, heartbeat_age_sec=180.0)

        report = reap_runs(self.store, grace_sec=30.0, local_host="dev-workstation", now=self.now)
        self.assertEqual(sorted(item["runId"] for item in report["alive"]), ["app-fresh-hb-nopid", "app-fresh-hb-pg"])
        self.assertEqual([item["runId"] for item in report["reaped"]], ["app-stale-hb-dead"])
        self.assertEqual(self.store.get_run("app-fresh-hb-pg")["status"], "running")  # type: ignore[index]
        self.assertEqual(self.store.get_run("app-fresh-hb-nopid")["status"], "running")  # type: ignore[index]
        self.assertEqual(self.store.get_run("app-stale-hb-dead")["status"], "failed")  # type: ignore[index]

    def test_inactive_scope_overrides_recycled_pid_and_unknown_scope_falls_back_safely(self) -> None:
        # Should-fix 2: explicit inactive/failed scope reaps even if PID was recycled; unknown scope falls back.
        dead = _dead_pid()
        self.add_run(
            "app-recycled-pid",
            status="running",
            pid=os.getpid(),
            scope_unit="orch-inactive-scope",
            age_sec=300.0,
            heartbeat_age_sec=300.0,
        )
        self.add_run(
            "app-unknown-scope-fresh",
            status="running",
            pid=dead,
            scope_unit="orch-unknown-scope",
            age_sec=300.0,
            heartbeat_age_sec=60.0,
        )

        def fake_inactive(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            unit = argv[-1]
            if unit == "orch-inactive-scope.scope":
                return subprocess.CompletedProcess(argv, 0, stdout="inactive\n", stderr="")
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="not connected")

        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.base)}), mock.patch(
            "orch.reap.shutil.which", return_value="/usr/bin/systemctl"
        ), mock.patch("orch.reap.subprocess.run", side_effect=fake_inactive):
            report = reap_runs(self.store, local_host="dev-workstation", now=self.now)
        self.assertEqual([item["runId"] for item in report["reaped"]], ["app-recycled-pid"])
        self.assertEqual([item["runId"] for item in report["alive"]], ["app-unknown-scope-fresh"])
        self.assertEqual(self.store.get_run("app-recycled-pid")["status"], "failed")  # type: ignore[index]
        self.assertEqual(self.store.get_run("app-unknown-scope-fresh")["status"], "running")  # type: ignore[index]

        # When systemctl is unavailable (scope_state is None), recent heartbeat within 120s is not treated as dead.
        with mock.patch("orch.reap.shutil.which", return_value=None):
            report2 = reap_runs(self.store, local_host="dev-workstation", now=self.now)
        self.assertEqual(report2["reaped"], [])
        self.assertEqual([item["runId"] for item in report2["alive"]], ["app-unknown-scope-fresh"])
        self.assertEqual(self.store.get_run("app-unknown-scope-fresh")["status"], "running")  # type: ignore[index]

    def test_oversized_or_corrupt_pid_does_not_abort_reap(self) -> None:
        # Should-fix 1: OverflowError / ValueError / bool / negative PID must never abort reaping.
        self.assertFalse(pid_is_alive(10**30))
        self.assertFalse(pid_is_alive(-5))
        self.assertFalse(pid_is_alive(True))  # type: ignore[arg-type]
        self.add_run("app-huge-pid", status="running", pid=None, age_sec=300.0, heartbeat_age_sec=300.0)
        with self.store._connect() as conn:
            conn.execute("UPDATE runs SET pid = ? WHERE run_id = ?", (2**62, "app-huge-pid"))
        report = reap_runs(self.store, local_host="dev-workstation", now=self.now)
        self.assertEqual([item["runId"] for item in report["reaped"]], ["app-huge-pid"])
        self.assertEqual(self.store.get_run("app-huge-pid")["status"], "failed")  # type: ignore[index]

    def test_auto_push_false_and_explicit_silent_run_never_leak_to_webhook(self) -> None:
        # Blocker 3: fail closed on auto_push; never push prompts when auto_push is false or disabled per run.
        _HookReceiver.received = []
        srv = HTTPServer(("127.0.0.1", 0), _HookReceiver)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        os.environ["ORCH_STATUS_URL"] = f"http://127.0.0.1:{port}"
        os.environ["ORCH_STATUS_TOKEN"] = "test-token"
        self.write_config({"auto_push": False})
        dead = _dead_pid()
        self.add_run("app-private-1", status="running", pid=dead, age_sec=300.0, heartbeat_age_sec=300.0)

        report = reap_runs(self.store, local_host="dev-workstation", now=self.now)
        self.assertEqual([item["runId"] for item in report["reaped"]], ["app-private-1"])
        self.assertEqual(report["pushed"], 0)
        self.assertEqual(_HookReceiver.received, [], "auto_push=false must make zero HTTP requests")

        # Even with global auto_push=true, a run dispatched explicitly with push=false stays silent.
        self.write_config({"auto_push": True})
        self.add_run("app-silent-mcp", status="running", pid=dead, age_sec=300.0, heartbeat_age_sec=300.0)
        spec_path = self.orch_home / "runs" / "app-silent-mcp" / "spec.json"
        spec_path.parent.mkdir(parents=True, exist_ok=True)
        spec_path.write_text(json.dumps({"run_id": "app-silent-mcp", "auto_push": False, "auto_push_explicit": True}))

        report2 = reap_runs(self.store, local_host="dev-workstation", now=self.now)
        self.assertEqual([item["runId"] for item in report2["reaped"]], ["app-silent-mcp"])
        self.assertEqual(report2["pushed"], 0)
        self.assertEqual(_HookReceiver.received, [], "explicit push=false run must stay silent")

    def test_webhook_push_failure_is_surfaced_in_report_and_stderr(self) -> None:
        # Should-fix 4: push failures must be visible in report JSON/output and CLI stderr.
        self.write_config({"auto_push": True})
        os.environ["ORCH_HOST"] = "dev-workstation"
        os.environ["ORCH_STATUS_URL"] = "http://127.0.0.1:1"
        os.environ["ORCH_STATUS_TOKEN"] = "test-token"
        dead = _dead_pid()
        self.add_run("app-push-fail", status="running", pid=dead, age_sec=300.0, heartbeat_age_sec=300.0)

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch(
            "orch.reap.post_batch", side_effect=OSError("connection refused")
        ):
            code = cli_main(["reap", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual([item["runId"] for item in payload["reaped"]], ["app-push-fail"])
        self.assertEqual(payload["pushed"], 0)
        self.assertIn("connection refused", payload.get("pushError", ""))
        self.assertIn("connection refused", err.getvalue())

    def test_dry_run_webhook_push_and_no_push(self) -> None:
        _HookReceiver.received = []
        srv = HTTPServer(("127.0.0.1", 0), _HookReceiver)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        self.write_config({"auto_push": True})
        os.environ["ORCH_STATUS_URL"] = f"http://127.0.0.1:{port}"
        os.environ["ORCH_STATUS_TOKEN"] = "test-token"
        dead = _dead_pid()
        self.add_run("app-push-1", status="running", pid=dead)

        # Dry run mutates nothing and sends nothing.
        dry = reap_runs(self.store, dry_run=True, local_host="dev-workstation", now=self.now)
        self.assertTrue(dry["dryRun"])
        self.assertEqual([item["runId"] for item in dry["reaped"]], ["app-push-1"])
        self.assertEqual(dry["pushed"], 0)
        self.assertEqual(_HookReceiver.received, [])
        self.assertEqual(self.store.get_run("app-push-1")["status"], "running")  # type: ignore[index]
        self.assertIn("Dry run: no runs were modified", format_reap_report(dry))

        # Live run pushes updated doc to webhook when auto_push is enabled.
        live = reap_runs(self.store, local_host="dev-workstation", now=self.now)
        self.assertEqual(live["pushed"], 1)
        self.assertEqual(len(_HookReceiver.received), 1)
        path, headers, body = _HookReceiver.received[0]
        self.assertEqual(path, "/api/status/agents/_batch")
        self.assertEqual(headers.get("Authorization"), "Bearer test-token")
        self.assertEqual(body[0]["runId"], "app-push-1")
        self.assertEqual(body[0]["status"], "failed")
        self.assertEqual(body[0]["error"], REAPED_ERROR)
        self.assertTrue(body[0]["endedAt"])

        # --no-push skips webhook even when auto_push is enabled.
        self.add_run("app-push-2", status="running", pid=dead)
        skipped_push = reap_runs(self.store, no_push=True, local_host="dev-workstation", now=self.now)
        self.assertEqual([item["runId"] for item in skipped_push["reaped"]], ["app-push-2"])
        self.assertEqual(skipped_push["pushed"], 0)
        self.assertEqual(len(_HookReceiver.received), 1)

    def test_cli_flags_and_systemd_units(self) -> None:
        os.environ["ORCH_HOST"] = "dev-workstation"
        dead = _dead_pid()
        self.add_run("app-cli-dead", status="running", pid=dead, age_sec=120.0)
        self.add_run("app-cli-remote", status="running", host="remote-box", pid=dead, age_sec=5000.0, heartbeat_age_sec=5000.0)

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_main(["reap", "--dry-run", "--json", "--grace-sec", "10", "--stale-sec", "60", "--no-push"])
        self.assertEqual(code, 0, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["dryRun"])
        self.assertEqual([item["runId"] for item in payload["reaped"]], ["app-cli-dead"])
        self.assertEqual([item["runId"] for item in payload["remoteStale"]], ["app-cli-remote"])

        out2, err2 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
            code2 = cli_main(["reap", "--grace-sec", "10", "--stale-sec", "60", "--no-push"])
        self.assertEqual(code2, 0, err2.getvalue())
        self.assertIn("app-cli-dead", out2.getvalue())
        self.assertIn("remote-stale", out2.getvalue())
        self.assertEqual(self.store.get_run("app-cli-dead")["status"], "failed")  # type: ignore[index]
        self.assertEqual(self.store.get_run("app-cli-remote")["status"], "running")  # type: ignore[index]

        # Validate systemd user unit files.
        repo_root = Path(__file__).resolve().parent.parent
        service = (repo_root / "systemd" / "orch-reap.service").read_text(encoding="utf-8")
        timer = (repo_root / "systemd" / "orch-reap.timer").read_text(encoding="utf-8")
        self.assertIn("Documentation=https://github.com/foliagelabs/orch", service)
        self.assertIn("ExecStart=/usr/bin/env orch reap", service)
        self.assertIn("Type=oneshot", service)
        self.assertIn("Documentation=https://github.com/foliagelabs/orch", timer)
        self.assertIn("OnCalendar=*:0/5", timer)
        self.assertIn("Unit=orch-reap.service", timer)


if __name__ == "__main__":
    unittest.main()
