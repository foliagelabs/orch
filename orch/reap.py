"""`orch reap`: mark dead local-host runs failed and report stale remote runs.

Safety rules:

* Only runs owned by the local host are ever reaped. Runs owned by other hosts are never
  mutated; when their heartbeat age exceeds ``stale_sec`` they are reported as
  ``remote-stale``.
* Freshly-spawned (or freshly-steered) runs within ``grace_sec`` and local runs with a
  fresh heartbeat are never reaped prematurely.
* Liveness checks the systemd ``scope_unit`` when available (explicitly ``inactive`` or
  ``failed`` scopes are treated as dead even if an OS PID was recycled) and falls back to
  PID + heartbeat checks when no scope is recorded or systemd is unreachable.
* Reaping uses an atomic conditional SQLite ``UPDATE`` so a run finishing mid-scan is
  never overwritten as ``failed``.
* Webhook pushes fail closed: only runs permitted by ``auto_push`` (config/env or per-run
  spec) are pushed, unless ``--no-push`` or ``--dry-run`` is set.
"""

from __future__ import annotations

from datetime import datetime, timezone
from http.client import HTTPException
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

from . import guard
from .config import setting_bool
from .store import STALE_SECONDS, Store, default_host, parse_utc
from .webhook import InsecureWebhook, WebhookNotConfigured, post_batch, resolve_webhook

REAPABLE_STATUSES = ("running", "queued", "starting", "pending")
REAPED_ERROR = "Process exited unexpectedly (reaped)"
DEFAULT_GRACE_SEC = 30.0
DEFAULT_HEARTBEAT_GRACE_SEC = float(STALE_SECONDS)
DEFAULT_STALE_SEC = 3600.0


