"""`orch prune`: only finished, clean, pushed workspaces inside the store are ever deleted."""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import subprocess
import unittest

from _support import HermeticTestCase, make_temp_repo

from orch.cli import main as cli_main
from orch.prune import format_report, parse_statuses, prune_workspaces
from orch.store import FINISHED_STATUSES, Store

GIT_IDENTITY = ("-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false")


def git(*args: str) -> None:
    subprocess.run(["git", *GIT_IDENTITY, *args], check=True, capture_output=True)


class TestPrune(HermeticTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store = Store(self.orch_home)
        self.workspaces = self.store.root / "workspaces"
        self.source = make_temp_repo(self.base, name="app")

    def record(self, run_id: str, workspace: Path, *, status: str = "done", age_days: float = 10.0) -> None:
        self.store.create_run(
            run_id=run_id,
            repo="app",
            repo_path=str(self.source),
            workspace_path=str(workspace),
            branch=f"orch/{run_id}",
            title=run_id,
            provider="mock",
            model="mock",
            effort="",
            mode="solo",
            isolation="dev",
            operator="alice",
            host="dev-workstation",
        )
        ended = datetime.now(timezone.utc) - timedelta(days=age_days)
        self.store.update_run(run_id, status=status, ended_at=ended.isoformat().replace("+00:00", "Z"))

    def make_run(self, run_id: str, *, status: str = "done", age_days: float = 10.0) -> Path:
        """An isolated clone on orch/<run_id>, exactly like a dispatched run's workspace."""
        ws = self.workspaces / run_id
        ws.parent.mkdir(parents=True, exist_ok=True)
        git("clone", "-q", "--local", str(self.source), str(ws))
        git("-C", str(ws), "checkout", "-q", "-b", f"orch/{run_id}")
        self.record(run_id, ws, status=status, age_days=age_days)
        return ws

    @staticmethod
    def reasons(report: dict) -> dict[str, str]:
        return {item["runId"]: item["reason"] for item in report["skipped"]}

    def test_dry_run_then_prune_a_clean_finished_workspace(self) -> None:
        ws = self.make_run("app-old")
        report = prune_workspaces(self.store, dry_run=True)
        self.assertTrue(report["dryRun"])
        self.assertEqual([p["runId"] for p in report["pruned"]], ["app-old"])
        self.assertTrue(ws.is_dir(), "a dry run must not delete anything")
        self.assertIn("Dry run: nothing was deleted", format_report(report))

        report = prune_workspaces(self.store)
        self.assertEqual([p["runId"] for p in report["pruned"]], ["app-old"])
        self.assertFalse(report["pruned"][0]["forced"])
        self.assertGreater(report["freedBytes"], 0)
        self.assertFalse(ws.exists())
        self.assertEqual(self.store.get_run("app-old")["status"], "done")  # type: ignore[index]
        self.assertEqual(self.store.list_events("app-old")[-1]["kind"], "pruned")
        self.assertTrue(self.source.is_dir(), "the source repository is never touched")

    def test_unsafe_or_ineligible_workspaces_are_skipped(self) -> None:
        self.make_run("active", status="running")
        self.make_run("recent", age_days=0.5)
        self.make_run("failed-run", status="failed")
        dirty = self.make_run("dirty")
        (dirty / "notes.txt").write_text("uncommitted agent output\n")
        unpushed = self.make_run("unpushed")
        (unpushed / "feature.txt").write_text("committed but never pushed\n")
        git("-C", str(unpushed), "add", "feature.txt")
        git("-C", str(unpushed), "commit", "-q", "-m", "agent work")
        (self.workspaces / "orphan").mkdir()

        report = prune_workspaces(self.store, statuses=("done",))
        self.assertEqual(report["pruned"], [])
        reasons = self.reasons(report)
        self.assertIn("active", reasons["active"])
        self.assertIn("less than 7 day", reasons["recent"])
        self.assertIn("not selected", reasons["failed-run"])
        self.assertIn("uncommitted changes", reasons["dirty"])
        self.assertIn("unpushed commits on orch/unpushed", reasons["unpushed"])
        self.assertIn("orphan", reasons["orphan"])

        forced = prune_workspaces(self.store, older_than_days=None, force=True)
        self.assertEqual(sorted(p["runId"] for p in forced["pruned"]), ["dirty", "failed-run", "recent", "unpushed"])
        self.assertTrue(all(p["forced"] == (p["runId"] in ("dirty", "unpushed")) for p in forced["pruned"]))
        self.assertTrue((self.workspaces / "active").is_dir(), "active runs are never pruned, even with --force")
        self.assertTrue((self.workspaces / "orphan").is_dir(), "unknown directories are left for a human")
        self.assertFalse(dirty.exists())

    def test_symlinks_out_of_the_store_are_never_followed(self) -> None:
        precious = self.base / "precious"
        precious.mkdir()
        (precious / "keep.txt").write_text("keep me\n")
        self.workspaces.mkdir(parents=True, exist_ok=True)
        link = self.workspaces / "linked"
        link.symlink_to(precious, target_is_directory=True)
        self.record("linked", link, age_days=400)
        report = prune_workspaces(self.store, older_than_days=None, force=True)
        self.assertEqual(report["pruned"], [])
        self.assertTrue((precious / "keep.txt").is_file())
        self.assertTrue(link.is_symlink())

    def test_keeps_precede_even_force_and_all_finished(self):
        first, second = self.home / "keep", self.base / "keep-more"
        first.write_text("# ignore\napp-\twhy\n  *beef # suffix\n")
        second.write_text("exact  with notes\n1234\nother-*\n")
        self.write_config({"keep_files": ["~/keep", str(second)]})
        names = ["app-one", "test-beef", "exact", "tail-1234", "other-name"]
        for name in names + ["free"]:
            self.make_run(name, status="done-unverified")
        for dry_run in (True, False):
            result = prune_workspaces(self.store, dry_run=dry_run, force=True, older_than_days=None)
            self.assertEqual([item["runId"] for item in result["pruned"]], ["free"])
            self.assertEqual(self.reasons(result), {name: "protected by keep list" for name in names})
            self.assertTrue(all((self.workspaces / name).is_dir() for name in names))

    def test_broken_keep_configuration_aborts_before_deletion(self):
        ws = self.make_run("old")
        for bad in ("string", [None], ["relative"], ["~/missing"], None):
            self.write_config({"keep_files": bad})
            with self.assertRaises(ValueError):
                prune_workspaces(self.store, force=True)
            self.assertTrue(ws.exists())

    def test_status_parsing_and_cli(self) -> None:
        self.assertEqual(parse_statuses(None), FINISHED_STATUSES)
        self.assertEqual(parse_statuses(" Done,failed,done "), ("done", "failed"))
        with self.assertRaises(ValueError):
            parse_statuses("running")

        self.make_run("cli-old")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_main(["prune", "--dry-run", "--all-finished", "--json"])
        self.assertEqual(code, 0, err.getvalue())
        report = json.loads(out.getvalue())
        self.assertTrue(report["dryRun"])
        self.assertEqual([p["runId"] for p in report["pruned"]], ["cli-old"])
        self.assertTrue((self.workspaces / "cli-old").is_dir())

        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(cli_main(["prune", "--status", "running"]), 1)
        self.assertIn("--status accepts", err.getvalue())


if __name__ == "__main__":
    unittest.main()
