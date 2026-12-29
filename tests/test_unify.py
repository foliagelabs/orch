"""Migration tests with a private store and synthetic launchers only."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from unittest import mock

from _support import HermeticTestCase
from orch import guard
from orch.store import Store

ROOT = Path(__file__).resolve().parents[1]


class TestUnify(HermeticTestCase):
    def setUp(self):
        super().setUp()
        self.main = runpy.run_path(str(ROOT / "tools/unify-orch.py"))["main"]
        root = self.base / "canonical"
        self.binary = root / "bin/orch"
        self.binary.parent.mkdir(parents=True)
        shutil.copy(ROOT / "bin/orch", self.binary)
        (root / "orch").symlink_to(ROOT / "orch", target_is_directory=True)
        self.main.__globals__["ROOT"] = root
        self.link = self.home / "bin/orch"
        self.link.parent.mkdir()
        self.link.symlink_to(self.binary)
        os.environ["PATH"] = str(self.link.parent) + os.pathsep + str(Path(sys.executable).parent)
        self.store = Store()
        for name in ("app-one", "other-1234", "old", "unlisted"):
            (self.store.root / "workspaces" / name).mkdir(parents=True)
        self.keep = self.base / "keep"
        self.keep.write_text("old\napp-one # keep")
        self.source = self.base / "another"
        self.source.write_bytes(b"# note\r\napp-one\talso needed\r\n1234\tlast part\n")
        self.config = self.write_config({
            "//comment": "keep this", "project_map": {"~/bin": "live", "~/gone": "old"},
            "keep_files": [str(self.source)],
        })
        self.deploy = self.base / "deploy/bin/orch"
        self.remote = self.base / "remote/bin/orch"
        self.wrapper = self.base / "entry.sh"
        for path in (self.deploy, self.remote, self.wrapper):
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text("#!/bin/sh\nexit 9\n")
            path.chmod(0o755)
        self.args = ["--entry", str(self.deploy), "--remote-entry", str(self.remote),
                     "--remote-entry", str(self.wrapper), "--keep-file", str(self.keep),
                     "--merge-from", str(self.source)]
        self.files = (self.deploy, self.remote, self.wrapper, self.config, self.keep, self.source)

    def snapshot(self):
        return [(path.is_symlink(), path.read_bytes(), path.stat().st_mtime_ns) for path in self.files]

    def invoke(self, *args):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(guard, "verified_lock", return_value={"active": True}):
            self.main([*self.args, *args])
        return out.getvalue()

    def test_preflight_reports_exact_missing_keys_without_changing_files(self):
        before = self.snapshot()
        report = self.invoke()
        self.assertIn("Missing project: ~/gone", report)
        self.assertIn("matching local workspaces: 3", report)
        self.assertIn("prune --dry-run verified", report)
        self.assertEqual(self.snapshot(), before)

    def test_idempotent_cutover_keeps_notes_and_redirects_local_work(self):
        self.invoke("--apply", "--retire-remote")
        self.assertEqual(self.deploy.resolve(), self.binary)
        self.assertEqual(self.link.resolve(), self.binary)
        self.assertEqual(json.loads(self.config.read_text()), {
            "//comment": "keep this", "project_map": {"~/bin": "live"}, "keep_files": [str(self.keep)]})
        self.assertEqual(self.keep.read_bytes(), b"old\napp-one # keep\n" + self.source.read_bytes())
        for command in ([sys.executable, str(self.remote)], ["/bin/sh", str(self.wrapper)]):
            out = subprocess.check_output([*command, "status", "--json"])
            self.assertIn("groups", json.loads(out))
            blocked = subprocess.run([*command, "dispatch", "--host", "other"], capture_output=True)
            self.assertIn(b"retired", blocked.stderr)
        before = self.snapshot()
        self.assertIn("Applied 0 file changes", self.invoke("--apply", "--retire-remote"))
        self.assertEqual(self.snapshot(), before)

    def test_refuse_worker_busy_store_and_unacknowledged_ssh_retirement(self):
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "retire-remote"):
            self.invoke("--apply")
        with mock.patch.dict(os.environ, ORCH_RUN_ID="app-test"), self.assertRaisesRegex(ValueError, "outside workers"):
            self.invoke("--apply", "--retire-remote")
        self.store.create_run(run_id="active", repo="app", repo_path="", workspace_path="", branch="orch/test",
                              title="test", provider="mock", model="mock", effort="", mode="solo", isolation="dev")
        with self.assertRaisesRegex(ValueError, "active runs"):
            self.invoke("--apply", "--retire-remote")
        self.assertEqual(self.snapshot(), before)

    def test_unlisted_path_shadow_blocks_apply(self):
        self.link.unlink()
        self.link.symlink_to(self.deploy)
        with self.assertRaisesRegex(ValueError, "PATH launchers"):
            self.invoke("--apply", "--retire-remote")
        self.assertFalse(self.deploy.is_symlink())
