"""orch hosts: configuration, setup, choosing a machine, prune, MCP, board, and older code on the same database."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
import unittest
from unittest import mock
from urllib.request import urlopen

from _hosts_support import HostsTestCase
from _support import HermeticTestCase, make_temp_repo

from orch import host_agent, hosts, remote, supervisor
from orch.board import create_server
from orch.cli import main, render_terminal_table, wait_for_runs
from orch.config import ConfigError, load_config, parse_size
from orch.doctor import run_checks
from orch.mcp_server import TOOLS, handle_request, handle_tool
from orch.store import Store

REPO_ROOT = Path(__file__).resolve().parent.parent
FIRST_RELEASE = "38c115f67613c13a706d5f1bf7a9fdc198518594"


def cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


class TestConfig(HermeticTestCase):
    def test_defaults_and_plain_errors(self) -> None:
        self.write_config({"hosts": [{"//": "a comment", "name": "build-box", "ssh": "alice@build-box"}]})
        host = remote.get_host("build-box")
        self.assertEqual((host.max_runs, host.enabled, host.orch_home), (2, True, "~/.local/share/orch"))
        bad = [
            ({"name": "auto"}, "reserved"),
            ({"name": "a b"}, "name"),
            ({"ssh": "-oProxyCommand=id"}, "ssh"),
            ({"ssh": "box; id"}, "ssh"),
            ({"ssh": "alice@-box"}, "ssh"),
            ({"ssh": "ssh://box:22"}, "ssh"),
            ({"orch_home": "relative/dir"}, "orch_home"),
            ({"orch_home": "/srv/../etc"}, "orch_home"),
            ({"workspace_root": "/srv/a\nb"}, "workspace_root"),
            ({"max_runs": 0}, "max_runs"),
            ({"max_runs": True}, "max_runs"),
            ({"nice": 20}, "nice"),
            ({"min_free_disk": "lots"}, "min_free_disk"),
            ({"providers": ["other"]}, "providers"),
            ({"enabled": "yes"}, "enabled"),
            ({"pasword": "x"}, "unknown key"),
        ]
        for change, text in bad:
            with self.subTest(change=change):
                self.write_config({"hosts": [{"name": "build-box", "ssh": "build-box", **change}]})
                with self.assertRaisesRegex(ConfigError, text):
                    load_config()
        self.write_config({"hosts": [{"name": "x", "ssh": "x"}, {"name": "X", "ssh": "y"}]})
        with self.assertRaisesRegex(ConfigError, "twice"):
            load_config()

    def test_sizes(self) -> None:
        self.assertEqual([parse_size(x) for x in ("4G", "512M", "1.5k", 10, "0")], [4 * 1024**3, 512 * 1024**2, 1536, 10, 0])
        self.assertEqual([parse_size(x) for x in ("infinity", "50%", "", None, True, -1)], [None] * 6)

    def test_enable_and_disable_change_only_the_flag(self) -> None:
        cfg = {"//": "keep me", "models": {"codex": "m"}, "hosts": [
            {"name": "a", "ssh": "a", "//note": "keep"}, {"name": "b", "ssh": "b", "note": "käse"}]}
        path = self.write_config(cfg)
        self.assertEqual(cli("hosts", "disable", "b")[0], 0)
        after = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(after["hosts"][1].pop("enabled"), False)
        self.assertEqual(after, cfg)
        self.assertEqual(cli("hosts", "enable", "b")[0], 0)
        self.assertTrue(remote.get_host("b").enabled)
        self.assertEqual(cli("hosts", "disable", "nope")[0], 1)

    def test_every_connection_uses_the_strict_options(self) -> None:
        self.write_config({"hosts": [{"name": "b", "ssh": "b", "orch_home": "~/it's; $(id)", "path": ["~/x y/bin"]}]})
        text = " ".join(remote.ssh_argv()) + remote.git_env()["GIT_SSH_COMMAND"]
        for option in ("BatchMode=yes", "StrictHostKeyChecking=yes", "ForwardAgent=no", "ConnectTimeout="):
            self.assertEqual(text.count(option), 2)
        # The configured paths survive two shells as one word each.
        command = remote.agent_command(remote.get_host("b"))
        os.environ["HOME"] = str(self.home)
        proc = subprocess.run(["sh", "-c", command], capture_output=True, text=True, check=False)
        self.assertIn(proc.returncode, (remote.NOT_INSTALLED, remote.NO_PYTHON), proc.stderr)
        self.assertNotIn("uid=", proc.stdout + proc.stderr)


class TestWithoutHosts(HermeticTestCase):
    def test_nothing_changes(self) -> None:
        repo = make_temp_repo(self.base)
        store = Store(self.orch_home)
        with mock.patch("orch.remote.subprocess", None), mock.patch("orch.hosts.spawn_detached", None):
            run, remarks = hosts.dispatch(
                store, host="mac-studio", repo=str(repo), provider="mock", title="t", prompt="p", mode="solo", mock_duration=0.1
            )
            wait_for_runs(store, [run["run_id"]], timeout_sec=20)
            self.assertEqual((run["host"], remarks), ("mac-studio", []))  # still only a label
            hosts.refresh(store, wait=1.5)
            self.assertEqual(hosts.prune_hosts(store, statuses=("done",), older_than_days=None, dry_run=False), [])
            self.assertNotIn("machine", store.grouped_snapshot()["groups"][0])
            self.assertNotIn("machine", store.to_dashboard_doc(store.get_run(run["run_id"]) or {}))
            self.assertNotIn("hosts", [c["name"] for c in run_checks()])
            listed = handle_request(store, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert listed is not None
            self.assertIs(listed["result"]["tools"], TOOLS)
            self.assertIn("No other machines", hosts.format_hosts(hosts.overview(store)))
        with self.assertRaisesRegex(ValueError, "ran on this machine"):
            hosts.pull(store, run["run_id"])


class TestSetupAndListing(HostsTestCase):
    INSTALL = False

    def test_setup_installs_this_checkout_and_reports_logins(self) -> None:
        code, out, _ = cli("hosts")
        self.assertEqual(code, 0)
        self.assertIn("orch hosts setup build-box", out)
        with self.assertRaisesRegex(remote.RemoteError, "not installed there"):
            self.dispatch()
        self.assertEqual(self.store.list_runs(), [])

        self.give_claude()
        code, out, _ = cli("hosts", "setup", "build-box")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"build-box +ready")
        self.assertIn("claude: logged in", out)
        self.assertIn("codex: not installed", out)
        self.assertNotIn("other build", out)
        # Only source files travel; nothing that could be a login.
        with tarfile.open(fileobj=io.BytesIO(remote.package_tar())) as tar:
            self.assertTrue(all(n.startswith("orch/") and n.endswith(".py") for n in tar.getnames()))
        launcher = self.box_home() / "orch home" / "bin" / "orch"
        shown = subprocess.run([str(launcher), "status"], capture_output=True, text=True, check=False, env={"PATH": os.environ["PATH"], "HOME": str(self.box_home())})
        self.assertIn("No agent or swarm runs", shown.stdout, shown.stderr)

        (self.box_home() / "logged-out").touch()
        item = hosts.overview(self.store)[0]
        self.assertFalse(item["logins"]["claude"]["ok"])
        self.assertIn("never copies a login", item["logins"]["claude"]["detail"])
        with self.assertRaisesRegex(remote.RemoteError, "claude: not logged in"):
            self.dispatch(provider="claude")
        self.assertIn("not logged in", hosts.rank_hosts(self.store, "claude")[1][0])

    def test_python_too_old_is_said_plainly(self) -> None:
        bin_dir = self.box_home() / ".local" / "bin"
        for name in ("python3", "python3.11", "python3.12", "python3.13", "python3.14"):
            self._script(bin_dir / name, "echo 3.9.6")
        with self.assertRaisesRegex(remote.RemoteError, "only Python 3.9.6 found there; orch needs Python 3.11"):
            hosts.setup(self.store, "build-box")

    def test_ssh_problems_are_told_apart(self) -> None:
        for mode, text in (
            ("changed-key", "has CHANGED"), ("unknown-key", "not known here"), ("denied", "refused the key"),
            ("refused", "refuses ssh"), ("timeout", "no answer in time"),
        ):
            self.set_mode(mode)
            with self.subTest(mode=mode):
                item = hosts.overview(self.store)[0]
                self.assertEqual(item["state"], "unreachable")
                self.assertIn(text, item["problem"])
                self.assertNotIn("192.0.2.7", json.dumps(item))
                with self.assertRaises(remote.RemoteError):
                    self.dispatch()
        self.assertEqual(self.store.list_runs(), [])

    def test_a_frozen_connection_is_given_up(self) -> None:
        self.set_mode("hang")
        started = time.monotonic()
        with self.assertRaisesRegex(remote.RemoteError, "no answer within 1 s"):
            remote.call(remote.get_host("build-box"), "probe", timeout=1)
        self.assertLess(time.monotonic() - started, 5)


class TestLogins(unittest.TestCase):
    def test_macos_keychain_is_explained(self) -> None:
        logged_out = {"provider": "claude", "ok": False, "auth": "not logged in", "binary": "/opt/x", "version": "1"}
        for codes, text in (((0, 36), "cannot be read over ssh"), ((44, 36), "may exist"), ((44, 0), "never copies a login")):
            with mock.patch("orch.host_agent.preflight", return_value=logged_out), mock.patch(
                "orch.host_agent.platform.system", return_value="Darwin"
            ), mock.patch("orch.host_agent._exit_code", side_effect=codes) as asked:
                self.assertIn(text, host_agent.login_state("claude")["detail"])
            # Only "does an item exist?": never the flags that print a secret.
            self.assertFalse({"-w", "-g"} & {arg for call in asked.call_args_list for arg in call.args[0]})

    def test_macos_memory(self) -> None:
        text = (
            "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
            "Pages free:                               1000.\nPages active:                             9000.\n"
            "Pages inactive:                           2000.\nPages speculative:                        10.\n"
            "Pages purgeable:                          5.\n"
        )
        with mock.patch("orch.host_agent.Path.read_text", side_effect=OSError), mock.patch("orch.host_agent._output", return_value=text):
            self.assertEqual(host_agent.free_memory(), 3015 * 16384)


class TestLiveScript(unittest.TestCase):
    def test_it_parses_and_asks_for_a_host(self) -> None:
        script = str(REPO_ROOT / "tools" / "hosts_live_test.sh")
        self.assertEqual(subprocess.run(["sh", "-n", script], capture_output=True, check=False).returncode, 0)
        proc = subprocess.run(["sh", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("HOST", proc.stderr)


class TestHostedContainment(HermeticTestCase):
    def test_a_scope_only_when_it_outlives_the_ssh_login(self) -> None:
        hosted = {"nice": 10, "memory_limits": {"solo": ["1G", "2G"]}}
        run_as = ["/usr/bin/systemd-run", "--user", "--scope"]
        with mock.patch("orch.supervisor.probe_systemd_scope", return_value=(run_as[0], "ok")):
            with mock.patch("orch.supervisor.linger_enabled", return_value=True):
                prefix, meta = supervisor._hosted_prefix("orch-x", "solo", hosted)
            self.assertEqual(prefix[:3], run_as)
            self.assertEqual(prefix[-4:], ["--", "nice", "-n", "10"])
            self.assertTrue({"--property=MemoryMax=2G", "--property=CPUWeight=50", "--unit=orch-x"} <= set(prefix))
            self.assertEqual((meta["containment"], meta["memMax"]), ("cgroup", "2G"))
            with mock.patch("orch.supervisor.linger_enabled", return_value=False):
                prefix, meta = supervisor._hosted_prefix("orch-x", "solo", hosted)
        self.assertEqual(prefix, ["nice", "-n", "10"])
        self.assertEqual((meta["containment"], meta["memMax"]), ("orch-watch", "2G"))
        self.assertIn("linger is off", meta["containmentNote"])


class TestChoosing(HostsTestCase):
    BOXES = {
        "build-box": {"providers": ["claude"]},
        "old-laptop": {"providers": ["codex"]},
        "fast-laptop": {"providers": ["claude", "codex"], "enabled": False},
    }

    def test_auto_picks_a_machine_with_room_or_says_why_not(self) -> None:
        self.give_claude()
        self.give_claude("old-laptop")
        ranked, reasons = hosts.rank_hosts(self.store, "claude")
        self.assertEqual([h.name for h in ranked], ["build-box"])
        self.assertEqual(sorted(r.split(":")[0] for r in reasons), ["fast-laptop", "old-laptop"])

        self.configure("build-box", min_free_disk="900000G")
        self.set_mode("timeout", "old-laptop")
        code, out, err = cli(
            "dispatch", "--host", "auto", "--repo", str(self.repo), "--provider", "mock", "--mode", "solo",
            "--title", "t", "--prompt", "p", "--mock-duration", "0.1", "--wait", "--json",
        )
        self.assertEqual(code, 0)
        self.assertNotIn("machine", json.loads(out))
        for text in ("staying on this machine", "of disk is free", "old-laptop: no answer in time", "fast-laptop: disabled"):
            self.assertIn(text, err)

        self.configure("build-box", min_free_disk="1M")
        run = self.dispatch("auto")
        self.assertEqual(run["host"], "build-box")
        self.finish(run)

    def test_a_named_machine_refuses_instead_of_falling_back(self) -> None:
        for change, text in (
            ({"min_free_memory": "900000G"}, "of memory is free"),
            ({"min_free_memory": "1M", "min_free_disk": "900000G"}, "of disk is free"),
        ):
            self.configure("build-box", **change)
            with self.subTest(change=change), self.assertRaisesRegex(remote.RemoteError, text):
                self.dispatch()
        for host, provider, text in (
            ("fast-laptop", "mock", "disabled"), ("old-laptop", "claude", "providers list"), ("typo", "mock", 'No host "typo"'),
        ):
            with self.subTest(host=host), self.assertRaisesRegex(ValueError, text):
                self.dispatch(host, provider=provider)
        self.assertEqual(self.store.list_runs(), [])
        self.assertNotIn("remote", self.dispatch("local"))

    def test_two_dispatches_at_once_share_one_place_correctly(self) -> None:
        self.configure("build-box", max_runs=1)
        results: list[object] = []

        def go() -> None:
            try:
                results.append(self.dispatch(mock_duration=8))
            except remote.RemoteError as exc:
                results.append(exc)

        threads = [threading.Thread(target=go) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        refused = [r for r in results if isinstance(r, remote.RemoteError)]
        self.assertEqual(len(refused), 1, results)
        self.assertIn("1 of at most 1 runs", str(refused[0]))
        self.assertEqual(len(self.store.list_runs()), 1)
        self.assertEqual(len(self.box_store().list_runs()), 1)
        hosts.cancel(self.store, next(r for r in results if isinstance(r, dict))["run_id"])


class TestVersions(HostsTestCase):
    def test_other_protocol_is_refused_and_setup_repairs_it(self) -> None:
        app = self.box_home() / "orch home" / "app" / "current" / "orch" / "host_agent.py"
        app.write_text(app.read_text().replace("PROTOCOL = 1", "PROTOCOL = 0"))
        with self.assertRaisesRegex(remote.RemoteError, "speaks protocol 0.*orch hosts setup build-box"):
            self.dispatch()
        self.assertEqual(self.store.list_runs(), [])
        app.write_text(app.read_text().replace("PROTOCOL = 0", "PROTOCOL = 1") + "# older build\n")
        self.assertIn("other build", hosts.format_hosts(hosts.overview(self.store)))
        # Same id, other content: setup must notice that the installed copy was changed.
        self.assertTrue(hosts.setup(self.store, "build-box")["sameBuild"])


class TestPrune(HostsTestCase):
    def prune(self, **kw: object) -> dict:
        args: dict = {"statuses": ("done", "cancelled", "failed", "deadline"), "older_than_days": None, "dry_run": False, **kw}
        return hosts.prune_hosts(self.store, **args)[0]

    def test_only_pulled_and_unchanged_workspaces_of_orch_are_deleted(self) -> None:
        with mock.patch("orch.hosts.ensure_follower", return_value=False):
            run = self.dispatch()
            self.wait_for(lambda: self.box_store().get_run(run["run_id"])["status"] == "done")
            hosts.sync_host(self.store, remote.get_host("build-box"), [self.store.get_run(run["run_id"])])
            ws = self.box_workspace(run["run_id"])
            foreign = ws.parent / "someones-project"
            foreign.mkdir()
            leftover = ws.parent / "exec-20260101-000000-abcdef"
            shutil.copytree(ws, leftover)
            (leftover / ".git" / "orch-owner").write_text(leftover.name)
            not_ours = ws.parent / "exec-notes"
            not_ours.mkdir()

            rep = self.prune()
            self.assertIn("has not been pulled", rep["skipped"][0]["reason"])
            self.assertTrue(ws.is_dir())
            self.assertFalse(leftover.exists())

            hosts.pull(self.store, run["run_id"])
            (ws / "later.txt").write_text("new work after the pull\n")
            self.assertIn("not been pulled", self.prune()["skipped"][0]["reason"])
            hosts.pull(self.store, run["run_id"])
            self.assertEqual(self.prune(older_than_days=3)["pruned"], [])
            self.assertEqual(len(self.prune(dry_run=True)["pruned"]), 1)
            self.assertTrue(ws.is_dir())

            (ws / ".git" / "orch-owner").rename(ws / ".git" / "gone")
            self.assertIn("cannot prove", self.prune()["skipped"][0]["reason"])
            (ws / ".git" / "gone").rename(ws / ".git" / "orch-owner")

            self.set_mode("timeout")
            self.assertIn("no answer in time", self.prune()["problem"])
            self.set_mode("ok")
            mirror = next((self.box_home() / "orch home" / "mirrors").glob("*.git"))
            foreign_mirror = mirror.with_name("mine.git")
            foreign_mirror.mkdir()
            rep = self.prune()
            self.assertEqual([p["runId"] for p in rep["pruned"]], [run["run_id"]])
            self.assertEqual((ws.exists(), mirror.exists()), (False, True))  # used a moment ago: a dispatch may be on its way
            for path in (mirror, foreign_mirror):
                stamp = time.time() - 9000
                for item in (path, path / "orch-owner"):
                    if item.exists():
                        os.utime(item, (stamp, stamp))
            self.assertEqual(len(self.prune()["mirrors"]), 1)
            self.assertEqual((mirror.exists(), foreign_mirror.exists(), foreign.exists(), not_ours.exists()), (False, True, True, True))
        # The local copy still works, and steering says what happened.
        self.assertEqual(hosts.verify(self.store, run["run_id"])["status"], "pass")
        with self.assertRaisesRegex(remote.RemoteError, "no longer exists"):
            hosts.steer(self.store, run["run_id"], "more")


    def test_work_that_git_does_not_carry_keeps_the_workspace(self) -> None:
        def git(repo: Path, *args: str) -> str:
            who = ("-c", "user.name=T", "-c", "user.email=t@example.com")
            return subprocess.run(["git", "-C", str(repo), *who, *args], check=True, capture_output=True, text=True).stdout.strip()

        run = self.finish(self.dispatch())
        ws, local = self.box_workspace(run["run_id"]), Path(run["workspace_path"])
        for text in ("one\n", "two\n"):
            (ws / "README.md").write_text(text)
            git(ws, "stash")
        stashes = git(ws, "stash", "list", "--format=%H").split()
        tree = ws / "side tree"
        git(ws, "worktree", "add", "-q", "-b", "side", str(tree))
        self.assertEqual(hosts.pull(self.store, run["run_id"])["notes"], [])
        for sha in stashes:
            git(local, "cat-file", "-e", sha)

        (tree / "draft.txt").write_text("only here\n")
        self.assertIn("nested git repositories stays there: side tree", hosts.pull(self.store, run["run_id"])["notes"][0])
        self.assertIn("not been pulled", self.prune()["skipped"][0]["reason"])
        git(ws, "worktree", "remove", "--force", str(tree))

        subprocess.run(["git", "init", "-q", str(ws / "lib")], check=True)
        git(ws / "lib", "commit", "-q", "--allow-empty", "-m", "nested")
        for step in ("untracked", "recorded as a link"):
            with self.subTest(step=step):
                self.assertIn("lib", hosts.pull(self.store, run["run_id"])["notes"][0])
                self.assertIn("not been pulled", self.prune()["skipped"][0]["reason"])
            if step == "untracked":
                git(ws, "add", "lib")
                git(ws, "commit", "-q", "-m", "link")
        shutil.rmtree(ws / "lib")
        hosts.pull(self.store, run["run_id"])
        self.assertEqual(len(self.prune()["pruned"]), 1)


class TestMcpAndBoard(HostsTestCase):
    def test_every_tool_works_with_a_remote_run(self) -> None:
        listed = handle_request(self.store, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert listed is not None
        tools = {t["name"]: t for t in listed["result"]["tools"]}
        self.assertEqual(tools["orch_dispatch"]["inputSchema"]["properties"]["host"]["enum"], ["local", "auto", "build-box"])
        self.assertTrue({"orch_hosts", "orch_pull"} <= set(tools))
        self.assertNotIn("host", TOOLS[1]["inputSchema"]["properties"])

        self.assertEqual(handle_tool(self.store, "orch_hosts", {})[0]["state"], "ready")
        run = handle_tool(self.store, "orch_dispatch", {
            "repo": str(self.repo), "title": "t", "prompt": "p", "provider": "mock", "mode": "solo", "host": "build-box",
        })
        run_id = run["run_id"]
        self.assertEqual(run["remote"]["host_name"], "build-box")
        self.finish(run)
        self.assertEqual(handle_tool(self.store, "orch_status", {"run_id": run_id})["machine"]["name"], "build-box")
        self.assertEqual(handle_tool(self.store, "orch_status", {})["groups"][0]["machine"]["name"], "build-box")
        self.assertTrue(handle_tool(self.store, "orch_inspect", {"run_id": run_id})["workspace"]["exists"])
        self.assertEqual(handle_tool(self.store, "orch_pull", {"run_id": run_id})["files"], {})
        self.assertEqual(handle_tool(self.store, "orch_verify", {"run_id": run_id, "host": "build-box"})["host"], "build-box")
        self.assertEqual(handle_tool(self.store, "orch_steer", {"run_id": run_id, "message": "more"})["status"], "done")
        with self.assertRaisesRegex(ValueError, "already finished"):
            handle_tool(self.store, "orch_cancel", {"run_id": run_id})

        srv = create_server(self.store, port=0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            self.set_mode("hang")
            started = time.monotonic()
            with urlopen(f"{base}/api/agents", timeout=5) as resp:
                snap = json.loads(resp.read())
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertEqual(snap["groups"][0]["machine"]["name"], "build-box")
            with urlopen(f"{base}/agents", timeout=5) as resp:
                self.assertIn("machineNote", resp.read().decode())
        finally:
            srv.shutdown()
            srv.server_close()


class TestOlderCode(HermeticTestCase):
    """Supervisors that started before an update keep running the old code on the migrated database."""

    # Statements of orch 0.1.0's store, frozen here: they must keep working on today's schema.
    OLD_INSERT = (
        "INSERT INTO runs (run_id, doc_id, operator, host, repo, repo_path, workspace_path, branch, title, provider, model, "
        "effort, mode, isolation, dispatched_by, prompt, status, current_step, drill_in_json, metrics_json, started_at, "
        "heartbeat_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'starting', 'Preparing workspace', ?, ?, ?, ?, ?)"
    )
    OLD_COLUMNS = {
        "runs": "run_id doc_id operator host repo repo_path workspace_path branch title provider model effort mode isolation "
        "dispatched_by prompt status current_step session_id scope_unit pid pgid error summary subagents_json metrics_json "
        "gate_json drill_in_json started_at heartbeat_at ended_at updated_at",
        "events": "id run_id at kind actor target message",
    }

    def test_old_statements_and_columns_still_fit(self) -> None:
        store = Store(self.orch_home)
        conn = sqlite3.connect(store.db_path)
        try:
            for table, columns in self.OLD_COLUMNS.items():
                self.assertEqual([r[1] for r in conn.execute(f"PRAGMA table_info({table})")], columns.split())
            with conn:
                conn.execute(self.OLD_INSERT, [f"r{i}" for i in range(16)] + ["{}", "{}"] + ["2026-12-23T00:00:00.000Z"] * 3)
                conn.execute("UPDATE runs SET status = ?, pid = ?, updated_at = ? WHERE run_id = ?", ("running", 1, "x", "r0"))
                conn.execute("INSERT INTO events (run_id, at, kind, actor, target, message) VALUES ('r0', 'a', 'b', 'c', 'd', 'e')")
        finally:
            conn.close()
        self.assertEqual(store.get_run("r0")["status"], "running")

    def test_a_supervisor_of_the_first_release_survives_the_migration(self) -> None:
        archive = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "archive", FIRST_RELEASE, "orch"], capture_output=True, check=False
        )
        if archive.returncode != 0:
            self.skipTest("the first release is not in this clone's history (shallow clone)")
        old = self.base / "old"
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            for member in tar:
                if member.isfile():
                    target = old / member.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(tar.extractfile(member).read())
        repo = make_temp_repo(self.base)
        env = {**os.environ, "PYTHONPATH": str(old)}

        def old_orch(*argv: str) -> str:
            proc = subprocess.run([sys.executable, "-m", "orch", *argv], env=env, cwd=old, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout

        doc = json.loads(old_orch(
            "dispatch", "--repo", str(repo), "--provider", "mock", "--title", "old", "--prompt", "p", "--mock-duration", "2.5", "--json",
        ))
        with sqlite3.connect(self.orch_home / "state.db") as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        conn.close()
        self.assertNotIn("remote_runs", tables)
        store = Store(self.orch_home)  # the migration, while the old supervisor works
        self.assertIn(store.get_run(doc["runId"])["status"], ("starting", "running"))
        store.create_run(
            run_id="there-1", repo="r", repo_path="/r", workspace_path="/w", branch="b", title="t", provider="claude",
            model="m", effort="e", mode="solo", isolation="dev", host="build-box",
        )
        store.add_remote_run("there-1", host_name="build-box")
        store.note_host("build-box", error="asleep")
        done = wait_for_runs(store, [doc["runId"]], timeout_sec=30)[0]
        self.assertEqual(done["status"], "done", done["error"])
        self.assertGreaterEqual(len(store.list_events(doc["runId"])), 5)
        # Old readers and writers go on too, with remote rows in the table.
        self.assertIn("there-1", old_orch("status"))
        self.assertEqual(json.loads(old_orch("steer", doc["runId"], "again"))["status"], "done")


if __name__ == "__main__":
    unittest.main()
