"""Isolated local git clones (safe for nested swarms) and local build semaphore."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Iterator

from .config import workspace_root as configured_workspace_root

# Module-local alias so tests can patch the lock-wait sleep without replacing the global
# time.sleep, which Python 3.11's subprocess.Popen._wait polls with under a timeout.
_sleep = time.sleep

# POSIX sh (no bashisms) so the guard also works where bash is absent.
PROTECTED_PRE_PUSH_HOOK = """#!/bin/sh
# Installed by orch: agents work on orch/<run-id> branches and must never push main/master.
while read -r local_ref local_sha remote_ref remote_sha; do
  case "$remote_ref" in
    refs/heads/main|refs/heads/master)
      echo "orch guard: pushing directly to $remote_ref is blocked" >&2
      exit 1
      ;;
  esac
done
exit 0
"""

# CPU gates (Tier 1 and Tier 2) share this many slots. GPU and browser gates keep their own single slot.
CPU_GATE_SLOTS = 2
GATE_POLL_SEC = 0.5
# An origin with credentials in it does not match, so a token never reaches a label or a record.
GITHUB_ORIGIN = re.compile(r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)"
                           r"([^/]+/[^/]+?)(?:\.git)?/?")
# OWNER/REPO as GitHub writes them. A dot segment would climb out of ``repos/`` in an API path.
GITHUB_SLUG = re.compile(r"[A-Za-z0-9-]+/(?!\.\.?$)[A-Za-z0-9._-]+")


def resolve_repo_path(repo: str, workspace_root: Path | None = None) -> tuple[str, Path]:
    """Resolve a repo name (e.g. ``app``) or a path to ``(repo_name, path)``.

    Names are resolved under ``workspace_root``: ORCH_WORKSPACE_ROOT > config.json
    ``workspace_root`` > the current directory.
    """
    candidate = Path(repo).expanduser()
    if candidate.is_dir() and (candidate / ".git").exists():
        resolved = candidate.resolve()
        return resolved.name, resolved
    root = (workspace_root or configured_workspace_root()).resolve()
    named = (root / repo).resolve()
    if not named.is_relative_to(root):
        raise ValueError(f"Repo escapes workspace root: {repo}")
    if not named.is_dir() or not (named / ".git").exists():
        raise ValueError(
            f"Git repository not found: {named} (set ORCH_WORKSPACE_ROOT or workspace_root in config.json, "
            "or pass a path)"
        )
    return named.name, named


def default_branch(repo_path: Path) -> str:
    """Detect origin/main if present, otherwise current HEAD branch/commit."""
    for ref in ("origin/main", "main", "origin/master", "master", "HEAD"):
        p = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "--verify", "--quiet", ref],
            capture_output=True,
            text=True,
            check=False,
        )
        if p.returncode == 0:
            return ref
    return "HEAD"


def prepare_workspace(
    *,
    store_root: Path,
    repo_path: Path,
    run_id: str,
    branch: str | None = None,
    base_ref: str | None = None,
) -> tuple[Path, str]:
    """Create a fast hardlinked local clone on an isolated orch/<run_id> branch.

    Using a self-contained local clone rather than a linked worktree allows nested
    swarms (Claude worktrees, Agy share/branch workspaces, Codex subagents) to manage
    internal branches without contending on the parent repo's .git directory.
    """
    workspaces_dir = store_root / "workspaces"
    workspaces_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = (workspaces_dir / run_id).resolve()
    if dest.exists():
        raise ValueError(f"Workspace already exists: {dest}")

    target_branch = branch or f"orch/{run_id}"
    if target_branch in ("main", "master"):
        raise ValueError("Refusing to run an agent directly on main/master")

    same_fs = os.stat(repo_path).st_dev == os.stat(workspaces_dir).st_dev
    clone_flags = ["--local", "--no-checkout"] if same_fs else ["--no-hardlinks", "--no-checkout"]
    clone = subprocess.run(
        ["git", "clone", *clone_flags, str(repo_path), str(dest)],
        capture_output=True,
        text=True,
        check=False,
    )
    if clone.returncode != 0:
        raise RuntimeError(f"git clone --local failed: {clone.stderr.strip()}")

    base = base_ref or default_branch(repo_path)
    # Resolve the base commit SHA from the source repo so origin/main is honored even if local main lags.
    sha_proc = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", base],
        capture_output=True,
        text=True,
        check=True,
    )
    base_sha = sha_proc.stdout.strip()

    checkout = subprocess.run(
        ["git", "-C", str(dest), "checkout", "-b", target_branch, base_sha],
        capture_output=True,
        text=True,
        check=False,
    )
    if checkout.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        raise RuntimeError(f"git checkout -b {target_branch} failed: {checkout.stderr.strip()}")

    hook_path = dest / ".git" / "hooks" / "pre-push"
    hook_path.write_text(PROTECTED_PRE_PUSH_HOOK)
    hook_path.chmod(0o700)
    return dest, target_branch


def workspace_head(workspace: Path) -> str:
    """Full commit id. Never fall through to a parent repository."""
    if not (workspace / ".git").exists():
        return ""
    try:
        proc = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=workspace,
                              capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def workspace_tree(workspace: Path) -> str:
    """Full tree id of HEAD. Two commits with one tree hold the same files."""
    if not (workspace / ".git").exists():
        return ""
    try:
        proc = subprocess.run(["git", "rev-parse", "--verify", "HEAD^{tree}"], cwd=workspace,
                              capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def github_repo(*checkouts: Path) -> str:
    """OWNER/REPO of the first checkout whose origin is on GitHub, or "".

    A run workspace is cloned from a local source repository, so its own origin is a path. Pass the
    workspace first and the source repository after it.
    """
    for checkout in checkouts:
        if not (checkout / ".git").exists():
            continue
        try:
            proc = subprocess.run(["git", "config", "--get", "remote.origin.url"], cwd=checkout,
                                  capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            continue
        match = GITHUB_ORIGIN.fullmatch(proc.stdout.strip())
        if match and GITHUB_SLUG.fullmatch(match[1]):
            return match[1]
    return ""


def inspect_workspace(workspace_path: Path) -> dict[str, object]:
    """Return branch, short status, diffstat, and recent commits for a task workspace."""
    if not workspace_path.is_dir():
        return {"exists": False}

    def git(*args: str) -> str:
        p = subprocess.run(
            ["git", "-C", str(workspace_path), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        return p.stdout.strip()

    return {
        "exists": True,
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "head": git("rev-parse", "--short", "HEAD"),
        "status": git("status", "--short"),
        "diffStat": git("diff", "--stat"),
        "recentCommits": git("log", "-n", "5", "--oneline"),
    }


@contextmanager
def verify_run_lock(store_root: Path, run_id: str) -> Iterator[None]:
    """Hold the one verification of a run (``runs/<run-id>/verify.lock``), or refuse at once.

    It never waits. A second verify of the same run would write over the running marker of the first
    and leave the workspace open to ``orch prune`` while that gate still runs. The kernel drops the
    lock when its holder dies, so a verify that was killed blocks nobody.
    """
    if not run_id or Path(run_id).name != run_id or run_id in (".", ".."):
        raise ValueError(f"Unknown run_id: {run_id}")
    run_dir = store_root / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    f = (run_dir / "verify.lock").open("a")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"Run {run_id} is being verified. Wait for that gate to finish.") from None
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
    finally:
        f.close()


@contextmanager
def cpu_gate_lock(store_root: Path, slots: int = CPU_GATE_SLOTS, timeout: float | None = None) -> Iterator[int]:
    """Hold one of the CPU gate slots (``locks/gate-slot-N.lock``) and yield its number.

    Waits for whichever slot frees first. With ``timeout`` it raises ``TimeoutError`` once that many
    seconds have passed with every slot held. The files are not those of ``build_gate_lock``, so a CPU
    gate never waits for a GPU or browser gate, nor the other way round.
    """
    locks_dir = store_root / "locks"
    locks_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        for idx in range(max(1, slots)):
            f = (locks_dir / f"gate-slot-{idx}.lock").open("a")
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                f.close()
                continue
            try:
                yield idx
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
                f.close()
            return
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("Every CPU gate slot is held")
        _sleep(GATE_POLL_SEC)


@contextmanager
def build_gate_lock(store_root: Path, slots: int = 1) -> Iterator[int]:
    """Serialize GPU and browser verification runs via local flock (one slot: ``locks/gate-0.lock``)."""
    locks_dir = store_root / "locks"
    locks_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    slot_count = max(1, slots)
    # Try non-blocking across slots first, then block on slot 0.
    for idx in range(slot_count):
        f = (locks_dir / f"gate-{idx}.lock").open("a")
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield idx
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
                f.close()
            return
        except BlockingIOError:
            f.close()
    f = (locks_dir / "gate-0.lock").open("a")
    fcntl.flock(f, fcntl.LOCK_EX)
    try:
        yield 0
    finally:
        fcntl.flock(f, fcntl.LOCK_UN)
        f.close()
