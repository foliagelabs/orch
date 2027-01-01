"""Tiered verification: Tier 0 holds no build lock, CPU gates share two slots, and a gate that
another party posted to GitHub is recorded only when GitHub reports success for the exact commit."""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import fcntl
import io
import json
import subprocess
import sys
import threading
from unittest import mock

from _support import HermeticTestCase, make_temp_repo
from orch import workspace as workspace_module
from orch.cli import main
from orch.mcp_server import TOOLS, handle_tool
from orch.prune import prune_workspaces
from orch.store import Store
from orch.supervisor import gate_tier, record_status_run, verify_run
from orch.workspace import build_gate_lock, cpu_gate_lock, github_repo, verify_run_lock

REAL_RUN = subprocess.run
# Touch our marker, then pass only if the other gate's marker appears while we still run.
MEET = """import pathlib, sys, time
own, peer = (pathlib.Path(arg) for arg in sys.argv[1:])
own.touch()
end = time.monotonic() + 20
while not peer.exists():
    if time.monotonic() > end:
        sys.exit(1)
    time.sleep(0.02)
print("gate: PASS tier=1")
"""


# Touch our marker, wait for the order to go on, then leave with the exit code we were given.
HOLD = """import pathlib, sys, time
started, go_on = (pathlib.Path(arg) for arg in sys.argv[1:3])
started.touch()
end = time.monotonic() + 30
while not go_on.exists():
    if time.monotonic() > end:
        sys.exit(9)
    time.sleep(0.02)
print("gate: tier=2")
sys.exit(int(sys.argv[3]))
"""


class Waited(Exception):
    """Raised in place of a sleep: the caller found every slot held and began to wait."""


def say(text, stream="stdout"):
    return [sys.executable, "-c", f"import sys; sys.{stream}.write({text!r})"]


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


class TieredCase(HermeticTestCase):
    def setUp(self):
        super().setUp()
        self.store = Store()
        self.ws = self.add_run("test")
        self.held = ExitStack()
        self.addCleanup(self.held.close)

    def add_run(self, run_id):
        # Where a dispatched run has its clone, so `orch prune` sees these workspaces too.
        ws = make_temp_repo(self.store.root / "workspaces", name=run_id)
        self.store.create_run(run_id=run_id, repo="app", repo_path="", workspace_path=str(ws),
                              branch=f"orch/{run_id}", title=run_id, provider="mock", model="mock",
                              effort="", mode="solo", isolation="dev")
        self.store.update_run(run_id, status="done-unverified")
        return ws

    def hold_cpu_slots(self):
        return [self.held.enter_context(cpu_gate_lock(self.store.root, timeout=0)) for _ in range(2)]

    def run_doc(self, run_id="test"):
        return self.store.get_run(run_id)


class TestCpuGateLock(TieredCase):
    def test_two_slots_are_granted_and_a_third_is_blocked(self):
        locks = self.store.root / "locks"
        with cpu_gate_lock(self.store.root, timeout=0) as first:
            with cpu_gate_lock(self.store.root, timeout=0) as second:
                self.assertEqual({first, second}, {0, 1})
                self.assertEqual(sorted(p.name for p in locks.iterdir()), ["gate-slot-0.lock", "gate-slot-1.lock"])
                with self.assertRaises(TimeoutError):
                    with cpu_gate_lock(self.store.root, timeout=0):
                        self.fail("a third CPU gate got a slot")
            # One slot is free again, so the next gate enters at once.
            with cpu_gate_lock(self.store.root, timeout=0) as third:
                self.assertEqual(third, second)

    def test_default_is_two_slots(self):
        self.assertEqual(workspace_module.CPU_GATE_SLOTS, 2)
        self.assertEqual(self.hold_cpu_slots(), [0, 1])
        with self.assertRaises(TimeoutError):
            with cpu_gate_lock(self.store.root, timeout=0):
                self.fail("a third CPU gate got a slot")

    def test_waiter_takes_whichever_slot_frees_first(self):
        slots = ExitStack()
        self.addCleanup(slots.close)
        low = ExitStack()
        self.addCleanup(low.close)
        low.enter_context(cpu_gate_lock(self.store.root, timeout=0))
        slots.enter_context(cpu_gate_lock(self.store.root, timeout=0))
        naps = []

        def nap(seconds):
            naps.append(seconds)
            slots.close()  # slot 1 frees while slot 0 stays held

        with mock.patch("orch.workspace.time.sleep", side_effect=nap):
            with cpu_gate_lock(self.store.root) as slot:
                self.assertEqual(slot, 1)
        self.assertEqual(naps, [workspace_module.GATE_POLL_SEC])

    def test_gpu_slot_is_single_and_apart_from_the_cpu_slots(self):
        with build_gate_lock(self.store.root, slots=1) as gpu:
            self.assertEqual(gpu, 0)
            # A held GPU slot takes nothing from the CPU gates.
            self.assertEqual(self.hold_cpu_slots(), [0, 1])
            with (self.store.root / "locks" / "gate-0.lock").open("a") as other:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Both CPU slots are still held here and the GPU slot is granted all the same.
        with build_gate_lock(self.store.root, slots=1) as gpu:
            self.assertEqual(gpu, 0)


