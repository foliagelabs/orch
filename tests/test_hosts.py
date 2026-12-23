"""orch hosts end to end over a fake ssh: dispatch, lost connections, steer, cancel, pull (zero tokens)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
import unittest
import unittest.mock

from _hosts_support import HostsTestCase, alive

from orch import hosts, remote
from orch.cli import render_terminal_table
from orch.proctree import ps_command, snapshot

NASTY = """it's "quoted"; $(touch /tmp/never) `id` \\ && echo; line
two -- end"""


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


class TestRemoteRun(HostsTestCase):
    def test_dispatch_runs_there_and_the_branch_comes_home(self) -> None:
        before = git(self.repo, "for-each-ref")
        run = self.dispatch(title="Tests; for 'us'", prompt=NASTY)
        self.assertEqual(run["host"], "build-box")
        self.assertEqual(run["remote"]["host_name"], "build-box")
        done = self.finish(run)
        self.assertEqual((done["status"], done["error"]), ("done", ""))
        self.assertTrue(done["remote"]["pulled_at"], done["remote"]["pull_error"])

        # The usual local workspace: right branch, uncommitted work still uncommitted, push guard in place.
        ws = Path(done["workspace_path"])
        self.assertEqual(ws, self.orch_home / "workspaces" / run["run_id"])
        self.assertEqual(git(ws, "rev-parse", "--abbrev-ref", "HEAD"), f"orch/{run['run_id']}")
        self.assertEqual(git(ws, "status", "--short"), "?? .orch-mock-output.txt")
        self.assertIn(f"prompt={NASTY}\n", (ws / ".orch-mock-output.txt").read_text())
        for place in (ws, self.box_workspace(run["run_id"])):
            hook = place / ".git" / "hooks" / "pre-push"
            blocked = subprocess.run(
                ["sh", str(hook)], input="a 1 refs/heads/main 2\n", capture_output=True, text=True, check=False
            )
            self.assertEqual(blocked.returncode, 1)
        # Commits work there although that machine has no git identity, and the source repo is untouched.
        self.assertEqual(git(self.box_workspace(run["run_id"]), "config", "user.email"), "test@example.com")
        self.assertEqual(git(self.repo, "for-each-ref"), before)
        self.assertEqual(git(self.repo, "status", "--short"), "")

        # Events arrive once and in order; the prompt was never part of a command line or a log.
        kinds = [e["kind"] for e in self.store.list_events(run["run_id"])]
        self.assertEqual(kinds.count("started"), 1)
        self.assertLess(kinds.index("started"), kinds.index("done"))
        self.assertNotIn("$(touch", (self.net / "calls.jsonl").read_text())
        for log in [*self.orch_home.rglob("*.log"), *self.box_home().rglob("*.log")]:
            self.assertNotIn("touch /tmp/never", log.read_text())
        # The mirror got the commit under a private name, never a main branch.
        mirror = next((self.box_home() / "orch home" / "mirrors").glob("*.git"))
        self.assertEqual(git(mirror, "for-each-ref", "--format=%(refname)"), f"refs/heads/orch-base/{run['run_id']}")

    def test_all_tools_show_the_machine_and_never_its_address(self) -> None:
        run = self.finish(self.dispatch())
        doc = self.store.to_dashboard_doc(run)
        self.assertEqual(doc["machine"]["name"], "build-box")
        self.assertTrue(doc["machine"]["reachable"] and doc["machine"]["pulled"])
        self.assertNotIn("alice@build-box", json.dumps(self.store.grouped_snapshot()["docs"]).replace(doc["id"], ""))
        self.assertIn("on build-box: branch pulled", render_terminal_table(self.store.grouped_snapshot()))
        self.assertTrue(hosts.inspect(self.store, run["run_id"])["workspace"]["exists"])
        self.assertEqual(hosts.verify(self.store, run["run_id"])["status"], "pass")
        argv, there = hosts.open_command(self.store, run)
        self.assertEqual(argv[0], "ssh")
        self.assertIn("git log", there)
        shown = subprocess.run(argv, capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)
        self.assertIn("init", shown.stdout)

    def test_commits_branches_and_ignored_files_come_with_a_pull(self) -> None:
        run = self.finish(self.dispatch())
        there = self.box_workspace(run["run_id"])
        (there / ".gitignore").write_text("results/\n")
        git(there, "add", ".gitignore")
        git(there, "commit", "-q", "-m", "ignore results")
        git(there, "branch", "side-work")
        odd = "a b; 'c' \"d\".csv"
        (there / "results").mkdir()
        (there / "results" / odd).write_text("1,2\n")
        (there / "results" / "big.bin").write_bytes(b"x" * 5000)

        result = hosts.pull(self.store, run["run_id"])
        ws = Path(run["workspace_path"])
        self.assertEqual(result["notes"], [])
        self.assertEqual(git(ws, "log", "-1", "--format=%s"), "ignore results")
        self.assertEqual(git(ws, "rev-parse", "side-work"), git(there, "rev-parse", "side-work"))
        self.assertEqual(git(ws, "status", "--short"), "?? .orch-mock-output.txt")
        self.assertFalse((ws / "results").exists())
        with self.assertRaisesRegex(remote.RemoteError, "more than the limit"):
            hosts.pull_files(self.store, run["run_id"], ["results"], 1000)
        copied = hosts.pull_files(self.store, run["run_id"], [f"results/{odd}"], 1000)
        self.assertEqual(list(copied), [f"results/{odd}"])
        self.assertEqual((ws / "results" / odd).read_text(), "1,2\n")
        for bad in ("../../state.db", "/etc/hosts"):
            with self.assertRaisesRegex(remote.RemoteError, "inside the workspace"):
                hosts.pull_files(self.store, run["run_id"], [bad], 1000)
        with self.assertRaisesRegex(remote.RemoteError, "no git-ignored"):
            hosts.pull_files(self.store, run["run_id"], ["README.md"], 1000)

    def test_copied_files_never_leave_the_workspace(self) -> None:
        run = self.finish(self.dispatch())
        ws, there = Path(run["workspace_path"]), self.box_workspace(run["run_id"])
        victim = self.base / "victim"
        victim.write_text("precious")
        (there / "r.txt").write_text("from there")
        (there / "linked").mkdir()
        (there / "linked" / "x").write_text("from there")
        for name in (".r.txt.orch-part", "r.txt"):
            (ws / name).symlink_to(victim)
        (ws / "linked").symlink_to(self.base)
        for path in ("r.txt", "linked"):
            with self.subTest(path=path), self.assertRaisesRegex(remote.RemoteError, "refusing to write"):
                hosts.pull_files(self.store, run["run_id"], [path], 1000)
        (ws / "r.txt").unlink()
        hosts.pull_files(self.store, run["run_id"], ["r.txt"], 1000)
        self.assertEqual(((ws / "r.txt").read_text(), victim.read_text()), ("from there", "precious"))
        self.assertFalse((self.base / "x").exists())

    def test_a_cancel_by_an_older_orch_does_not_hide_a_working_run(self) -> None:
        run = self.dispatch(mock_duration=6)
        self.wait_for(lambda: self.run_status(run) == "running")
        self.store.update_run(run["run_id"], status="cancelled")  # what 0.1.0 does: it knows only this machine
        done = self.wait_for(lambda: (r := self.store.get_run(run["run_id"])) and r["remote"]["pulled_at"] and r)
        self.assertEqual(done["status"], "done")

    def test_pull_never_overwrites_local_changes(self) -> None:
        run = self.finish(self.dispatch())
        ws, there = Path(run["workspace_path"]), self.box_workspace(run["run_id"])
        (ws / "README.md").write_text("my own edit\n")
        (there / "README.md").write_text("their edit\n")
        git(there, "commit", "-qam", "their edit")
        result = hosts.pull(self.store, run["run_id"])
        self.assertIn("changes of its own", " ".join(result["notes"]))
        self.assertEqual((ws / "README.md").read_text(), "my own edit\n")
        self.assertEqual(git(ws, "log", "-1", "--format=%s", f"refs/orch-host/heads/orch/{run['run_id']}"), "their edit")

    def test_steer_continues_the_session_there_and_pulls_again(self) -> None:
        run = self.finish(self.dispatch())
        steered = hosts.steer(self.store, run["run_id"], NASTY)
        self.assertEqual(steered["status"], "done", steered["error"])
        self.assertIn("steered", steered["summary"])
        self.assertEqual(steered["session_id"], run["session_id"])
        text = (Path(run["workspace_path"]) / ".orch-mock-output.txt").read_text()
        self.assertIn(f"prompt={NASTY}\n", text)
        self.assertNotIn("$(touch", (self.net / "calls.jsonl").read_text())

    def test_verify_there_before_the_pull_and_on_a_named_host(self) -> None:
        self.store.root.joinpath("workspaces").write_text("in the way: pulls fail")
        run = self.finish(self.dispatch())
        self.assertFalse(run["remote"]["pulled_at"])
        gate = hosts.verify(self.store, run["run_id"])
        self.assertEqual((gate["status"], gate["host"]), ("pass", "build-box"))
        self.assertIn("gate-ok", gate["summary"])
        self.store.root.joinpath("workspaces").unlink()
        hosts.pull(self.store, run["run_id"])
        # Uncommitted local work is part of what is checked, exactly as in a local verify.
        (Path(run["workspace_path"]) / "tools" / "gate.sh").write_text("echo new-gate; exit 3\n")
        gate = hosts.verify(self.store, run["run_id"], host="build-box")
        self.assertEqual((gate["status"], gate["exitCode"], gate["host"]), ("fail", 3, "build-box"))
        self.assertIn("new-gate", gate["summary"])


class TestLostContact(HostsTestCase):
    def test_answer_lost_after_the_start_the_run_goes_on(self) -> None:
        self.set_mode("lose-reply:start")
        run = self.dispatch(mock_duration=0.5)
        self.assertEqual((run["status"], run["remote"]["confirmed"]), ("starting", 0))
        self.set_mode("ok")
        done = self.finish(run)
        self.assertEqual((done["status"], bool(done["remote"]["pulled_at"])), ("done", True))
        self.assertEqual(len(self.box_store().list_runs()), 1)

    def test_answer_lost_after_a_steer_the_turn_is_still_followed(self) -> None:
        run = self.finish(self.dispatch())
        self.set_mode("lose-reply:steer")
        with self.assertRaisesRegex(remote.RemoteError, "may have arrived"):
            hosts.steer(self.store, run["run_id"], "more")
        self.set_mode("ok")
        done = self.finish(run)
        self.assertIn("steered", done["summary"])
        self.assertTrue(done["remote"]["pulled_at"])

    def test_a_dispatch_that_never_arrived_is_closed_and_cannot_start_later(self) -> None:
        real = remote.call

        def cut_before_start(host, op, **kw):
            if op == "start":
                raise remote.RemoteError(host.name, "lost", "the ssh connection was lost")
            return real(host, op, **kw)

        with unittest.mock.patch("orch.hosts.call", cut_before_start):
            run = self.dispatch()
        done = self.finish(run)
        self.assertEqual(done["status"], "failed")
        self.assertIn("never arrived", done["error"])
        row = {k: done[k] for k in ("run_id", "repo", "branch", "title", "provider", "model", "effort", "mode", "isolation")}
        with self.assertRaisesRegex(remote.RemoteError, "given up"):
            real(remote.get_host("build-box"), "start", row=row, spec={}, sha=done["remote"]["base_sha"], mirror=done["remote"]["mirror"])

    def test_sleeping_host_is_shown_unreachable_and_its_run_never_fails(self) -> None:
        run = self.dispatch(mock_duration=8)
        self.wait_for(lambda: self.run_status(run) == "running")
        self.set_mode("timeout")
        started = time.monotonic()
        hosts.refresh(self.store, wait=1.5)
        snap = self.store.grouped_snapshot()
        self.assertLess(time.monotonic() - started, 1.0, "a listing waited for the network")
        shown = self.wait_for(
            lambda: (text := render_terminal_table(self.store.grouped_snapshot())) and "UNREACHABLE" in text and text, 40
        )
        self.assertIn("last contact", shown)
        self.assertIn("last known state", shown)
        self.assertNotIn("192.0.2.7", shown + json.dumps(self.store.host_states()))
        cur = self.store.get_run(run["run_id"])
        assert cur is not None
        self.assertEqual((cur["status"], cur["stale"], cur["error"]), ("running", False, ""))
        self.assertEqual(snap["groups"][0]["host"], "build-box")
        # It worked on without us and tells us so when it is back.
        self.wait_for(lambda: self.box_store().get_run(run["run_id"])["status"] == "done")
        self.set_mode("ok")
        done = self.finish(run, timeout=60)
        self.assertEqual((done["status"], bool(done["remote"]["pulled_at"])), ("done", True))

    def test_a_listing_after_a_restart_of_this_machine_waits_only_a_moment(self) -> None:
        run = self.dispatch(mock_duration=30)
        self.wait_for(lambda: self.run_status(run) == "running")
        self.set_mode("hang")
        lock = self.orch_home / "locks" / "follow-build-box.lock"
        os.kill(int(lock.read_text()), 9)
        self.wait_for(lambda: hosts._is_free(lock))
        started = time.monotonic()
        hosts.refresh(self.store, wait=1.0)
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertEqual(self.run_status(run), "running")

    def test_connection_lost_during_a_pull_leaves_no_half_workspace(self) -> None:
        run = self.dispatch()
        done = self.finish(run)
        shutil.rmtree(done["workspace_path"])
        self.set_mode("lose-reply:snapshot")
        with self.assertRaises(remote.RemoteError):
            hosts.pull(self.store, run["run_id"])
        self.set_mode("ok")
        real = hosts.git_over_ssh

        def cut(host, repo, *args, **kw):
            real(host, repo, *args, **kw)
            raise remote.RemoteError(host.name, "lost", "the ssh connection was lost")

        with unittest.mock.patch("orch.hosts.git_over_ssh", cut), self.assertRaises(remote.RemoteError):
            hosts.pull(self.store, run["run_id"])
        self.assertEqual(list((self.orch_home / "workspaces").iterdir()), [])
        hosts.pull(self.store, run["run_id"])
        self.assertTrue(Path(done["workspace_path"]).is_dir())

    def test_rebooted_host_reports_the_run_as_failed_and_it_can_be_steered(self) -> None:
        run = self.dispatch(mock_duration=60)
        there = self.wait_for(lambda: (r := self.box_store().get_run(run["run_id"])) and r["pid"] and r)
        spec_path = self.box_home() / "orch home" / "runs" / run["run_id"] / "spec.json"
        spec = json.loads(spec_path.read_text())
        spec["hosted"]["boot"] = "an-earlier-boot"
        spec["mock_duration"] = 0.1
        spec_path.write_text(json.dumps(spec))
        ps = subprocess.run(ps_command("pid", "command", flags="-axww"), capture_output=True, text=True, check=True).stdout
        supervisor = next(int(ln.split()[0]) for ln in ps.splitlines() if str(spec_path) in ln)
        os.kill(supervisor, 9)
        done = self.finish(run)
        self.assertEqual(done["status"], "failed")
        self.assertIn("the machine restarted", done["error"])
        self.assertFalse(alive(there["pid"]))
        self.assertEqual(hosts.steer(self.store, run["run_id"], "go on")["status"], "done")


class TestProcessList(unittest.TestCase):
    def test_every_column_has_its_own_option(self) -> None:
        # macOS takes the rest of the argument after the first "=" as a header text.
        self.assertEqual(ps_command("pid", "ppid"), ["ps", "-ax", "-o", "pid=", "-o", "ppid="])
        me = snapshot()[os.getpid()]
        self.assertEqual((me.ppid, me.pgid), (os.getppid(), os.getpgrp()))
        self.assertGreater(me.rss, 1024**2)
        self.assertRegex(me.started, r"^\w{3} \w{3} +\d+ \d\d:\d\d:\d\d \d{4}$")


class TestCancel(HostsTestCase):
    def test_cancel_ends_the_whole_tree(self) -> None:
        self.give_claude()
        for prompt in ("plain", "ORPHAN"):
            with self.subTest(prompt=prompt):
                (self.box_home() / "child.pid").unlink(missing_ok=True)
                run = self.dispatch(provider="claude", prompt=prompt)
                child = self.child_pid()
                # The agent writes child.pid before the supervisor has stored the agent's own pid.
                there = self.wait_for(lambda: (r := self.box_store().get_run(run["run_id"])) and r["pid"] and r)
                self.assertEqual(there["metrics"]["containment"], "orch-watch")
                self.assertTrue(alive(child) and alive(there["pid"]))
                res = hosts.cancel(self.store, run["run_id"])
                self.assertEqual(res["status"], "cancelled")
                self.assertFalse(alive(child) or alive(there["pid"]))
                time.sleep(0.3)
                self.assertEqual(self.box_store().get_run(run["run_id"])["status"], "cancelled")
                with self.assertRaisesRegex(ValueError, "already finished"):
                    hosts.cancel(self.store, run["run_id"])

    def test_cancel_right_after_the_dispatch_never_lets_the_agent_start(self) -> None:
        self.give_claude()
        run = self.dispatch(provider="claude")
        self.assertEqual(hosts.cancel(self.store, run["run_id"])["status"], "cancelled")
        time.sleep(1)
        self.assertEqual(self.box_store().get_run(run["run_id"])["status"], "cancelled")
        path = self.box_home() / "child.pid"
        self.assertFalse(path.exists() and alive(int(path.read_text())))

    def test_cancel_while_the_dispatch_is_on_its_way(self) -> None:
        self.give_claude()
        real = remote.call
        result: list[dict] = []

        def cancel_meanwhile(host, op, **kw):
            if op == "start":
                run_id = kw["row"]["run_id"]
                thread = threading.Thread(target=lambda: result.append(hosts.cancel(self.store, run_id)))
                thread.start()
                self.addCleanup(thread.join)
                self.wait_for(lambda: self.store.get_run(run_id)["remote"]["cancel_requested"])
            return real(host, op, **kw)

        with unittest.mock.patch("orch.hosts.call", cancel_meanwhile):
            run = self.dispatch(provider="claude")
            self.wait_for(lambda: result)
        self.assertEqual(result[0]["status"], "cancelled")
        self.assertEqual(self.box_store().get_run(run["run_id"])["status"], "cancelled")
        path = self.box_home() / "child.pid"
        self.assertFalse(path.exists() and alive(int(path.read_text())))

    def test_cancel_for_a_silent_host_is_saved_and_delivered(self) -> None:
        self.give_claude()
        run = self.dispatch(provider="claude")
        child = self.child_pid()
        self.wait_for(lambda: self.run_status(run) == "running")
        self.set_mode("timeout")
        with self.assertRaisesRegex(remote.RemoteError, "NOT stopped yet"):
            hosts.cancel(self.store, run["run_id"])
        self.assertEqual(self.run_status(run), "running")
        self.assertTrue(alive(child))
        self.assertIn("cancel is saved", render_terminal_table(self.store.grouped_snapshot()))
        self.set_mode("ok")
        self.wait_for(lambda: self.run_status(run) == "cancelled", 40)
        self.assertFalse(alive(child))

    def test_memory_over_the_limit_stops_the_run(self) -> None:
        self.give_claude()
        self.configure(memory_limits={"solo": ["100M", "200M"]})
        run = self.dispatch(provider="claude", prompt="EAT_MEMORY")
        child = self.child_pid()
        done = self.finish(run)
        self.assertEqual(done["status"], "failed")
        self.assertIn("memory limit", done["error"])
        self.assertFalse(alive(child))


class TestExec(HostsTestCase):
    def exec(self, *argv: str, sha: str | None = None, timeout: float = 60) -> tuple[int, str, bytes, bytes]:
        got: dict[str, bytes] = {"o": b"", "e": b""}

        def keep(kind: str, data: bytes) -> None:
            got[kind] += data

        code, note = hosts.exec_on(
            self.store, remote.get_host("build-box"), self.repo, sha or git(self.repo, "rev-parse", "HEAD"), list(argv),
            timeout=timeout, out=keep,
        )
        return code, note, got["o"], got["e"]

    def leftovers(self) -> list[Path]:
        home = self.box_home() / "orch home"
        return [*(home / "workspaces").glob("*"), *(home / "locks" / "exec").glob("*")]

    def test_exit_codes_output_and_quoting(self) -> None:
        self.assertEqual(self.exec("sh", "tools/gate.sh")[:3], (0, "", b"gate-ok\n"))
        code, _, out, err = self.exec("sh", "-c", 'printf "%s|" "$@"; printf \'\\377\\000\' >&2; exit 7', "sh", NASTY, "", "a b", "--")
        self.assertEqual((code, out, err), (7, f"{NASTY}||a b|--|".encode(), b"\xff\x00"))
        self.assertEqual(self.exec("sh", "-c", "kill -9 $$")[0], 137)
        self.assertEqual(self.exec("sh", "-c", "exit 255")[0], 255)
        code, _, _, err = self.exec("no such command")
        self.assertEqual(code, 127)
        self.assertIn(b"no such command", err)
        code, note, _, _ = self.exec("sleep", "60", timeout=1)
        self.assertEqual(code, 124)
        self.assertIn("time limit", note)
        self.assertEqual(self.leftovers(), [])

    def test_it_runs_the_given_commit_in_a_clean_clone(self) -> None:
        old = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "README.md").write_text("newer\n")
        git(self.repo, "commit", "-qam", "newer")
        (self.repo / "README.md").write_text("dirty\n")
        self.assertEqual(self.exec("cat", "README.md", sha=old)[2], b"# Sample\n")
        self.assertEqual(self.exec("cat", "README.md")[2], b"newer\n")
        self.assertEqual(self.exec("git", "status", "--short")[2], b"")
        # The command does not see orch's own environment (a gate of orch itself must test its own code).
        self.assertEqual(self.exec("sh", "-c", 'echo "$PYTHONPATH$ORCH_HOME"')[2], b"\n")

    def test_a_lost_connection_stops_the_command_and_cleans_up(self) -> None:
        pid_file = self.box_home() / "exec.pid"
        failure: list[BaseException] = []

        def run() -> None:
            try:
                self.exec("sh", "-c", f"sleep 100 & echo $! > '{pid_file}'; wait")
            except BaseException as exc:
                failure.append(exc)

        thread = threading.Thread(target=run)
        thread.start()
        self.wait_for(lambda: pid_file.exists() and pid_file.read_text().strip())
        self.assertEqual(hosts.overview(self.store)[0]["activeRuns"], 1)
        self.set_mode("cut")
        thread.join(20)
        self.assertIsInstance(failure[0], remote.RemoteError)
        self.wait_for(lambda: not alive(int(pid_file.read_text())))
        self.wait_for(lambda: not self.leftovers())

    def test_command_line_passes_the_exit_code_through(self) -> None:
        import contextlib
        import io

        from orch.cli import main

        base = ["exec", "--host", "build-box", "--repo", str(self.repo), "--commit", "main", "--"]
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main([*base, "sh", "-c", "exit 5", "--", "--host"]), 5)
            self.set_mode("changed-key")
            self.assertEqual(main([*base, "true"]), 255)
            self.assertIn("CHANGED", err.getvalue())
            self.assertEqual(main(["exec", "--host", "nowhere", "--repo", str(self.repo), "--", "true"]), 1)


if __name__ == "__main__":
    unittest.main()
