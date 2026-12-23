"""Test base for orch hosts: a fake network of temporary "machines" that run the real host agent."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from _support import HermeticTestCase, make_temp_repo

from orch import hosts, remote
from orch.host_agent import _is_free
from orch.proctree import RunTree, ps_command
from orch.store import Store

FAKE_SSH = Path(__file__).with_name("_fake_ssh.py")

# A provider CLI for the far side: speaks Claude Code's stream-json and leaves a child in a session of its own.
FAKE_CLAUDE = """
import json, os, subprocess, sys, time
home = os.path.expanduser("~")
if "--version" in sys.argv: print("9.9.9 (fake)"); sys.exit()
if sys.argv[1:3] == ["auth", "status"]:
    ok = not os.path.exists(home + "/logged-out")
    print(json.dumps({"loggedIn": ok})); sys.exit(0 if ok else 1)
print(json.dumps({"type": "system", "subtype": "init", "session_id": "s-1", "model": "fake"}), flush=True)
hold = "import sys, time; block = bytearray(int(sys.argv[1])); time.sleep(120)"
size = "300000000" if "EAT_MEMORY" in sys.argv[-1] else "1"
if "ORPHAN" in sys.argv[-1]:
    # started by a parent that is already gone, in its own session: neither child nor group member
    middle = "import subprocess, sys; p = subprocess.Popen(sys.argv[1:], start_new_session=True, stdout=subprocess.DEVNULL); print(p.pid)"
    pid = subprocess.run([sys.executable, "-c", middle, sys.executable, "-c", hold, size], stdout=subprocess.PIPE, text=True).stdout
else:
    pid = subprocess.Popen([sys.executable, "-c", hold, size], start_new_session=True).pid
open(home + "/child.pid", "w").write(str(pid).strip())
time.sleep(120)
"""


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False).stdout
    return bool(out.strip()) and not out.strip().startswith("Z")


class HostsTestCase(HermeticTestCase):
    """One main machine (this process) and the machines named in ``BOXES``, reachable by the fake ssh."""

    BOXES: dict[str, dict] = {"build-box": {}}
    INSTALL = True

    def setUp(self) -> None:
        super().setUp()
        self.net = self.base / "net"
        tools = self.base / "tools-bin"
        tools.mkdir()
        self._script(tools / "ssh", f'exec "{sys.executable}" -I "{FAKE_SSH}" "$@"')
        os.environ["PATH"] = f"{tools}{os.pathsep}{os.environ['PATH']}"
        os.environ["FAKE_SSH_ROOT"] = str(self.net)
        os.environ.pop("XDG_RUNTIME_DIR", None)
        self.repo = make_temp_repo(self.base, "sample repo")
        entries = []
        for name, extra in self.BOXES.items():
            home = self.net / f"alice@{name}" / "home"
            (home / ".local" / "bin").mkdir(parents=True)
            self._script(home / ".local" / "bin" / "python3", f'exec "{sys.executable}" "$@"')
            self.set_mode("ok", name)
            entries.append({
                "name": name, "ssh": f"alice@{name}", "orch_home": "~/orch home", "min_free_memory": "1M",
                "min_free_disk": "1M", "nice": 1, **extra,
            })
        self.write_config({"hosts": entries})
        self.store = Store(self.orch_home)
        self.addCleanup(self._stop_everything)
        if self.INSTALL:
            for host in remote.configured_hosts():
                remote.install(host)

    @staticmethod
    def _script(path: Path, body: str) -> None:
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def _stop_everything(self) -> None:
        for lock in (self.orch_home / "locks").glob("follow-*.lock"):
            if not _is_free(lock):
                try:
                    os.kill(int(lock.read_text() or 0), signal.SIGKILL)
                except (ProcessLookupError, ValueError):
                    pass
        # A process may start another one while the list is read, so look again until nothing is left.
        for _ in range(20):
            procs = subprocess.run(ps_command("pid", "command", flags="-axww"), capture_output=True, text=True, check=False).stdout
            left = [
                int(pid) for pid, _, command in (line.strip().partition(" ") for line in procs.splitlines())
                if str(self.base) in command and int(pid) != os.getpid()
            ]
            if not left:
                break
            for pid in left:
                RunTree("-", pid).kill(grace=0)
            time.sleep(0.05)

    # -- the network ------------------------------------------------------------------------

    def set_mode(self, mode: str, name: str = "build-box") -> None:
        box = self.net / f"alice@{name}"
        (box / "mode.new").write_text(mode)
        os.replace(box / "mode.new", box / "mode")

    def ssh_calls(self) -> list[dict]:
        log = self.net / "calls.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    # -- the other machine --------------------------------------------------------------------

    def box_home(self, name: str = "build-box") -> Path:
        return self.net / f"alice@{name}" / "home"

    def box_store(self, name: str = "build-box") -> Store:
        return Store(self.box_home(name) / "orch home")

    def box_workspace(self, run_id: str, name: str = "build-box") -> Path:
        return self.box_home(name) / "orch home" / "workspaces" / run_id

    def give_claude(self, name: str = "build-box") -> None:
        script = self.box_home(name) / "fake_claude.py"
        script.write_text(FAKE_CLAUDE)
        self._script(self.box_home(name) / ".local" / "bin" / "claude", f'exec "{sys.executable}" "{script}" "$@"')

    def child_pid(self, name: str = "build-box") -> int:
        path = self.box_home(name) / "child.pid"
        self.wait_for(lambda: path.exists() and path.read_text().strip())
        return int(path.read_text())

    # -- shortcuts ----------------------------------------------------------------------------

    def configure(self, name: str = "build-box", **changes: object) -> None:
        path = self.config_dir / "config.json"
        cfg = json.loads(path.read_text())
        next(h for h in cfg["hosts"] if h["name"] == name).update(changes)
        path.write_text(json.dumps(cfg))

    def dispatch(self, host: str | None = "build-box", **kw: object) -> dict:
        args: dict = {
            "repo": str(self.repo), "provider": "mock", "mode": "solo", "title": "Remote work",
            "prompt": "Do the thing", "mock_duration": 0.2, **kw,
        }
        return hosts.dispatch(self.store, host=host, **args)[0]

    def finish(self, run: dict, timeout: float = 40) -> dict:
        return hosts.wait_finished(self.store, run["run_id"], timeout=timeout)

    def wait_for(self, check, timeout: float = 25):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            value = check()
            if value:
                return value
            time.sleep(0.05)
        self.fail("timed out waiting for a condition")

    def run_status(self, run: dict) -> str:
        return (self.store.get_run(run["run_id"]) or {}).get("status", "")
