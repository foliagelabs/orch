"""Process supervisor: containment, streaming telemetry, steering, and gate verification.

Containment model:

* Linux with a reachable systemd user manager: every agent runs in a transient
  ``systemd-run --user --scope`` unit with cgroup v2 ``MemoryHigh`` / ``MemoryMax`` /
  ``MemorySwapMax`` caps, so a runaway swarm is throttled/OOM-killed alone instead of
  taking the workstation down.
* Everywhere else (macOS, containers, WSL without systemd, CI): agents run in their own
  process group / session (``start_new_session=True``). Cancel and timeouts still kill
  the whole tree, but there are no memory caps.
* Runs that another machine sent here (``hosted`` in the spec, see orch/host_agent.py) also get
  a lower CPU priority, and without a cgroup orch itself watches the tree and its memory.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import getpass
import json
import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Iterator

from .clients import EventTracker, build_command, classify_error, drill_in_info, resolve_provider, resolve_selection
from .config import load_config, parse_size, setting_bool
from .proctree import RunTree, started_at
from .push import push_run_best_effort, push_usage_best_effort
from .store import ACTIVE_STATUSES, Store, make_run_id, sanitize_id, utc_now
from .workspace import build_gate_lock, prepare_workspace, resolve_repo_path

CGROUP_LIMITS = {
    "solo": ("4G", "8G"),
    "swarm": ("12G", "16G"),
}
DEFAULT_LIMITS = ("8G", "12G")
SWAP_MAX = "512M"
SCOPE_PREFIX = "orch-"
WATCH_SECONDS = 2.0


def memory_limits(mode: str, override: dict[str, Any] | None = None) -> tuple[str, str]:
    """(MemoryHigh, MemoryMax) for a mode; overridable via config ``memory_limits``."""
    configured = (override or {}).get(mode) or (load_config().get("memory_limits") or {}).get(mode)
    if configured:
        return str(configured[0]), str(configured[1])
    return CGROUP_LIMITS.get(mode, DEFAULT_LIMITS)


def probe_systemd_scope() -> tuple[str | None, str]:
    """Return (systemd-run path, detail) if transient user scopes work here, else (None, reason)."""
    systemd_run = shutil.which("systemd-run")
    if not systemd_run:
        return None, "systemd-run not found (macOS, container, or non-systemd Linux)"
    if not os.environ.get("XDG_RUNTIME_DIR"):
        return None, "no XDG_RUNTIME_DIR (no systemd user session, e.g. ssh/cron/container)"
    true_bin = shutil.which("true") or "/bin/true"
    try:
        probe = subprocess.run(
            [systemd_run, "--user", "--scope", "--quiet", "--collect", "--", true_bin],
            capture_output=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"systemd-run --user probe failed ({exc.__class__.__name__})"
    if probe.returncode != 0:
        return None, "systemd user manager unreachable (systemd-run --user --scope failed)"
    return systemd_run, "systemd-run --user --scope (cgroup v2 memory caps)"


def linger_enabled() -> bool:
    """Does the systemd user manager outlive the login? Without it an ssh logout ends every user scope."""
    try:
        user = getpass.getuser()
    except (OSError, KeyError):
        return False
    return Path("/var/lib/systemd/linger", user).exists()


def _hosted_prefix(scope_unit: str, mode: str, hosted: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
    """Containment for a run that arrived over ssh: a scope that survives the logout, or orch's own watch."""
    nice = int(hosted.get("nice") or 0)
    low = ["nice", "-n", str(nice)] if nice else []
    high, maximum = memory_limits(mode, hosted.get("memory_limits"))
    if linger_enabled():
        prefix, meta = _systemd_prefix(scope_unit, mode, hosted.get("memory_limits"))
        if prefix:
            weight = f"--property=CPUWeight={max(1, 100 - 5 * nice)}"
            return [*prefix[:-1], weight, "--", *low], {**meta, "nice": str(nice)}
        note = meta["containmentNote"]
    elif probe_systemd_scope()[0]:
        note = "linger is off for this user, so a systemd scope would end with the ssh login"
    else:
        note = "no systemd user session"
    return low, {
        "containment": "orch-watch",
        "containmentNote": f"{note}; orch watches the process tree and its memory",
        "memMax": maximum,
        "nice": str(nice),
    }