class TestTieredVerify(TieredCase):
    def test_tier0_runs_with_every_lock_held(self):
        self.hold_cpu_slots()
        self.held.enter_context(build_gate_lock(self.store.root, slots=1))
        with mock.patch("orch.workspace.time.sleep", side_effect=Waited), \
             mock.patch("orch.supervisor.cpu_gate_lock") as cpu, \
             mock.patch("orch.supervisor.build_gate_lock") as gpu:
            gate = verify_run(self.store, "test", tier=0)
            cpu.assert_not_called()
            gpu.assert_not_called()
        self.assertEqual((gate["status"], gate["tier"], gate["tierSource"]), ("pass", 0, "flag"))
        self.assertEqual(self.run_doc()["status"], "done")

    def test_tier1_tier2_and_unstated_wait_for_a_cpu_slot(self):
        self.hold_cpu_slots()
        for tier in (1, 2, None):
            with self.subTest(tier=tier), mock.patch("orch.workspace.time.sleep", side_effect=Waited):
                with self.assertRaises(Waited):
                    verify_run(self.store, "test", tier=tier)
                self.assertEqual(self.run_doc()["gate"], {})
                self.assertEqual(self.run_doc()["status"], "done-unverified")
        self.held.close()
        self.assertEqual(verify_run(self.store, "test", tier=1)["status"], "pass")

    def test_two_cpu_gates_run_at_the_same_time(self):
        self.add_run("peer")
        marks = {"test": self.base / "mark-test", "peer": self.base / "mark-peer"}
        results = {}

        def check(run_id, other, tier):
            command = [sys.executable, "-c", MEET, str(marks[run_id]), str(marks[other])]
            try:
                results[run_id] = verify_run(Store(), run_id, command, tier=tier)
            except Exception as exc:  # the assertion below shows it
                results[run_id] = {"status": repr(exc)}

        threads = [threading.Thread(target=check, args=("test", "peer", 1)),
                   threading.Thread(target=check, args=("peer", "test", 2))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        # One lock for the machine would run them one after the other, and neither would meet its peer.
        self.assertEqual({name: gate["status"] for name, gate in results.items()}, {"test": "pass", "peer": "pass"})
        self.assertEqual((self.run_doc("test")["status"], self.run_doc("peer")["status"]), ("done", "done"))

    def test_cpu_gate_does_not_wait_for_the_gpu_slot(self):
        self.held.enter_context(build_gate_lock(self.store.root, slots=1))
        with mock.patch("orch.workspace.time.sleep", side_effect=Waited):
            self.assertEqual(verify_run(self.store, "test", tier=2)["status"], "pass")

    def test_gpu_gate_holds_the_single_slot_and_a_cpu_slot(self):
        for tier, cpu_calls in ((2, 1), (None, 1), (0, 0)):
            with self.subTest(tier=tier), \
                 mock.patch("orch.supervisor.build_gate_lock", wraps=build_gate_lock) as gpu, \
                 mock.patch("orch.supervisor.cpu_gate_lock", wraps=cpu_gate_lock) as cpu:
                self.assertEqual(verify_run(self.store, "test", tier=tier, gpu=True)["status"], "pass")
                gpu.assert_called_once_with(self.store.root, slots=1)
                self.assertEqual(cpu.call_count, cpu_calls)
        with mock.patch("orch.supervisor.build_gate_lock") as gpu:
            verify_run(self.store, "test", tier=2)
            gpu.assert_not_called()

    def test_tier_and_tree_are_kept_in_gate_json(self):
        gate = verify_run(self.store, "test", tier=2)
        with self.store._connect() as conn:
            stored = json.loads(conn.execute("SELECT gate_json FROM runs WHERE run_id = 'test'").fetchone()[0])
        self.assertEqual(stored, gate)
        self.assertEqual(stored["head"], git(self.ws, "rev-parse", "HEAD"))
        self.assertEqual(stored["treeSha"], git(self.ws, "rev-parse", "HEAD^{tree}"))
        self.assertRegex(stored["treeSha"], "^[0-9a-f]{40}$")
        self.assertNotEqual(stored["treeSha"], stored["head"])
        self.assertEqual((stored["tier"], stored["tierSource"], stored["status"]), (2, "flag", "pass"))
        self.assertEqual(stored["command"], "sh tools/gate.sh")
        self.assertEqual(stored["summary"], "gate-ok")
        self.assertIsInstance(stored["seconds"], float)
        doc = self.store.to_dashboard_doc(self.run_doc())
        self.assertEqual((doc["gate"]["tier"], doc["gate"]["treeSha"]), (2, stored["treeSha"]))
        self.assertIn("tier 2", self.store.list_events("test")[-1]["message"])

    def test_running_gate_already_names_tier_and_tree(self):
        seen = []
        record = self.store.record_gate

        def spy(run, gate):
            seen.append(dict(gate))
            record(run, gate)

        with mock.patch.object(self.store, "record_gate", side_effect=spy):
            verify_run(self.store, "test", tier=1)
        self.assertEqual([gate["status"] for gate in seen], ["running", "pass"])
        self.assertEqual((seen[0]["tier"], seen[0]["treeSha"]), (1, git(self.ws, "rev-parse", "HEAD^{tree}")))

    def test_tier_is_read_from_the_gate_summary_line(self):
        for stated in (None, 2):
            with self.subTest(stated=stated):
                gate = verify_run(self.store, "test", say("step ok\ngate: PASS tier=1 steps=4\n"), tier=stated)
                self.assertEqual((gate["status"], gate["tier"], gate["tierSource"]), ("pass", 1, "gate"))
                self.assertEqual(self.run_doc()["gate"]["tier"], 1)
        # A failing gate still says which tier it ran.
        failed = verify_run(self.store, "test", [sys.executable, "-c", "print('gate: FAIL tier=2'); raise SystemExit(3)"])
        self.assertEqual((failed["status"], failed["exitCode"], failed["tier"]), ("fail", 3, 2))

    def test_tier_stays_unknown_when_nobody_states_it(self):
        for command in (None, say("gate: PASS tier=1\n", stream="stderr"), say("gate: PASS frontier=1\n")):
            with self.subTest(command=command):
                gate = verify_run(self.store, "test", command)
                self.assertEqual((gate["status"], gate["tier"], gate["tierSource"]), ("pass", None, ""))
        self.assertNotIn("tier", self.store.list_events("test")[-1]["message"])

    def test_gate_tier_needs_every_token_to_name_the_same_tier(self):
        for text, tier in (
            ("tier=0", 0),
            ("gate: PASS tier=1 head=abc", 1),
            ("GATE PASS (tier=2, 41s)", 2),
            ("shard 1 tier=2\nshard 2 tier=2\nsummary tier=2\n", 2),
            ("Gate: PASS Tier=1", 1),
            ("GATE PASS TIER=2", 2),
            ("tier = 1", None),
            ("frontier=1", None),
            ("multi-tier=1", None),
            ("gate.tier=1", None),
            ("usage: gate.sh [--tier=N]", None),
            ("no summary", None),
            ("", None),
            (None, None),
        ):
            with self.subTest(text=text):
                self.assertEqual(gate_tier(text), tier)
        for text in (
            "tier=2 then tier=9",
            "tier=9 then tier=2",
            "tier=1 tier=0",
            "tier=0 tier=1",
            "tier=0\nlater\nsummary tier=2\n",
            "TIER=2\ntier=0\n",
            "tier=3",
            "tier=12",
            "tier=1x",
            "tier=02",
            "tier=",
            "tier=-1",
            "tier=0 tier=",
        ):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "must name one tier of 0, 1 or 2"):
                gate_tier(text)

    def test_contradicting_tier_output_never_passes_as_tier0(self):
        # Every slot is held: a Tier 0 verify runs all the same, so it must not pass on heavier work.
        self.hold_cpu_slots()
        for output in ("gate: PASS tier=2 then tier=9\n", "gate: PASS tier=1 tier=0\n", "tier=0\ngate: PASS tier=2\n",
                       "tier=2\ngate: PASS tier=0\n", "gate: PASS TIER=2\n", "gate: PASS tier=9\n",
                       "gate: PASS tier=0 tier=\n"):
            with self.subTest(output=output):
                gate = verify_run(self.store, "test", say(output), tier=0)
                self.assertEqual((gate["status"], gate["exitCode"]), ("fail", 1))
                self.assertNotEqual((gate["tier"], gate["tierSource"]), (0, "gate"))
                self.assertEqual(self.run_doc()["status"], "done-unverified")
                self.assertEqual(self.run_doc()["gate"]["status"], "fail")
        self.assertIn("must name one tier", verify_run(self.store, "test", say("tier=2 then tier=9\n"), tier=0)["summary"])

    def test_contradicting_tier_output_fails_under_any_stated_tier(self):
        for tier in (None, 1, 2):
            with self.subTest(tier=tier):
                gate = verify_run(self.store, "test", say("gate: PASS tier=1 tier=0\n"), tier=tier)
                self.assertEqual((gate["status"], gate["tier"]), ("fail", tier))
                self.assertIn("tier=0, tier=1", gate["summary"])
                self.assertEqual(self.run_doc()["status"], "done-unverified")
        # A gate that failed by itself keeps its own last lines.
        own = verify_run(self.store, "test", [sys.executable, "-c", "print('tier=1 tier=0 broke'); raise SystemExit(4)"])
        self.assertEqual((own["status"], own["exitCode"], own["summary"]), ("fail", 4, "tier=1 tier=0 broke"))

    def test_cli_refuses_a_second_tier_that_names_another(self):
        for argv in (["--tier", "2", "--tier", "0"], ["--tier", "0", "--tier", "2"], ["--tier=1", "--tier=0"],
                     ["--tier", "0", "--command", "true", "--tier", "1"],
                     ["--record-status", "--repo", "acme/app", "--tier", "2", "--tier", "0"]):
            err = io.StringIO()
            with self.subTest(argv=argv), redirect_stderr(err), \
                 mock.patch("orch.cli.verify_run") as verify, mock.patch("orch.cli.record_status_run") as record:
                with self.assertRaises(SystemExit) as stop:
                    main(["verify", "test", *argv])
                self.assertEqual(stop.exception.code, 2)
                self.assertIn("conflicting --tier", err.getvalue())
                verify.assert_not_called()
                record.assert_not_called()
        self.assertEqual(self.run_doc()["gate"], {})
        with redirect_stdout(io.StringIO()), mock.patch("orch.cli.verify_run") as verify:
            verify.return_value = {"status": "pass"}
            self.assertEqual(main(["verify", "test", "--tier", "0", "--tier", "0"]), 0)
            verify.assert_called_once_with(mock.ANY, "test", command=None, tier=0, gpu=False)

    def test_tier0_is_refused_when_the_gate_reports_heavier_work(self):
        for reported in (1, 2):
            with self.subTest(reported=reported):
                gate = verify_run(self.store, "test", say(f"gate: PASS tier={reported}\n"), tier=0)
                self.assertEqual((gate["status"], gate["tier"], gate["tierSource"]), ("fail", reported, "gate"))
                self.assertIn("holds no build lock", gate["summary"])
                self.assertEqual(self.run_doc()["status"], "done-unverified")
        agreed = verify_run(self.store, "test", say("gate: PASS tier=0\n"), tier=0)
        self.assertEqual((agreed["status"], agreed["tier"], agreed["tierSource"]), ("pass", 0, "gate"))

    def test_unknown_tier_is_refused_before_anything_runs(self):
        for tier in (3, -1, True, "1", 1.0):
            with self.subTest(tier=tier), mock.patch("orch.supervisor.subprocess.run") as launched:
                with self.assertRaisesRegex(ValueError, "Tier must be 0, 1 or 2"):
                    verify_run(self.store, "test", tier=tier)
                with self.assertRaisesRegex(ValueError, "Tier must be 0, 1 or 2"):
                    record_status_run(self.store, "test", repo="acme/app", tier=tier)
                launched.assert_not_called()
        self.assertEqual(self.run_doc()["gate"], {})

    def test_moved_tree_fails_the_gate(self):
        with mock.patch("orch.supervisor.workspace_tree", side_effect=["a" * 40, "b" * 40]):
            gate = verify_run(self.store, "test", tier=0)
        self.assertEqual((gate["status"], gate["summary"]), ("fail", "Workspace HEAD changed during verification"))

    def test_cli_and_mcp_pass_tier_and_gpu(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["verify", "test", "--tier", "0"]), 0)
        self.assertEqual(json.loads(out.getvalue())["tier"], 0)
        with redirect_stdout(io.StringIO()), mock.patch("orch.cli.verify_run") as verify:
            verify.return_value = {"status": "pass"}
            main(["verify", "test", "--tier", "1", "--gpu", "--command", "true"])
            verify.assert_called_once_with(mock.ANY, "test", command=["true"], tier=1, gpu=True)
            main(["verify", "test"])
            verify.assert_called_with(mock.ANY, "test", command=None, tier=None, gpu=False)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["verify", "test", "--tier", "3"])
        self.assertEqual(handle_tool(self.store, "orch_verify", {"run_id": "test", "tier": 1})["tier"], 1)
        with mock.patch("orch.mcp_server.verify_run") as verify:
            handle_tool(self.store, "orch_verify", {"run_id": "test", "tier": 2, "gpu": True})
            verify.assert_called_once_with(self.store, "test", tier=2, gpu=True)
        schema = next(tool for tool in TOOLS if tool["name"] == "orch_verify")["inputSchema"]
        self.assertEqual(schema["properties"]["tier"]["enum"], [0, 1, 2])
        self.assertEqual(schema["required"], ["run_id"])


