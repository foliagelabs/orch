"""Process-tree tracking where no cgroup holds a run together (macOS, Linux without systemd).

A process group alone is not enough: coding CLIs start their tools in sessions of their own,
and a child whose parent has exited belongs to nobody. So orch watches the tree while the run
works, remembers every process it saw, and finds the rest by the ``ORCH_RUN_ID`` variable that
each worker inherits. A process is identified by pid *and* start time, so a reused pid is never
signalled.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

MARKER = "ORCH_RUN_ID"


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    pgid: int
    rss: int  # bytes
    zombie: bool
    started: str


def ps_command(*columns: str, flags: str = "-ax") -> list[str]:
    """`ps` without headers. One ``-o`` per column: macOS reads ``-o pid=,ppid=`` as "pid, titled ,ppid="."""
    return ["ps", flags, *(part for column in columns for part in ("-o", f"{column}="))]


def snapshot() -> dict[int, Proc]:
    """All visible processes (`ps` with the options that Linux and macOS share)."""
    env = {**os.environ, "LC_ALL": "C"}
    try:
        out = subprocess.run(
            ps_command("pid", "ppid", "pgid", "rss", "stat", "lstart"),
            capture_output=True,
            text=True,
            errors="replace",
            env=env,
            check=False,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    procs: dict[int, Proc] = {}
    for line in out.splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        try:
            pid, ppid, pgid, rss = (int(x) for x in parts[:4])
        except ValueError:
            continue
        procs[pid] = Proc(pid, ppid, pgid, rss * 1024, parts[4].startswith("Z"), parts[5].strip())
    return procs


def marked_pids(run_id: str) -> set[int]:
    """Processes whose environment carries this run's id. Best effort: macOS hides some of them."""
    needle = f"{MARKER}={run_id}"
    found: set[int] = set()
    if sys.platform.startswith("linux"):
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    if needle.encode() in (entry / "environ").read_bytes().split(b"\0"):
                        found.add(int(entry.name))
                except OSError:
                    continue
        return found
    try:
        out = subprocess.run(
            ps_command("pid", "command", flags="-axEww"),
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return found
    for line in out.splitlines():
        pid, _, rest = line.strip().partition(" ")
        if pid.isdigit() and needle in rest.split():
            found.add(int(pid))
    return found


def _own_line(procs: dict[int, Proc]) -> set[int]:
    """This process and its ancestors: never part of a run we stop."""
    line = {0, 1}
    pid = os.getpid()
    while pid not in line:
        line.add(pid)
        pid = procs[pid].ppid if pid in procs else 1
    return line


class RunTree:
    """The processes of one run, remembered from poll to poll."""

    def __init__(self, run_id: str, root_pid: int | None = None, root_started: str = ""):
        self.run_id = run_id
        self.known: dict[int, str] = {}
        if root_pid:
            now = snapshot().get(root_pid)
            if now and (not root_started or now.started == root_started):
                self.known[root_pid] = now.started

    def poll(self, *, marked: bool = False) -> list[Proc]:
        """Live members now: known ones, their descendants, those in their groups, marked ones."""
        procs = snapshot()
        exclude = _own_line(procs)
        members = {pid for pid, started in self.known.items() if pid in procs and procs[pid].started == started}
        if marked:
            members |= {pid for pid in marked_pids(self.run_id) if pid in procs}
        members -= exclude
        # Only groups led by a member: a group we merely share with others is not ours to stop.
        while True:
            groups = {pid for pid in members if procs[pid].pgid == pid}
            more = {
                p.pid for p in procs.values() if (p.ppid in members or p.pgid in groups) and p.pid not in exclude
            } - members
            if not more:
                break
            members |= more
        for pid in members:
            self.known[pid] = procs[pid].started
        return [procs[pid] for pid in members if not procs[pid].zombie]

    def kill(self, grace: float = 2.0) -> int:
        """SIGTERM, a short grace, then SIGKILL until nothing is left. Returns how many survived."""
        alive = self.poll(marked=True)
        self._signal(alive, signal.SIGTERM)
        deadline = time.monotonic() + grace
        while alive and time.monotonic() < deadline:
            time.sleep(0.1)
            alive = self.poll()
        for _ in range(10):
            alive = self.poll(marked=True)
            if not alive:
                return 0
            self._signal(alive, signal.SIGKILL)
            time.sleep(0.1)
        return len(self.poll(marked=True))

    @staticmethod
    def _signal(procs: list[Proc], sig: int) -> None:
        for proc in procs:
            try:
                os.kill(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass


def started_at(pid: int) -> str:
    """Start-time identity of a pid ('' when it is gone)."""
    proc = snapshot().get(pid)
    return proc.started if proc else ""
