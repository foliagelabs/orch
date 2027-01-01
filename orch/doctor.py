"""`orch doctor`: environment checks with zero token spend.

Output collapses ``$HOME`` to ``~`` and never prints webhook URLs or secrets, so it is
safe to paste into bug reports.
"""

from __future__ import annotations

import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .clients import REAL_PROVIDERS, preflight
from .config import ConfigError, config_path, data_dir, load_config, tilde, workspace_root
from .machine import describe_reading, take_reading
from .supervisor import probe_systemd_scope, scope_slice, slice_installed
from .webhook import InsecureWebhook, WebhookNotConfigured, env_file_path, resolve_webhook

MIN_PYTHON = (3, 11)
LOW_DISK_BYTES = 5 * 1024**3
CRITICAL_DISK_BYTES = 512 * 1024**2

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"
_MARKS = {OK: "[ ok ]", WARN: "[warn]", FAIL: "[FAIL]", INFO: "[info]"}


def _check(name: str, status: str, detail: str) -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


def _first_line(cmd: list[str], timeout: float = 10) -> str:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return "unknown version"
    text = (proc.stdout or proc.stderr or "").strip()
    return text.splitlines()[0][:80] if text else "unknown version"


def _store_check(root: Path) -> dict[str, str]:
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(dir=root, prefix=".doctor-", delete=True):
            pass
        free = shutil.disk_usage(root).free
    except OSError as exc:
        return _check("store", FAIL, f"{tilde(root)} is not writable ({exc.strerror or exc})")
    gib = free / 1024**3
    if free < CRITICAL_DISK_BYTES:
        return _check("store", FAIL, f"{tilde(root)}: only {gib:.2f} GiB free; agents need room for workspaces")
    if free < LOW_DISK_BYTES:
        return _check("store", WARN, f"{tilde(root)}: {gib:.1f} GiB free (run `orch prune` to reclaim space)")
    return _check("store", OK, f"{tilde(root)} (writable, {gib:.1f} GiB free)")


def _containment_check() -> dict[str, str]:
    systemd_run, why = probe_systemd_scope()
    if systemd_run:
        detail = "systemd-run --user --scope: cgroup v2 memory caps per run"
        try:
            slice_name, problem = scope_slice(systemd_run)
        except ConfigError:  # the config check reports it
            return _check("containment", OK, detail)
        if problem:
            return _check("containment", WARN, f"{detail}; {problem}")
        if slice_name and not slice_installed(slice_name):
            return _check("containment", WARN, f"{detail}; {slice_name} has no unit file, so it sets no shared ceiling")
        if slice_name:
            detail += f", all runs together under {slice_name}"
        return _check("containment", OK, detail)
    status = WARN if sys.platform.startswith("linux") else INFO
    return _check("containment", status, f"process-group fallback, no memory caps ({why})")


def _machine_check() -> dict[str, str]:
    try:
        complete, detail = describe_reading(take_reading())
    except ConfigError:
        return _check("machine", WARN, "no readings until config.json is fixed")
    except RuntimeError as exc:
        return _check("machine", INFO, str(exc))
    return _check("machine", OK if complete else WARN, detail)


def _config_checks() -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    path = config_path()
    try:
        load_config()
    except ConfigError as exc:
        return [_check("config", FAIL, str(exc))]
    if path.exists():
        out.append(_check("config", OK, tilde(path)))
    else:
        out.append(_check("config", INFO, f"{tilde(path)} not found (optional; run `orch init`)"))
    root = workspace_root()
    status = OK if root.is_dir() else WARN
    out.append(_check("workspace", status, f"{tilde(root)}" + ("" if root.is_dir() else " does not exist")))
    try:
        hook = resolve_webhook()
        auth = "token" if hook.token else "no token"
        out.append(_check("webhook", OK, f"{urlsplit(hook.url).hostname} ({auth})"))
    except WebhookNotConfigured:
        out.append(_check("webhook", INFO, "not configured (optional; orch stays fully local)"))
    except (InsecureWebhook, ValueError) as exc:
        out.append(_check("webhook", FAIL, str(exc)))
    env_file = env_file_path()
    if env_file.is_file():
        mode = env_file.stat().st_mode & 0o777
        if mode & 0o077:
            out.append(_check("secrets", WARN, f"{tilde(env_file)} is readable by other users (chmod 600 it)"))
        else:
            out.append(_check("secrets", OK, f"{tilde(env_file)} (mode {mode:o})"))
    return out


def _provider_checks(auth: bool) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    found = 0
    for provider in REAL_PROVIDERS:
        binary = shutil.which(provider)
        if not binary:
            out.append(_check(provider, INFO, "not found on PATH (optional)"))
            continue
        found += 1
        if auth:
            res = preflight(provider)
            detail = f"{res.get('version', '')} auth={res.get('auth', res.get('error', ''))}"
            out.append(_check(provider, OK if res.get("ok") else WARN, detail))
        else:
            out.append(_check(provider, OK, f"{_first_line([binary, '--version'])} ({tilde(binary)})"))
    if not found:
        out.append(_check("providers", WARN, "no claude/codex/agy CLI found: only --provider mock will work"))
    return out


def run_checks(*, auth: bool = False, store_root: Path | None = None) -> list[dict[str, str]]:
    checks: list[dict[str, str]] = []
    py_ok = sys.version_info >= MIN_PYTHON
    checks.append(_check("python", OK if py_ok else FAIL, f"{platform.python_version()} (requires >= 3.11)"))
    if os.name != "posix":
        checks.append(_check("platform", FAIL, f"{platform.system()} is unsupported; use Linux, macOS, or WSL"))
    git = shutil.which("git")
    if git:
        checks.append(_check("git", OK, _first_line([git, "--version"])))
    else:
        checks.append(_check("git", FAIL, "git not found on PATH (required for isolated workspaces)"))
    checks.append(_store_check(store_root or data_dir()))
    checks.append(_containment_check())
    checks.append(_machine_check())
    checks.extend(_config_checks())
    checks.extend(_provider_checks(auth))
    checks.append(_check("tmux", OK if shutil.which("tmux") else INFO, "available for `orch ui`" if shutil.which("tmux") else "not found (only needed for `orch ui`)"))
    return checks


def summarize(checks: list[dict[str, str]]) -> dict[str, Any]:
    counts = {s: sum(1 for c in checks if c["status"] == s) for s in (OK, WARN, FAIL, INFO)}
    return {"version": __version__, "ok": counts[FAIL] == 0, "counts": counts, "checks": checks}


def format_checks(checks: list[dict[str, str]]) -> str:
    lines = [f"orch doctor (v{__version__})"]
    for c in checks:
        lines.append(f"  {_MARKS.get(c['status'], '[ ?? ]')} {c['name']:<12} {c['detail']}")
    s = summarize(checks)["counts"]
    verdict = "ready" if not s[FAIL] else "not ready"
    lines.append(f"\n{verdict}: {s[OK]} ok, {s[WARN]} warnings, {s[FAIL]} failures")
    return "\n".join(lines)