class TestOneVerifyPerRun(TieredCase):
    def setUp(self):
        super().setUp()
        self.started, self.go_on = self.base / "started", self.base / "go-on"
        self.first = {}

    def start_gate(self, exit_code, tier=2):
        """A gate on run `test` that stays running until `finish` lets it leave with `exit_code`."""
        command = [sys.executable, "-c", HOLD, str(self.started), str(self.go_on), str(exit_code)]

        def check():
            try:
                self.first.update(verify_run(Store(), "test", command, tier=tier))
            except Exception as exc:  # shown by the assertions on self.first
                self.first["error"] = repr(exc)

        self.thread = threading.Thread(target=check)
        self.thread.start()
        self.addCleanup(self.finish)
        for _ in range(1500):
            if self.started.exists() or not self.thread.is_alive():
                break
            self.thread.join(0.02)
        self.assertTrue(self.started.exists(), self.first)

    def finish(self):
        self.go_on.touch()
        self.thread.join(60)

    def prune_plan(self):
        return prune_workspaces(self.store, older_than_days=None, dry_run=True, force=True)

    def test_second_verify_cannot_write_over_a_running_gate(self):
        self.start_gate(exit_code=1)
        marker = self.run_doc()["gate"]
        self.assertEqual((marker["status"], marker["tier"]), ("running", 2))
        events = self.store.list_events("test")
        with mock.patch("orch.supervisor.subprocess.run") as launched:
            for tier in (1, 0, None):
                with self.subTest(tier=tier), self.assertRaisesRegex(ValueError, "Run test is being verified"):
                    verify_run(self.store, "test", tier=tier)
            with self.assertRaisesRegex(ValueError, "Run test is being verified"):
                record_status_run(self.store, "test", repo="acme/app")
            launched.assert_not_called()
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(main(["verify", "test", "--tier", "1"]), 1)
        self.assertIn("is being verified", err.getvalue())
        with self.assertRaisesRegex(ValueError, "is being verified"):
            handle_tool(self.store, "orch_verify", {"run_id": "test", "tier": 1})
        # The marker is still the first gate's, so prune keeps the workspace it runs in.
        self.assertEqual(self.run_doc()["gate"], marker)
        self.assertEqual(self.run_doc()["status"], "done-unverified")
        self.assertEqual(self.store.list_events("test"), events)
        plan = self.prune_plan()
        self.assertEqual(plan["pruned"], [])
        self.assertEqual([(item["runId"], item["reason"]) for item in plan["skipped"]],
                         [("test", "verification in progress")])
        # The first gate then fails, and its exit code is what the run keeps.
        self.finish()
        self.assertEqual((self.first.get("status"), self.first.get("exitCode")), ("fail", 1), self.first)
        self.assertEqual(self.run_doc()["gate"], self.first)
        self.assertEqual(self.run_doc()["status"], "done-unverified")
        # With that gate over, the run can be verified again.
        self.assertEqual(verify_run(self.store, "test", tier=1)["status"], "pass")
        self.assertEqual(self.run_doc()["status"], "done")

    def test_passing_first_gate_keeps_its_own_result(self):
        self.start_gate(exit_code=0)
        with self.assertRaisesRegex(ValueError, "is being verified"):
            verify_run(self.store, "test", [sys.executable, "-c", "raise SystemExit(5)"], tier=0)
        self.finish()
        self.assertEqual((self.first.get("status"), self.first.get("tier")), ("pass", 2), self.first)
        self.assertEqual(self.run_doc()["status"], "done")

    def test_other_runs_are_not_held_up(self):
        self.add_run("peer")
        self.start_gate(exit_code=0)
        self.assertEqual(verify_run(self.store, "peer", tier=1)["status"], "pass")
        with verify_run_lock(self.store.root, "third"):
            pass

    def test_verify_waiting_for_a_slot_already_holds_the_run(self):
        self.hold_cpu_slots()
        with verify_run_lock(self.store.root, "test"):
            # Refused at once, before any wait for a CPU slot.
            with mock.patch("orch.workspace.time.sleep", side_effect=Waited):
                with self.assertRaisesRegex(ValueError, "is being verified"):
                    verify_run(self.store, "test", tier=2)
        # While a verify waits for a slot, it holds the run: a second one is refused.
        seen = []

        def nap(_seconds):
            with self.assertRaisesRegex(ValueError, "is being verified"):
                record_status_run(self.store, "test", repo="acme/app")
            seen.append(self.run_doc()["gate"])
            self.held.close()

        with mock.patch("orch.workspace.time.sleep", side_effect=nap):
            self.assertEqual(verify_run(self.store, "test", tier=2)["status"], "pass")
        self.assertEqual(seen, [{}])

    def test_lock_is_released_when_verify_stops_early(self):
        (self.ws / "tools/gate.sh").unlink()
        with self.assertRaisesRegex(ValueError, "Missing tools/gate.sh"):
            verify_run(self.store, "test")
        with self.assertRaisesRegex(ValueError, "Expected OWNER/REPO"):
            record_status_run(self.store, "test", repo="acme")
        with verify_run_lock(self.store.root, "test"):
            with self.assertRaisesRegex(ValueError, "is being verified"):
                with verify_run_lock(self.store.root, "test"):
                    self.fail("two verifies hold one run")
        self.assertEqual(verify_run(self.store, "test", say("ok"))["status"], "pass")

    def test_unknown_or_unsafe_run_ids_take_no_lock(self):
        for run_id in ("missing", "../test", "a/b", "", ".", ".."):
            with self.subTest(run_id=run_id):
                with self.assertRaisesRegex(ValueError, "Unknown run_id"):
                    verify_run(self.store, run_id)
                with self.assertRaisesRegex(ValueError, "Unknown run_id"):
                    record_status_run(self.store, run_id, repo="acme/app")
        for run_id in ("../test", "a/b", "/tmp/x", "", ".", ".."):
            with self.subTest(lock=run_id), self.assertRaisesRegex(ValueError, "Unknown run_id"):
                with verify_run_lock(self.store.root, run_id):
                    self.fail("locked a path outside runs/")
        self.assertFalse((self.store.root / "runs").exists())
        self.assertEqual(sorted(path.name for path in self.store.root.rglob("verify.lock")), [])