def pid_is_alive(pid: int | None) -> bool:
    """Return True if ``pid`` refers to a live (non-zombie) process."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (ProcessLookupError, OverflowError, ValueError, OSError):
        return False
    # On Linux, os.kill(pid, 0) succeeds for zombie processes. Inspect /proc/<pid>/stat.
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        raw = stat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    rparen = raw.rfind(")")
    if rparen != -1:
        rest = raw[rparen + 1 :].lstrip()
        if rest and rest[0] in ("Z", "X", "x"):
            return False
    return True


def scope_is_active(scope_unit: str) -> bool | None:
    """Return True if a systemd user scope is active, False if inactive/failed, None if unknown."""
    unit_raw = (scope_unit or "").strip()
    if not unit_raw:
        return None
    systemctl = shutil.which("systemctl")
    if not systemctl or not os.environ.get("XDG_RUNTIME_DIR"):
        return None
    unit = unit_raw if unit_raw.endswith(".scope") else f"{unit_raw}.scope"
    try:
        proc = subprocess.run(
            [systemctl, "--user", "show", "--property=ActiveState", "--value", unit],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    state = (proc.stdout or "").strip().lower()
    if state in ("active", "activating", "reloading"):
        return True
    if state in ("inactive", "failed", "deactivating"):
        return False
    return None


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _spawn_time(run: dict[str, Any]) -> datetime | None:
    candidates = [
        dt
        for key in ("started_at", "turn_started_at")
        if (dt := parse_utc(str(run.get(key) or ""))) is not None
    ]
    return max(candidates) if candidates else None


def _heartbeat_time(run: dict[str, Any]) -> datetime | None:
    for key in ("heartbeat_at", "started_at"):
        dt = parse_utc(str(run.get(key) or ""))
        if dt is not None:
            return dt
    return None


def _should_push_run(store: Store, run_id: str, *, default_auto_push: bool) -> bool:
    """Respect per-run spec auto_push choice and global auto_push setting (fail closed)."""
    spec_path = store.root / "runs" / run_id / "spec.json"
    if not spec_path.is_file():
        return default_auto_push
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(spec, dict):
        return False
    if spec.get("auto_push_explicit"):
        return bool(spec.get("auto_push"))
    if "auto_push_explicit" not in spec and bool(spec.get("auto_push")):
        return True
    return default_auto_push


def _is_local_run_alive(
    *,
    pid: int | None,
    scope_unit: str,
    hb_dt: datetime | None,
    hb_age: float,
    heartbeat_grace_sec: float,
) -> tuple[bool, str]:
    """Evaluate local-run liveness using dedicated heartbeat window, systemd scope, and PID."""
    # Never reap a local run whose heartbeat is still fresh within heartbeat_grace_sec,
    # independent of --grace-sec (which only controls startup/steer spawn grace).
    if heartbeat_grace_sec > 0 and hb_dt is not None and hb_age < heartbeat_grace_sec:
        return True, "fresh heartbeat"

    scope_state = scope_is_active(scope_unit)
    if scope_state is True:
        return True, "systemd scope active"
    if scope_state is False:
        # Systemd explicitly confirmed the cgroup scope is inactive/failed, even if PID was recycled.
        return False, "systemd scope inactive"

    # No scope_unit or systemd unavailable: fall back to PID check.
    if pid_is_alive(pid):
        return True, "pid alive"

    return False, "process dead"


def reap_runs(
    store: Store,
    *,
    grace_sec: float = DEFAULT_GRACE_SEC,
    heartbeat_grace_sec: float = DEFAULT_HEARTBEAT_GRACE_SEC,
    stale_sec: float = DEFAULT_STALE_SEC,
    dry_run: bool = False,
    no_push: bool = False,
    local_host: str | None = None,
    now: datetime | None = None,
    status_url: str | None = None,
    write_secret: str | None = None,
) -> dict[str, Any]:
    """Scan active runs, reap dead local runs atomically, and flag remote-stale runs."""
    if grace_sec < 0:
        raise ValueError("--grace-sec must be 0 or greater")
    if heartbeat_grace_sec < 0:
        raise ValueError("--heartbeat-grace-sec must be 0 or greater")
    if stale_sec < 0:
        raise ValueError("--stale-sec must be 0 or greater")

    host = local_host or default_host()
    now_dt = now or datetime.now(timezone.utc)
    now_iso = _iso_utc(now_dt)

    candidates = store.list_runs(statuses=REAPABLE_STATUSES, limit=500)
    reaped: list[dict[str, Any]] = []
    alive: list[dict[str, Any]] = []
    grace: list[dict[str, Any]] = []
    remote_stale: list[dict[str, Any]] = []
    remote_active: list[dict[str, Any]] = []
    reaped_ids: list[str] = []

    for run in candidates:
        run_id = run["run_id"]
        run_host = run.get("host") or ""
        hb_dt = _heartbeat_time(run)
        hb_age = max(0.0, round((now_dt - hb_dt).total_seconds(), 1)) if hb_dt else 0.0

        if run_host != host:
            if hb_age > stale_sec:
                remote_stale.append(
                    {
                        "runId": run_id,
                        "host": run_host,
                        "operator": run["operator"],
                        "status": run["status"],
                        "classification": "remote-stale",
                        "heartbeatAgeSec": hb_age,
                    }
                )
            else:
                remote_active.append(
                    {
                        "runId": run_id,
                        "host": run_host,
                        "operator": run["operator"],
                        "status": run["status"],
                        "heartbeatAgeSec": hb_age,
                    }
                )
            continue

        spawn_dt = _spawn_time(run)
        spawn_age = max(0.0, (now_dt - spawn_dt).total_seconds()) if spawn_dt else None
        if grace_sec > 0 and spawn_age is not None and spawn_age < grace_sec:
            grace.append(
                {
                    "runId": run_id,
                    "host": run_host,
                    "operator": run["operator"],
                    "status": run["status"],
                    "ageSec": round(spawn_age, 1),
                    "reason": f"within {grace_sec:g}s grace window",
                }
            )
            continue

        pid = run.get("pid")
        scope_unit = run.get("scope_unit") or ""
        is_alive, alive_reason = _is_local_run_alive(
            pid=pid,
            scope_unit=scope_unit,
            hb_dt=hb_dt,
            hb_age=hb_age,
            heartbeat_grace_sec=heartbeat_grace_sec,
        )
        if is_alive:
            alive.append(
                {
                    "runId": run_id,
                    "host": run_host,
                    "operator": run["operator"],
                    "status": run["status"],
                    "pid": pid,
                    "scopeUnit": scope_unit,
                    "reason": alive_reason,
                }
            )
            continue

        if not dry_run:
            updated = store.reap_run_if_active(
                run_id,
                active_statuses=REAPABLE_STATUSES,
                error=REAPED_ERROR,
                now_iso=now_iso,
            )
            if not updated:
                # Run transitioned to a terminal state between scan and atomic update.
                continue
            guard.release(guard.claim_path(guard.policy(), run["repo"], run_id))

        reaped.append(
            {
                "runId": run_id,
                "host": run_host,
                "operator": run["operator"],
                "previousStatus": run["status"],
                "status": "failed",
                "pid": pid,
                "scopeUnit": scope_unit,
                "error": REAPED_ERROR,
            }
        )
        reaped_ids.append(run_id)

    pushed = 0
    push_error = ""
    if reaped_ids and not dry_run and not no_push:
        default_auto_push = setting_bool("auto_push", default=False)
        pushable_ids = [
            rid for rid in reaped_ids if _should_push_run(store, rid, default_auto_push=default_auto_push)
        ]
        if pushable_ids:
            try:
                hook = resolve_webhook(url=status_url, token=write_secret)
            except WebhookNotConfigured:
                hook = None
            except (InsecureWebhook, ValueError) as exc:
                hook = None
                push_error = str(exc)
            if hook is not None:
                docs = [store.to_dashboard_doc(r) for rid in pushable_ids if (r := store.get_run(rid))]
                try:
                    pushed = post_batch(hook, "agents", docs, timeout=15)
                except (OSError, HTTPException) as exc:
                    push_error = str(exc)

    report: dict[str, Any] = {
        "dryRun": dry_run,
        "host": host,
        "graceSec": grace_sec,
        "heartbeatGraceSec": heartbeat_grace_sec,
        "staleSec": stale_sec,
        "reaped": reaped,
        "alive": alive,
        "grace": grace,
        "remoteStale": remote_stale,
        "remoteActive": remote_active,
        "pushed": pushed,
    }
    if push_error:
        report["pushError"] = push_error
    return report


def format_reap_report(report: dict[str, Any]) -> str:
    verb = "Would reap" if report["dryRun"] else "Reaped"
    pushed_note = f", pushed {report['pushed']}" if report.get("pushed") else ""
    lines = [
        f"{verb} {len(report['reaped'])} run(s) on {report['host']}{pushed_note} "
        f"(alive: {len(report['alive'])}, grace: {len(report['grace'])}, remote-stale: {len(report['remoteStale'])})"
    ]
    for item in report["reaped"]:
        pid_txt = f"pid={item['pid']}" if item.get("pid") else "pid=none"
        scope_txt = f" scope={item['scopeUnit']}" if item.get("scopeUnit") else ""
        lines.append(f"  - {item['runId']:<48} {item['previousStatus']} -> failed  ({pid_txt}{scope_txt})")
    if report["remoteStale"]:
        lines.append(f"Remote-stale ({len(report['remoteStale'])}, not modified):")
        for item in report["remoteStale"]:
            lines.append(
                f"  - {item['runId']:<48} remote-stale  host={item['host']}  heartbeat={int(item['heartbeatAgeSec'])}s ago"
            )
    if report.get("pushError"):
        lines.append(f"Webhook push error: {report['pushError']}")
    if report["dryRun"] and report["reaped"]:
        lines.append("Dry run: no runs were modified. Re-run without --dry-run to apply.")
    return "\n".join(lines)
