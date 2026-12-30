"""An exit code completes a turn. Only a passing gate verifies it."""

import sys
from unittest import mock

from _support import HermeticTestCase, make_temp_repo
from orch.mcp_server import handle_tool
from orch.store import Store
from orch.supervisor import verify_run


class TestVerify(HermeticTestCase):
    def setUp(self):
        super().setUp()
        self.store = Store()
        self.ws = make_temp_repo(self.base)
        self.store.create_run(run_id="test", repo="app", repo_path="", workspace_path=str(self.ws),
                              branch="orch/test", title="test", provider="mock", model="mock",
                              effort="", mode="solo", isolation="dev")
        self.store.update_run("test", status="done-unverified")

    def tool(self, name):
        return handle_tool(self.store, "orch_" + name, {"run_id": "test"})

    def test_mcp_status_inspect_gate_and_failed_recheck(self):
        self.assertEqual(self.tool("status")["status"], "done-unverified")
        self.assertEqual(self.tool("inspect")["run"]["status"], "done-unverified")
        self.write_config({"auto_push": True})
        with mock.patch("orch.supervisor.push_run_best_effort") as push:
            gate = self.tool("verify")
            push.assert_called_once_with(self.store, "test")
            self.assertEqual(gate["head"][:7], self.tool("inspect")["workspace"]["head"][:7])
            self.assertEqual(self.tool("inspect")["run"]["status"], "done")
            failed = verify_run(self.store, "test", [sys.executable, "-c", "raise SystemExit(2)"])
            self.assertEqual(failed["status"], "fail")
            self.assertEqual(self.tool("status")["status"], "done-unverified")

    def test_no_gate_or_missing_executable_cannot_verify(self):
        (self.ws / "tools/gate.sh").unlink()
        with self.assertRaisesRegex(ValueError, "Missing tools/gate.sh"):
            verify_run(self.store, "test")
        result = verify_run(self.store, "test", [str(self.base / "missing")])
        self.assertEqual(result["status"], "fail")
        self.assertEqual(self.tool("status")["status"], "done-unverified")

    def test_old_pass_not_shown_on_a_different_head(self):
        self.tool("verify")
        with mock.patch("orch.store.workspace_head", return_value="changed"):
            doc = self.tool("status")
            self.assertEqual((doc["status"], doc["gate"]["status"]), ("done-unverified", "stale"))

    def test_gate_cannot_promote_failure_or_active_turn(self):
        for status in ("failed", "cancelled", "deadline"):
            self.store.update_run("test", status=status)
            self.tool("verify")
            self.assertEqual(self.tool("status")["status"], status)
        self.store.update_run("test", status="running")
        with self.assertRaisesRegex(ValueError, "finish"):
            self.tool("verify")

    def test_head_changes_and_delayed_gate_cannot_promote(self):
        with mock.patch("orch.supervisor.workspace_head", side_effect=["a" * 40, "b" * 40]):
            self.assertEqual(self.tool("verify")["status"], "fail")
        run = self.store.get_run("test")
        self.assertEqual(run["status"], "done-unverified")
        self.store.update_run("test", status="running", gate={})
        with self.assertRaisesRegex(ValueError, "changed"):
            self.store.record_gate(run, {"status": "pass", "head": "a" * 40})
        self.assertEqual(self.tool("status")["gate"], {})