class TestRecordStatus(TieredCase):
    def setUp(self):
        super().setUp()
        self.head = git(self.ws, "rev-parse", "HEAD")
        self.tree = git(self.ws, "rev-parse", "HEAD^{tree}")
        self.asked = []
        self.other = []

    def github(self, statuses=(), check_runs=(), sha=None, broken=None, status_total=None, runs_total=None):
        """Answer `gh api` from memory, 100 rows to a page, and let every other command (git) through."""
        def run(cmd, *args, **kwargs):
            if list(cmd[:2]) != ["gh", "api"]:
                self.other.append(list(cmd))
                return REAL_RUN(cmd, *args, **kwargs)
            self.asked.append((cmd[2], kwargs))
            if broken == "gh":
                raise subprocess.CalledProcessError(1, cmd)
            if broken == "json":
                return mock.Mock(stdout="<html>")
            if broken == "list":
                return mock.Mock(stdout="[]")
            path, query = cmd[2].split("?")
            asked_sha = path.split("/commits/")[1].split("/")[0]
            params = dict(pair.split("=") for pair in query.split("&"))
            self.assertEqual(params["per_page"], "100")
            first = (int(params["page"]) - 1) * 100
            if path.endswith("/check-runs"):
                self.assertEqual(params["filter"], "latest")
                rows = list(check_runs)
                return mock.Mock(stdout=json.dumps({"total_count": len(rows) if runs_total is None else runs_total,
                                                    "check_runs": rows[first:first + 100]}))
            rows = list(statuses)
            return mock.Mock(stdout=json.dumps({"sha": sha or asked_sha, "state": "success",
                                                "total_count": len(rows) if status_total is None else status_total,
                                                "statuses": rows[first:first + 100]}))
        return mock.patch("orch.supervisor.subprocess.run", side_effect=run)

    def status(self, state="success", context="check", description="local-ci auto passed in 41s"):
        return {"context": context, "state": state, "description": description}

    def check_run(self, conclusion="success", status="completed", name="check", sha=None, title="All steps passed"):
        return {"name": name, "head_sha": sha or self.head, "status": status, "conclusion": conclusion,
                "output": {"title": title}}

    def refused(self, pattern, **kwargs):
        events = self.store.list_events("test")
        with self.assertRaisesRegex(ValueError, pattern):
            record_status_run(self.store, "test", **{"repo": "acme/app", **kwargs})
        self.assertEqual(self.run_doc()["gate"], {})
        self.assertEqual(self.run_doc()["status"], "done-unverified")
        self.assertEqual(self.store.list_events("test"), events)

    def test_success_on_the_exact_head_is_recorded_and_verifies_the_turn(self):
        self.write_config({"auto_push": True})
        with self.github([self.status("failure", context="deploy"), self.status()]), \
             mock.patch("orch.supervisor.push_run_best_effort") as push:
            gate = record_status_run(self.store, "test", repo="acme/app")
            push.assert_called_once_with(self.store, "test")
        run = self.run_doc()
        self.assertEqual(run["status"], "done")
        self.assertEqual(run["gate"], gate)
        self.assertEqual((gate["status"], gate["head"], gate["treeSha"]), ("pass", self.head, self.tree))
        self.assertEqual((gate["source"], gate["context"], gate["exitCode"]), ("commit-status", "check", 0))
        self.assertEqual(gate["command"], f"gh api repos/acme/app/commits/{self.head}/status")
        self.assertEqual(gate["summary"], "local-ci auto passed in 41s")
        self.assertIsInstance(gate["seconds"], float)
        self.assertEqual((gate["tier"], gate["tierSource"]), (None, ""))
        # Both places were read, each for the full commit id, and no gate was launched.
        self.assertEqual([path for path, _ in self.asked],
                         [f"repos/acme/app/commits/{self.head}/status?per_page=100&page=1",
                          f"repos/acme/app/commits/{self.head}/check-runs?filter=latest&per_page=100&page=1"])
        for _, kwargs in self.asked:
            self.assertEqual((kwargs["check"], kwargs["timeout"]), (True, 20))
        self.assertTrue(self.other)
        self.assertEqual({cmd[0] for cmd in self.other}, {"git"})
        self.assertIn(self.head, self.store.list_events("test")[-1]["message"])
        self.assertEqual(self.store.to_dashboard_doc(run)["status"], "done")

    def test_recorded_without_any_build_lock(self):
        self.hold_cpu_slots()
        self.held.enter_context(build_gate_lock(self.store.root, slots=1))
        with self.github([self.status()]), mock.patch("orch.workspace.time.sleep", side_effect=Waited):
            self.assertEqual(record_status_run(self.store, "test", repo="acme/app")["status"], "pass")

    def test_tier_comes_from_the_description_or_the_flag(self):
        for description, stated, expected in (
            ("local-ci passed tier=0 in 12s", None, (0, "gate")),
            ("local-ci passed tier=1 in 12s", 2, (1, "gate")),
            ("local-ci passed Tier=2 in 12s", 0, (2, "gate")),
            ("local-ci auto passed in 41s", 1, (1, "flag")),
            ("", 2, (2, "flag")),
        ):
            with self.subTest(description=description, stated=stated), self.github([self.status(description=description)]):
                gate = record_status_run(self.store, "test", repo="acme/app", tier=stated)
                self.assertEqual((gate["tier"], gate["tierSource"]), expected)
                self.assertEqual(self.run_doc()["gate"]["tier"], expected[0])
        self.assertEqual(gate["summary"], "check is success")

    def test_check_run_of_that_name_counts(self):
        with self.github(check_runs=[self.check_run(name="lint", conclusion="failure"), self.check_run()]):
            gate = record_status_run(self.store, "test", repo="acme/app")
        self.assertEqual((gate["status"], gate["source"], gate["summary"]), ("pass", "check-run", "All steps passed"))
        self.assertEqual(gate["command"], f"gh api repos/acme/app/commits/{self.head}/check-runs?filter=latest")
        self.assertEqual(self.run_doc()["status"], "done")

    def test_other_context_is_asked_for_by_name(self):
        with self.github([self.status(), self.status(context="ci / gate (3.12)")]):
            gate = record_status_run(self.store, "test", repo="acme/app", context="ci / gate (3.12)")
        self.assertEqual(gate["context"], "ci / gate (3.12)")
        # The name goes into no URL: both lists are read whole and compared here.
        self.assertFalse([path for path, _ in self.asked if "gate" in path or "3.12" in path])
        with self.github([self.status()]):
            self.store.update_run("test", status="done-unverified", gate={})
            self.refused("No commit status gate on", context="gate")

    def test_anything_but_success_is_refused_and_nothing_is_written(self):
        for state in ("pending", "failure", "error"):
            with self.subTest(state=state), self.github([self.status(state)]):
                self.refused(f"Commit status check is {state} on {self.head}, not success")
        with self.github([self.status("<script>")]):
            self.refused("is unknown on")
        with self.github([self.status(None)]):
            self.refused("is None on")
        with self.github([self.status(context="deploy")]):
            self.refused(f"No commit status check on {self.head}")
        with self.github():
            self.refused("No commit status check on")

    def test_check_run_that_failed_or_has_not_finished_is_refused(self):
        for run, state in ((self.check_run("failure"), "failure"), (self.check_run("cancelled"), "cancelled"),
                           (self.check_run(None, status="in_progress"), "in_progress"),
                           (self.check_run("success", status="queued"), "queued")):
            with self.subTest(state=state), self.github(check_runs=[run]):
                self.refused(f"Commit status check is {state} on")
        # A posted success does not cover a failing check run of the same name, nor the reverse.
        with self.github([self.status()], [self.check_run("failure")]):
            self.refused("is failure on")
        with self.github([self.status("failure")], [self.check_run()]):
            self.refused("is failure on")

    def test_answer_for_another_commit_is_refused(self):
        with self.github([self.status()], sha="c" * 40):
            self.refused("another commit")
        with self.github(check_runs=[self.check_run(sha="c" * 40)]):
            self.refused("another commit")

    def test_unreadable_answer_is_refused(self):
        for broken in ("gh", "json", "list"):
            with self.subTest(broken=broken), self.github([self.status()], broken=broken):
                self.refused("Cannot read the commit status from GitHub")
        for statuses in ("check", [None], [{"state": "success"}]):
            with self.subTest(statuses=statuses), self.github(statuses):
                self.refused("Cannot read the commit status from GitHub")
        with self.github([self.status()], check_runs=[{"name": "check"}]):
            self.refused("Cannot read the commit status from GitHub")
        with self.github([self.status()]), mock.patch("orch.supervisor.subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(ValueError, "Cannot"):
                record_status_run(self.store, "test", repo="acme/app")

    def test_refused_before_github_is_asked(self):
        with self.github([self.status()]):
            for repo in ("acme", "acme/app/extra", "acme/app?x=1", "../app", "acme/..", "acme/.", "acme/ app",
                         "acme/app\n", "/app", "acme/", 7):
                with self.subTest(repo=repo):
                    self.refused("Expected OWNER/REPO", repo=repo)
            for context in ("", "   ", "c" * 256, None):
                with self.subTest(context=context):
                    self.refused("name of a commit status", context=context)
            with self.assertRaisesRegex(ValueError, "Unknown run_id"):
                record_status_run(self.store, "missing", repo="acme/app")
            self.store.update_run("test", status="running")
            with self.assertRaisesRegex(ValueError, "finish"):
                record_status_run(self.store, "test", repo="acme/app")
            self.assertEqual(self.asked, [])

    def test_head_that_moves_while_github_answers_is_refused(self):
        with self.github([self.status()]), \
             mock.patch("orch.supervisor.workspace_head", side_effect=[self.head, "d" * 40]):
            self.refused("Workspace HEAD changed during verification")
        with self.github([self.status()]), mock.patch("orch.supervisor.workspace_head", return_value=""):
            self.refused("without a Git HEAD")

    def test_turn_that_changes_while_github_answers_is_refused(self):
        def steer(*args, **kwargs):
            self.store.update_run("test", current_step="another turn")
            return [{"source": "commit-status", "state": "success", "summary": "", "command": "gh api x"}]

        with mock.patch("orch.supervisor.posted_checks", side_effect=steer):
            with self.assertRaisesRegex(ValueError, "Run changed during verification"):
                record_status_run(self.store, "test", repo="acme/app")
        self.assertEqual(self.run_doc()["gate"], {})

    def test_status_replaces_a_failed_local_gate_but_never_promotes_a_failed_run(self):
        self.assertEqual(verify_run(self.store, "test", [sys.executable, "-c", "raise SystemExit(2)"])["status"], "fail")
        self.assertEqual(self.run_doc()["status"], "done-unverified")
        with self.github([self.status()]):
            record_status_run(self.store, "test", repo="acme/app")
            self.assertEqual(self.run_doc()["status"], "done")
            for status in ("failed", "cancelled", "deadline"):
                self.store.update_run("test", status=status, gate={})
                self.assertEqual(record_status_run(self.store, "test", repo="acme/app")["status"], "pass")
                self.assertEqual(self.run_doc()["status"], status)

    def test_recorded_pass_goes_stale_when_the_workspace_moves(self):
        with self.github([self.status()]):
            record_status_run(self.store, "test", repo="acme/app")
        with mock.patch("orch.store.workspace_head", return_value="e" * 40):
            doc = self.store.to_dashboard_doc(self.run_doc())
        self.assertEqual((doc["status"], doc["gate"]["status"]), ("done-unverified", "stale"))

    def test_repository_is_read_from_the_origin(self):
        source = make_temp_repo(self.base, name="source")
        git(source, "remote", "add", "origin", "git@github.com:acme/app.git")
        git(self.ws, "remote", "add", "origin", str(source))
        with self.store._connect() as conn:
            conn.execute("UPDATE runs SET repo_path = ? WHERE run_id = 'test'", (str(source),))
        with self.github([self.status()]):
            gate = record_status_run(self.store, "test")
        self.assertIn(f"repos/acme/app/commits/{self.head}/", gate["command"])
        # An origin that is not on GitHub names no repository.
        git(source, "remote", "set-url", "origin", "https://example.com/acme/app.git")
        self.store.update_run("test", status="done-unverified", gate={})
        self.asked.clear()
        with self.github([self.status()]):
            self.refused("pass --repo", repo=None)
            self.assertEqual(self.asked, [])

    def test_github_repo_reads_known_origin_forms_only(self):
        repo = make_temp_repo(self.base, name="forms")
        git(repo, "remote", "add", "origin", "https://github.com/acme/app.git")
        with_token = "https://alice:token" + "@github.com/acme/app.git"
        for url, slug in (
            ("https://github.com/acme/app.git", "acme/app"),
            ("https://github.com/acme/app", "acme/app"),
            ("https://github.com/acme/app/", "acme/app"),
            ("https://github.com/acme/my.app.js.git", "acme/my.app.js"),
            ("git@github.com:acme/app.git", "acme/app"),
            ("ssh://git@github.com/acme/app", "acme/app"),
            (with_token, ""),
            ("https://example.com/acme/app.git", ""),
            ("https://github.com.example.com/acme/app.git", ""),
            ("https://github.com/acme/app/tree/main", ""),
            ("https://github.com/acme", ""),
            ("https://github.com/acme/..", ""),
            ("git@github.com:../app.git", ""),
            ("https://github.com/acme/app?x=1", ""),
            (str(self.ws), ""),
        ):
            with self.subTest(url=url):
                git(repo, "remote", "set-url", "origin", url)
                self.assertEqual(github_repo(repo), slug)
        self.assertEqual(github_repo(self.base / "absent", self.ws), "")
        git(repo, "remote", "set-url", "origin", "git@github.com:acme/app.git")
        self.assertEqual(github_repo(self.ws, repo), "acme/app")

    def test_contradicting_tier_in_the_description_is_refused(self):
        for description in ("local-ci tier=2 then tier=9", "tier=1 tier=0", "tier=7"):
            with self.subTest(description=description), self.github([self.status(description=description)]):
                self.refused("must name one tier of 0, 1 or 2", tier=0)
        # The status and a check run of the same name must agree as well.
        with self.github([self.status(description="tier=0")], [self.check_run(title="tier=2")]):
            self.refused("tier=0, tier=2")

    def test_name_is_matched_without_regard_to_case(self):
        # GitHub holds one status for check, Check and CHECK: a failing one in another case still counts.
        for failing in ("Check", "CHECK", "cHeCk"):
            with self.subTest(failing=failing), \
                 self.github([self.status("failure", context=failing)], [self.check_run()]):
                self.refused(f"Commit status check is failure on {self.head}")
            with self.subTest(failing_run=failing), \
                 self.github([self.status()], [self.check_run("failure", name=failing)]):
                self.refused("is failure on")
        with self.github([self.status("failure")], [self.check_run()]):
            self.refused("is failure on", context="Check")
        with self.github([self.status(context="Check")]):
            gate = record_status_run(self.store, "test", repo="acme/app")
        self.assertEqual((gate["status"], gate["source"], gate["context"]), ("pass", "commit-status", "check"))
        # A name that only resembles it is another status.
        with self.github([self.status("failure", context="check2"), self.status("failure", context="a check")]):
            self.store.update_run("test", status="done-unverified", gate={})
            self.refused("No commit status check on")

    def test_failing_status_on_a_later_page_is_found(self):
        unrelated = [self.status(context=f"other-{n}") for n in range(100)]
        with self.github([*unrelated, self.status("failure")], [self.check_run()]):
            self.refused("Commit status check is failure on")
        self.assertEqual([path.split("?")[1] for path, _ in self.asked if "/status?" in path],
                         ["per_page=100&page=1", "per_page=100&page=2"])
        self.asked.clear()
        # 250 statuses: the wanted one is the last row of the third page.
        many = [self.status(context=f"other-{n}") for n in range(249)]
        with self.github([*many, self.status(description="tier=1")]):
            gate = record_status_run(self.store, "test", repo="acme/app")
        self.assertEqual((gate["status"], gate["tier"]), ("pass", 1))
        self.assertEqual([path.split("?")[1] for path, _ in self.asked if "/status?" in path],
                         [f"per_page=100&page={page}" for page in (1, 2, 3)])

    def test_failing_check_run_on_a_later_page_is_found(self):
        unrelated = [self.check_run(name=f"job-{n}") for n in range(100)]
        with self.github([self.status()], [*unrelated, self.check_run("failure")]):
            self.refused("Commit status check is failure on")
        self.assertEqual([path.split("?")[1] for path, _ in self.asked if "/check-runs?" in path],
                         ["filter=latest&per_page=100&page=1", "filter=latest&per_page=100&page=2"])
        with self.github(check_runs=[*unrelated, *unrelated, self.check_run()]):
            self.assertEqual(record_status_run(self.store, "test", repo="acme/app")["source"], "check-run")

    def test_answer_that_stops_short_of_its_total_is_refused(self):
        unrelated = [self.status(context=f"other-{n}") for n in range(100)]
        jobs = [self.check_run(name=f"job-{n}") for n in range(100)]
        for name, answer in (
            ("statuses end early", self.github([*unrelated, self.status()], status_total=205)),
            ("first page short", self.github([self.status()], status_total=2)),
            ("more than promised", self.github([self.status(), self.status(context="x")], status_total=1)),
            ("check runs end early", self.github([self.status()], [*jobs, self.check_run()], runs_total=300)),
            ("check runs short", self.github([self.status()], [self.check_run()], runs_total=2)),
            ("total is no count", self.github([self.status()], status_total="1")),
            ("total is a flag", self.github([self.status()], status_total=True)),
        ):
            with self.subTest(name=name), answer:
                self.refused("GitHub did not return every commit status|Cannot read the commit status from GitHub")
        # A list that never ends is given up on after a fixed number of pages.
        self.asked.clear()
        endless = [self.status(context=f"other-{n}") for n in range(100 * 21)]
        with self.github(endless, status_total=10 ** 6):
            self.refused("GitHub did not return every commit status")
        self.assertEqual(len(self.asked), 20)
        with self.github([self.status()]), mock.patch("orch.supervisor.GITHUB_PAGES", 1):
            self.assertEqual(record_status_run(self.store, "test", repo="acme/app")["status"], "pass")

    def test_missing_total_is_refused(self):
        def run(cmd, *args, **kwargs):
            if list(cmd[:2]) != ["gh", "api"]:
                return REAL_RUN(cmd, *args, **kwargs)
            return mock.Mock(stdout=json.dumps({"sha": self.head, "statuses": [self.status()], "check_runs": []}))

        with mock.patch("orch.supervisor.subprocess.run", side_effect=run):
            self.refused("Cannot read the commit status from GitHub")

    def test_cli_and_mcp_record_status(self):
        out = io.StringIO()
        with self.github([self.status()]), redirect_stdout(out):
            self.assertEqual(main(["verify", "test", "--record-status", "--repo", "acme/app", "--tier", "1"]), 0)
        printed = json.loads(out.getvalue())
        self.assertEqual((printed["status"], printed["tier"], printed["head"]), ("pass", 1, self.head))
        self.store.update_run("test", status="done-unverified", gate={})
        err = io.StringIO()
        with self.github([self.status("failure")]), redirect_stderr(err):
            self.assertEqual(main(["verify", "test", "--record-status", "--repo", "acme/app"]), 1)
        self.assertIn("not success", err.getvalue())
        self.asked.clear()
        for extra, message in ((["--record-status", "--command", "true"], "runs no gate"),
                               (["--record-status", "--gpu"], "runs no gate"),
                               (["--repo", "acme/app"], "belong to --record-status"),
                               (["--context", "check"], "belong to --record-status")):
            err = io.StringIO()
            with self.subTest(extra=extra), self.github([self.status()]), redirect_stderr(err):
                self.assertEqual(main(["verify", "test", *extra]), 1)
                self.assertIn(message, err.getvalue())
        self.assertEqual(self.asked, [])
        self.assertEqual(self.run_doc()["gate"], {})
        with self.github([self.status()]):
            gate = handle_tool(self.store, "orch_verify", {"run_id": "test", "record_status": True, "repo": "acme/app",
                                                           "context": "check", "tier": 0})
            self.assertEqual((gate["status"], gate["tier"], gate["source"]), ("pass", 0, "commit-status"))
            for args, message in (({"record_status": True, "gpu": True}, "runs no gate"),
                                  ({"repo": "acme/app"}, "belong to record_status")):
                with self.subTest(args=args), self.assertRaisesRegex(ValueError, message):
                    handle_tool(self.store, "orch_verify", {"run_id": "test", **args})
