"""Shared fixtures: a hermetic environment and throwaway git repos (zero token spend)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

_CLEARED_PREFIXES = ("ORCH_",)
_CLEARED_VARS = ("XDG_CONFIG_HOME", "XDG_DATA_HOME")


def make_temp_repo(root: Path, name: str = "sample-repo") -> Path:
    """A tiny committed repo with a passing tools/gate.sh."""
    repo = root / name
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    # Portable alternative to `git init -b main` (needs git >= 2.28).
    subprocess.run(["git", "-C", str(repo), "symbolic-ref", "HEAD", "refs/heads/main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "commit.gpgsign", "false"], check=True)
    (repo / "README.md").write_text("# Sample\n")
    (repo / "tools").mkdir()
    gate = repo / "tools" / "gate.sh"
    gate.write_text("#!/bin/sh\nset -eu\necho 'gate-ok'\n")
    gate.chmod(0o755)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, capture_output=True)
    return repo


class HermeticTestCase(unittest.TestCase):
    """Isolated HOME / ORCH_HOME / ORCH_CONFIG_DIR with every ORCH_* and XDG_* override cleared.

    Guarantees tests never read a developer's real config, credentials, CLI logs, or system-wide
    systemd slice units and never publish to a configured webhook.
    """

    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in list(os.environ):
            if key.startswith(_CLEARED_PREFIXES) or key in _CLEARED_VARS:
                del os.environ[key]
        self.home = self.base / "home"
        self.home.mkdir()
        self.orch_home = self.base / "orch-home"
        self.config_dir = self.base / "orch-config"
        os.environ["HOME"] = str(self.home)
        os.environ["ORCH_HOME"] = str(self.orch_home)
        os.environ["ORCH_CONFIG_DIR"] = str(self.config_dir)
        # A slice unit installed system-wide on the developer's machine must not change a test.
        units = mock.patch("orch.supervisor.SYSTEM_UNIT_DIRS", ())
        units.start()
        self.addCleanup(units.stop)

    def write_config(self, cfg: dict, *, directory: Path | None = None) -> Path:
        path = (directory or self.config_dir) / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return path
