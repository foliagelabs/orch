"""Follow-ups (`orch steer`): when a turn counts as answered. Offline, with a small fake CLI process."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any
import unittest
from unittest import mock

from _support import HermeticTestCase, make_temp_repo

from orch import supervisor
from orch.cli import main
from orch.mcp_server import TOOLS, handle_request
from orch.store import Store
from orch.supervisor import cancel_run, dispatch_background, run_worker_from_spec, steer_run

# Plays a script: ["emit", event], ["sleep", seconds], ["touch", path], ["exit", code].
FAKE_CLI = """
import json, sys, time
for step, value in json.loads(sys.argv[1]):
    if step == "emit":
        print(json.dumps(value), flush=True)
    elif step == "sleep":
        time.sleep(value)
    elif step == "touch":
        open(value, "w").close()
    elif step == "exit":
        sys.exit(value)
"""

INIT = ["emit", {"type": "system", "subtype": "init", "session_id": "s-1", "model": "claude-test"}]
LINGER = ["sleep", 60]


def said(text: str, model: str = "claude-test") -> list:
    return ["emit", {"type": "assistant", "message": {"model": model, "content": [{"type": "text", "text": text}]}}]


def used_tool() -> list:
    block = {"type": "tool_use", "id": "t-1", "name": "Bash", "input": {"command": "true"}}
    return ["emit", {"type": "assistant", "message": {"content": [block]}}]


def result(text: str, *, origin: str = "", ok: bool = True) -> list:
    event: dict[str, Any] = {"type": "result", "subtype": "success", "is_error": not ok, "result": text, "session_id": "s-1"}
    if origin:
        event["origin"] = {"kind": origin}
    return ["emit", event]


# The CLI's own turn about background tasks that the earlier process left behind.
NOTIFICATION_TURN = [INIT, result("", origin="task-notification")]


class FollowUpCase(HermeticTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store = Store(self.orch_home)
        which = mock.patch("orch.supervisor.shutil.which", return_value=None)  # plain process groups
        which.start()
        self.addCleanup(which.stop)

    def finished_run(self, provider: str = "claude", run_id: str = "app-run-1", **spec: Any) -> str:
        workspace = self.base / f"ws-{run_id}"
        workspace.mkdir()
        self.store.create_run(
            run_id=run_id,
            repo="app",
            repo_path="/workspace/acme/app",
            workspace_path=str(workspace),
            branch=f"orch/{run_id}",
            title="Parser hardening",
            provider=provider,
            model="test-model",
            effort="high",
            mode="solo",
            isolation="dev",
            operator="alice",
            host="dev-workstation",
        )
        self.store.update_run(run_id, status="done", session_id="s-1", summary="first answer")
        full = {
            "run_id": run_id,
            "provider": provider,
            "mode": "solo",
            "prompt": "first prompt",
            "workspace_path": str(workspace),
            "timeout_sec": 30,
            "auto_push": False,
            **spec,
        }
        spec_path = self.orch_home / "runs" / run_id / "spec.json"
        spec_path.parent.mkdir(parents=True)
        spec_path.write_text(json.dumps(full))
        return run_id

    def fake_cli(self, *steps: list) -> Any:
        argv = [sys.executable, "-c", FAKE_CLI, json.dumps(steps)]
        return mock.patch("orch.supervisor.build_command", return_value=(argv, {}))

    def steer(self, run_id: str, *steps: list, **kwargs: Any) -> tuple[dict[str, Any], float]:
        started = time.monotonic()
        with self.fake_cli(*steps):
            run = steer_run(self.store, run_id, "Fix the last test", **kwargs)
        return run, time.monotonic() - started


class TestLostFollowUp(FollowUpCase):
    def test_a_notification_turn_does_not_end_the_follow_up(self) -> None:
        finished = self.base / "real-turn-finished"
        run, _ = self.steer(
            self.finished_run(),
            *NOTIFICATION_TURN,
            ["sleep", 0.5],
            INIT,
            said("Working on it"),
            ["sleep", 1.0],
            result("The real answer"),
            ["touch", str(finished)],
        )
        self.assertEqual((run["status"], run["summary"], run["error"]), ("done-unverified", "The real answer", ""))
        self.assertTrue(finished.exists(), "the real turn was killed")

    def test_both_turns_in_one_write(self) -> None:
        run, _ = self.steer(self.finished_run(), *NOTIFICATION_TURN, INIT, result("The real answer"))
        self.assertEqual((run["status"], run["summary"]), ("done-unverified", "The real answer"))

    def test_an_older_cli_that_names_no_origin(self) -> None:
        run, _ = self.steer(
            self.finished_run(),
            INIT,
            said("Nothing to do.", model="<synthetic>"),
            result(""),
            ["sleep", 0.7],
            INIT,
            result("The real answer"),
        )
        self.assertEqual((run["status"], run["summary"]), ("done-unverified", "The real answer"))

    def test_a_notification_after_the_answer_does_not_replace_it(self) -> None:
        run, _ = self.steer(
            self.finished_run(),
            INIT,
            result("The real answer"),
            ["sleep", 0.3],
            INIT,
            said("The dev server stopped."),
            result("The dev server stopped.", origin="task-notification"),
        )
        self.assertEqual((run["status"], run["summary"]), ("done-unverified", "The real answer"))

    def test_a_subagent_message_after_the_answer_is_not_a_new_turn(self) -> None:
        late = ["emit", {"type": "assistant", "parent_tool_use_id": "t-9", "message": {"content": []}}]
        with mock.patch.object(supervisor, "RESULT_GRACE", 0.5):
            run, _ = self.steer(self.finished_run(), INIT, result("The real answer"), late, LINGER)
        self.assertEqual((run["status"], run["summary"]), ("done-unverified", "The real answer"))


class TestEndOfTheTurn(FollowUpCase):
    def test_no_delay_when_the_process_ends_by_itself(self) -> None:
        with mock.patch.object(supervisor, "RESULT_GRACE", 20.0):
            run, elapsed = self.steer(self.finished_run(), INIT, result("Done"))
        self.assertEqual(run["status"], "done-unverified")
        self.assertLess(elapsed, 8.0)

    def test_a_lingering_process_is_ended_after_the_grace_time(self) -> None:
        with mock.patch.object(supervisor, "RESULT_GRACE", 1.0):
            run, elapsed = self.steer(self.finished_run(), INIT, result("Done"), LINGER)
        self.assertEqual((run["status"], run["summary"]), ("done-unverified", "Done"))
        self.assertGreaterEqual(elapsed, 1.0)
        self.assertLess(elapsed, 12.0)
        with self.assertRaises(ProcessLookupError):  # ended and reaped
            os.killpg(run["pgid"], 0)

    def test_first_turns_and_other_providers_get_no_grace_time(self) -> None:
        codex = [["emit", {"type": "item.completed", "item": {"type": "agent_message", "text": "Done"}}],
                 ["emit", {"type": "turn.completed"}], LINGER]
        agy = [["emit", {"event": "result", "result": {"status": "SUCCESS", "response": "Done"}}], LINGER]
        with mock.patch.object(supervisor, "RESULT_GRACE", 40.0):
            for provider, steps in (("codex", codex), ("agy", agy)):
                with self.subTest(provider=provider):
                    run, elapsed = self.steer(self.finished_run(provider, f"app-{provider}"), *steps)
                    self.assertEqual((run["status"], run["summary"]), ("done-unverified", "Done"))
                    self.assertLess(elapsed, 15.0)
            with self.subTest("first claude turn"), self.fake_cli(INIT, result("Done"), LINGER):
                run_id = self.finished_run(run_id="app-first")
                spec = json.loads((self.orch_home / "runs" / run_id / "spec.json").read_text())
                started = time.monotonic()
                run = run_worker_from_spec(self.store, spec)
                self.assertEqual((run["status"], run["summary"]), ("done-unverified", "Done"))
                self.assertLess(time.monotonic() - started, 15.0)

    def test_cancel_during_the_grace_time(self) -> None:
        waiting = self.base / "waiting"
        run_id = self.finished_run()

        def cancel() -> None:
            until = time.monotonic() + 15
            while not waiting.exists() and time.monotonic() < until:
                time.sleep(0.02)
            time.sleep(0.4)  # let the supervisor read the result
            cancel_run(self.store, run_id)

        canceller = threading.Thread(target=cancel)
        canceller.start()
        with mock.patch.object(supervisor, "RESULT_GRACE", 40.0):
            run, elapsed = self.steer(run_id, INIT, result("Done"), ["touch", str(waiting)], LINGER)
        canceller.join()
        self.assertEqual(run["status"], "cancelled")
        self.assertLess(elapsed, 20.0)

    def test_deadline_during_the_grace_time(self) -> None:
        with mock.patch.object(supervisor, "RESULT_GRACE", 40.0):
            with self.subTest("the answer is there: it counts, as it always did"):
                run, elapsed = self.steer(self.finished_run(run_id="app-a", timeout_sec=1), INIT, result("Done"), LINGER)
                self.assertEqual((run["status"], run["summary"]), ("done-unverified", "Done"))
                self.assertLess(elapsed, 15.0)
            with self.subTest("only the notification was answered"):
                run, elapsed = self.steer(self.finished_run(run_id="app-b", timeout_sec=1), *NOTIFICATION_TURN, LINGER)
                self.assertEqual((run["status"], run["error"]), ("deadline", "exceeded 1s deadline"))
                self.assertLess(elapsed, 15.0)


class TestUnanswered(FollowUpCase):
    def check(self, provider: str, name: str, status: str, *steps: list) -> None:
        with self.subTest(provider=provider, case=name):
            run, _ = self.steer(self.finished_run(provider, f"{provider}-{name}"), *steps)
            error = supervisor.UNANSWERED if status == "failed" else ""
            self.assertEqual((run["status"], run["error"]), (status, error))

    def test_claude(self) -> None:
        self.assertEqual(supervisor.UNANSWERED, "The follow-up was not answered; send it again.")
        self.check("claude", "only-notification", "failed", *NOTIFICATION_TURN)
        self.check("claude", "real-turn-cut-off", "failed", *NOTIFICATION_TURN, INIT)
        self.check("claude", "empty", "failed", INIT, result(""))
        self.check("claude", "text-of-the-cli", "failed", INIT, said("Nothing to do.", "<synthetic>"), result(""))
        self.check("claude", "short", "done-unverified", INIT, result("OK"))
        self.check("claude", "only-tool", "done-unverified", INIT, used_tool(), result(""))
        late = [INIT, result("The dev server stopped.", origin="task-notification")]
        self.check("claude", "only-tool-then-notification", "done-unverified", INIT, used_tool(), result(""), *late)
        self.check("claude", "no-event-before-the-answer", "done-unverified", *NOTIFICATION_TURN, result("OK"))

    def test_claude_that_lingers_without_an_answer(self) -> None:
        with mock.patch.object(supervisor, "MESSAGE_GRACE", 0.5):
            self.check("claude", "lingers", "failed", *NOTIFICATION_TURN, LINGER)

    def test_codex(self) -> None:
        def item(**fields: Any) -> list:
            return ["emit", {"type": "item.completed", "item": fields}]

        end = ["emit", {"type": "turn.completed"}]
        self.check("codex", "empty", "failed", end)
        self.check("codex", "only-reasoning", "failed", item(type="reasoning", text="Hm"), end)
        self.check("codex", "short", "done-unverified", item(type="agent_message", text="OK"), end)
        self.check("codex", "only-command", "done-unverified", item(type="command_execution", command="true"), end)

    def test_agy(self) -> None:
        def end(text: str) -> list:
            return ["emit", {"event": "result", "result": {"status": "SUCCESS", "response": text}}]

        tool = ["emit", {"event": "step_update", "step_update": {"tool_name": "run_command", "state": "DONE"}}]
        self.check("agy", "empty", "failed", end(""))
        self.check("agy", "short", "done-unverified", end("OK"))
        self.check("agy", "only-tool", "done-unverified", tool, end(""))

    def test_an_error_keeps_its_own_words(self) -> None:
        run, _ = self.steer(self.finished_run(), INIT, result("usage limit reached", ok=False))
        self.assertEqual((run["status"], run["error"]), ("failed", "quota"))

    def test_a_first_turn_without_text_stays_done(self) -> None:
        run_id = self.finished_run()
        spec = json.loads(Path(self.orch_home / "runs" / run_id / "spec.json").read_text())
        with self.fake_cli(INIT, result("")):
            self.assertEqual(run_worker_from_spec(self.store, spec)["status"], "done-unverified")


class TestReporting(FollowUpCase):
    def reports(self, name: str, *, setting: bool, **spec: Any) -> bool:
        """Does a follow-up of a run with this spec send its state while the setting has this value?"""
        self.write_config({"auto_push": setting})
        run_id = self.finished_run(run_id=f"app-{name}", **spec)
        with mock.patch("orch.supervisor.push_run_best_effort") as push, mock.patch(
            "orch.supervisor.push_usage_best_effort"
        ):
            self.steer(run_id, INIT, result("Done"))
        return push.called

    def test_which_follow_ups_report(self) -> None:
        cases = [
            # name, auto_push, chosen at dispatch (None: an old spec), setting now, reports
            ("chosen-on", True, True, False, True),
            ("chosen-off", False, True, True, False),
            ("setting-was-off", False, False, True, True),
            ("setting-was-on", True, False, False, False),
            ("setting-still-on", True, False, True, True),
            ("old-off-now-on", False, None, True, True),
            ("old-off-now-off", False, None, False, False),
            ("old-on-now-off", True, None, False, True),
        ]
        for name, value, explicit, now, expected in cases:
            with self.subTest(name):
                spec = {"auto_push": value, **({} if explicit is None else {"auto_push_explicit": explicit})}
                self.assertEqual(self.reports(name, setting=now, **spec), expected)

    def test_dispatch_stores_where_the_choice_came_from(self) -> None:
        repo = make_temp_repo(self.base)
        self.write_config({"auto_push": True})
        cases = [(None, (True, False)), (True, (True, True)), (False, (False, True))]
        with mock.patch("orch.supervisor.subprocess.run", side_effect=self.no_worker):
            for choice, expected in cases:
                with self.subTest(choice=choice):
                    run = dispatch_background(
                        self.store, repo=str(repo), provider="mock", title="t", prompt="p", auto_push=choice
                    )
                    spec = json.loads((self.orch_home / "runs" / run["run_id"] / "spec.json").read_text())
                    self.assertEqual((spec["auto_push"], spec["auto_push_explicit"]), expected)

    _real_run = staticmethod(subprocess.run)

    def no_worker(self, argv: list[str], *args: Any, **kwargs: Any) -> Any:
        """Everything as usual (git), but the detached supervisor is not started."""
        if "orch.supervisor" in argv:
            return subprocess.CompletedProcess(argv, 0)
        return self._real_run(argv, *args, **kwargs)


class TestTitle(FollowUpCase):
    def by_cli(self, run_id: str, *title: str) -> tuple[int, str]:
        """(exit code, what was printed)."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), self.fake_cli(INIT, result("Done")):
            code = main(["steer", run_id, "Fix the last test", *(f"--title={t}" for t in title)])
        return code, out.getvalue()

    def by_mcp(self, run_id: str, **title: Any) -> tuple[bool, str]:
        """(isError, text of the reply)."""
        arguments = {"run_id": run_id, "message": "Fix the last test", **title}
        params = {"name": "orch_steer", "arguments": arguments}
        with self.fake_cli(INIT, result("Done")):
            reply = handle_request(self.store, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
        assert reply is not None
        return reply["result"]["isError"], reply["result"]["content"][0]["text"]

    def title_events(self, run_id: str) -> list[str]:
        return [e["message"] for e in self.store.list_events(run_id) if e["kind"] == "title"]

    def check_changed(self, run_id: str, doc: dict[str, Any]) -> None:
        self.assertEqual((doc["title"], doc["status"]), ("Parser fuzzing", "done-unverified"))
        run = self.store.get_run(run_id)
        assert run is not None
        self.assertEqual(run["title"], "Parser fuzzing")
        self.assertEqual(self.title_events(run_id), ['Title changed from "Parser hardening" to "Parser fuzzing"'])

    def check_untouched(self, run_id: str, summary: str) -> None:
        run = self.store.get_run(run_id)
        assert run is not None
        self.assertEqual((run["title"], run["summary"]), ("Parser hardening", summary))
        self.assertEqual(self.title_events(run_id), [])

    def test_set(self) -> None:
        code, printed = self.by_cli(self.finished_run(run_id="app-cli"), "  Parser fuzzing ")
        self.assertEqual(code, 0)
        self.check_changed("app-cli", json.loads(printed))
        is_error, text = self.by_mcp(self.finished_run(run_id="app-mcp"), title="Parser fuzzing")
        self.assertFalse(is_error)
        self.check_changed("app-mcp", json.loads(text))

    def test_an_empty_title_is_refused_before_anything_starts(self) -> None:
        for number, title in enumerate(("", "  ")):
            with self.subTest(title=title):
                code, printed = self.by_cli(self.finished_run(run_id=f"app-cli-{number}"), title)
                self.assertNotEqual(code, 0)
                self.assertIn("title is empty", printed)
                self.check_untouched(f"app-cli-{number}", "first answer")
                is_error, text = self.by_mcp(self.finished_run(run_id=f"app-mcp-{number}"), title=title)
                self.assertTrue(is_error)
                self.assertIn("title is empty", text)
                self.check_untouched(f"app-mcp-{number}", "first answer")

    def test_without_a_title_nothing_changes(self) -> None:
        self.assertEqual(self.by_cli(self.finished_run(run_id="app-cli"))[0], 0)
        self.check_untouched("app-cli", "Done")
        self.assertFalse(self.by_mcp(self.finished_run(run_id="app-mcp"))[0])
        self.check_untouched("app-mcp", "Done")

    def test_the_mcp_tool_offers_the_title(self) -> None:
        schema = next(t for t in TOOLS if t["name"] == "orch_steer")["inputSchema"]
        self.assertIn("title", schema["properties"])
        self.assertNotIn("title", schema["required"])


if __name__ == "__main__":
    unittest.main()