def _systemd_prefix(
    scope_unit: str, mode: str, limits: dict[str, Any] | None = None
) -> tuple[list[str], dict[str, str]]:
    """argv prefix + metrics for containment; falls back to plain process groups gracefully."""
    systemd_run, detail = probe_systemd_scope()
    if not systemd_run:
        return [], {"containment": "process-group", "containmentNote": detail}
    high, maximum = memory_limits(mode, limits)
    meta = {"containment": "cgroup", "memHigh": high, "memMax": maximum, "memSwapMax": SWAP_MAX}
    return (
        [
            systemd_run,
            "--user",
            "--scope",
            "--quiet",
            "--collect",
            f"--unit={scope_unit}",
            f"--property=MemoryHigh={high}",
            f"--property=MemoryMax={maximum}",
            f"--property=MemorySwapMax={SWAP_MAX}",
            "--property=OOMPolicy=continue",
            "--",
        ],
        meta,
    )


def _kill_run(pid: int | None, pgid: int | None, scope_unit: str) -> None:
    if scope_unit and shutil.which("systemctl"):
        try:
            subprocess.run(
                ["systemctl", "--user", "stop", f"{scope_unit}.scope"],
                capture_output=True,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    target_pgid = pgid or pid
    if target_pgid:
        try:
            os.killpg(target_pgid, signal.SIGTERM)
            time.sleep(0.2)
            os.killpg(target_pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def dispatcher_label(dispatched_by: str | None) -> str:
    """Who asked for a run: an explicit label, or the CLI whose session we are in."""
    dispatcher = (dispatched_by or os.environ.get("ORCH_DISPATCHED_BY") or "").strip()
    if dispatcher:
        return dispatcher
    if os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "Antigravity"
    if os.environ.get("CLAUDECODE"):
        return "Claude Code"
    if os.environ.get("CODEX_THREAD_ID"):
        return "Codex"
    return "CLI"


def spawn_detached(argv: list[str], log_path: Path, env: dict[str, str], cwd: Path | None = None) -> None:
    """Start a process that outlives us. A one-shot launcher keeps the parent free of zombies."""
    launcher = (
        "import subprocess, sys; "
        "subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, "
        "stdout=sys.stdout, stderr=sys.stderr, start_new_session=True)"
    )
    with log_path.open("ab") as log_file:
        subprocess.run(
            [sys.executable, "-c", launcher, *argv],
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            env=env,
            cwd=cwd,
            check=True,
        )


def orch_env(store: Store) -> dict[str, str]:
    """Environment for a detached orch process: same store, this very code."""
    env = os.environ.copy()
    env["ORCH_HOME"] = str(store.root)
    pkg_root = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = f"{pkg_root}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else pkg_root
    return env


def dispatch_background(
    store: Store,
    *,
    repo: str,
    provider: str | None,
    title: str,
    prompt: str,
    mode: str = "swarm",
    isolation: str = "dev",
    model: str | None = None,
    effort: str | None = None,
    max_subagents: int = 4,
    timeout_sec: int = 2400,
    yolo: bool = False,
    claude_teams: bool = False,
    operator: str | None = None,
    host: str | None = None,
    dispatched_by: str | None = None,
    simulate_provider: str | None = None,
    mock_duration: float = 1.5,
    base_ref: str | None = None,
    auto_push: bool | None = None,
) -> dict[str, Any]:
    """Create workspace, persist run, and spawn a detached supervisor worker process."""
    provider = resolve_provider(provider)
    if simulate_provider and simulate_provider not in ("codex", "claude", "agy"):
        raise ValueError(f"simulate_provider must be one of codex, claude, agy (got {simulate_provider!r})")
    repo_name, repo_path = resolve_repo_path(repo)
    chosen_model, chosen_effort = resolve_selection(provider, mode, model, effort)
    effective_provider = simulate_provider if provider == "mock" and simulate_provider else provider
    run_id = make_run_id(repo_name, effective_provider)
    workspace_path, branch = prepare_workspace(
        store_root=store.root,
        repo_path=repo_path,
        run_id=run_id,
        base_ref=base_ref,
    )
    dispatcher = dispatcher_label(dispatched_by)

    run = store.create_run(
        run_id=run_id,
        repo=repo_name,
        repo_path=str(repo_path),
        workspace_path=str(workspace_path),
        branch=branch,
        title=title.strip() or f"{repo_name} ({mode})",
        provider=effective_provider,
        model=chosen_model,
        effort=chosen_effort,
        mode=mode,
        isolation=isolation,
        dispatched_by=dispatcher,
        prompt=prompt,
        operator=operator,
        host=host,
        drill_in=drill_in_info(effective_provider, run_id),
        metrics={},
    )

    spec_dir = store.root / "runs" / run_id
    spec_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    should_push = auto_push if auto_push is not None else setting_bool("auto_push")
    spec = {
        "run_id": run_id,
        "provider": provider,
        "display_provider": effective_provider,
        "mode": mode,
        "isolation": isolation,
        "model": chosen_model,
        "effort": chosen_effort,
        "max_subagents": max_subagents,
        "timeout_sec": timeout_sec,
        "yolo": yolo,
        "claude_teams": claude_teams,
        "prompt": prompt,
        "workspace_path": str(workspace_path),
        "simulate_provider": simulate_provider,
        "mock_duration": mock_duration,
        "auto_push": bool(should_push),
    }
    spec_path = spec_dir / "spec.json"
    spec_path.write_text(json.dumps(spec, indent=2) + "\n")

    argv = [sys.executable, "-u", "-m", "orch.supervisor", "--run-spec", str(spec_path)]
    spawn_detached(argv, spec_dir / "supervisor.log", orch_env(store))
    return run


def run_worker_from_spec(
    store: Store,
    spec: dict[str, Any],
    *,
    session_id: str = "",
    prompt_override: str | None = None,
) -> dict[str, Any]:
    """Execute one supervised agent/swarm turn and update SQLite live."""
    run_id = spec["run_id"]
    before = store.get_run(run_id) or {}
    if before.get("status") == "cancelled" and (prompt_override is None or spec.get("hosted")):
        return before  # cancelled before the agent was launched: do not launch it
    provider = spec["provider"]
    display_provider = spec.get("display_provider") or provider
    mode = spec["mode"]
    prompt = prompt_override if prompt_override is not None else spec["prompt"]
    workspace = Path(spec["workspace_path"])
    timeout_sec = int(spec.get("timeout_sec") or 2400)

    argv, extra_env = build_command(
        provider,
        mode,
        prompt,
        run_id=run_id,
        model=spec.get("model"),
        effort=spec.get("effort"),
        max_subagents=int(spec.get("max_subagents") or 4),
        yolo=bool(spec.get("yolo")),
        claude_teams=bool(spec.get("claude_teams")),
        session_id=session_id,
        simulate_provider=spec.get("simulate_provider"),
        mock_duration=float(spec.get("mock_duration") or 1.5),
    )

    scope_unit = f"{SCOPE_PREFIX}{sanitize_id(run_id)[:40]}"
    hosted = spec.get("hosted")
    if hosted:
        scope_unit = f"{SCOPE_PREFIX}{sanitize_id(run_id)}"  # 40 characters cut off what makes the id unique
        prefix, mem_meta = _hosted_prefix(scope_unit, mode, hosted)
    else:
        prefix, mem_meta = _systemd_prefix(scope_unit, mode)
    watched = mem_meta["containment"] == "orch-watch"
    full_argv = [*prefix, *argv]

    env = os.environ.copy()
    env.update(extra_env)
    pkg_root = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = f"{pkg_root}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else pkg_root
    env["ORCH_RUN_ID"] = run_id

    tracker = EventTracker(provider)
    existing = store.get_run(run_id) or {}
    if existing.get("subagents") and session_id:
        for item in existing["subagents"]:
            tracker.subagents[str(item.get("id"))] = item
    containment_keys = ("containment", "containmentNote", "memHigh", "memMax", "memSwapMax", "nice")
    prior = {k: v for k, v in (existing.get("metrics") or {}).items() if k not in containment_keys}
    metrics = {**prior, **mem_meta}

    start_mono = time.monotonic()
    deadline = start_mono + timeout_sec
    last_flush = start_mono
    last_push = 0.0
    auto_push = bool(spec.get("auto_push"))

    store.update_run(
        run_id,
        status="running",
        current_step="Launching agent" if not session_id else "Applying steering message",
        scope_unit=scope_unit if mem_meta["containment"] == "cgroup" else "",
        heartbeat_at=utc_now(),
        ended_at="",
        error="",
        metrics=metrics,
    )
    if auto_push:
        push_run_best_effort(store, run_id)
        last_push = start_mono
    store.add_event(
        run_id,
        "steered" if session_id else "started",
        f"Launched {display_provider} ({mode})" if not session_id else "Dispatched follow-up turn",
        actor=display_provider,
    )

    proc = subprocess.Popen(
        full_argv,
        cwd=workspace,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    store.update_run(run_id, pid=proc.pid, pgid=proc.pid, heartbeat_at=utc_now())
    tree: RunTree | None = None
    memory_cap = parse_size(mem_meta.get("memMax")) if watched else None
    last_watch = 0.0
    over_memory = False
    if hosted:
        tree = RunTree(run_id, proc.pid)
        identity = {"pid": proc.pid, "started": tree.known.get(proc.pid) or started_at(proc.pid)}
        (store.root / "runs" / run_id / "agent.json").write_text(json.dumps(identity) + "\n")

    buf = b""
    err_tail = b""
    status: str | None = None
    stderr_lines: list[str] = []

    def flush_events() -> int:
        drained = tracker.drain_events()
        for ev in drained:
            store.add_event(
                run_id,
                ev["kind"],
                ev["message"],
                actor=ev.get("actor") or display_provider,
                target=ev.get("target") or "",
                at=ev.get("at"),
            )
        return len(drained)

    def sync_live(force: bool = False) -> None:
        nonlocal last_flush, last_push
        now_m = time.monotonic()
        if not force and now_m - last_flush < 1.0:
            return
        added_events = flush_events()
        merged_metrics = {**metrics, **tracker.metrics}
        updates: dict[str, Any] = {
            "current_step": tracker.current_step,
            "subagents": tracker.subagent_list(),
            "metrics": merged_metrics,
            "heartbeat_at": utc_now(),
        }
        if tracker.session_id:
            updates["session_id"] = tracker.session_id
            updates["drill_in"] = drill_in_info(display_provider, run_id, tracker.session_id)
        if tracker.reported_model:
            updates["model"] = tracker.reported_model
        store.update_run(run_id, **updates)
        last_flush = now_m
        push_interval = 3.0 if added_events else 5.0
        if auto_push and (force or now_m - last_push >= push_interval):
            push_run_best_effort(store, run_id)
            last_push = now_m

    try:
        assert proc.stdout is not None and proc.stderr is not None
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            sel.register(proc.stderr, selectors.EVENT_READ)
            while True:
                now_m = time.monotonic()
                current = store.get_run(run_id)
                if current and current["status"] == "cancelled":
                    status = "cancelled"
                    break
                if now_m >= deadline:
                    status = "deadline"
                    break
                if watched and tree and now_m - last_watch >= WATCH_SECONDS:
                    last_watch = now_m
                    used = sum(p.rss for p in tree.poll())
                    metrics["memRss"] = used
                    if memory_cap and used > memory_cap:
                        status, over_memory = "failed", True
                        tracker.problem = (
                            f"memory limit: the run used {used / 1024**3:.1f} GiB of {mem_meta['memMax']}; orch stopped it"
                        )
                        tracker.current_step = "Stopped at the memory limit"
                        break
                if not sel.get_map():
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
                    continue
                for key, _ in sel.select(min(0.25, max(0.05, deadline - now_m))):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        sel.unregister(key.fileobj)
                    if key.fileobj is proc.stderr:
                        lines = (err_tail + chunk).split(b"\n")
                        err_tail = lines.pop()[-2048:] if chunk else b""
                        for raw_line in lines:
                            decoded = raw_line.decode(errors="ignore").strip()
                            if decoded:
                                stderr_lines.append(decoded[-300:])
                                stderr_lines = stderr_lines[-20:]
                                tracker.problem = classify_error(decoded) or tracker.problem
                        continue
                    buf += chunk
                    lines = buf.split(b"\n")
                    buf = lines.pop() if chunk else b""
                    for raw_line in lines:
                        text = raw_line.strip()
                        if not text:
                            continue
                        try:
                            event = json.loads(text)
                            if isinstance(event, dict):
                                tracker.feed(event)
                        except ValueError:
                            continue
                    sync_live(force=False)
                if tracker.result:
                    status = tracker.result
                    break
                if now_m - last_flush >= 5.0:
                    sync_live(force=True)
                if proc.poll() is not None and not sel.get_map():
                    break
        if watched and tree and (status in ("cancelled", "deadline") or over_memory):
            tree.kill()  # at once: there is no result to wait for
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            pass
    finally:
        if watched and tree:
            tree.kill()  # before the leader dies and its children lose their parent
        _kill_run(proc.pid, proc.pid, scope_unit if mem_meta["containment"] == "cgroup" else "")
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()

    latest = store.get_run(run_id)
    if latest and latest["status"] == "cancelled":
        status = "cancelled"
    elif status is None:
        status = "done" if proc.returncode == 0 else "failed"
    if status == "done" and proc.returncode not in (0, None):
        status = "failed"

    err_msg = ""
    if status == "failed":
        err_msg = tracker.problem or (stderr_lines[-1] if stderr_lines else f"exit code {proc.returncode}")
    elif status == "deadline":
        err_msg = f"exceeded {timeout_sec}s deadline"

    # Never leave subagents stuck in "running" after the parent run has exited.
    terminal_sub_state = {
        "done": "done",
        "cancelled": "cancelled",
        "failed": "failed",
        "deadline": "failed",
    }.get(status, "done")
    final_subagents = []
    for sub in tracker.subagent_list():
        item = dict(sub)
        if item.get("state") == "running":
            item["state"] = terminal_sub_state
            item["updatedAt"] = utc_now()
        final_subagents.append(item)

    flush_events()
    merged_metrics = {**metrics, **tracker.metrics, "exitStatus": proc.returncode}
    final = store.update_run(
        run_id,
        status=status,
        current_step=tracker.current_step if status != "cancelled" else "Cancelled by operator",
        session_id=tracker.session_id or existing.get("session_id", ""),
        drill_in=drill_in_info(display_provider, run_id, tracker.session_id or existing.get("session_id", "")),
        subagents=final_subagents,
        metrics=merged_metrics,
        summary=(tracker.final_text or "")[:16000],
        error=err_msg[:400],
        heartbeat_at=utc_now(),
        ended_at=utc_now(),
    )
    store.add_event(
        run_id,
        status,
        err_msg or tracker.final_text[:180] or f"Finished with status={status}",
        actor=display_provider,
    )
    if auto_push:
        push_run_best_effort(store, run_id)
        push_usage_best_effort(store)
    return final or {}


def cancel_run(store: Store, run_id: str) -> dict[str, Any]:
    run = store.get_run(run_id)
    if not run:
        raise ValueError(f"Unknown run_id: {run_id}")
    if run["status"] not in ACTIVE_STATUSES:
        # Never signal a stored pid/pgid of a finished run: the OS may have reused it.
        raise ValueError(f"Run {run_id} already finished (status={run['status']}); nothing to cancel")
    subs = [
        {**s, "state": "cancelled", "updatedAt": utc_now()} if s.get("state") == "running" else s
        for s in (run.get("subagents") or [])
    ]
    store.update_run(run_id, status="cancelled", current_step="Cancelling", subagents=subs, ended_at=utc_now())
    _kill_run(run.get("pid"), run.get("pgid"), run.get("scope_unit") or "")
    store.add_event(run_id, "cancelled", "Stopped by operator", actor="orch")
    return store.get_run(run_id) or {}


def steer_run(store: Store, run_id: str, message: str) -> dict[str, Any]:
    run = store.get_run(run_id)
    if not run:
        raise ValueError(f"Unknown run_id: {run_id}")
    if run["status"] in ACTIVE_STATUSES:
        raise ValueError(f"Run {run_id} is still active; wait for turn completion or cancel first")
    spec_path = store.root / "runs" / run_id / "spec.json"
    if not spec_path.is_file():
        raise ValueError(f"Missing run spec for {run_id}")
    if not Path(run["workspace_path"]).is_dir():
        raise ValueError(f"Workspace for {run_id} no longer exists (pruned?); dispatch a new run instead")
    spec = json.loads(spec_path.read_text())
    session_id = run.get("session_id") or ""
    return run_worker_from_spec(store, spec, session_id=session_id, prompt_override=message)


def verify_run(store: Store, run_id: str, command: list[str] | None = None, slots: int = 1) -> dict[str, Any]:
    """Run repo tools/gate.sh (or a custom check) under the local build semaphore."""
    run = store.get_run(run_id)
    if not run:
        raise ValueError(f"Unknown run_id: {run_id}")
    workspace = Path(run["workspace_path"])
    if not workspace.is_dir():
        raise ValueError(f"Workspace missing: {workspace}")

    gate_cmd = command
    if not gate_cmd:
        gate_script = workspace / "tools" / "gate.sh"
        if gate_script.is_file():
            gate_cmd = ["sh", "tools/gate.sh"]
        else:
            gate_cmd = ["git", "status", "--short"]

    store.update_run(run_id, gate={"status": "running", "command": " ".join(gate_cmd), "checkedAt": utc_now()})
    store.add_event(run_id, "gate", f"Running verification: {' '.join(gate_cmd)}", actor="verifier")

    started = time.monotonic()
    with build_gate_lock(store.root, slots=slots):
        proc = subprocess.run(
            gate_cmd,
            cwd=workspace,
            capture_output=True,
            text=True,
            check=False,
            timeout=1800,
        )
    elapsed = round(time.monotonic() - started, 2)
    tail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip().splitlines()[-8:]
    result = {
        "status": "pass" if proc.returncode == 0 else "fail",
        "exitCode": proc.returncode,
        "command": " ".join(gate_cmd),
        "seconds": elapsed,
        "summary": "\n".join(tail)[:800],
        "checkedAt": utc_now(),
    }
    store.update_run(run_id, gate=result)
    store.add_event(run_id, "gate", f"Gate {result['status']} ({elapsed}s)", actor="verifier")
    return result


@contextmanager
def supervisor_lock(store: Store, run_id: str) -> Iterator[None]:
    """Held while a hosted run is supervised. The kernel drops it on a crash or a reboot, whatever the pid."""
    path = store.root / "runs" / run_id / "supervisor.lock"
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--run-spec", required=True)
    ap.add_argument("--steer", action="store_true", help="Send the message in steer.json to the finished session")
    args = ap.parse_args()
    spec_path = Path(args.run_spec)
    spec = json.loads(spec_path.read_text())
    store = Store()
    if not spec.get("hosted"):
        run_worker_from_spec(store, spec)
        return 0
    os.environ.pop("ORCH_RUN_ID", None)
    with supervisor_lock(store, spec["run_id"]):
        turn: dict[str, Any] = {}
        if args.steer:
            steer_path = spec_path.with_name("steer.json")
            turn = json.loads(steer_path.read_text())
            steer_path.unlink()
        try:
            run_worker_from_spec(
                store, spec, session_id=turn.get("session_id", ""), prompt_override=turn.get("message")
            )
        except Exception as exc:
            # Nobody sits at this machine: say it in the run, not only in a log file.
            reason = f"supervisor error: {exc.__class__.__name__}: {exc}"
            if isinstance(exc, FileNotFoundError):
                reason = f"cannot start {spec['provider']}: command not found on this machine"
            store.update_run(spec["run_id"], status="failed", error=reason[:400], ended_at=utc_now())
            store.add_event(spec["run_id"], "failed", reason, actor="orch")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
