"""Offline guard tests. Neither a real provider nor GitHub is invoked."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import threading
import time
from unittest import mock

from _support import HermeticTestCase, make_temp_repo
from orch import cli, guard, merge_guard, supervisor
from orch.mcp_server import handle_request
from orch.reap import reap_runs
from orch.store import Store

TOOLS = Path(__file__).resolve().parents[1] / "tools"
TAG = "REMEDIATION: REM-01a\n"
SHA = "a" * 40
PARAGRAPH = "Always check the sample data."
WAKE = {
    "area": "sample", "header": "PING {time}Z", "hourly": "- idle",
    "run": "- job {id} ({status}, {time}Z): {title}", "inbox": "- note: {path}",
    "footer": "See {brief} for details.",
}


class GuardCase(HermeticTestCase):
    def setUp(self):
        super().setUp()
        self.store = Store()
        self.repo = make_temp_repo(self.base, "app")
        self.leads = self.base / "reports/leads"
        self.leads.mkdir(parents=True)
        self.cfg = {"workspace_root": str(self.base), "dispatch_guard": {"leads_dir": str(self.leads)}}
        self.write_config(self.cfg)
        self.plan = self.leads / guard.PLAN
        self.plan.write_text("approved plan\n")
        self.path = self.leads / "REMEDIATION-LOCK.json"
        self.hold = self.home / ".foliage-lanes/hold"
        self.hold.parent.mkdir()
        self.lock = {
            "active": True, "itemsSha256Recipe": guard.RECIPE, "plan": "reports/leads/" + guard.PLAN,
            "decision5bDeadlineUtc": "2027-01-03T23:59:59Z",
            "grandfatheredRuns": [{"runId": "legacy", "itemId": "REM-03", "disposition": "active_exception"}],
            "signedParallelExceptions": [{"itemId": "REM-03", "reason": "étude"}],
            "items": [
                {"id": tag, "phase": phase,
                 "repos": ["app", "client", "server", "orch", "architecture", "app-tools" if phase == 0 else "viewer"],
                 "status": "in_progress",
                 "receipt": None, "makers": [{"family": "codex"}], "reviewers": [{"family": "claude"}, {"family": "gemini"}]}
                for tag, phase in [("REM-01a", 0), ("REM-02", 1), ("REM-03", 2)]
            ],
        }
        payload = {k: self.lock[k] for k in ("grandfatheredRuns", "signedParallelExceptions", "decision5bDeadlineUtc")}
        payload["items"] = [dict(id=i["id"], phase=i["phase"], repos=i["repos"], makers=i["makers"],
                                 reviewers=i["reviewers"]) for i in self.lock["items"]]
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        hashes = dict(planSha256=hashlib.sha256(self.plan.read_bytes()).hexdigest(),
                      itemsSha256=hashlib.sha256(raw).hexdigest())
        self.lock.update(hashes, signatures={k: dict(signed=True, **hashes) for k in ("alice", "bob", "carol", "dave")})
        self.save()
        self.rules = {
            "expectedPlanSha256": hashes["planSha256"], "expectedItemsSha256": hashes["itemsSha256"],
            "signers": list(self.lock["signatures"]), "guardedRepos": ["server", "client", "viewer"],
            "requiredParagraph": PARAGRAPH, "wakeTemplates": WAKE,
        }
        guard.policy_path().write_text(json.dumps(self.rules))
        self.enterContext(mock.patch("orch.supervisor.shutil.which", return_value=None))

    def save(self):
        self.path.write_text(json.dumps(self.lock))

    def mcp(self, tool, **args):
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "orch_" + tool, "arguments": args}}
        result = handle_request(self.store, req)["result"]
        return result["isError"], result["content"][0]["text"]

    def cli(self, *args):
        out = io.StringIO()
        with redirect_stderr(out), redirect_stdout(out):
            code = cli.main(list(args))
        return code, out.getvalue()

    def reject(self, expected, prompt=TAG + "work", title="Task", **options):
        args = ["dispatch", "--repo", "app", "--prompt", prompt, "--title", title, "--provider", "mock",
                "--simulate", "codex"]
        if "guard_override" in options:
            args += ["--guard-override", options["guard_override"]]
        with mock.patch.object(supervisor, "prepare_workspace", side_effect=AssertionError("unexpected clone")) as clone:
            for error, text in (self.cli(*args), self.mcp("dispatch", repo="app", prompt=prompt, title=title,
                                                         provider="mock", simulate_provider="codex", **options)):
                self.assertTrue(error)
                self.assertIn(expected, text)
            clone.assert_not_called()

    def reserve(self, rid="one", **kwargs):
        args = dict(repo="app", run_id=rid, title="Task", prompt=TAG + "work", provider="codex")
        return guard.reserve(**dict(args, **kwargs))

    def write_roadmaps(self):
        directory = self.base / "architecture/roadmap"
        directory.mkdir(parents=True)
        app = {"milestones": [
            {"id": "ACME-M1", "status": "running", "phases": [
                {"id": "ACME-M1.P1", "items": [{"id": "ACME-M1.P9"}]},
                {"id": "ACME-M1.P2", "needs": [{"phase": "ACME-M9.P9"}]},
            ]},
            {"id": "ACME-M2", "phases": [{"id": "ACME-M2.P3"}]},
        ]}
        web = {"milestones": [{"id": "WEB-P1", "phases": [{"id": "WEB-P1.1", "status": "waiting"}]}]}
        (directory / "acme.json").write_text(json.dumps(app))
        (directory / "web.json").write_text(json.dumps(web))
        (directory / "roadmap.v1.schema.json").write_text('{"type": "object"}')
        return directory

    def without_lock(self):
        self.write_config({"workspace_root": str(self.base)})
        self.plan.unlink()
        self.path.unlink()

    def test_unlocked_roadmap_claims_across_domains(self):
        self.lift()
        self.write_roadmaps()
        for tag, suffix in (("ACME-M1", ""), ("ACME-M1.P2", ": work"), ("ACME-M2.P3", " (task)"),
                            ("WEB-P1", "\nwork"), ("WEB-P1.1", "\r\nwork")):
            with self.subTest(tag=tag), self.reserve(tag, prompt=tag + suffix) as claim:
                self.assertEqual(json.loads(claim.read_text())["item"], tag)
        self.reject("Unknown roadmap ID WEB-P2.1", "WEB-P2.1\nwork")

    def test_roadmap_without_lock_checks_definitions_before_cloning(self):
        self.without_lock()
        directory = self.write_roadmaps()
        with self.reserve(prompt="ACME-M1.P1\nwork") as claim:
            self.assertEqual(json.loads(claim.read_text())["item"], "ACME-M1.P1")
        for tag in ("ACME-M9", "ACME-M9.P9", "ACME-M1.P9", "FAKE-M1.P1", "WEB-P1.10"):
            with self.subTest(tag=tag):
                self.reject("Unknown roadmap ID " + tag, tag + ": work")
        (directory / "acme.json").write_text("{")
        self.reject("architecture/roadmap/*.json", "ACME-M1.P1\nwork")
        with self.reserve("two", prompt="WEB-P1.1") as claim:
            self.assertEqual(json.loads(claim.read_text())["item"], "WEB-P1.1")

    def test_unlocked_legacy_tags_with_and_without_roadmaps(self):
        self.without_lock()
        for present in (False, True):
            if present:
                self.write_roadmaps()
            prompts = ("PRIORITY-1", "PIPELINE-E2E", "neither, because this fixes the sample", "Check sample data")
            for i, prompt in enumerate(prompts):
                with self.subTest(present=present, prompt=prompt), self.reserve(
                        f"legacy-{present}-{i}", prompt=prompt + "\nACME-M9.P9") as claim:
                    self.assertEqual(json.loads(claim.read_text())["item"], "")

    def test_active_lock_requires_remediation_even_with_roadmaps(self):
        self.write_roadmaps()
        for prompt in ("ACME-M1", "ACME-M1.P1", "WEB-P1.1", "PRIORITY-1"):
            self.reject("First line must be REMEDIATION:", prompt)
        with self.reserve(prompt=TAG + "ACME-M1.P1") as claim:
            self.assertEqual(json.loads(claim.read_text())["item"], "REM-01a")

    def test_roadmap_ids_preserve_unlocked_safeguards(self):
        self.lift()
        self.write_roadmaps()
        self.reject("U+2014", "ACME-M1.P1\nx\u2014y")
        with self.assertRaisesRegex(guard.Refused, "verbatim paragraph"), self.reserve(repo="client", prompt="ACME-M1"):
            pass
        with self.reserve(prompt="ACME-M1", paths=["src"]):
            with self.assertRaisesRegex(guard.Refused, "Conflicting"), self.reserve(
                    "two", prompt="WEB-P1.1", paths=["src/file"]):
                pass
        self.hold.touch()
        self.reject("on hold", "WEB-P1.1")

    def finished(self, rid="one", prompt=TAG + "work", repo="app"):
        self.store.create_run(run_id=rid, repo=repo, repo_path=str(self.repo), workspace_path=str(self.repo),
                              branch="orch/" + rid, title="Task", provider="mock", model="mock", effort="",
                              mode="solo", isolation="dev", prompt=prompt)
        self.store.update_run(rid, status="done")
        spec = self.orch_home / "runs" / rid / "spec.json"
        spec.parent.mkdir(parents=True)
        spec.write_text(json.dumps(dict(provider="mock", simulate_provider="codex", run_id=rid, prompt=prompt)))
        return rid

    def test_both_front_doors_refuse_before_cloning(self):
        self.reject("First line", "untagged")
        self.reject("First line", "\n" + TAG)
        self.reject("Unknown", "REMEDIATION: REM-99")
        self.reject("out of phase", "REMEDIATION: REM-02")
        self.reject("Cross-family", title="Review: changes")
        self.reject("Cross-family", TAG + "Please review REM-01a")
        self.reject("U+2014", TAG + "a\u2014b")
        self.reject("U+2014", title="a\u2014b")
        self.hold.touch()
        self.reject("on hold")
        self.reject("owner words", guard_override="  ")

    def test_integrity_and_mutable_fields(self):
        self.lock["items"][0].update(receipt="ok", status="verified_live")
        self.save()
        with self.reserve(prompt="REMEDIATION: REM-02", original=""):
            pass
        self.lock["items"][0]["phase"] = 3
        self.save()
        self.reject("itemsSha256", guard_override="permission")
        self.lock["items"][0]["phase"] = 0
        self.lock["itemsSha256"] = "0" * 64
        self.save()
        self.reject("itemsSha256")
        self.plan.write_text("changed")
        self.reject("planSha256")
        self.path.unlink()
        self.reject("lock missing")
        self.path.write_text("{")
        self.reject("malformed")

    def test_signatures_and_lift(self):
        sig = self.lock["signatures"]["alice"]
        for field, bad in (("signed", 1), ("planSha256", "wrong"), ("itemsSha256", "wrong")):
            with mock.patch.dict(sig, {field: bad}):
                self.save()
                self.reject("signatures")
        del self.lock["signatures"]["alice"]
        self.save()
        self.reject("signatures")
        self.lock.update(liftedBy="owner", liftedWords=" ")
        self.save()
        self.reject("signatures")

    def test_inactive_requires_owner_lift_on_every_surface(self):
        check = runpy.run_path(str(TOOLS / "session-guard.py"))["check"]
        event = dict(tool_name="Bash", cwd=str(self.base), tool_input={"command": "git push"})
        self.lock["active"] = False
        with mock.patch("orch.merge_guard.subprocess.run") as gh:
            for fields in ({}, {"liftedBy": "owner"}, {"liftedWords": "continue"},
                           {"liftedBy": "other", "liftedWords": "continue"},
                           {"liftedBy": "owner", "liftedWords": " \t"},
                           {"liftedBy": "owner", "liftedWords": "\u200b"},
                           {"liftedBy": "owner", "liftedWords": "\u00a0\x00\ufeff\u200d\ufe0f"},
                           {"liftedBy": "owner", "liftedWords": True}):
                with self.subTest(fields=fields), mock.patch.dict(self.lock, fields):
                    self.save()
                    self.reject("tamper", "untagged", guard_override="permission")
                    with self.assertRaisesRegex(guard.Refused, "tamper"):
                        merge_guard.merge_check("acme/app", 8)
                    with self.assertRaisesRegex(guard.Refused, "tamper"):
                        check(event)
            self.lock.update(liftedBy="owner", liftedWords="continue")
            self.save()
            with self.reserve(original="", prompt="work"):
                pass
            check(event)
            gh.assert_not_called()
            # The owner lift drops the item rules. The merge check still reads the PR and refuses.
            with self.assertRaisesRegex(guard.Refused, "Cannot verify"):
                merge_guard.merge_check("acme/app", 8)
            gh.assert_called_once()

    def test_invisible_words_do_not_lift_active_lock(self):
        self.lock.update(liftedBy="owner", liftedWords="\u200b")
        self.save()
        self.reject("First line", "untagged")
        self.reject("owner words", guard_override="\u200b")

    def test_seal_precedes_any_lift(self):
        check = runpy.run_path(str(TOOLS / "session-guard.py"))["check"]
        event = dict(tool_name="Bash", cwd=str(self.base), tool_input={"command": "git status"})
        for state in (dict(active=False), dict(active=False, liftedBy="owner", liftedWords="continue"),
                      dict(active=True, liftedBy="owner", liftedWords="continue")):
            for field, value, error in (("planSha256", "bad", "planSha256"),
                                        ("itemsSha256Recipe", "bad", "itemsSha256Recipe"),
                                        ("items", [], "itemsSha256"), ("signatures", {}, "signatures")):
                with self.subTest(state=state, field=field), mock.patch.dict(self.lock, state, **{field: value}):
                    self.save()
                    self.reject(error, "untagged")
                    with self.assertRaisesRegex(guard.Refused, error):
                        merge_guard.merge_check("acme/app", 8)
                    with self.assertRaisesRegex(guard.Refused, error):
                        check(event)

    def test_explicit_review_markers_require_reviewer_family(self):
        for title in ("REM-01a review", "Independent cross-family review, merge", "[REVIEW] patch",
                      "Re-review: changes", "Second review", "Final review:", "Third review",
                      "2nd review", "Peer review:", "Rereview:", "Verify REM-01a", "final sign-off"):
            self.reject("Cross-family", title=title)
        for body in ("Ruthlessly review orch/guard.py", "Context.\nReview the PR.", "Role: reviewer",
                     "Context.\nREVIEW: read the diff", "[review] test", "Notes.\n- Review this",
                     "Reviewing changes", "Re-review: results", "Second review", "Final review:", "Third review",
                     "2nd review", "Peer review:", "Rereview:", "Verify REM-01a", "final sign-off"):
            self.reject("Cross-family", TAG + body)
        with self.reserve(title="REM-01a review", provider="claude", original=""):
            pass
        with self.reserve(title="Fixes after the review, then tests", prompt=TAG + "Fix the defect from the review.",
                          original=""):
            pass

    def test_parallel_exception_and_distinct_reviewers(self):
        for provider in ("claude", "agy"):
            with self.reserve(prompt="REMEDIATION: REM-03", title="Review: task", provider=provider, original=""):
                pass
        with mock.patch.object(supervisor, "prepare_workspace", return_value=(self.repo, "orch/test")), \
             mock.patch.object(supervisor.subprocess, "run") as launch:
            err, _ = self.mcp("dispatch", repo="app", title="Task", prompt="REMEDIATION: REM-03", provider="mock")
            self.assertFalse(err)
            launch.assert_called_once()

    def test_lift_still_enforces_paragraph_hold_and_character_checks(self):
        self.lock.update(active=False, liftedBy="owner", liftedWords="continue")
        self.save()
        self.reject("U+2014", "x\u2014y")
        self.reject("U+2014", "untagged", title="x\u2014y")
        for repo in ("server", "client", "viewer"):
            with self.subTest(repo=repo), self.assertRaisesRegex(guard.Refused, "verbatim paragraph"):
                with self.reserve(repo=repo, prompt="work"):
                    pass
        self.hold.touch()
        self.reject("on hold", "untagged")
        with self.reserve(original="", non_heavy=True, repo="client", prompt="> " + PARAGRAPH):
            pass

    def test_policy_required_on_all_surfaces_even_for_owner_lift(self):
        check = runpy.run_path(str(TOOLS / "session-guard.py"))["check"]
        event = dict(tool_name="Bash", cwd=str(self.base), tool_input={"command": "git status"})
        self.lock.update(active=False, liftedBy="owner", liftedWords="resume")
        self.save()
        path = guard.policy_path()
        path.unlink()
        for bad in (None, "{", "{}", '{"key":1,"key":2}', {"expectedPlanSha256": "0" * 64},
                    {"expectedItemsSha256": "1" * 64}, {"signers": ["alice"]}, {"requiredParagraph": "\u200b"},
                    {"guardedRepos": []}, {"guardedRepos": ["unknown"]}, {"wakeTemplates": {}}):
            with self.subTest(bad=bad):
                if isinstance(bad, dict):
                    path.write_text(json.dumps(self.rules | bad))
                elif bad is not None:
                    path.write_text(bad)
                with self.assertRaises(guard.Refused), self.reserve(prompt="work"):
                    pass
                with self.assertRaises(guard.Refused):
                    merge_guard.merge_check("acme/app", 8)
                with self.assertRaises(guard.Refused):
                    check(event)
        path.unlink()
        path.mkdir()
        self.reject("Guard policy")
        self.path.unlink()
        self.write_config({"workspace_root": str(self.base)})
        self.plan.unlink()
        with self.reserve(original="", prompt="work"):
            pass

    def test_policy_override_and_exact_scope(self):
        os.environ["ORCH_GUARD_POLICY"] = str(self.base / "local.json")
        self.reject("Guard policy")
        rules = self.rules | {"guardedRepos": ["app"], "requiredParagraph": "A different rule."}
        guard.policy_path().write_text(json.dumps(rules))
        self.reject("verbatim paragraph", TAG + PARAGRAPH)
        with self.reserve(original="", prompt=TAG + "> A different\n> rule."):
            pass
        with self.reserve(original="", repo="client"):
            pass
        with self.reserve(original="", repo="app-tools"):
            pass

    def test_replacing_lock_and_all_signatures_cannot_repin_policy(self):
        self.lock["items"][0]["phase"] = 2
        self.lock["itemsSha256"] = guard.items_hash(self.lock)
        for signature in self.lock["signatures"].values():
            signature["itemsSha256"] = self.lock["itemsSha256"]
        self.save()
        self.reject("itemsSha256")

    def test_paragraph_scope_and_administrative_work(self):
        for repo in ("orch", "architecture"):
            with self.reserve(repo=repo, title="Product", prompt=TAG + "Check sample and viewer.", original=""):
                pass
        for title in ("Governance: check receipts", "Signing only", "Metadata-only: fix labels"):
            with self.reserve(repo="client", title=title, original=""):
                pass
        with self.reserve(repo="client", prompt=TAG + "Signing only\nSign the receipt.", original=""):
            pass
        with self.assertRaisesRegex(guard.Refused, "verbatim paragraph"):
            with self.reserve(repo="server", title="Update code and metadata", original=TAG):
                pass
        with self.reserve(repo="client", original=TAG + PARAGRAPH, prompt="continue"):
            pass

    def test_steer_checks_before_retitle_and_allows_continuation(self):
        rid = self.finished()
        with mock.patch.object(supervisor, "run_worker_from_spec", return_value=self.store.get_run(rid)) as worker:
            for err, text in (self.cli("steer", rid, "bad\u2014", "--title", "changed"),
                              self.mcp("steer", run_id=rid, message="bad\u2014", title="changed"),
                              self.cli("steer", rid, "continue", "--title", "bad\u2014"),
                              self.mcp("steer", run_id=rid, message="continue", title="bad\u2014")):
                self.assertTrue(err)
                self.assertIn("U+2014", text)
            self.assertEqual(self.store.get_run(rid)["title"], "Task")
            self.assertTrue(self.mcp("steer", run_id=rid, message="REMEDIATION: REM-03")[0])
            self.assertTrue(self.cli("steer", rid, "work", "--title", "Review: now")[0])
            worker.assert_not_called()
            self.assertFalse(self.mcp("steer", run_id=rid, message="continue")[0])
            self.assertEqual(self.cli("steer", rid, TAG + "finish")[0], 0)
            self.assertEqual(worker.call_count, 2)
            self.assertFalse(list((self.leads / "wip").glob("*.json")))

    def test_grandfathered_sample_steer_only(self):
        rid = self.finished("legacy", "old", repo="client")
        self.store.update_run(rid, title="Changes after the review, then tests")
        with mock.patch.object(supervisor, "run_worker_from_spec", return_value=self.store.get_run(rid)) as worker:
            self.assertFalse(self.mcp("steer", run_id=rid, message="finish tests")[0])
            self.assertEqual(self.cli("steer", rid, "continue")[0], 0)
            self.assertTrue(self.mcp("steer", run_id=rid, message=TAG + "switch")[0])
            self.hold.touch()
            self.assertTrue(self.cli("steer", rid, "continue")[0])
            self.assertEqual(worker.call_count, 2)
        with self.assertRaisesRegex(guard.Refused, "verbatim paragraph"):
            with self.reserve(rid, repo="client", prompt="REMEDIATION: REM-03"):
                pass

    def test_registered_wake_only(self):
        self.finished("lead", "old")
        self.finished("other", "old")
        self.store.update_run("other", ended_at="2026-12-29T11:59:00Z")
        sample = self.leads / "sample"
        sample.mkdir()
        (sample / "lead-run.txt").write_text("lead\n")
        (sample / "runs.txt").write_text("other\n")
        inbox = sample / "inbox" / "note.md"
        inbox.parent.mkdir()
        inbox.touch()
        hourly = "- idle"
        ended = "- job other (done, 11:59Z): Task"
        note = f"- note: {inbox}"

        def wake(news):
            return f"PING 12:00Z\n{news}\nSee {sample / 'BRIEF.md'} for details."

        with mock.patch.object(supervisor, "run_worker_from_spec", return_value=self.store.get_run("lead")) as worker:
            self.assertTrue(self.mcp("steer", run_id="lead", message="untagged")[0])
            self.hold.touch()
            for news in (hourly, ended, note, ended + "\n" + note):
                self.assertFalse(self.mcp("steer", run_id="lead", message=wake(news))[0])
            for news in ("- run whatever you like", ended + " now", ended.replace("done", "failed"),
                         hourly + "\n" + note, note + " extra", note.replace("inbox/", "")):
                self.assertTrue(self.mcp("steer", run_id="lead", message=wake(news))[0])
            self.assertTrue(self.mcp("steer", run_id="other", message=wake(hourly))[0])
            (sample / "lead-run.txt").write_text("lead extra")
            self.assertTrue(self.mcp("steer", run_id="lead", message=wake(hourly))[0])
            self.assertEqual(worker.call_count, 4)
            self.reject("First line", wake(hourly), title="sample-lead-wake")

    def test_unclaimed_work_and_review_can_share_a_repo(self):
        with self.reserve(paths=["src"]), self.reserve("two") as second:
            self.assertEqual(json.loads(second.read_text())["paths"], [])
            with self.reserve("three", title="Review: changes", provider="claude", non_heavy=True):
                with self.reserve("four", paths=["docs"]):
                    pass
            with self.assertRaisesRegex(guard.Refused, "Conflicting"):
                with self.reserve("five", title="Review: changes", provider="claude", paths=["src/file"]):
                    pass

    def test_claim_conflict_failure_cleanup_and_reap(self):
        with self.reserve(paths=["src"]) as first:
            self.assertEqual(json.loads(first.read_text())["item"], "REM-01a")
            with self.assertRaisesRegex(guard.Refused, "Conflicting"):
                with self.reserve("two", paths=["src/a"]):
                    pass
            with self.reserve("two", paths=["docs"], original="") as second:
                self.assertTrue(second.exists())
            self.assertFalse(second.exists())
        self.finished()
        self.store.update_run("one", status="running", pid=None)
        with mock.patch("orch.reap._is_local_run_alive", return_value=(False, "dead")):
            reap_runs(self.store, grace_sec=0, dry_run=True)
            self.assertTrue(first.exists())
            reap_runs(self.store, grace_sec=0, no_push=True)
            self.assertFalse(first.exists())
        with mock.patch.object(supervisor, "prepare_workspace", side_effect=ValueError("clone failed")):
            self.assertTrue(self.cli("dispatch", "--repo", "app", "--prompt", TAG, "--provider", "mock", "--title", "work")[0])
        self.assertFalse(list(first.parent.glob("*.json")))

    def test_detached_claim_handoff_and_completion(self):
        run = supervisor.dispatch_background(self.store, repo="app", title="Task", prompt=TAG + "work",
                                             provider="mock", mode="solo", mock_duration=1.2)
        rid = run["run_id"]
        claim = guard.claim_path(guard.policy(), "app", rid)
        deadline = time.monotonic() + 20
        adopted = False
        while time.monotonic() < deadline:
            if not claim.exists():
                break
            with guard._exclusive(claim.parent):
                if claim.exists():
                    adopted |= json.loads(claim.read_text())["pid"] != os.getpid()
            time.sleep(0.05)
        self.assertTrue(adopted)
        self.assertFalse(claim.exists())
        self.assertEqual(self.store.get_run(rid)["status"], "done-unverified")

    def test_missing_custom_guard_fails_closed(self):
        self.cfg["dispatch_guard"]["script"] = str(self.base / "missing")
        self.write_config(self.cfg)
        self.reject("local policy")

    def test_override_dashboard_and_offline_alarm(self):
        sent = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                sent.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(201)
                self.end_headers()

        self.hold.touch()
        rid = self.finished()
        words = "allow this fixture"
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                os.environ["ORCH_STATUS_URL"] = f"http://127.0.0.1:{server.server_port}"
                with mock.patch.object(supervisor, "run_worker_from_spec", return_value=self.store.get_run(rid)):
                    self.assertFalse(self.cli("steer", rid, "continue", "--guard-override", words)[0])
                    self.assertFalse(self.mcp("steer", run_id=rid, message="continue", guard_override=words)[0])
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0][0], "/api/status/needs")
        self.assertEqual(sent[0][1]["priority"], "needed-now")
        self.assertNotIn(words, str(sent))
        audit = (self.leads / "guard-overrides.log").read_text()
        self.assertEqual(len(audit.splitlines()), 2)
        self.assertIn(hashlib.sha256(words.encode()).hexdigest(), audit)
        self.assertNotIn(words, audit)
        with mock.patch.object(guard, "post_need", side_effect=OSError(words)), redirect_stderr(io.StringIO()) as err:
            with self.reserve(original="", override=words):
                pass
        self.assertIn("ALARM", err.getvalue())
        self.assertNotIn(words, err.getvalue())
        self.assertIn("failed", (self.leads / "health-alerts.log").read_text())

    def test_merge_guard_title_review_head_and_family(self):
        data = dict(title="No tag", head=dict(sha=SHA, ref="orch/app-codex-20261229-010000-abcd"))
        args = ("merge-check", "--repo", "acme/app", "--pr", "8", "--head", SHA, "--reviewer")
        with mock.patch("orch.merge_guard.subprocess.run") as gh:
            gh.return_value.stdout = json.dumps(data)
            self.assertTrue(self.cli(*args, "claude")[0])
            data["title"] = "REM-01a: work"
            gh.return_value.stdout = json.dumps(data)
            self.assertTrue(self.cli(*args, "codex")[0])
            self.assertFalse(self.cli(*args, "claude")[0])
            self.assertTrue(self.cli(*args, "claude", "--maker", "claude")[0])
            self.assertTrue(self.cli(*args, "claude", "--tested-head", "b" * 40)[0])
            data["head"]["sha"] = "b" * 40
            gh.return_value.stdout = json.dumps(data)
            self.assertTrue(self.cli(*args, "claude")[0])

    def lift(self):
        self.lock.update(active=False, liftedBy="owner", liftedWords="continue")
        self.save()

    def pull(self, gh, branch="orch/app-codex-20261229-010000-abcd", sha=SHA, title="Plain title"):
        gh.return_value.stdout = json.dumps(dict(title=title, head=dict(sha=sha, ref=branch)))

    def refused(self, expected, **kwargs):
        options = dict(head=SHA, tested_head=SHA, reviewer="claude")
        with self.assertRaisesRegex(guard.Refused, expected):
            merge_guard.merge_check("acme/app", 8, **dict(options, **kwargs))

    def test_lifted_lock_refuses_same_family_review(self):
        self.lift()
        with mock.patch("orch.merge_guard.subprocess.run") as gh:
            for provider, reviewers in (("claude", ("claude", "Claude", " claude\n")),
                                        ("codex", ("codex", "CODEX")),
                                        ("gemini", ("gemini", "agy", "antigravity", "Antigravity")),
                                        ("agy", ("agy", "gemini", "antigravity"))):
                self.pull(gh, f"orch/app-{provider}-20261229-010000-abcd")
                for reviewer in reviewers:
                    for tier in merge_guard.TIERS:
                        with self.subTest(provider=provider, reviewer=reviewer, tier=tier):
                            self.refused("Cross-family", reviewer=reviewer, tier=tier)
                            self.refused("Cross-family", reviewer=reviewer, maker=provider, tier=tier)
                            code, text = self.cli("merge-check", "--repo", "acme/app", "--pr", "8", "--head", SHA,
                                                  "--tested-head", SHA, "--reviewer", reviewer, "--tier", str(tier))
                            self.assertEqual(code, 1)
                            self.assertIn("Cross-family", text)
            # Without an orch branch the explicit maker attestation is compared instead.
            self.pull(gh, "topic")
            for name, same in (("claude", "claude"), ("codex", "Codex"), ("gemini", "agy"), ("antigravity", "gemini")):
                with self.subTest(maker=name, reviewer=same):
                    self.refused("Cross-family", maker=name, reviewer=same)
                    self.refused("Cross-family", maker=name, reviewer=same, tier=0)

    def test_lifted_lock_refuses_spoofed_or_unknown_families(self):
        self.lift()
        with mock.patch("orch.merge_guard.subprocess.run") as gh:
            for branch in ("orch/app-claude-20261229-010000-abcd", "orch/app-claude-20261229-010000-abcd-v2",
                           "orch/app-codex-claude-20261229-010000-abcd"):
                self.pull(gh, branch)
                for tier in merge_guard.TIERS:
                    with self.subTest(branch=branch, tier=tier):
                        # The caller names another maker so that a Claude reviewer looks independent.
                        self.refused("Maker conflicts", maker="codex", reviewer="claude", tier=tier)
                        self.refused("Maker conflicts", maker="gemini", reviewer="claude", tier=tier)
                        self.refused("maker family", maker="other", reviewer="codex", tier=tier)
                        # The branch, not the flag, names the maker.
                        self.refused("Cross-family", maker="claude", reviewer="claude", tier=tier)
                        merge_guard.merge_check("acme/app", 8, head=SHA, tested_head=SHA, reviewer="codex",
                                                maker="claude", tier=tier)
            # A second run segment appended to a real run name must not replace its maker.
            for branch in ("orch/app-claude-20261229-010000-abcd-codex-20261230-020000-beef",
                           "orch/app-codex-20261230-020000-beef-claude-20261229-010000-abcd",
                           "orch/app-claude-20261229-010000-abcd/x-agy-20261230-020000-beef",
                           "orch/app-claude-20261229-010000-abcd-v2-codex-20261230-020000-beef-v3"):
                self.pull(gh, branch)
                for tier in merge_guard.TIERS:
                    with self.subTest(branch=branch, tier=tier):
                        self.refused("Ambiguous orch branch", maker="codex", reviewer="claude", tier=tier)
                        for maker in ("", "claude", "codex", "gemini"):
                            for reviewer in ("claude", "codex", "gemini"):
                                self.refused("Ambiguous orch branch", maker=maker, reviewer=reviewer, tier=tier)
                        code, text = self.cli("merge-check", "--repo", "acme/app", "--pr", "8", "--head", SHA,
                                              "--tested-head", SHA, "--maker", "codex", "--reviewer", "claude",
                                              "--tier", str(tier))
                        self.assertEqual(code, 1)
                        self.assertIn("Ambiguous orch branch", text)
            # Segments of one family leave no doubt about the maker.
            for branch in ("orch/app-claude-20261229-010000-abcd-claude-20261230-020000-beef",
                           "orch/app-gemini-20261229-010000-abcd-agy-20261230-020000-beef"):
                self.pull(gh, branch)
                named = "claude" if "claude" in branch else "gemini"
                for tier in merge_guard.TIERS:
                    with self.subTest(branch=branch, tier=tier):
                        self.refused("Maker conflicts", maker="codex", reviewer=named, tier=tier)
                        self.refused("Cross-family", reviewer=named, tier=tier)
                        merge_guard.merge_check("acme/app", 8, head=SHA, tested_head=SHA, reviewer="codex", tier=tier)
            self.pull(gh, "orch/app-agy-20261229-010000-abcd")
            self.refused("Maker conflicts", maker="claude", reviewer="gemini")
            merge_guard.merge_check("acme/app", 8, head=SHA, tested_head=SHA, reviewer="claude", maker="gemini")
            for branch in ("topic", "orch/topic", "orch/app-mock-20261229-010000-abcd"):
                self.pull(gh, branch)
                with self.subTest(branch=branch):
                    self.refused("maker family")
                    self.refused("maker family", maker=" ")
                    self.refused("maker family", maker="mock")
                    self.refused("maker family", maker="claude-codex")
                    self.refused("maker family", maker=None)
            self.pull(gh)
            for reviewer in ("", " ", "other", "mock", "claude,codex", None, 7):
                with self.subTest(reviewer=reviewer):
                    self.refused("reviewer family", reviewer=reviewer)
                    self.refused("reviewer family", reviewer=reviewer, tier=0)

    def test_lifted_lock_refuses_head_mismatch(self):
        self.lift()
        other = "b" * 40
        with mock.patch("orch.merge_guard.subprocess.run") as gh:
            self.pull(gh)
            for tier in merge_guard.TIERS:
                with self.subTest(tier=tier):
                    self.refused("commits differ", tested_head=other, tier=tier)
                    self.refused("commits differ", head=other, tier=tier)
                    self.refused("match the PR head", head=other, tested_head=other, tier=tier)
                    self.refused("match the PR head", head=SHA[:12], tested_head=SHA[:12], tier=tier)
                    self.refused("match the PR head", head=SHA.upper(), tested_head=SHA.upper(), tier=tier)
            self.refused("commits differ", tested_head="", tier=0)
            for tier in (1, 2):
                with self.subTest(tier=tier):
                    self.refused("require both", head="", tier=tier)
                    self.refused("require both", tested_head="", tier=tier)
                    self.refused("require both", tested_head=None, tier=tier)
                    self.refused("require both", head="", tested_head=None, tier=tier)
                    self.refused("require both", head="", tested_head="", tier=tier)
            self.refused("require both", head="")
            self.refused("reviewed or tested head", head="", tested_head=None, tier=0)
            self.refused("match the PR head", head="", tested_head="", tier=0)
            self.refused("match the PR head", head="", tested_head=other, tier=0)
            self.refused("match the PR head", head=other, tested_head=None, tier=0)
            # The PR moved after the review.
            self.pull(gh, sha=other)
            for tier in merge_guard.TIERS:
                self.refused("match the PR head", tier=tier)
                code, text = self.cli("merge-check", "--repo", "acme/app", "--pr", "8", "--head", SHA,
                                      "--tested-head", SHA, "--reviewer", "claude", "--tier", str(tier))
                self.assertEqual(code, 1)
                self.assertIn("match the PR head", text)

    def test_lifted_lock_accepts_cross_family_merge(self):
        self.lift()
        args = ("merge-check", "--repo", "acme/app", "--pr", "8", "--reviewer")
        with mock.patch("orch.merge_guard.subprocess.run") as gh:
            for provider, reviewers in (("claude", ("codex", "gemini", "agy", "Antigravity")),
                                        ("codex", ("claude", "gemini", "agy")),
                                        ("gemini", ("claude", "codex")), ("agy", ("claude", "Codex"))):
                self.pull(gh, f"orch/app-{provider}-20261229-010000-abcd")
                for reviewer in reviewers:
                    with self.subTest(provider=provider, reviewer=reviewer):
                        # Tier 1 and Tier 2 (the default) need the reviewed and the tested commit.
                        self.assertEqual(self.cli(*args, reviewer, "--head", SHA, "--tested-head", SHA), (0, ""))
                        for tier in ("1", "2"):
                            self.assertEqual(
                                self.cli(*args, reviewer, "--head", SHA, "--tested-head", SHA, "--tier", tier), (0, ""))
                        # Tier 0: the cross-family lead who merges read the diff. One pinned commit is enough.
                        self.assertEqual(self.cli(*args, reviewer, "--tested-head", SHA, "--tier", "0"), (0, ""))
                        self.assertEqual(self.cli(*args, reviewer, "--head", SHA, "--tier", "0"), (0, ""))
                        self.assertEqual(
                            self.cli(*args, reviewer, "--head", SHA, "--tested-head", SHA, "--tier", "0"), (0, ""))
                        self.assertEqual(self.cli(*args, reviewer, "--head", SHA, "--tested-head", SHA, "--maker",
                                                  provider), (0, ""))
            gh.assert_called_with(["gh", "api", "repos/acme/app/pulls/8"], capture_output=True, text=True,
                                  check=True, timeout=20)
            # Other branches rely on the explicit maker attestation. No item ID is needed in the title.
            self.pull(gh, "topic", title="REM-01a and REM-02 notes")
            self.assertEqual(self.cli(*args, "gemini", "--maker", "claude", "--head", SHA, "--tested-head", SHA),
                             (0, ""))
            self.assertEqual(self.cli(*args, "claude", "--maker", "agy", "--tested-head", SHA, "--tier", "0"), (0, ""))

    def test_lifted_lock_refuses_unverifiable_requests(self):
        self.lift()
        with mock.patch("orch.merge_guard.subprocess.run") as gh:
            self.pull(gh)
            for tier in (3, -1, True, "0", None, 1.0):
                with self.subTest(tier=tier):
                    self.refused("Tier must be", tier=tier)
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                cli.main(["merge-check", "--repo", "acme/app", "--pr", "8", "--head", SHA, "--tested-head", SHA,
                          "--reviewer", "claude", "--tier", "3"])
            gh.assert_not_called()
            with self.assertRaisesRegex(guard.Refused, "OWNER/REPO"):
                merge_guard.merge_check("app", 8, head=SHA, tested_head=SHA, reviewer="claude")
            gh.assert_not_called()
            for stdout in ("", "{", "[]", "{}", json.dumps(dict(title="x", head=dict(ref="topic"))),
                           json.dumps(dict(title="x", head=dict(sha=None, ref="topic"))),
                           json.dumps(dict(title="x", head=dict(sha="a" * 39, ref="topic"))),
                           json.dumps(dict(title="x", head=dict(sha=SHA, ref=None)))):
                gh.return_value.stdout = stdout
                for tier in merge_guard.TIERS:
                    with self.subTest(stdout=stdout, tier=tier):
                        self.refused("Cannot verify", maker="codex", tier=tier)
            for error in (OSError("gh"), subprocess.CalledProcessError(1, "gh"), subprocess.TimeoutExpired("gh", 20)):
                gh.side_effect = error
                with self.subTest(error=error):
                    self.refused("Cannot verify")
                    self.refused("Cannot verify", tier=0)

    def test_tier_never_relaxes_active_lock(self):
        with mock.patch("orch.merge_guard.subprocess.run") as gh:
            self.pull(gh, title="REM-01a: work")
            for tier in merge_guard.TIERS:
                with self.subTest(tier=tier):
                    merge_guard.merge_check("acme/app", 8, head=SHA, reviewer="claude", tier=tier)
                    merge_guard.merge_check("acme/app", 8, head=SHA, tested_head=SHA, reviewer="gemini", tier=tier)
                    self.refused("match the PR head", head="", tested_head=None, tier=tier)
                    self.refused("commits differ", head="", tier=tier)
                    self.refused("Cross-family", reviewer="codex", tier=tier)
                    self.refused("Maker conflicts", reviewer="claude", maker="claude", tier=tier)
            self.pull(gh)
            self.refused("exactly one remediation item", tier=0)
            self.lock.update(liftedBy="owner", liftedWords="\u200b")
            self.save()
            self.refused("exactly one remediation item", tier=0)

    def test_workspace_hook(self):
        check = runpy.run_path(str(TOOLS / "session-guard.py"))["check"]
        for tool in ("Bash", "run_shell_command"):
            event = dict(tool_name=tool, cwd=str(self.base), tool_input={"command": "git status"})
            check(event)
            for command in ("git push", "git -C app push", "git status && gh pr merge 2", "gh api -X PUT pulls/2/merge",
                            "git merge topic", "ORCH_ITEM=REM-02 git -C app push origin HEAD:orch/work"):
                event["tool_input"]["command"] = command
                with self.assertRaises(guard.Refused):
                    check(event)
            event["tool_input"]["command"] = "ORCH_ITEM=REM-01a git -C app push origin HEAD:orch/work"
            check(event)
        self.plan.write_text("tamper")
        with self.assertRaises(guard.Refused):
            check(event)
        proc = subprocess.run([sys.executable, "-I", str(TOOLS / "session-guard.py")], input=json.dumps(event),
                              text=True, capture_output=True)
        self.assertEqual(proc.returncode, 2)

    def test_session_commands_and_attestations(self):
        check = runpy.run_path(str(TOOLS / "session-guard.py"))["check"]
        helper = self.leads / "lead-merge.sh"
        env = f"ORCH_REVIEWER_FAMILY=claude ORCH_REVIEWED_HEAD={SHA}"
        invoke = "reports/leads/lead-merge.sh app 8"
        for tool in ("Bash", "run_shell_command"):
            def run(command):
                check(dict(tool_name=tool, cwd=str(self.base), tool_input={"command": command}))

            helper.write_text("exit 1\n")
            with self.assertRaises(guard.Refused):
                run(f"{env} {invoke}")
            helper.write_text('"$HOME/.local/bin/orch" merge-check --pr 8 || exit 3\n')
            for command in ("cat reports/leads/lead-merge.sh", "grep -n merge", "git merge-base main HEAD",
                            "gh pr list --search merge", "git stash push", "ls # don't recurse", "orch merge-check --pr 8",
                            f"{env} {invoke}", f"env {env} {invoke}", f"export {env}; {invoke}",
                            f"export {env} && {invoke}", f"export ORCH_REVIEWER_FAMILY=claude\n"
                            f"export ORCH_REVIEWED_HEAD={SHA}\n{invoke}", invoke):
                with self.subTest(tool=tool, command=command):
                    run(command)
            for command in ("gh pr merge 8", "gh api -X POST repos/acme/app/merges",
                            "gh api -X PUT repos/acme/app/pulls/8/merge",
                            "git push origin main", "git -C app push origin HEAD:refs/heads/main",
                            "ORCH_ITEM=REM-01a git -C app push origin HEAD:main",
                            f"{env} gh pr merge 8", f"env {env} git push origin main",
                            f"export {env}; gh api --method POST repos/acme/app/merges",
                            f"{env} {invoke} && git push origin main", "git stash push;git push origin main",
                            "cat reports/leads/lead-merge.sh | gh pr merge 8", "ls # don't recurse\ngit push",
                            "ls #comment\ngit push", 'echo "#" && git push', 'echo "$(git push)"',
                            "git push>out", "git -C stash push", "env -u X git push", "gh pr -R acme/app merge 8",
                            "gh api graphql -f query=mergePullRequest", "bash -c 'git push origin main'"):
                with self.subTest(tool=tool, command=command), self.assertRaises(guard.Refused):
                    run(command)

    def test_activation_idempotent_and_busy_refusal(self):
        activate = runpy.run_path(str(TOOLS / "activate-guard.py"))["main"]
        root = self.base / "orch"
        (root / "bin").mkdir(parents=True)
        binary = self.home / ".local/bin/orch"
        binary.parent.mkdir(parents=True)
        binary.symlink_to(root / "bin/orch")
        lead = self.leads / "lead-merge.sh"
        lead.write_text('{ cat "$body"; printf "Co-Authored-By: Alice"; } > "out"\n'
                        'gh pr checks "$pr" || exit 1\n'
                        'gh pr merge "$pr" --match-head-commit "$sha" --squash\n')
        original = lead.read_bytes()
        engine = self.base / "sample-engine/tools/lanes/merge-pr.sh"
        engine.parent.mkdir(parents=True)
        engine.write_text("gh api -X PUT $R/pulls/$N/merge -f sha=$SHA --jq .\n" * 2)
        guard.policy_path().unlink()
        skill = self.home / ".codex/skills/foliage-orch/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("Instructions\n\n   > Always check\n   > the sample data.\n")
        area = self.leads / "sample"
        area.mkdir()
        (area / "lead-run.txt").write_text("lead")
        (area / "runs.txt").touch()
        (self.leads / "lead-wake.py").write_text(
            """news.append(f'- job {rid} ({status}, {time}Z): {title}')
