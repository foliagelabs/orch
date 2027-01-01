"""Process supervisor: containment, streaming telemetry, steering, and gate verification.

Containment model:

* Linux with a reachable systemd user manager: every agent runs in a transient
  ``systemd-run --user --scope`` unit with cgroup v2 ``MemoryHigh`` / ``MemoryMax`` /
  ``MemorySwapMax`` caps, so a runaway swarm is throttled/OOM-killed alone instead of
  taking the workstation down. Where the shared parent slice (``foliage-agents.slice`` unless
  ``systemd_slice`` names another) is installed, every scope joins it, so the kernel also
  holds all parallel runs together under that slice's ceiling.
* Everywhere else (macOS, containers, WSL without systemd, CI): agents run in their own
  process group / session (``start_new_session=True``). Cancel and timeouts still kill
  the whole tree, but there are no memory caps.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Iterator

from . import guard
from .clients import EventTracker, build_command, classify_error, drill_in_info, resolve_provider, resolve_selection
from .config import load_config, setting_bool
from .push import push_run_best_effort, push_usage_best_effort, should_push_run
from .store import ACTIVE_STATUSES, FINISHED_STATUSES, Store, make_run_id, sanitize_id, utc_now
from .workspace import (GITHUB_SLUG, build_gate_lock, cpu_gate_lock, github_repo, prepare_workspace,
                        resolve_repo_path, verify_run_lock, workspace_head, workspace_tree)

# After a result in a resumed Claude Code session: how long to wait quietly for one more turn.
RESULT_GRACE = 3.0
# The same when that result only answered the CLI's own notification, so our message is still to come.
MESSAGE_GRACE = 30.0
UNANSWERED = "The follow-up was not answered; send it again."

CGROUP_LIMITS = {
    "solo": ("4G", "8G"),
    "swarm": ("12G", "16G"),
}
DEFAULT_LIMITS = ("8G", "12G")
SWAP_MAX = "512M"
SCOPE_PREFIX = "orch-"
DEFAULT_SLICE = "foliage-agents.slice"
# Where a slice unit file counts as installed, besides the user's own systemd directory.
SYSTEM_UNIT_DIRS: tuple[Path, ...] = (Path("/etc/systemd/user"),)

GATE_TIERS = (0, 1, 2)
TIER_TOKEN = re.compile(r"(?<![\w.-])tier=(\w*)", re.IGNORECASE)
# Pages of 100 read from one GitHub list before the answer is refused as too long to trust.
GITHUB_PAGES = 20


def memory_limits(mode: str) -> tuple[str, str]:
    """(MemoryHigh, MemoryMax) for a mode; overridable via config ``memory_limits``."""
    configured = (load_config().get("memory_limits") or {}).get(mode)
    if configured:
        return str(configured[0]), str(configured[1])
    return CGROUP_LIMITS.get(mode, DEFAULT_LIMITS)


def _scope_starts(systemd_run: str, slice_name: str = "") -> bool:
    """Whether a transient user scope starts here, inside ``slice_name`` when one is given."""
    true_bin = shutil.which("true") or "/bin/true"
    where = [f"--slice={slice_name}"] if slice_name else []
    probe = subprocess.run(
        [systemd_run, "--user", "--scope", "--quiet", "--collect", *where, "--", true_bin],
        capture_output=True,
        check=False,
        timeout=5,
    )
    return probe.returncode == 0


def probe_systemd_scope() -> tuple[str | None, str]:
    """Return (systemd-run path, detail) if transient user scopes work here, else (None, reason)."""
    systemd_run = shutil.which("systemd-run")
    if not systemd_run:
        return None, "systemd-run not found (macOS, container, or non-systemd Linux)"
    if not os.environ.get("XDG_RUNTIME_DIR"):
        return None, "no XDG_RUNTIME_DIR (no systemd user session, e.g. ssh/cron/container)"
    try:
        started = _scope_starts(systemd_run)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"systemd-run --user probe failed ({exc.__class__.__name__})"
    if not started:
        return None, "systemd user manager unreachable (systemd-run --user --scope failed)"
    return systemd_run, "systemd-run --user --scope (cgroup v2 memory caps)"


def configured_slice() -> tuple[str, bool]:
    """(parent slice for run scopes, whether ``config.json`` chose it); ``""`` means switched off."""
    cfg = load_config()
    if "systemd_slice" in cfg:
        return str(cfg["systemd_slice"] or ""), True
    return DEFAULT_SLICE, False


def _slice_unit_dirs() -> list[Path]:
    raw = os.environ.get("XDG_CONFIG_HOME", "").strip()
    config_home = Path(raw) if raw and os.path.isabs(raw) else Path(os.path.expanduser("~")) / ".config"
    return [config_home / "systemd" / "user", *SYSTEM_UNIT_DIRS]


def slice_installed(name: str) -> bool:
    """Whether a unit file or drop-in defines the slice, so that joining it brings real limits.

    systemd calls any slice name "loaded", with or without a file, so the load state says
    nothing. The usual directories are read first; systemd is then asked where its own copy
    came from, which covers every other unit path and slices set up at run time.
    """
    for directory in _slice_unit_dirs():
        try:
            if (directory / name).is_file():
                return True
        except OSError:
            continue
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return False
    try:
        shown = subprocess.run(
            [systemctl, "--user", "show", "--property=FragmentPath", "--property=DropInPaths", "--value", "--", name],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return shown.returncode == 0 and bool((shown.stdout or "").strip())


def scope_slice(systemd_run: str) -> tuple[str, str]:
    """(slice that run scopes join, problem); both empty when scopes stay where systemd puts them.

    A slice named in ``config.json`` is always used, with no probe: a probe that fails or times
    out must never take a run out from under the shared ceiling its operator asked for. The
    default one is used only where it is installed, so a machine without it starts its scopes
    exactly as before; if systemd refuses it, it is left out and reported, and the run keeps
    its own memory caps.
    """
    name, explicit = configured_slice()
    if not name:
        return "", ""
    if explicit:
        return name, ""
    if not slice_installed(name):
        return "", ""
    try:
        usable = _scope_starts(systemd_run, name)
    except (OSError, subprocess.SubprocessError):
        usable = False
    if not usable:
        return "", f"systemd refused {name}: per-run memory caps only, no shared ceiling"
    return name, ""


def _systemd_prefix(scope_unit: str, mode: str) -> tuple[list[str], dict[str, str]]:
    """argv prefix + metrics for containment; falls back to plain process groups gracefully."""
    systemd_run, detail = probe_systemd_scope()
    if not systemd_run:
        return [], {"containment": "process-group", "containmentNote": detail}
    high, maximum = memory_limits(mode)
    meta = {"containment": "cgroup", "memHigh": high, "memMax": maximum, "memSwapMax": SWAP_MAX}
    slice_name, problem = scope_slice(systemd_run)
    if slice_name:
        meta["slice"] = slice_name
    elif problem:
        meta["containmentNote"] = problem
    return (
        [
            systemd_run,
            "--user",
            "--scope",
            "--quiet",
            "--collect",
            f"--unit={scope_unit}",
            *([f"--slice={slice_name}"] if slice_name else []),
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
    guard_override: str | None = None,
    non_heavy: bool = False,
    paths: list[str] | None = None,
) -> dict[str, Any]:
    """Create workspace, persist run, and spawn a detached supervisor worker process."""
    provider = resolve_provider(provider)
    if simulate_provider and simulate_provider not in ("codex", "claude", "agy"):
        raise ValueError(f"simulate_provider must be one of codex, claude, agy (got {simulate_provider!r})")
    repo_name, repo_path = resolve_repo_path(repo)
    chosen_model, chosen_effort = resolve_selection(provider, mode, model, effort)
    effective_provider = simulate_provider if provider == "mock" and simulate_provider else provider
    run_id = make_run_id(repo_name, effective_provider)
    with guard.reserve(repo=repo_name, run_id=run_id, title=title, prompt=prompt, provider=effective_provider,
                     override=guard_override, non_heavy=non_heavy, paths=paths) as claim:
        workspace_path, branch = prepare_workspace(
            store_root=store.root,
            repo_path=repo_path,
            run_id=run_id,
            base_ref=base_ref,
        )
        dispatcher = (dispatched_by or os.environ.get("ORCH_DISPATCHED_BY") or "").strip()
        if not dispatcher:
            if os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
                dispatcher = "Antigravity"
            elif os.environ.get("CLAUDECODE"):
                dispatcher = "Claude Code"
            elif os.environ.get("CODEX_THREAD_ID"):
                dispatcher = "Codex"
            else:
                dispatcher = "CLI"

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
            "wip": claim is not None,
            "paths": paths,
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
            "auto_push_explicit": auto_push is not None,
        }
        spec_path = spec_dir / "spec.json"
        spec_path.write_text(json.dumps(spec, indent=2) + "\n")

        log_path = spec_dir / "supervisor.log"
        env = os.environ.copy()
        env["ORCH_HOME"] = str(store.root)
        pkg_root = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = f"{pkg_root}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else pkg_root

        with log_path.open("ab") as log_file:
            # Detach via a one-shot launcher so the parent never leaks a zombie or ResourceWarning.
            launcher = (
                "import subprocess, sys; "
                "subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, "
                "stdout=sys.stdout, stderr=sys.stderr, start_new_session=True)"
            )
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    launcher,
                    sys.executable,
                    "-u",
                    "-m",
                    "orch.supervisor",
                    "--run-spec",
                    str(spec_path),
                ],
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=log_file,
                env=env,
                check=True,
            )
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
    prefix, mem_meta = _systemd_prefix(scope_unit, mode)
    full_argv = [*prefix, *argv]

    env = os.environ.copy()
    env.update(extra_env)
    pkg_root = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = f"{pkg_root}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else pkg_root
    env["ORCH_RUN_ID"] = run_id

    tracker = EventTracker(provider, resumed=bool(session_id))
    existing = store.get_run(run_id) or {}
    if existing.get("subagents") and session_id:
        for item in existing["subagents"]:
            tracker.subagents[str(item.get("id"))] = item
    containment_keys = ("containment", "containmentNote", "memHigh", "memMax", "memSwapMax", "slice")
    prior = {k: v for k, v in (existing.get("metrics") or {}).items() if k not in containment_keys}
    metrics = {**prior, **mem_meta}

    start_mono = time.monotonic()
    deadline = start_mono + timeout_sec
    last_flush = start_mono
    last_push = 0.0
    auto_push = bool(spec.get("auto_push"))

    now_iso = utc_now()
    start_updates: dict[str, Any] = {
        "status": "running",
        "gate": {},
        "current_step": "Launching agent" if not session_id else "Applying steering message",
        "scope_unit": scope_unit if prefix else "",
        "pid": None,
        "pgid": None,
        "heartbeat_at": now_iso,
        "ended_at": "",
        "error": "",
        "metrics": metrics,
    }
    if prompt_override is not None:
        start_updates["turn_started_at"] = now_iso
    store.update_run(run_id, **start_updates)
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
                answer_ready = bool(tracker.result) and not tracker.own_turn_only
                if now_m >= deadline:
                    status = tracker.result if answer_ready else "deadline"
                    break
                if tracker.result and now_m - tracker.result_at >= (RESULT_GRACE if answer_ready else MESSAGE_GRACE):
                    status = tracker.result
                    break
                if not sel.get_map():
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
                    continue
                exited = bool(tracker.result) and proc.poll() is not None  # asked first, so nothing written is missed
                ready = sel.select(min(0.25, max(0.05, deadline - now_m)))
                if exited and not ready:
                    break  # only a leftover child still holds the pipe
                for key, _ in ready:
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
                if tracker.result and not tracker.resumed:
                    status = tracker.result
                    break
                if now_m - last_flush >= 5.0:
                    sync_live(force=True)
                if proc.poll() is not None and not sel.get_map():
                    break
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            pass
    finally:
        _kill_run(proc.pid, proc.pid, scope_unit if prefix else "")
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()

    latest = store.get_run(run_id)
    if latest and latest["status"] == "cancelled":
        status = "cancelled"
    elif status is None:
        status = tracker.result or ("done" if proc.returncode == 0 else "failed")
    if status == "done" and proc.returncode not in (0, None):
        status = "failed"
    unanswered = status == "done" and prompt_override is not None and not tracker.answered
    if unanswered:
        status = "failed"
        tracker.current_step = "Not answered"

    err_msg = ""
    if unanswered:
        err_msg = UNANSWERED
    elif status == "failed":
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

    if status == "done":
        status = "done-unverified"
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
    try:
        proc.wait(timeout=5)  # a process that we had to end must not stay behind as a zombie
    except subprocess.TimeoutExpired:
        pass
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


def retitle_run(store: Store, run_id: str, title: str) -> None:
    """Give a run a new title and record the change as an event."""
    new = title.strip() if isinstance(title, str) else ""
    if not new:
        raise ValueError("The new title is empty")
    old = (store.get_run(run_id) or {}).get("title", "")
    if new != old:
        store.update_run(run_id, title=new)
        store.add_event(run_id, "title", f'Title changed from "{old}" to "{new}"', actor="orch")


def steer_run(
    store: Store, run_id: str, message: str, *, title: str | None = None,
    guard_override: str | None = None, non_heavy: bool = False, paths: list[str] | None = None,
) -> dict[str, Any]:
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
    # Keep a choice made at dispatch, else use the setting of now. Older specs do not say where their
    # value came from: true may have been a choice, so it stays.
    if not spec.get("auto_push_explicit", bool(spec.get("auto_push"))):
        spec["auto_push"] = setting_bool("auto_push")
    provider = spec["provider"]
    if provider == "mock":
        provider = spec.get("simulate_provider") or provider
    with guard.reserve(store=store, repo=run["repo"], run_id=run_id, title=title or run["title"], prompt=message,
                     provider=provider, original=run.get("prompt") or spec["prompt"], override=guard_override,
                     non_heavy=non_heavy, paths=paths if paths is not None else spec.get("paths")):
        if title is not None:
            retitle_run(store, run_id, title)
        session_id = run.get("session_id") or ""
        return run_worker_from_spec(store, spec, session_id=session_id, prompt_override=message)


def gate_tier(text: str) -> int | None:
    """Tier named by the ``tier=`` tokens of a gate's summary output, or None when there is no token.

    Every token must name the same tier. Output that names two tiers, or one that is not 0, 1 or 2,
    raises ``ValueError``: no token is picked over another, so a later one cannot hide heavier work.
    """
    found = set(TIER_TOKEN.findall(text or ""))
    if not found:
        return None
    if len(found) > 1 or not found <= {"0", "1", "2"}:
        named = ", ".join(f"tier={token[:12]}" for token in sorted(found)[:6])
        raise ValueError(f"Gate output must name one tier of 0, 1 or 2, but names: {named}")
    return int(found.pop())


def _check_tier(tier: int | None) -> None:
    if tier is not None and (type(tier) is not int or tier not in GATE_TIERS):
        raise ValueError("Tier must be 0, 1 or 2")


@contextmanager
def _gate_locks(store_root: Path, tier: int | None, gpu: bool) -> Iterator[None]:
    """Tier 0 holds no build lock. Tier 1, Tier 2 and an unstated tier hold one of the CPU slots.

    A gate that uses the GPU or a browser also holds the single slot of ``build_gate_lock``. It is taken
    first, so a gate waiting for it keeps no CPU slot from the others.
    """
    with ExitStack() as stack:
        if gpu:
            stack.enter_context(build_gate_lock(store_root, slots=1))
        if tier != 0:
            stack.enter_context(cpu_gate_lock(store_root))
        yield


def verify_run(store: Store, run_id: str, command: list[str] | None = None, *, tier: int | None = None,
               gpu: bool = False) -> dict[str, Any]:
    """Verify a finished turn at a stable Git HEAD.

    ``tier`` is the caller's statement and decides the lock before the gate starts: an unstated tier
    is treated as Tier 2. A ``tier=`` token in the gate's own stdout is what the record keeps.
    """
    _check_tier(tier)
    if not store.get_run(run_id):
        raise ValueError(f"Unknown run_id: {run_id}")
    # One verify of a run at a time: the running marker below stays its owner's until the result is in.
    with verify_run_lock(store.root, run_id), _gate_locks(store.root, tier, gpu):
        run = store.get_run(run_id)
        if not run:
            raise ValueError(f"Unknown run_id: {run_id}")
        workspace = Path(run["workspace_path"])
        if not workspace.is_dir():
            raise ValueError(f"Workspace missing: {workspace}")
        if not command and not (workspace / "tools/gate.sh").is_file():
            raise ValueError("Missing tools/gate.sh. Supply a verification --command.")
        gate_cmd = command or ["sh", "tools/gate.sh"]
        head = workspace_head(workspace)
        tree = workspace_tree(workspace)
        if not head or not tree:
            raise ValueError("Cannot verify a workspace without a Git HEAD")
        gate = {"status": "running", "command": " ".join(gate_cmd), "checkedAt": utc_now(), "head": head,
                "treeSha": tree, "tier": tier, "tierSource": "" if tier is None else "flag"}
        store.record_gate(run, gate)
        checking = store.get_run(run_id)
        if not checking or checking["gate"] != gate:
            raise ValueError("Run changed before verification")
        store.add_event(run_id, "gate", f"Running verification at {head}", actor="verifier")
        started = time.monotonic()
        reported, unclear = None, ""
        try:
            proc = subprocess.run(gate_cmd, cwd=workspace, capture_output=True, text=True,
                                  errors="replace", check=False, timeout=1800)
            code = proc.returncode
            summary = "\n".join((proc.stdout + "\n" + proc.stderr).strip().splitlines()[-8:])[:800]
            try:
                reported = gate_tier(proc.stdout)
            except ValueError as exc:
                unclear = str(exc)
            if workspace_head(workspace) != head or workspace_tree(workspace) != tree:
                code, summary = 1, "Workspace HEAD changed during verification"
            elif code == 0 and unclear:
                # Whatever was stated, a pass is not recorded on a tier report that contradicts itself.
                code, summary = 1, unclear
            elif code == 0 and tier == 0 and reported not in (None, 0):
                # The gate did heavier work than the caller stated, and it did so outside the build lock.
                code, summary = 1, (f"Gate reported tier={reported}, but a Tier 0 verify holds no build lock. "
                                    "Verify again without --tier 0.")
        except (OSError, subprocess.TimeoutExpired) as exc:
            code, summary = 1, f"Verification failed ({type(exc).__name__})"
        elapsed = round(time.monotonic() - started, 2)
        result = {**gate, "status": "pass" if code == 0 else "fail", "exitCode": code,
                  "seconds": elapsed, "summary": summary, "checkedAt": utc_now()}
        if reported is not None:
            result.update(tier=reported, tierSource="gate")
        store.record_gate(checking, result)
        known = "" if result["tier"] is None else f", tier {result['tier']}"
        store.add_event(run_id, "gate", f"Gate {result['status']} ({elapsed}s{known})", actor="verifier")
    if should_push_run(store, run_id, default_auto_push=setting_bool("auto_push")):
        push_run_best_effort(store, run_id)
    return result


def _gh_api(path: str) -> dict[str, Any]:
    try:
        proc = subprocess.run(["gh", "api", path], capture_output=True, text=True, check=True, timeout=20)
        data = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ValueError("Cannot read the commit status from GitHub") from exc
    if not isinstance(data, dict):
        raise ValueError("Cannot read the commit status from GitHub")
    return data


def _gh_rows(path: str, key: str, sha: str = "") -> list[Any]:
    """Every row of a paged GitHub list. A page that was not read could hold the failure, so an answer
    that stops short of its own ``total_count`` is refused."""
    rows: list[Any] = []
    for page in range(1, GITHUB_PAGES + 1):
        data = _gh_api(f"{path}per_page=100&page={page}")
        batch, total = data[key], data["total_count"]
        if not isinstance(batch, list) or type(total) is not int:
            raise TypeError(key)
        if sha and data["sha"] != sha:
            raise ValueError("GitHub answered for another commit")
        rows += batch
        if len(rows) == total:
            return rows
        if not batch or len(rows) > total:
            break
    raise ValueError("GitHub did not return every commit status")


def posted_checks(repo: str, sha: str, context: str) -> list[dict[str, str]]:
    """What GitHub holds under ``context`` for exactly ``sha``: commit statuses first, then check runs.

    A gate posted with ``gh api repos/OWNER/REPO/statuses/SHA`` is a commit status. A GitHub Actions
    job of that name is a check run. Each entry carries ``source``, ``state``, ``summary`` and the
    ``command`` that read it. A check run that has not finished is given its status as state.

    Every page of both lists is read and the name is compared without regard to case, as GitHub does
    for a status context, so a failing ``Check`` is found when ``check`` is asked for.
    """
    status_path = f"repos/{repo}/commits/{sha}/status"
    runs_path = f"repos/{repo}/commits/{sha}/check-runs?filter=latest"
    name = context.casefold()
    found: list[dict[str, str]] = []
    try:
        for row in _gh_rows(status_path + "?", "statuses", sha):
            if row["context"].casefold() == name:
                found.append({"source": "commit-status", "state": str(row["state"]),
                              "summary": str(row.get("description") or ""), "command": f"gh api {status_path}"})
        for row in _gh_rows(runs_path + "&", "check_runs"):
            if row["name"].casefold() != name:
                continue
            if row["head_sha"] != sha:
                raise ValueError("GitHub answered for another commit")
            done = row["status"] == "completed"
            found.append({"source": "check-run", "state": str(row["conclusion"] if done else row["status"]),
                          "summary": str((row.get("output") or {}).get("title") or ""),
                          "command": f"gh api {runs_path}"})
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Cannot read the commit status from GitHub") from exc
    return found


def record_status_run(store: Store, run_id: str, *, repo: str | None = None, context: str = "check",
                      tier: int | None = None) -> dict[str, Any]:
    """Record a gate that another party ran and posted to GitHub as this turn's gate, with no second run.

    Refuses unless every commit status and check run named ``context`` on the exact workspace HEAD is
    ``success``, and there is at least one. Nothing is written on a refusal.
    """
    _check_tier(tier)
    if not store.get_run(run_id):
        raise ValueError(f"Unknown run_id: {run_id}")
    with verify_run_lock(store.root, run_id):
        gate = _record_status(store, run_id, repo, context, tier)
    if should_push_run(store, run_id, default_auto_push=setting_bool("auto_push")):
        push_run_best_effort(store, run_id)
    return gate


def _record_status(store: Store, run_id: str, repo: str | None, context: str, tier: int | None) -> dict[str, Any]:
    run = store.get_run(run_id)
    if not run:
        raise ValueError(f"Unknown run_id: {run_id}")
    if run["status"] not in FINISHED_STATUSES:
        raise ValueError("Wait for the run to finish before verifying")
    workspace = Path(run["workspace_path"])
    if not workspace.is_dir():
        raise ValueError(f"Workspace missing: {workspace}")
    head = workspace_head(workspace)
    tree = workspace_tree(workspace)
    if not re.fullmatch("[0-9a-f]{40}", head) or not tree:
        raise ValueError("Cannot verify a workspace without a Git HEAD")
    if not isinstance(context, str) or not context.strip() or len(context) > 255:
        raise ValueError("Expected the name of a commit status, such as check")
    slug = repo or github_repo(workspace, Path(run["repo_path"] or workspace))
    if not isinstance(slug, str) or not GITHUB_SLUG.fullmatch(slug):
        raise ValueError("Expected OWNER/REPO: the origin is not on GitHub, so pass --repo")
    started = time.monotonic()
    found = posted_checks(slug, head, context)
    if not found:
        raise ValueError(f"No commit status {context} on {head}")
    for entry in found:
        if entry["state"] != "success":
            state = entry["state"] if entry["state"].isidentifier() else "unknown"
            raise ValueError(f"Commit status {context} is {state} on {head}, not success")
    if workspace_head(workspace) != head or workspace_tree(workspace) != tree:
        raise ValueError("Workspace HEAD changed during verification")
    reported = gate_tier("\n".join(entry["summary"] for entry in found))
    summary = next((entry["summary"] for entry in found if entry["summary"]), "")[:800]
    gate = {"status": "pass", "source": found[0]["source"], "context": context, "command": found[0]["command"],
            "exitCode": 0, "seconds": round(time.monotonic() - started, 2),
            "summary": summary or f"{context} is success", "checkedAt": utc_now(), "head": head, "treeSha": tree,
            "tier": tier if reported is None else reported,
            "tierSource": "gate" if reported is not None else "" if tier is None else "flag"}
    store.record_gate(run, gate)
    store.add_event(run_id, "gate", f"Recorded posted status {context[:60]} (success) at {head}", actor="verifier")
    return gate


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--run-spec", required=True)
    args = ap.parse_args()
    spec = json.loads(Path(args.run_spec).read_text())
    store = Store()
    claim = None
    try:
        if spec.get("wip"):
            run = store.get_run(spec["run_id"])
            claim = guard.claim_path(guard.policy(), run["repo"], spec["run_id"])
            guard.adopt(claim)
        run_worker_from_spec(store, spec)
    finally:
        guard.release(claim)
    return 0


if __name__ == "__main__":
    sys.exit(main())
