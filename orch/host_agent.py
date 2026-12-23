"""The far side of `orch hosts`: answers one request per ssh connection, on the machine that does the work.

The main machine runs this module through ssh (see orch/hosts.py). The request is one JSON line on
stdin, so prompts never appear in an argument list. The answer is one marked JSON line on stdout;
anything a login shell prints around it is ignored. Runs are ordinary local runs of this machine:
its own store, its own detached supervisor. They do not need the connection that started them.

Nothing here reads, stores or sends a credential. A provider CLI that is not logged in is reported.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any, Callable, Iterator

from . import __version__
from .clients import REAL_PROVIDERS, preflight
from .config import parse_size
from .proctree import RunTree, started_at
from .store import ACTIVE_STATUSES, Store, parse_utc, sanitize_id, utc_now
from .supervisor import (
    _hosted_prefix,
    _kill_run,
    linger_enabled,
    orch_env,
    probe_systemd_scope,
    spawn_detached,
    verify_run,
)
from .workspace import inspect_workspace, prepare_workspace

PROTOCOL = 1
REPLY_MARK = "ORCH-REPLY"
FRAME_MARK = "ORCH-FRAME"
OWNER_MARK = "orch-owner"  # inside .git of every clone and mirror orch makes: only those are ever deleted
WIP_LIMIT_BYTES = 200 * 1024**2
START_GRACE_SECONDS = 60
MIRROR_KEEP_SECONDS = 3600
EXEC_SILENCE_SECONDS = 60  # the main machine sends a heartbeat every 10 s
RUN_FIELDS = (
    "status", "current_step", "session_id", "error", "summary", "subagents", "metrics", "gate",
    "model", "heartbeat_at", "ended_at",
)
# Where the CLIs keep a login in the macOS keychain. Only the item's existence is checked, never its value.
KEYCHAIN_SERVICES = {"claude": "Claude Code-credentials", "codex": "Codex Auth"}


class Refused(Exception):
    """A request this machine understands but will not do; ``kind`` tells the caller why."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def build_id() -> str:
    """Fingerprint of the installed source, so two machines can tell whether they run the same code."""
    digest = hashlib.sha256()
    for path in sorted(Path(__file__).resolve().parent.glob("*.py")):
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()[:12]


# -- this machine ------------------------------------------------------------------------------


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return _output(["sysctl", "-n", "kern.boottime"])


def _output(cmd: list[str], timeout: float = 10) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def free_memory() -> int | None:
    """Memory a new process could use without swapping, in bytes."""
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    text = _output(["vm_stat"])
    size = re.search(r"page size of (\d+) bytes", text)
    if not size:
        return None
    pages = {m[0].strip().lower(): int(m[1]) for m in re.findall(r"^([^:\n]+):\s+(\d+)\.", text, re.MULTILINE)}
    usable = ("pages free", "pages inactive", "pages speculative", "pages purgeable")
    return int(size.group(1)) * sum(pages.get(key, 0) for key in usable)


def expand(raw: str) -> Path:
    return Path(raw).expanduser()


def workspaces_dir(store: Store, req: dict[str, Any]) -> Path:
    raw = str((req.get("host") or {}).get("workspace_root") or "")
    path = expand(raw) if raw else store.root / "workspaces"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path.resolve()


def login_state(provider: str) -> dict[str, Any]:
    """Is this CLI usable from an ssh session? Plain words, no account data."""
    try:
        res = preflight(provider)
    except (OSError, subprocess.SubprocessError):
        return {"ok": False, "detail": "the CLI did not answer in time"}
    if res.get("ok"):
        return {"ok": True, "detail": "logged in", "version": str(res.get("version") or "")[:60]}
    if "binary" not in res:
        return {"ok": False, "detail": "not installed (or not on PATH for ssh; see \"path\")"}
    detail = "not logged in on this machine; log in there yourself, orch never copies a login"
    if platform.system() == "Darwin":
        service = KEYCHAIN_SERVICES.get(provider)
        stored = bool(service) and _exit_code(["security", "find-generic-password", "-s", str(service)]) == 0
        locked = _exit_code(["security", "show-keychain-info"]) != 0
        if stored:
            detail = (
                "a login is stored in the macOS keychain, but it cannot be read over ssh; it works in a terminal "
                "on that machine and not from here until the keychain is unlocked for ssh sessions"
            )
        elif locked:
            detail = (
                "not logged in as seen over ssh; the macOS keychain is locked for ssh sessions, so a login made "
                "on that machine's screen may exist and still be unreadable from here"
            )
    return {"ok": False, "detail": detail, "version": str(res.get("version") or "")[:60]}


def _exit_code(cmd: list[str]) -> int:
    try:
        return subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL, check=False, timeout=10).returncode
    except (OSError, subprocess.SubprocessError):
        return -1