news.append(f'- note: {f}')
text = f'PING {now():%H:%M}Z\\n' + ('\\n'.join(news) if news else '- idle') + '\\nSee ' + str(L / 'BRIEF.md') + ' for details.'
""")
        with mock.patch.object(sys, "argv", ["activate"]), redirect_stdout(io.StringIO()):
            activate()
        self.assertFalse(guard.policy_path().exists())
        self.assertEqual(lead.read_bytes(), original)
        rid = self.finished()
        self.store.update_run(rid, status="running")
        with mock.patch.dict(activate.__globals__, ROOT=root), mock.patch.object(sys, "argv", ["activate", "--activate"]), \
             redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(guard.Refused, "active runs"):
                activate()
            self.assertFalse(guard.policy_path().exists())
            self.store.update_run(rid, status="done")
            activate()
            activate()
        self.assertEqual(engine.read_text().count("merge-check"), 2)
        self.assertEqual(lead.read_text().count("merge-check"), 1)
        self.assertEqual(b"".join(line for line in lead.read_bytes().splitlines(True) if b"merge-check" not in line),
                         original)
        self.assertEqual(guard.policy_path().stat().st_mode & 0o777, 0o600)
        rules = guard.read_policy()
        self.assertEqual(rules["requiredParagraph"], PARAGRAPH)
        self.assertEqual(rules["wakeTemplates"], WAKE)
        self.assertEqual(rules["guardedRepos"], ["app", "client", "orch", "server", "viewer"])
        self.assertEqual(guard.verified_lock(guard.policy()), self.lock)
        skill.write_text("> Changed.\n")
        with mock.patch.object(sys, "argv", ["activate"]), self.assertRaisesRegex(guard.Refused, "disagrees"):
            activate()
        self.assertEqual(guard.read_policy(), rules)
        for directory, key in ((self.home / ".gemini", "BeforeTool"), (self.base / ".claude", "PreToolUse")):
            data = json.loads((directory / "settings.json").read_text())
            self.assertEqual(len(data["hooks"][key]), 1)
