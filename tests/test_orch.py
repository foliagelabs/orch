"""Offline core tests: provider adapters, supervisor, isolation, board, push (zero token spend)."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from _support import HermeticTestCase, make_temp_repo

from orch.board import create_server
from orch.cli import render_terminal_table, wait_for_runs
from orch.clients import EventTracker, build_command, drill_in_info, resolve_provider, resolve_selection
from orch.mcp_server import handle_request
from orch.push import build_usage_payload, push_to_dashboard, push_usage_to_dashboard
from orch.store import Store
from orch.supervisor import _systemd_prefix, cancel_run, dispatch_background, steer_run, verify_run
from orch.workspace import inspect_workspace


class _Receiver(BaseHTTPRequestHandler):
    """Minimal webhook receiver capturing (path, headers, body)."""

    received: list[tuple[str, dict[str, str], list[dict]]] = []

    def log_message(self, fmt, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        type(self).received.append((self.path, dict(self.headers.items()), body))
        resp = json.dumps({"written": len(body)}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


def _serve(handler: type[BaseHTTPRequestHandler]) -> tuple[HTTPServer, int]:
    srv = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


class TestProviderAdapters(HermeticTestCase):
    def test_provider_solo_vs_swarm_flags(self) -> None:
        c_solo, _ = build_command("codex", "solo", "hi", run_id="r1")
        c_swarm, _ = build_command("codex", "swarm", "hi", run_id="r1", max_subagents=5)
        self.assertIn("--disable", c_solo)
        self.assertIn("multi_agent_v2", c_solo)
        self.assertIn("--enable", c_swarm)
        self.assertIn("agents.max_threads=5", c_swarm)

        cl_solo, env_solo = build_command("claude", "solo", "hi", run_id="r2")
        cl_swarm, env_swarm = build_command("claude", "swarm", "hi", run_id="r2", claude_teams=True)
        self.assertIn("--disallowedTools", cl_solo)
        self.assertEqual(env_solo.get("CLAUDE_CODE_DISABLE_WORKFLOWS"), "1")
        self.assertIn("--forward-subagent-text", cl_swarm)
        self.assertEqual(env_swarm.get("CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"), "1")

        a_solo, _ = build_command("agy", "solo", "hi", run_id="r3")
        a_swarm, _ = build_command("agy", "swarm", "hi", run_id="r3")
        self.assertIn("--disable-slash-commands", a_solo)
        self.assertNotIn("--disable-slash-commands", a_swarm)

    def test_agy_variant_does_not_conflict_with_effort(self):
        for mode, effort in (("solo", "high"), ("swarm", "xhigh")):
            model, level = resolve_selection("agy", mode)
            self.assertEqual((model, level), ("gemini-4-neon-" + effort, effort))
            argv, _ = build_command("agy", mode, "test", run_id="run", model=model, effort=level)
            self.assertNotIn("--effort", argv)
            self.assertIn("stream-json", argv)
        self.write_config({"models": {"agy": "gemini-4-neon-xhigh"}})
        self.assertEqual(resolve_selection("agy", "solo")[1], "xhigh")
        argv, _ = build_command("agy", "solo", "test", run_id="run", session_id="s")
        self.assertNotIn("--effort", argv)
        self.assertIn("-r", argv)
        argv, _ = build_command("agy", "solo", "test", run_id="run", model="custom", effort="low")
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        with self.assertRaisesRegex(ValueError, "conflicts"):
            resolve_selection("agy", "solo", model="custom-xhigh", effort="high")
        agy = EventTracker("agy")
        agy.feed({"event": "result", "result": {"status": "ERROR", "error": "model conflicts with --effort=high"}})
        self.assertEqual(agy.problem, "invalid model selection")

    def test_non_yolo_headless_flags(self) -> None:
        # Non-yolo defaults avoid the removed --full-auto and blocking accept-edits modes.
        c_solo, _ = build_command("codex", "solo", "hi", run_id="r1")
        self.assertIn("--approve-for-me", c_solo)
        self.assertNotIn("--full-auto", c_solo)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", c_solo)

        cl_solo, _ = build_command("claude", "solo", "hi", run_id="r2")
        idx = cl_solo.index("--permission-mode")
        self.assertEqual(cl_solo[idx + 1], "auto")
        self.assertNotIn("--dangerously-skip-permissions", cl_solo)

        a_solo, _ = build_command("agy", "solo", "hi", run_id="r3")
        idx = a_solo.index("--mode")
        self.assertEqual(a_solo[idx + 1], "auto")

        # Resume keeps --skip-git-repo-check; yolo is honoured on resume too.
        c_res, _ = build_command("codex", "swarm", "continue", run_id="r1", session_id="th-1")
        self.assertEqual(c_res[:3], ["codex", "exec", "resume"])
        self.assertIn("--skip-git-repo-check", c_res)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", c_res)
        self.assertEqual(c_res[-2:], ["th-1", "continue"])
        c_res_yolo, _ = build_command("codex", "swarm", "continue", run_id="r1", session_id="th-1", yolo=True)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", c_res_yolo)
        self.assertIn("--skip-git-repo-check", c_res_yolo)

    def test_provider_and_model_defaults_come_from_config(self) -> None:
        with self.assertRaises(ValueError):
            resolve_provider(None)
        self.write_config({"default_provider": "mock", "models": {"claude": "claude-custom-model"}})
        self.assertEqual(resolve_provider(None), "mock")
        self.assertEqual(resolve_provider("codex"), "codex")
        self.assertEqual(resolve_selection("claude", "solo")[0], "claude-custom-model")
        self.assertEqual(resolve_selection("claude", "solo", model="explicit")[0], "explicit")
        with self.assertRaises(ValueError):
            resolve_provider("not-a-provider")

    def test_drill_in_commands_quote_agent_supplied_session_ids(self) -> None:
        info = drill_in_info("claude", "run-1", "abc; touch /tmp/pwned")
        self.assertEqual(info["command"], "claude --resume 'abc; touch /tmp/pwned'")
        self.assertEqual(drill_in_info("codex", "run-1", "th-9")["command"], "codex resume th-9")

    def test_event_trackers_normalize_subagents(self) -> None:
        cl = EventTracker("claude")
        cl.feed({"type": "system", "subtype": "init", "session_id": "s-1", "model": "claude-fable-5-2[1m]"})
        cl.feed({
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "tu-1", "name": "Agent", "input": {"description": "Audit tests"}}
                ]
            },
        })
        cl.feed({
            "type": "assistant",
            "parent_tool_use_id": "tu-1",
            "message": {"content": [{"type": "text", "text": "Running pytest on parser.py"}]},
        })
        cl.feed({
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "tu-1", "is_error": False}]},
        })
        self.assertEqual(cl.session_id, "s-1")
        self.assertEqual(len(cl.subagent_list()), 1)
        self.assertEqual(cl.subagent_list()[0]["state"], "done")
        cl_events = cl.drain_events()
        self.assertTrue(any(e["kind"] == "assign" and e["target"] == "Audit tests" for e in cl_events))
        self.assertTrue(any(e["kind"] == "message" and e["actor"] == "Audit tests" for e in cl_events))
        self.assertTrue(any(e["kind"] == "return" and e["actor"] == "Audit tests" for e in cl_events))

        cx = EventTracker("codex")
        cx.feed({"type": "thread.started", "thread_id": "th-9"})
        cx.feed({"type": "item.started", "item": {"type": "spawn_agent", "id": "sub-a", "role": "coder"}})
        self.assertEqual(cx.session_id, "th-9")
        self.assertEqual(cx.subagent_list()[0]["role"], "coder")

        ag = EventTracker("agy")
        ag.feed({"event": "init", "conversation_id": "conv-7", "init": {"model": "gemini-4-neon-xhigh"}})
        ag.feed({"event": "step_update", "step_update": {"tool_name": "invoke_subagent", "step_index": 2, "state": "DONE"}})
        self.assertEqual(ag.session_id, "conv-7")
        self.assertEqual(ag.subagent_list()[0]["state"], "done")


class TestContainment(HermeticTestCase):
    def test_falls_back_to_process_groups_without_systemd(self) -> None:
        with mock.patch("orch.supervisor.shutil.which", return_value=None):
            prefix, meta = _systemd_prefix("orch-x", "swarm")
        self.assertEqual(prefix, [])
        self.assertEqual(meta["containment"], "process-group")
        self.assertNotIn("memMax", meta)

    def test_probe_timeouts_and_errors_fall_back_instead_of_crashing(self) -> None:
        os_env = {"XDG_RUNTIME_DIR": str(self.base)}
        for exc in (subprocess.TimeoutExpired(cmd="systemd-run", timeout=5), OSError("boom")):
            with self.subTest(exc=type(exc).__name__), mock.patch.dict("os.environ", os_env), mock.patch(
                "orch.supervisor.shutil.which", return_value="/usr/bin/systemd-run"
            ), mock.patch("orch.supervisor.subprocess.run", side_effect=exc):
                prefix, meta = _systemd_prefix("orch-x", "solo")
            self.assertEqual(prefix, [])
            self.assertEqual(meta["containment"], "process-group")

    def test_cgroup_prefix_uses_configured_memory_limits(self) -> None:
        self.write_config({"memory_limits": {"solo": ["1G", "2G"]}})
        ok = subprocess.CompletedProcess(args=[], returncode=0)
        with mock.patch.dict("os.environ", {"XDG_RUNTIME_DIR": str(self.base)}), mock.patch(
            "orch.supervisor.shutil.which", return_value="/usr/bin/systemd-run"
        ), mock.patch("orch.supervisor.subprocess.run", return_value=ok):
            prefix, meta = _systemd_prefix("orch-x", "solo")
        self.assertIn("--property=MemoryHigh=1G", prefix)
        self.assertIn("--property=MemoryMax=2G", prefix)
        self.assertIn("--unit=orch-x", prefix)
        self.assertEqual(meta, {"containment": "cgroup", "memHigh": "1G", "memMax": "2G", "memSwapMax": "512M"})


class TestOrchestration(HermeticTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = make_temp_repo(self.base)
        self.store = Store(self.orch_home)

    def test_end_to_end_parallel_mock_swarms_grouping_verify_steer_and_board(self) -> None:
        r1 = dispatch_background(
            self.store,
            repo=str(self.repo),
            provider="mock",
            simulate_provider="claude",
            mode="swarm",
            title="Billing bulk tests",
            prompt="Check bulk adapters",
            operator="alice",
            host="dev-workstation",
            mock_duration=0.4,
        )
        r2 = dispatch_background(
            self.store,
            repo=str(self.repo),
            provider="mock",
            simulate_provider="codex",
            mode="swarm",
            title="Parser benchmark",
            prompt="Benchmark the parser",
            operator="alice",
            host="dev-workstation",
            mock_duration=0.4,
        )
        r3 = dispatch_background(
            self.store,
            repo=str(self.repo),
            provider="mock",
            simulate_provider="agy",
            mode="solo",
            title="Infra review",
            prompt="Review CORS rules",
            operator="bob",
            host="mac-studio",
            mock_duration=0.3,
        )

        done = wait_for_runs(self.store, [r1["run_id"], r2["run_id"], r3["run_id"]], timeout_sec=20)
        self.assertEqual(len(done), 3)
        for item in done:
            self.assertEqual(item["status"], "done-unverified", item.get("error"))
            self.assertTrue(item["session_id"])
            self.assertIn(item["metrics"].get("containment"), ("cgroup", "process-group"))

        # Swarm runs captured 3 subagents; solo captured 0.
        r1_done = self.store.get_run(r1["run_id"])
        r3_done = self.store.get_run(r3["run_id"])
        assert r1_done is not None and r3_done is not None
        self.assertEqual(len(r1_done["subagents"]), 3)
        self.assertEqual(len(r3_done["subagents"]), 0)
        self.assertTrue(r1_done["branch"].startswith("orch/"))

        # Workspace isolation & pre-push guard check.
        ws_path = Path(r1_done["workspace_path"])
        ws = inspect_workspace(ws_path)
        self.assertTrue(ws["exists"])
        self.assertIn(".orch-mock-output.txt", str(ws["status"]))
        hook = ws_path / ".git" / "hooks" / "pre-push"
        self.assertTrue(hook.is_file())
        # The guard rejects main/master and allows feature branches.
        for remote_ref, expected in (("refs/heads/main", 1), ("refs/heads/master", 1), ("refs/heads/orch/x", 0)):
            proc = subprocess.run(
                ["sh", str(hook), "origin", "url"],
                input=f"refs/heads/x 1111 {remote_ref} 2222\n",
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, expected, remote_ref)
        # Parent repo stayed completely untouched!
        parent_status = subprocess.check_output(["git", "-C", str(self.repo), "status", "--short"], text=True)
        self.assertEqual(parent_status.strip(), "")

        # Verify gate.sh under build semaphore.
        gate = verify_run(self.store, r1["run_id"])
        self.assertEqual(gate["status"], "pass")
        self.assertIn("gate-ok", gate["summary"])
        self.assertEqual(gate["head"], subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ws_path, text=True).strip())
        self.assertEqual(self.store.get_run(r1["run_id"])["status"], "done")

        # Multi-turn steering preserves session_id.
        steered = steer_run(self.store, r1["run_id"], "Tighten edge cases")
        self.assertEqual(steered["status"], "done-unverified")
        self.assertEqual(steered["gate"], {})
        self.assertEqual(steered["session_id"], r1_done["session_id"])
        self.assertIn("steered", steered["summary"])

        # Grouping separates operators/hosts cleanly.
        snap = self.store.grouped_snapshot()
        self.assertEqual(snap["totals"]["hosts"], 2)
        self.assertEqual(snap["totals"]["swarms"], 2)
        rendered = render_terminal_table(snap)
        self.assertIn("@alice · dev-workstation", rendered)
        self.assertIn("@bob · mac-studio", rendered)

        # Browser board HTTP endpoints return valid HTML and webhook-shaped batch docs.
        srv = create_server(self.store, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/agents", timeout=5) as resp:
                html = resp.read().decode("utf-8")
                self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
            self.assertIn("<title>orch · Multi-LLM Agents &amp; Swarms</title>", html)
            with urlopen(f"http://127.0.0.1:{port}/api/agents", timeout=5) as resp:
                api_data = json.loads(resp.read())
            self.assertEqual(len(api_data["groups"]), 2)
            with urlopen(f"http://127.0.0.1:{port}/api/dashboard-batch", timeout=5) as resp:
                batch = json.loads(resp.read())
            self.assertEqual(len(batch), 3)
            self.assertTrue(all("@" in d["id"] and ":" in d["id"] for d in batch))
            self.assertTrue(all(d.get("prompt") for d in batch))
            self.assertTrue(all(d.get("dispatchedBy") for d in batch))
            swarm_doc = next(d for d in batch if d["runId"] == r1["run_id"])
            self.assertTrue(len(swarm_doc.get("events") or []) >= 5)
            self.assertTrue(any(e["kind"] == "assign" for e in swarm_doc["events"]))
            self.assertTrue(any(e["kind"] == "message" for e in swarm_doc["events"]))
            self.assertTrue(any(e["kind"] == "return" for e in swarm_doc["events"]))
            # DNS-rebinding guard: a foreign Host header is refused on a loopback-bound board.
            req = Request(f"http://127.0.0.1:{port}/api/agents", headers={"Host": "attacker.example.com"})
            with self.assertRaises(HTTPError) as ctx:
                urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()
        finally:
            srv.shutdown()
            srv.server_close()

        # MCP JSON-RPC protocol works cleanly.
        init_resp = handle_request(self.store, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "orch")
        st_resp = handle_request(
            self.store,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "orch_status", "arguments": {}}},
        )
        assert st_resp is not None
        self.assertFalse(st_resp["result"]["isError"])

    def test_board_title_override_is_escaped(self) -> None:
        os.environ["ORCH_BOARD_TITLE"] = "Team <b>board</b>"
        srv = create_server(self.store, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                html = resp.read().decode("utf-8")
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertIn("<title>Team &lt;b&gt;board&lt;/b&gt;</title>", html)
        self.assertNotIn("<b>board</b>", html)

    def test_cancel_active_swarm_and_refuse_finished_runs(self) -> None:
        r = dispatch_background(
            self.store,
            repo=str(self.repo),
            provider="mock",
            simulate_provider="codex",
            mode="swarm",
            title="Long swarm",
            prompt="Sleepy task",
            mock_duration=20.0,
        )
        # Wait briefly for worker to start, then cancel and confirm process exits cleanly.
        for _ in range(60):
            cur = self.store.get_run(r["run_id"])
            if cur and cur.get("pid"):
                break
            time.sleep(0.05)
        cancelled = cancel_run(self.store, r["run_id"])
        self.assertEqual(cancelled["status"], "cancelled")
        time.sleep(0.35)
        final = self.store.get_run(r["run_id"])
        assert final is not None
        self.assertEqual(final["status"], "cancelled")
        self.assertFalse(any(s.get("state") == "running" for s in final["subagents"]))
        # A finished run must never be signalled again (its pid/pgid may have been reused).
        with mock.patch("orch.supervisor.os.killpg") as killpg:
            with self.assertRaises(ValueError):
                cancel_run(self.store, r["run_id"])
        killpg.assert_not_called()

    def test_push_to_webhook(self) -> None:
        _Receiver.received = []
        r = dispatch_background(
            self.store,
            repo=str(self.repo),
            provider="mock",
            simulate_provider="claude",
            mode="swarm",
            title="Push test",
            prompt="Check push",
            mock_duration=0.2,
        )
        wait_for_runs(self.store, [r["run_id"]], timeout_sec=15)

        srv, port = _serve(_Receiver)
        try:
            out = push_to_dashboard(self.store, status_url=f"http://127.0.0.1:{port}", write_secret="sec")
            self.assertEqual(out["written"], 1)
            self.assertEqual(len(_Receiver.received), 1)
            path, headers, body = _Receiver.received[0]
            self.assertEqual(path, "/api/status/agents/_batch")
            self.assertEqual(headers.get("Authorization"), "Bearer sec")
            self.assertEqual(body[0]["provider"], "claude")
            self.assertEqual(body[0]["mode"], "swarm")
            self.assertEqual(body[0]["status"], "done-unverified")
            self.assertNotIn("turnElapsedSec", body[0]["metrics"])

            # Orch-run usage aggregation (Antigravity + orch Claude, Codex skipped by default).
            r_agy = dispatch_background(
                self.store,
                repo=str(self.repo),
                provider="mock",
                simulate_provider="agy",
                mode="swarm",
                title="Agy usage test",
                prompt="Check usage",
                mock_duration=0.2,
            )
            r_codex = dispatch_background(
                self.store,
                repo=str(self.repo),
                provider="mock",
                simulate_provider="codex",
                mode="solo",
                title="Codex usage test",
                prompt="Check usage",
                mock_duration=0.2,
            )
            wait_for_runs(self.store, [r_agy["run_id"], r_codex["run_id"]], timeout_sec=15)

            rows_default, accts_default = build_usage_payload(self.store, fetch_limits=False)
            self.assertEqual({row["provider"] for row in rows_default}, {"anthropic", "google"})
            self.assertTrue(any(a["provider"] == "google" for a in accts_default))
            self.assertFalse(any("orch-" in a["id"] for a in accts_default))

            rows_all, _ = build_usage_payload(self.store, include_codex=True, fetch_limits=False)
            self.assertEqual({row["provider"] for row in rows_all}, {"anthropic", "google", "openai"})

            usage_out = push_usage_to_dashboard(
                self.store, status_url=f"http://127.0.0.1:{port}", write_secret="sec", fetch_limits=False
            )
            self.assertEqual(usage_out["writtenUsage"], 2)
            self.assertEqual(usage_out["writtenAccounts"], 2)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