# -- locks and dead supervisors ----------------------------------------------------------------


@contextmanager
def _flock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def dispatch_lock(store: Store) -> Any:
    """Serializes "is there room?" with "take the place", so two dispatches cannot share one slot."""
    return _flock(store.root / "locks" / "hosted-dispatch.lock")


def _is_free(path: Path) -> bool:
    """True when no living process holds this lock file (the kernel frees it on a crash or reboot)."""
    try:
        with path.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    except OSError:
        return True


def _run_dir(store: Store, run_id: str) -> Path:
    return store.root / "runs" / run_id


def _run_tree(store: Store, run_id: str) -> RunTree:
    try:
        ident = json.loads((_run_dir(store, run_id) / "agent.json").read_text())
        return RunTree(run_id, int(ident["pid"]), str(ident["started"] or "-"))
    except (OSError, ValueError, KeyError):
        return RunTree(run_id)


def _age(stamp: str) -> float:
    at = parse_utc(stamp)
    return (datetime.now(timezone.utc) - at).total_seconds() if at else float("inf")


def reconcile(store: Store) -> None:
    """Close hosted runs whose supervisor is gone. Only the machine itself can know this."""
    for status in ACTIVE_STATUSES:
        for run in store.list_runs(status=status, limit=500):
            run_id = run["run_id"]
            lock = _run_dir(store, run_id) / "supervisor.lock"
            if run.get("remote") or not lock.exists():
                continue
            if status == "starting" and _age(run["heartbeat_at"]) < START_GRACE_SECONDS:
                continue
            if not _is_free(lock):
                continue
            again = store.get_run(run_id) or {}
            if again.get("status") != status:
                continue  # it ended properly between the two looks
            _run_tree(store, run_id).kill()
            if run.get("scope_unit"):
                _kill_run(None, None, run["scope_unit"])
            try:
                boot = json.loads((_run_dir(store, run_id) / "spec.json").read_text())["hosted"].get("boot")
            except (OSError, ValueError, KeyError):
                boot = None
            rebooted = bool(boot) and boot != boot_id()
            reason = (
                "the machine restarted while the run was working"
                if rebooted
                else "the supervisor on that machine stopped unexpectedly"
            ) + "; the workspace is kept, `orch steer` can go on from there"
            subs = [{**s, "state": "failed"} if s.get("state") == "running" else s for s in run["subagents"]]
            store.update_run(run_id, status="failed", error=reason, subagents=subs, ended_at=utc_now())
            store.add_event(run_id, "failed", reason, actor="orch")


def _live_execs(store: Store) -> set[str]:
    locks = store.root / "locks" / "exec"
    if not locks.is_dir():
        return set()
    return {p.stem for p in locks.glob("*.lock") if not _is_free(p)}


def _active(store: Store) -> int:
    runs = [r for s in ACTIVE_STATUSES for r in store.list_runs(status=s, limit=500) if not r.get("remote")]
    return len(runs) + len(_live_execs(store))


def _room_problem(store: Store, req: dict[str, Any]) -> str:
    """Why this machine cannot take one more run now ('' = it can)."""
    limits = req.get("host") or {}
    active, most = _active(store), int(limits.get("max_runs") or 1)
    if active >= most:
        return f"{active} of at most {most} runs are working there"
    need = parse_size(limits.get("min_free_memory")) or 0
    have = free_memory()
    if have is not None and have < need:
        return f"only {have / 1024**3:.1f} GiB of memory is free ({limits['min_free_memory']} needed)"
    need = parse_size(limits.get("min_free_disk")) or 0
    free = min(shutil.disk_usage(p).free for p in (store.root, workspaces_dir(store, req)))
    if free < need:
        return f"only {free / 1024**3:.1f} GiB of disk is free ({limits['min_free_disk']} needed)"
    return ""


def _need_room(store: Store, req: dict[str, Any]) -> None:
    problem = _room_problem(store, req)
    if problem:
        raise Refused("no-room", problem)


# -- git ---------------------------------------------------------------------------------------


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        errors="replace",
        env={**os.environ, **(env or {})},
        check=False,
        timeout=600,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {proc.stderr.strip()[-300:]}")
    return proc.stdout.strip()


def _owned(git_dir: Path, owner: str | None = None) -> bool:
    try:
        text = (git_dir / OWNER_MARK).read_text().strip()
    except OSError:
        return False
    return bool(text) if owner is None else text == owner


def _checked_id(value: Any) -> str:
    text = str(value or "")
    if not text or text.startswith(".") or sanitize_id(text) != text:
        raise Refused("bad-request", "invalid id")
    return text


def _mirror_path(store: Store, key: Any) -> Path:
    return store.root / "mirrors" / f"{_checked_id(key)}.git"


def _clone(store: Store, req: dict[str, Any], name: str, sha: str) -> Path:
    """Clean clone of one pushed commit on orch/<name>, with the push guard, marked as made by orch."""
    if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        raise Refused("bad-request", "invalid commit id")
    dest, _branch = prepare_workspace(
        store_root=store.root,
        repo_path=_mirror_path(store, req.get("mirror")),
        run_id=name,
        base_ref=sha,
        workspaces_dir=workspaces_dir(store, req),
    )
    (dest / ".git" / OWNER_MARK).write_text(name + "\n")
    base = str(req.get("base_name") or "")
    if base in ("main", "master"):
        # What agents and gates usually compare against. A local ref only: nothing is pushed.
        _git(dest, "update-ref", f"refs/remotes/origin/{base}", sha)
    for key, value in (req.get("identity") or {}).items():
        if key in ("user.name", "user.email") and value and not _git(dest, "config", key, check=False):
            _git(dest, "config", key, str(value))
    return dest


def workspace_state(ws: Path, *, keep: bool = False) -> dict[str, Any]:
    """Every branch tip plus one tree id for the files as they are now (uncommitted work included).

    With ``keep`` the uncommitted work also becomes a commit under ``refs/orch/wip``, so that a pull
    can fetch it. The workspace's own index and branches are not touched.
    """
    head = _git(ws, "rev-parse", "HEAD")
    refs = dict(
        line.split(" ", 1)
        for line in _git(ws, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads").splitlines()
    )
    # Only the newest stash is a ref; the older ones live in a log that a fetch does not copy.
    for nr, sha in enumerate(_git(ws, "stash", "list", "--format=%H").split()):
        refs[f"refs/orch/stash/{nr}"] = sha
        if keep:
            _git(ws, "update-ref", f"refs/orch/stash/{nr}", sha)
    state: dict[str, Any] = {
        "path": str(ws),
        "head": head,
        "headRef": _git(ws, "symbolic-ref", "--quiet", "HEAD", check=False),
        "refs": refs,
        "tree": _git(ws, "rev-parse", "HEAD^{tree}"),
        "wip": "",
        "wipProblem": "",
    }
    status = subprocess.run(
        ["git", "-C", str(ws), "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames"],
        capture_output=True,
        check=True,
        timeout=600,
    ).stdout
    names = [os.fsdecode(item[3:]) for item in status.split(b"\0") if item]
    if not names:
        return _with_nested(ws, state, _git(ws, "ls-files", "--stage", "-z"))
    size = 0
    for name in names:
        try:
            size += os.lstat(ws / name).st_size
        except OSError:
            continue
    state["uncommitted"] = len(names)
    if size > WIP_LIMIT_BYTES:
        state["tree"] = ""  # unknown: never equal to a pulled state, so prune keeps the workspace
        state["wipProblem"] = (
            f"{len(names)} uncommitted files ({size / 1e6:.0f} MB) are too large to carry over; use --files PATH"
        )
        return state
    with tempfile.TemporaryDirectory(prefix="orch-index-") as tmp:
        index = Path(tmp) / "index"
        real = Path(_git(ws, "rev-parse", "--absolute-git-dir")) / "index"
        if real.exists():
            shutil.copyfile(real, index)
        env = {
            "GIT_INDEX_FILE": str(index),
            "GIT_AUTHOR_NAME": "orch", "GIT_AUTHOR_EMAIL": "orch@localhost",
            "GIT_COMMITTER_NAME": "orch", "GIT_COMMITTER_EMAIL": "orch@localhost",
        }
        try:
            _git(ws, "-c", "advice.addEmbeddedRepo=false", "add", "--all", env=env)
            staged = _git(ws, "ls-files", "--stage", "-z", env=env)
            state["tree"] = _git(ws, "write-tree", env=env)
            if keep:
                state["wip"] = _git(
                    ws, "-c", "commit.gpgsign=false", "commit-tree", state["tree"], "-p", head,
                    "-m", "orch: uncommitted work", env=env,
                )
        except RuntimeError as exc:
            state["tree"] = ""
            state["wipProblem"] = f"uncommitted files could not be carried over ({exc})"
            return state
    return _with_nested(ws, state, staged)


def _with_nested(ws: Path, state: dict[str, Any], staged: str) -> dict[str, Any]:
    """Git repositories and worktrees inside the workspace: git records only their commit id, not their work.

    When one holds something that the pulled branches do not have, the tree id is dropped. Then the
    workspace never counts as fully pulled, and prune keeps it.
    """
    inside = {line.split("\t", 1)[1] for line in staged.split("\0") if line.startswith("160000 ")}
    places = {ws / name for name in inside if (ws / name / ".git").exists()}
    listed = _git(ws, "worktree", "list", "--porcelain")
    linked = {Path(ln[len("worktree ") :]).resolve() for ln in listed.splitlines() if ln.startswith("worktree ")}
    linked.discard(ws.resolve())
    kept = []
    for place in sorted({p.resolve() for p in places} | {p for p in linked if p.is_dir()}):
        try:
            shared = place in linked and not _git(place, "status", "--porcelain")
            safe = shared and _git(ws, "for-each-ref", "--count=1", "--contains", _git(place, "rev-parse", "HEAD"), "refs/heads")
        except RuntimeError:
            safe = ""
        if not safe:
            kept.append(place.name)
    if kept:
        state["tree"] = ""
        note = f"work inside nested git repositories stays there: {', '.join(kept[:5])}"
        state["wipProblem"] = "; ".join(filter(None, [state["wipProblem"], note]))
    return state


# -- operations --------------------------------------------------------------------------------


def _facts(store: Store, req: dict[str, Any]) -> dict[str, Any]:
    ws = workspaces_dir(store, req)
    scope, scope_note = probe_systemd_scope()
    if scope and linger_enabled():
        containment = "systemd scope"
    elif scope:
        containment = "orch watches the tree (linger is off: `loginctl enable-linger` there allows systemd scopes)"
    else:
        containment = f"orch watches the tree: {scope_note}"
    return {
        "system": f"{platform.system()} {platform.machine()}",
        "python": platform.python_version(),
        "git": _output(["git", "--version"]).removeprefix("git version ") or None,
        "cpus": os.cpu_count(),
        "load": round(os.getloadavg()[0], 2),
        "freeMemory": free_memory(),
        "freeDisk": min(shutil.disk_usage(p).free for p in (store.root, ws)),
        "activeRuns": _active(store),
        "containment": containment,
        "roomProblem": _room_problem(store, req) if (req.get("host") or {}).get("max_runs") else "",
    }


def op_probe(store: Store, req: dict[str, Any]) -> dict[str, Any]:
    reconcile(store)
    wanted = [p for p in req.get("logins") or [] if p in REAL_PROVIDERS]
    with ThreadPoolExecutor(max_workers=4) as pool:
        logins = dict(zip(wanted, pool.map(login_state, wanted)))
    return {**_facts(store, req), "logins": logins}


def op_admit(store: Store, req: dict[str, Any]) -> dict[str, Any]:
    """Cheap checks before anything is sent, and the mirror that the commit will be pushed to."""
    reconcile(store)
    _need_room(store, req)
    provider = req.get("provider")
    if provider in REAL_PROVIDERS:
        login = login_state(provider)
        if not login["ok"]:
            raise Refused("login", f"{provider}: {login['detail']}")
    mirror = _mirror_path(store, req.get("mirror"))
    with _flock(store.root / "locks" / "mirrors.lock"):
        if not _owned(mirror):
            if mirror.exists():
                raise Refused("failed", "the mirror directory exists but orch did not make it")
            mirror.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            subprocess.run(["git", "init", "-q", "--bare", str(mirror)], check=True, capture_output=True, timeout=60)
            _git(mirror, "config", "receive.shallowUpdate", "true")
            (mirror / OWNER_MARK).write_text("mirror\n")
        os.utime(mirror / OWNER_MARK)
    return {"mirrorPath": str(mirror.resolve())}


def _spawn(store: Store, spec: dict[str, Any], *, steer: bool = False) -> None:
    run_dir = _run_dir(store, spec["run_id"])
    argv = [sys.executable, "-u", "-m", "orch.supervisor", "--run-spec", str(run_dir / "spec.json")]
    if steer:
        argv.append("--steer")
    systemd_run = probe_systemd_scope()[0] if linger_enabled() else None
    if systemd_run:
        # Out of the ssh login's own scope, which some systems kill at logout.
        unit = f"orch-sup-{sanitize_id(spec['run_id'])}-{int(time.time())}"
        argv = [systemd_run, "--user", "--scope", "--quiet", "--collect", f"--unit={unit}", "--", *argv]
    env = orch_env(store)
    env.pop("ORCH_RUN_ID", None)
    spawn_detached(argv, run_dir / "supervisor.log", env, cwd=run_dir)


def _write_private(path: Path, payload: dict[str, Any]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")


def _tombstone(store: Store, run_id: str) -> Path:
    return store.root / "locks" / "never-start" / run_id


def op_start(store: Store, req: dict[str, Any]) -> dict[str, Any]:
    row, spec = req["row"], dict(req["spec"])
    run_id = _checked_id(row["run_id"])
    reconcile(store)
    with dispatch_lock(store):
        if _tombstone(store, run_id).exists():
            raise Refused("gone", "this run was given up before it arrived")
        if store.get_run(run_id):
            return {"already": True}
        _need_room(store, req)
        dest = workspaces_dir(store, req) / run_id
        store.create_run(
            **row, repo_path=str(_mirror_path(store, req.get("mirror"))), workspace_path=str(dest),
        )
        run_dir = _run_dir(store, run_id)
        try:
            _clone(store, req, run_id, str(req["sha"]))
            run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            limits = req.get("host") or {}
            spec.update(
                run_id=run_id,
                workspace_path=str(dest),
                auto_push=False,
                hosted={"nice": limits.get("nice"), "memory_limits": limits.get("memory_limits"), "boot": boot_id()},
            )
            _write_private(run_dir / "spec.json", spec)
            (run_dir / "supervisor.lock").touch()
            _spawn(store, spec)
        except BaseException:
            store.delete_run(run_id)
            if _owned(dest / ".git", run_id) or not (dest / ".git" / OWNER_MARK).exists():
                shutil.rmtree(dest, ignore_errors=True)
            raise
    return {"workspace": str(dest)}


def op_settle(store: Store, req: dict[str, Any]) -> dict[str, Any]:
    """Did a dispatch whose answer was lost arrive? If not, make sure that it never starts later."""
    run_id = _checked_id(req.get("run_id"))
    with dispatch_lock(store):
        found = store.get_run(run_id) is not None
        if not found:
            stone = _tombstone(store, run_id)
            stone.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            stone.touch()
    return {"found": found}


def op_sync(store: Store, req: dict[str, Any]) -> dict[str, Any]:
    """State and new events of the asked runs; with ``wait`` it answers as soon as a status changes."""
    until = time.monotonic() + min(float(req.get("wait") or 0), 20.0)
    ids = {_checked_id(r["run_id"]): int(r["cursor"]) for r in req["runs"]}
    known = {r["run_id"]: r.get("status") for r in req["runs"]}
    while True:
        reconcile(store)
        runs = {run_id: store.get_run(run_id) for run_id in ids}
        if time.monotonic() >= until or any(r is None or r["status"] != known[i] for i, r in runs.items()):
            break
        time.sleep(0.3)
    out: dict[str, Any] = {}
    for run_id, run in runs.items():
        if run is None:
            out[run_id] = None
            continue
        events = store.events_after(run_id, ids[run_id])
        out[run_id] = {
            "fields": {key: run[key] for key in RUN_FIELDS},
            "events": events,
            "cursor": events[-1]["id"] if events else ids[run_id],
            "workspace": run["workspace_path"],
        }
    return {"runs": out, "now": utc_now(), "facts": _facts(store, req)}


def _known_run(store: Store, req: dict[str, Any], *, finished: bool = False) -> dict[str, Any]:
    run_id = _checked_id(req.get("run_id"))
    run = store.get_run(run_id)
    if not run:
        raise Refused("unknown", "that machine does not know this run")
    if finished:
        if run["status"] in ACTIVE_STATUSES:
            raise Refused("active", "the run is still working; wait for it or cancel it first")
        if not Path(run["workspace_path"]).is_dir():
            raise Refused("pruned", "its workspace on that machine no longer exists")
    return run


def op_inspect(store: Store, req: dict[str, Any]) -> dict[str, Any]:
    return {"workspace": inspect_workspace(Path(_known_run(store, req)["workspace_path"]))}


def op_snapshot(store: Store, req: dict[str, Any]) -> dict[str, Any]:
    run = _known_run(store, req, finished=True)
    ws = Path(run["workspace_path"])
    state = workspace_state(ws, keep=True)
    if state["wip"]:
        _git(ws, "update-ref", "refs/orch/wip", state["wip"])
    _git(ws, "update-ref", "refs/orch/head", state["head"])
    return state


def op_steer(store: Store, req: dict[str, Any]) -> dict[str, Any]:
    reconcile(store)
    with dispatch_lock(store):
        run = _known_run(store, req, finished=True)
        # A follow-up needs a free place and memory; its workspace is already on disk.
        _need_room(store, {**req, "host": {**(req.get("host") or {}), "min_free_disk": "0"}})
        run_dir = _run_dir(store, run["run_id"])
        try:
            spec = json.loads((run_dir / "spec.json").read_text())
        except OSError as exc:
            raise Refused("failed", "the run's spec is missing on that machine") from exc
        limits = req.get("host") or {}
        spec["hosted"] = {
            "nice": limits.get("nice"), "memory_limits": limits.get("memory_limits"), "boot": boot_id(),
        }
        _write_private(run_dir / "spec.json", spec)
        _write_private(run_dir / "steer.json", {"session_id": run["session_id"], "message": str(req["message"])})
        store.update_run(
            run["run_id"], status="starting", current_step="Applying steering message",
            heartbeat_at=utc_now(), ended_at="", error="",
        )
        _spawn(store, spec, steer=True)
    return {}


def op_cancel(store: Store, req: dict[str, Any]) -> dict[str, Any]:
    reconcile(store)
    run = _known_run(store, req)
    run_id = run["run_id"]
    if run["status"] not in ACTIVE_STATUSES:
        raise Refused("finished", f"already finished (status={run['status']}); nothing to cancel")
    lock = _run_dir(store, run_id) / "supervisor.lock"
    tree = _run_tree(store, run_id)
    tree.poll(marked=True)
    until = time.monotonic() + 15
    while True:
        run = store.get_run(run_id) or run
        if run["status"] != "cancelled" or run["current_step"] != "Cancelled by operator":
            subs = [
                {**s, "state": "cancelled", "updatedAt": utc_now()} if s.get("state") == "running" else s
                for s in run["subagents"]
            ]
            store.update_run(
                run_id, status="cancelled", current_step="Cancelled by operator", subagents=subs, ended_at=utc_now()
            )
        if run.get("scope_unit"):
            _kill_run(None, None, run["scope_unit"])
        _merge_trees(tree, _run_tree(store, run_id)).kill()
        # The supervisor saw every process of the run and ends what we could not find.
        if _is_free(lock) and (store.get_run(run_id) or {}).get("status") == "cancelled":
            break
        if time.monotonic() > until:
            break
        time.sleep(0.1)
    left = _merge_trees(tree, _run_tree(store, run_id)).kill()
    store.add_event(run_id, "cancelled", "Stopped by operator", actor="orch")
    return {"left": left}


def _merge_trees(first: RunTree, second: RunTree) -> RunTree:
    first.known.update(second.known)
    return first


def op_verify(store: Store, req: dict[str, Any]) -> dict[str, Any]:
    run = _known_run(store, req, finished=True)
    os.nice(int((req.get("host") or {}).get("nice") or 0))
    command = [str(c) for c in req.get("command") or []] or None
    return {"gate": verify_run(store, run["run_id"], command=command)}


def op_prune(store: Store, req: dict[str, Any]) -> dict[str, Any]:
    dry = bool(req.get("dry_run"))
    pruned: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    reconcile(store)
    with dispatch_lock(store):
        for item in req.get("runs") or []:
            run_id = _checked_id(item["run_id"])
            run = store.get_run(run_id)
            ws = Path(run["workspace_path"]) if run else None
            if run is None or ws is None or not ws.exists():
                pruned.append({"runId": run_id, "freedBytes": 0, "gone": True})
                continue
            reason = _keep_reason(run, ws, item)
            if reason:
                skipped.append({"runId": run_id, "reason": reason})
                continue
            size = _disk_use(ws)
            if not dry:
                shutil.rmtree(ws)
                store.add_event(run_id, "pruned", "Workspace deleted by orch prune", actor="orch")
            pruned.append({"runId": run_id, "freedBytes": size})
        leftovers = _prune_execs(store, req, dry)
        mirrors = _prune_mirrors(store, float(req.get("mirror_age") or 0), dry)
    return {"pruned": pruned, "skipped": skipped, "leftovers": leftovers, "mirrors": mirrors}


def _keep_reason(run: dict[str, Any], ws: Path, item: dict[str, Any]) -> str:
    if run["status"] in ACTIVE_STATUSES:
        return "the run is working"
    if ws.is_symlink() or not _owned(ws / ".git", run["run_id"]):
        return "orch cannot prove that it made this directory"
    try:
        state = workspace_state(ws)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return "its git state cannot be read"
    if not item.get("refs") or state["refs"] != item["refs"] or not state["tree"] or state["tree"] != item.get("tree"):
        return "it holds work that has not been pulled (`orch pull` it first)"
    return ""


def _disk_use(path: Path) -> int:
    total = 0
    for folder, _dirs, files in os.walk(path):
        for name in files:
            try:
                info = os.lstat(os.path.join(folder, name))
            except OSError:
                continue
            total += info.st_size if stat.S_ISREG(info.st_mode) and info.st_nlink <= 1 else 0
    return total


def _prune_execs(store: Store, req: dict[str, Any], dry: bool) -> int:
    """Clones of `orch exec` commands that died with the machine."""
    live, count = _live_execs(store), 0
    for path in workspaces_dir(store, req).glob("exec-*"):
        if path.name in live or path.is_symlink() or not _owned(path / ".git", path.name):
            continue
        count += 1
        if not dry:
            shutil.rmtree(path, ignore_errors=True)
            (store.root / "locks" / "exec" / f"{path.name}.lock").unlink(missing_ok=True)
    return count


def _prune_mirrors(store: Store, max_age: float, dry: bool) -> list[str]:
    """Delete mirrors that no workspace needs. One used in the last hour may have a dispatch on its way."""
    out: list[str] = []
    root = store.root / "mirrors"
    for mirror in sorted(root.glob("*.git")) if root.is_dir() else []:
        if mirror.is_symlink() or not _owned(mirror):
            continue
        idle = time.time() - (mirror / OWNER_MARK).stat().st_mtime
        if idle < max(MIRROR_KEEP_SECONDS, max_age):
            continue
        refs = _git(mirror, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/heads/orch-base", check=False)
        live = _live_execs(store)
        needed = False
        for run_id in refs.splitlines():
            run = store.get_run(run_id)
            needed = needed or run_id in live or bool(run and Path(run["workspace_path"]).exists())
        if not needed:
            out.append(mirror.name.removesuffix(".git"))
            if not dry:
                shutil.rmtree(mirror, ignore_errors=True)
    return out


# -- streams -----------------------------------------------------------------------------------


class Wire:
    """Marked lines on the real stdout; everything else this process prints goes to stderr."""

    def __init__(self, nonce: str):
        self.nonce = nonce
        self.fd = os.dup(1)
        os.dup2(2, 1)

    def raw(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[os.write(self.fd, view) :]

    def reply(self, payload: dict[str, Any]) -> None:
        envelope = {"protocol": PROTOCOL, "version": __version__, "build": build_id(), **payload}
        self.raw(f"\n{REPLY_MARK} {self.nonce} {json.dumps(envelope)}\n".encode())

    def frame(self, kind: str, data: bytes) -> None:
        self.raw(f"{FRAME_MARK} {self.nonce} {kind} ".encode() + base64.b64encode(data) + b"\n")


class _Lost(Exception):
    """The main machine went away."""


def stream_exec(store: Store, req: dict[str, Any], wire: Wire) -> None:
    """Run one command on one commit in a clean clone; the clone and the whole tree end with it."""
    exec_id = _checked_id(req.get("exec_id"))
    if not exec_id.startswith("exec-"):
        raise Refused("bad-request", "invalid id")
    argv = [str(a) for a in req["argv"]]
    lock_path = store.root / "locks" / "exec" / f"{exec_id}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    reconcile(store)
    lock = lock_path.open("a")
    dest: Path | None = None
    try:
        with dispatch_lock(store):
            _need_room(store, req)
            fcntl.flock(lock, fcntl.LOCK_EX)
        dest = workspaces_dir(store, req) / exec_id
        _clone(store, req, exec_id, str(req["sha"]))
        wire.reply({"ok": True, "result": {}})
        try:
            code, note = _pump(req, wire, exec_id, argv, dest)
        except (BrokenPipeError, ConnectionResetError, _Lost):
            return
        wire.frame("x", json.dumps({"code": code, "note": note}).encode())
    finally:
        if dest is not None:
            shutil.rmtree(dest, ignore_errors=True)
        mirror = _mirror_path(store, req.get("mirror"))
        _git(mirror, "update-ref", "-d", f"refs/heads/orch-base/{exec_id}", check=False)
        lock_path.unlink(missing_ok=True)
        lock.close()


def _pump(req: dict[str, Any], wire: Wire, exec_id: str, argv: list[str], cwd: Path) -> tuple[int, str]:
    unit = f"orch-{exec_id}"
    prefix, meta = _hosted_prefix(unit, "exec", req.get("host") or {})
    scoped = meta["containment"] == "cgroup"
    cap = None if scoped else parse_size(meta.get("memMax"))
    env = {k: v for k, v in os.environ.items() if k not in ("ORCH_HOME", "PYTHONPATH")}
    env["ORCH_RUN_ID"] = exec_id
    try:
        proc = subprocess.Popen(
            [*prefix, *argv], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )
    except OSError as exc:
        return 127, f"cannot start {argv[0]!r}: {exc.strerror}"
    tree = RunTree(exec_id, proc.pid)
    if proc.pid not in tree.known:
        tree.known[proc.pid] = started_at(proc.pid)
    deadline = time.monotonic() + float(req.get("timeout") or 7200)
    heard = watched = time.monotonic()
    ended = 0.0
    note = ""
    code: int | None = None
    try:
        with selectors.DefaultSelector() as sel:
            assert proc.stdout is not None and proc.stderr is not None
            sel.register(proc.stdout, selectors.EVENT_READ, "o")
            sel.register(proc.stderr, selectors.EVENT_READ, "e")
            sel.register(0, selectors.EVENT_READ, "in")
            open_streams = 2
            while True:
                for key, _ in sel.select(0.2):
                    chunk = os.read(key.fd, 65536)
                    if key.data == "in":
                        if not chunk:
                            raise _Lost
                        heard = time.monotonic()
                    elif chunk:
                        wire.frame(key.data, chunk)
                    else:
                        sel.unregister(key.fileobj)
                        open_streams -= 1
                now = time.monotonic()
                if now - heard > EXEC_SILENCE_SECONDS:
                    raise _Lost
                if proc.poll() is not None:
                    ended = ended or now
                    # A background child may keep the pipes open for ever; the command itself is over.
                    if open_streams == 0 or now - ended > 2:
                        code = proc.returncode
                        break
                if now > deadline:
                    code, note = 124, f"stopped after {req.get('timeout')} s (time limit)"
                    break
                if not scoped and now - watched >= 2:
                    watched = now
                    used = sum(p.rss for p in tree.poll())
                    if cap and used > cap:
                        code, note = 137, f"stopped: it used {used / 1024**3:.1f} GiB of {meta['memMax']} memory"
                        break
    finally:
        tree.kill()
        if scoped:
            _kill_run(None, None, unit)
        proc.wait()
        for pipe in (proc.stdout, proc.stderr):
            if pipe:
                pipe.close()
    return (128 - code if code < 0 else code), note


def stream_files(store: Store, req: dict[str, Any], wire: Wire) -> None:
    """Send chosen files that git does not carry, as a tar stream after the reply line."""
    ws = Path(_known_run(store, req, finished=True)["workspace_path"]).resolve()
    names: dict[str, int] = {}
    for raw in req["paths"]:
        rel = Path(str(raw))
        if rel.is_absolute() or ".." in rel.parts:
            raise Refused("bad-request", f"--files takes paths inside the workspace, not {str(raw)!r}")
        # No exclude rules: this lists ignored files as well as other untracked ones.
        listed = subprocess.run(
            ["git", "--literal-pathspecs", "-C", str(ws), "ls-files", "--others", "-z", "--", str(rel)],
            capture_output=True, check=False, timeout=600,
        ).stdout
        for item in listed.split(b"\0"):
            name = os.fsdecode(item)
            path = ws / name
            if not name or name.endswith("/") or path.is_symlink() or not path.is_file():
                continue
            if path.resolve().is_relative_to(ws):
                names[name] = path.stat().st_size
    if not names:
        raise Refused("nothing", "no git-ignored or untracked files under the given path (tracked files come with the pull)")
    total, limit = sum(names.values()), int(req["limit"])
    if total > limit:
        raise Refused("too-large", f"{len(names)} files, {total / 1e6:.1f} MB: more than the limit of {limit / 1e6:.0f} MB (--max-size)")
    wire.reply({"ok": True, "result": {"files": names, "total": total}})
    with os.fdopen(os.dup(wire.fd), "wb") as raw_out, tarfile.open(fileobj=raw_out, mode="w|") as tar:
        for name, size in names.items():
            info = tarfile.TarInfo(name)
            info.size = size
            info.mode = (ws / name).stat().st_mode & 0o777
            with (ws / name).open("rb") as handle:
                tar.addfile(info, handle)


OPS: dict[str, Callable[[Store, dict[str, Any]], dict[str, Any]]] = {
    "probe": op_probe,
    "admit": op_admit,
    "start": op_start,
    "settle": op_settle,
    "sync": op_sync,
    "inspect": op_inspect,
    "snapshot": op_snapshot,
    "steer": op_steer,
    "cancel": op_cancel,
    "verify": op_verify,
    "prune": op_prune,
}
STREAMS: dict[str, Callable[[Store, dict[str, Any], Wire], None]] = {"exec": stream_exec, "files": stream_files}


def _stop(signum: int, _frame: Any) -> None:
    raise SystemExit(128 + signum)  # run the `finally` blocks: a stopped agent must not leave a tree behind


def main(home: str) -> int:
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _stop)
    root = expand(home).resolve()
    os.environ["ORCH_HOME"] = str(root)
    try:
        req = json.loads(sys.stdin.buffer.readline())
        op, nonce = str(req["op"]), _checked_id(req["nonce"])
    except (ValueError, KeyError, TypeError, Refused):
        print("orch host agent: no valid request on stdin", file=sys.stderr)
        return 2
    wire = Wire(nonce)
    try:
        if req.get("protocol") != PROTOCOL:
            raise Refused("version", f"orch {__version__} there speaks protocol {PROTOCOL}, not {req.get('protocol')}")
        store = Store(root)
        if op in STREAMS:
            STREAMS[op](store, req, wire)
            return 0
        if op not in OPS:
            raise Refused("version", f"orch {__version__} there does not know {op!r}")
        payload: dict[str, Any] = {"ok": True, "result": OPS[op](store, req)}
    except Refused as exc:
        payload = {"ok": False, "kind": exc.kind, "error": str(exc)}
    except Exception as exc:
        payload = {"ok": False, "kind": "failed", "error": f"{exc.__class__.__name__}: {exc}"[:500]}
    try:
        wire.reply(payload)
    except (BrokenPipeError, ConnectionResetError):
        pass  # the work is done and recorded here; the main machine asks again
    return 0
