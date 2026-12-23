"""orch hosts, main side: use the owner's other machines and bring the work back.

State: a remote run has a normal row in the local ``runs`` table (what every view reads) plus a row in
``remote_runs``. The machine that does the work is the authority; the local row is its last known state.
A detached *follower* per host copies news into the local store and pulls the branch when a run ends, so
listings only read the local store and never wait for a network.

A host that does not answer changes nothing about its runs: they keep their last known status, shown
with the time of the last contact. Only the host itself can say that a run failed.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Callable

from . import __version__
from .clients import DEFAULT_MODELS, drill_in_info, resolve_provider, resolve_selection
from .config import setting_bool
from .host_agent import WIP_LIMIT_BYTES, _flock, _git, _is_free, build_id, workspace_state
from .push import push_run_best_effort
from .remote import (
    Host,
    RemoteError,
    _path_setup,
    _sh,
    call,
    configured_hosts,
    exec_stream,
    fetch_files,
    get_host,
    git_over_ssh,
    install,
    ssh_argv,
    write_out,
)
from .store import ACTIVE_STATUSES, Store, default_host, default_operator, make_run_id, parse_utc, sanitize_id, utc_now
from . import supervisor
from .supervisor import dispatch_background, dispatcher_label, orch_env, spawn_detached
from .workspace import default_branch, inspect_workspace, prepare_workspace, resolve_repo_path

MAX_PULL_ATTEMPTS = 5
FOLLOW_WAIT = 4.0  # seconds one sync request may wait on the host for news
FOLLOW_GIVE_UP = 24 * 3600
DEFAULT_FILES_LIMIT = "200M"


# -- small helpers -----------------------------------------------------------------------------


def _contact(store: Store, host: Host, op: str, *, timeout: float = 30, **params: Any) -> dict[str, Any]:
    """`call` that also records when the host last answered."""
    try:
        result = call(host, op, timeout=timeout, **params)
    except RemoteError as exc:
        if exc.offline or exc.kind in ("no-python", "not-installed", "version"):
            store.note_host(host.name, error=exc.reason)
        else:
            store.note_host(host.name)  # it answered: "no" is an answer
        raise
    store.note_host(host.name)
    return result


def _run(store: Store, run_id: str) -> dict[str, Any]:
    run = store.get_run(run_id)
    if not run:
        raise ValueError(f"Unknown run_id: {run_id}")
    return run


def is_active(run: dict[str, Any]) -> bool:
    return run["status"] in ACTIVE_STATUSES


def needs_pull(run: dict[str, Any]) -> bool:
    remote = run["remote"]
    return (
        not is_active(run)
        and bool(remote["confirmed"])
        and not remote["pulled_at"]
        and not remote["pruned_at"]
        and remote["pull_attempts"] < MAX_PULL_ATTEMPTS
    )


def open_runs(store: Store, host_name: str | None = None) -> list[dict[str, Any]]:
    """Remote runs that still need contact: working ones, and finished ones not brought home yet."""
    return [r for r in store.list_remote_runs(host_name) if is_active(r) or needs_pull(r)]


def local_workspace(store: Store, run_id: str) -> Path:
    return store.root / "workspaces" / run_id


def _lock(store: Store, name: str) -> Path:
    path = store.root / "locks" / name
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def _resolve_commit(repo: Path, ref: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        raise ValueError(f"No commit {ref!r} in {repo.name}")
    return proc.stdout.strip()


def _mirror_key(repo: Path) -> str:
    """One mirror per source repository. The hash keeps equal names apart and says nothing about paths."""
    return f"{sanitize_id(repo.name)[:40].lstrip('.') or 'repo'}-{hashlib.sha256(str(repo).encode()).hexdigest()[:10]}"


def _identity(repo: Path) -> dict[str, str]:
    """Commit author for clones on a host that has none; the same person's commits, so the same name."""
    return {key: _git(repo, "config", key, check=False) for key in ("user.name", "user.email")}


def _push_commit(host: Host, repo: Path, sha: str, mirror_path: str, name: str) -> None:
    git_over_ssh(
        host, repo,
        "-c", "push.followTags=false", "-c", "push.gpgSign=false", "-c", "push.recurseSubmodules=no",
        "push", "--quiet", f"{host.ssh}:{mirror_path}", f"{sha}:refs/heads/orch-base/{name}",
    )


def _base_name(repo: Path) -> str:
    return default_branch(repo).removeprefix("origin/")


# -- choosing a host and dispatching -----------------------------------------------------------


def _provider_allowed(host: Host, provider: str) -> bool:
    return provider == "mock" or provider in host.providers  # mock spends nothing: rehearse anywhere


def probe_hosts(store: Store, hosts: list[Host], logins: Callable[[Host], list[str]], timeout: float = 75) -> dict[str, Any]:
    """Ask every host at once. Values are the answer or the RemoteError."""

    def ask(host: Host) -> Any:
        try:
            info = _contact(store, host, "probe", logins=logins(host), timeout=timeout)
            store.note_host(host.name, info=info)
            return info
        except RemoteError as exc:
            return exc

    if not hosts:
        return {}
    with ThreadPoolExecutor(max_workers=min(16, len(hosts))) as pool:
        return dict(zip([h.name for h in hosts], pool.map(ask, hosts)))


def rank_hosts(store: Store, provider: str) -> tuple[list[Host], list[str]]:
    """Hosts that can take a run of this provider now, best first, and why each other one cannot."""
    reasons: list[str] = []
    asked: list[Host] = []
    for host in configured_hosts():
        if not host.enabled:
            reasons.append(f"{host.name}: disabled")
        elif not _provider_allowed(host, provider):
            reasons.append(f"{host.name}: {provider} is not in its providers list")
        else:
            asked.append(host)
    answers = probe_hosts(store, asked, lambda _h: [provider])
    fits: list[tuple[float, Host]] = []
    for host in asked:
        info = answers[host.name]
        if isinstance(info, RemoteError):
            reasons.append(str(info))
            continue
        login = info["logins"].get(provider)
        if login and not login["ok"]:
            reasons.append(f"{host.name}: {provider}: {login['detail']}")
        elif info["roomProblem"]:
            reasons.append(f"{host.name}: {info['roomProblem']}")
        else:
            busy = info["load"] / max(1, info["cpus"] or 1) + info["activeRuns"] / host.max_runs
            fits.append((busy, host))
    return [host for _, host in sorted(fits, key=lambda item: item[0])], reasons


def dispatch(store: Store, *, host: str | None, **kw: Any) -> tuple[dict[str, Any], list[str]]:
    """Dispatch here or on another machine. Returns the run and remarks for the user.

    Without configured hosts ``host`` is what it always was: a label for the board.
    """
    names = [h.name for h in configured_hosts()]
    if host == "auto":
        if not names:
            return dispatch_background(store, host=None, **kw), ["auto: no hosts are configured; staying on this machine"]
        ranked, reasons = rank_hosts(store, resolve_provider(kw.get("provider")))
        for candidate in ranked:
            try:
                return dispatch_remote(store, candidate, **kw), [f"auto: chose {candidate.name}"]
            except RemoteError as exc:
                reasons.append(str(exc))
        return dispatch_background(store, host=None, **kw), ["auto: staying on this machine", *reasons]
    if host is None or not names:
        return dispatch_background(store, host=host, **kw), []
    if host in names:
        return dispatch_remote(store, get_host(host), **kw), []
    if host in ("local", default_host()):
        return dispatch_background(store, host=None, **kw), []
    raise ValueError(f'No host "{host}" in config.json (configured: {", ".join(names)}; or use auto / local)')


def dispatch_remote(
    store: Store,
    host: Host,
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
    dispatched_by: str | None = None,
    simulate_provider: str | None = None,
    mock_duration: float = 1.5,
    base_ref: str | None = None,
    auto_push: bool | None = None,
) -> dict[str, Any]:
    provider = resolve_provider(provider)
    if simulate_provider and simulate_provider not in DEFAULT_MODELS:
        raise ValueError(f"simulate_provider must be one of codex, claude, agy (got {simulate_provider!r})")
    if not host.enabled:
        raise ValueError(f"{host.name} is disabled (orch hosts enable {host.name})")
    if not _provider_allowed(host, provider):
        raise ValueError(f"{host.name}: {provider} is not in its providers list ({', '.join(host.providers)})")
    repo_name, repo_path = resolve_repo_path(repo)
    chosen_model, chosen_effort = resolve_selection(provider, mode, model, effort)
    shown = simulate_provider if provider == "mock" and simulate_provider else provider
    sha = _resolve_commit(repo_path, base_ref or default_branch(repo_path))
    mirror = _mirror_key(repo_path)
    admitted = _contact(store, host, "admit", provider=provider, mirror=mirror, timeout=90)

    run_id = make_run_id(repo_name, shown)
    _push_commit(host, repo_path, sha, admitted["mirrorPath"], run_id)
    row = {
        "run_id": run_id,
        "repo": repo_name,
        "branch": f"orch/{run_id}",
        "title": title.strip() or f"{repo_name} ({mode})",
        "provider": shown,
        "model": chosen_model,
        "effort": chosen_effort,
        "mode": mode,
        "isolation": isolation,
        "dispatched_by": dispatcher_label(dispatched_by),
        "prompt": prompt,
        "operator": operator or default_operator(),
        "host": host.name,
    }
    spec = {
        "provider": provider,
        "display_provider": shown,
        "mode": mode,
        "isolation": isolation,
        "model": chosen_model,
        "effort": chosen_effort,
        "max_subagents": max_subagents,
        "timeout_sec": timeout_sec,
        "yolo": yolo,
        "claude_teams": claude_teams,
        "prompt": prompt,
        "simulate_provider": simulate_provider,
        "mock_duration": mock_duration,
    }
    # While this lock is held the follower leaves the unconfirmed run alone.
    with _flock(_lock(store, f"dispatch-{run_id}.lock")):
        store.create_run(
            **row,
            repo_path=str(repo_path),
            workspace_path=str(local_workspace(store, run_id)),
            drill_in=_drill_in(run_id),
            metrics={},
        )
        push_events = auto_push if auto_push is not None else setting_bool("auto_push")
        store.add_remote_run(run_id, host_name=host.name, base_sha=sha, mirror=mirror, auto_push=int(push_events))
        try:
            started = _contact(
                store, host, "start", row=row, spec=spec, sha=sha, mirror=mirror,
                base_name=_base_name(repo_path), identity=_identity(repo_path), timeout=600,
            )
        except RemoteError as exc:
            if not exc.offline:
                store.delete_run(run_id)
                raise
            store.add_event(run_id, "waiting", f"No answer from {host.name} to the dispatch; orch will ask again", actor="orch")
        else:
            store.update_remote_run(run_id, confirmed=1, remote_workspace=started.get("workspace", ""))
            if _run(store, run_id)["remote"]["cancel_requested"]:  # asked for while we were dispatching
                try:
                    _send_cancel(store, host, run_id)
                except RemoteError:
                    pass  # still saved: the follower sends it
    _lock(store, f"dispatch-{run_id}.lock").unlink(missing_ok=True)
    ensure_follower(store, host.name)
    return _run(store, run_id)


def _drill_in(run_id: str) -> dict[str, str]:
    # The board and the webhook show this command: no ssh target, no remote path.
    return {"command": f"orch open {shlex.quote(run_id)} --exec", "label": "Open on its machine"}


# -- copying news into the local store ---------------------------------------------------------


def _shift(stamp: str, offset: timedelta) -> str:
    """A host's timestamp on this machine's clock (small differences are left alone)."""
    at = parse_utc(stamp)
    if at is None or abs(offset.total_seconds()) <= 2:
        return stamp
    return (at + offset).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _settle(store: Store, host: Host, run: dict[str, Any]) -> bool:
    """A dispatch whose answer was lost: ask whether it arrived. False = still being dispatched."""
    run_id = run["run_id"]
    if not _is_free(_lock(store, f"dispatch-{run_id}.lock")):
        return False
    if _contact(store, host, "settle", run_id=run_id)["found"]:
        store.update_remote_run(run_id, confirmed=1)
        return True
    reason = "the dispatch never arrived there (connection lost); nothing was started"
    store.update_run(run_id, status="failed", current_step="Never started", error=reason, ended_at=utc_now())
    store.add_event(run_id, "failed", reason, actor="orch")
    return False


def sync_host(store: Store, host: Host, runs: list[dict[str, Any]], *, wait: float = 0) -> None:
    """Bring the local rows of these runs up to date and deliver a cancel that had to wait."""
    known = [r for r in runs if r["remote"]["confirmed"] or _settle(store, host, r)]
    for run in known:
        if run["remote"]["cancel_requested"] and is_active(run):
            try:
                _send_cancel(store, host, run["run_id"])
            except RemoteError as exc:
                if exc.offline:
                    raise  # else: one run's trouble must not hide the news of the others
    if not known:
        return
    asked = [{"run_id": r["run_id"], "cursor": r["remote"]["events_cursor"], "status": r["status"]} for r in known]
    reply = _contact(store, host, "sync", runs=asked, wait=wait, timeout=wait + 25)
    store.note_host(host.name, info=reply["facts"])
    now = parse_utc(reply["now"])
    offset = datetime.now(timezone.utc) - now if now else timedelta()
    for run in known:
        run_id = run["run_id"]
        news = reply["runs"].get(run_id)
        if news is None:
            reason = "that machine no longer knows this run (was its orch home deleted?)"
            if is_active(run):
                store.update_run(run_id, status="failed", error=reason, ended_at=utc_now())
                store.add_event(run_id, "failed", reason, actor="orch")
            store.update_remote_run(run_id, pull_error=reason, pull_attempts=MAX_PULL_ATTEMPTS)
            continue
        fields = news["fields"]
        for key in ("heartbeat_at", "ended_at"):
            fields[key] = _shift(fields[key], offset)
        fields["drill_in"] = _drill_in(run_id)
        events = [{**ev, "at": _shift(ev["at"], offset)} for ev in news["events"]]
        store.merge_remote(run_id, fields, events, int(news["cursor"]))
        store.update_remote_run(run_id, remote_workspace=news["workspace"])
        if run["remote"]["auto_push"]:
            push_run_best_effort(store, run_id)


# -- the follower ------------------------------------------------------------------------------


def _follower_lock(store: Store, name: str) -> Path:
    return _lock(store, f"follow-{sanitize_id(name)}.lock")


def ensure_follower(store: Store, name: str) -> bool:
    """Start the detached follower of one host unless it is running. True = started one now."""
    if name not in [h.name for h in configured_hosts()] or not _is_free(_follower_lock(store, name)):
        return False
    log = _lock(store, f"follow-{sanitize_id(name)}.log")
    log.write_bytes(b"")
    env = orch_env(store)
    env.pop("ORCH_RUN_ID", None)
    spawn_detached([sys.executable, "-u", "-m", "orch.hosts", "--follow", name], log, env, cwd=store.root)
    return True


def refresh(store: Store, wait: float = 0.0) -> None:
    """Make sure that somebody follows every host with open runs. Never contacts a host itself.

    When a follower had to be started (after a reboot of this machine, say), a listing may wait a
    moment for its first news; the hosts are asked in parallel and ``wait`` is the total limit.
    """
    begin = utc_now()
    names = {r["remote"]["host_name"] for r in open_runs(store)}
    started = [name for name in names if ensure_follower(store, name)]
    until = time.monotonic() + wait
    while started and time.monotonic() < until:
        states = store.host_states()
        if all(states.get(name, {}).get("last_try", "") >= begin for name in started):
            return
        time.sleep(0.05)


def follow(store: Store, name: str) -> None:
    """Follow one host until none of its runs needs contact."""
    while store.db_path.exists():
        with _flock(_follower_lock(store, name)):
            _follower_lock(store, name).write_text(f"{os.getpid()}\n")
            _follow_locked(store, name)
        # A run dispatched while we were letting go found the lock taken: look once more.
        if not store.db_path.exists() or not open_runs(store, name) or not _is_free(_follower_lock(store, name)):
            return
        if _given_up(store, name):
            return


def _given_up(store: Store, name: str) -> bool:
    state = store.host_states().get(name) or {}
    seen = parse_utc(state.get("last_contact") or "")
    return bool(state.get("error")) and (
        seen is None or (datetime.now(timezone.utc) - seen).total_seconds() > FOLLOW_GIVE_UP
    )


def _follow_locked(store: Store, name: str) -> None:
    pause, silent_since = 0.0, time.monotonic()
    while store.db_path.exists():
        runs = open_runs(store, name)
        host = next((h for h in configured_hosts() if h.name == name), None)
        if not runs or host is None:
            return
        try:
            waiting = not any(needs_pull(r) for r in runs) and all(r["remote"]["confirmed"] for r in runs)
            sync_host(store, host, runs, wait=FOLLOW_WAIT if waiting else 0)
            pause, silent_since = 0.0, time.monotonic()
        except RemoteError:
            pause = min(60.0, max(2.0, pause * 2))
            if time.monotonic() - silent_since > FOLLOW_GIVE_UP:
                return  # `orch status` starts a new follower
            _sleep_while_store_exists(store, pause)
            continue
        for run in open_runs(store, name):
            if needs_pull(run):
                try:
                    pull(store, run["run_id"], only_missing=True)
                except (RemoteError, ValueError, RuntimeError, OSError, subprocess.SubprocessError):
                    pause = min(60.0, max(1.0, pause * 2))  # recorded on the run by pull()
        _sleep_while_store_exists(store, pause or 0.2)


def _sleep_while_store_exists(store: Store, seconds: float) -> None:
    until = time.monotonic() + seconds
    while store.db_path.exists() and (left := until - time.monotonic()) > 0:
        time.sleep(min(1.0, left))


# -- bringing the work home --------------------------------------------------------------------


def pull(store: Store, run_id: str, *, only_missing: bool = False) -> dict[str, Any]:
    """Fetch a finished run's branches into the usual local workspace. Safe to repeat."""
    run = _run(store, run_id)
    if not run.get("remote"):
        raise ValueError(f"{run_id} ran on this machine; there is nothing to pull")
    host = get_host(run["remote"]["host_name"])
    with _flock(_lock(store, f"pull-{run_id}.lock")):
        run = _run(store, run_id)
        if only_missing and run["remote"]["pulled_at"]:
            return run["remote"]["pulled"]
        if is_active(run) or not run["remote"]["confirmed"]:
            sync_host(store, host, [run])
            run = _run(store, run_id)
        if is_active(run):
            raise ValueError(f"{run_id} is still working on {host.name}; wait for it or cancel it first")
        try:
            state = _contact(store, host, "snapshot", run_id=run_id, timeout=300)
            result = _bring_home(store, host, run, state)
        except Exception as exc:
            offline = isinstance(exc, RemoteError) and exc.offline
            if isinstance(exc, RemoteError) and exc.kind == "active":
                sync_host(store, host, [run])  # an older orch closed it only here: show the truth again
                raise
            # A silent host costs no attempt: the pull is due when it is back.
            attempts = run["remote"]["pull_attempts"] + (0 if offline else 1)
            text = exc.reason if isinstance(exc, RemoteError) else str(exc)
            store.update_remote_run(run_id, pull_error=text[:300], pull_attempts=attempts)
            raise
        store.update_remote_run(run_id, pulled_at=utc_now(), pulled=result, pull_error="", pull_attempts=0)
        store.add_event(run_id, "pulled", f"Branch fetched from {host.name}" + "".join(f"; {n}" for n in result["notes"]), actor="orch")
        return result


def _bring_home(store: Store, host: Host, run: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    run_id, branch = run["run_id"], run["branch"]
    final = local_workspace(store, run_id)
    notes: list[str] = [state["wipProblem"]] if state["wipProblem"] else []
    fresh = not final.exists()
    ws = final
    if fresh:
        # Built under another name and renamed when complete, so a lost connection leaves no half workspace.
        ws = final.with_name(f".pull-{run_id}")
        shutil.rmtree(ws, ignore_errors=True)
        ws, _ = prepare_workspace(
            store_root=store.root, repo_path=Path(run["repo_path"]), run_id=ws.name, branch=branch,
            base_ref=run["remote"]["base_sha"],
        )
    try:
        git_over_ssh(
            host, ws, "fetch", "--quiet", "--no-tags", "--prune", "--no-write-fetch-head", "--no-recurse-submodules",
            f"{host.ssh}:{state['path']}", "+refs/*:refs/orch-host/*",
        )
        tip = state["refs"].get(f"refs/heads/{branch}") or state["head"]
        for sha in {tip, state["head"], *state["refs"].values(), *([state["wip"]] if state["wip"] else [])}:
            _git(ws, "cat-file", "-e", f"{sha}^{{commit}}")
        wip = state["wip"]
        if wip and state["head"] != tip:
            notes.append("uncommitted work belongs to another branch there; it is kept in refs/orch-host/orch/wip")
            wip = ""
        previous = run["remote"]["pulled"]
        if fresh or _untouched(ws, branch, previous):
            _checkout_state(ws, branch, tip, wip, previous.get("localTree") if not fresh else None)
        else:
            notes.append(
                "the local workspace has changes of its own and was left as it is; "
                f"the new work is in refs/orch-host/heads/{branch}"
            )
        _other_branches(ws, branch, state["refs"], notes)
        local = workspace_state(ws)
        if fresh:
            os.rename(ws, final)
    except BaseException:
        if fresh:
            shutil.rmtree(ws, ignore_errors=True)
        raise
    return {
        "refs": state["refs"],
        "tree": state["tree"],
        "head": tip,
        "uncommitted": state.get("uncommitted", 0),
        "localHead": local["head"],
        "localTree": local["tree"],
        "notes": notes,
        "workspace": str(final),
    }


def _untouched(ws: Path, branch: str, previous: dict[str, Any]) -> bool:
    """Is the local workspace exactly what the last pull left?"""
    if not previous.get("localTree"):
        return False
    now = workspace_state(ws)
    return (
        now["headRef"] == f"refs/heads/{branch}"
        and now["head"] == previous.get("localHead")
        and now["tree"] == previous["localTree"]
    )


def _checkout_state(ws: Path, branch: str, tip: str, wip: str, current_tree: str | None) -> None:
    """Move branch and files to ``tip``, with the uncommitted work as uncommitted work."""
    before = current_tree or "HEAD"
    if current_tree:
        _git(ws, "read-tree", current_tree)
        _git(ws, "update-index", "-q", "--refresh", check=False)
    _git(ws, "read-tree", "-m", "-u", before, wip or tip)
    _git(ws, "update-ref", "-m", "orch: pulled", f"refs/heads/{branch}", tip)
    _git(ws, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    _git(ws, "reset", "-q", check=False)


def _other_branches(ws: Path, branch: str, refs: dict[str, str], notes: list[str]) -> None:
    """Branches that the agents made besides the run's own: keep them as branches here too."""
    for ref, sha in refs.items():
        if not ref.startswith("refs/heads/") or ref == f"refs/heads/{branch}":
            continue
        have = _git(ws, "rev-parse", "--verify", "--quiet", ref, check=False)
        if have and have != sha:
            merged = subprocess.run(["git", "-C", str(ws), "merge-base", "--is-ancestor", have, sha], capture_output=True, check=False)
            if merged.returncode != 0:
                notes.append(f"branch {ref.removeprefix('refs/heads/')} differs here and was left as it is")
                continue
        _git(ws, "update-ref", ref, sha)


def pull_files(store: Store, run_id: str, paths: list[str], limit: int) -> dict[str, int]:
    """Copy chosen git-ignored results into the local workspace."""
    run = _run(store, run_id)
    if not run.get("remote"):
        raise ValueError(f"{run_id} ran on this machine; its files are in its workspace")
    ws = local_workspace(store, run_id)
    free = shutil.disk_usage(ws).free
    if free < limit // 10:
        raise ValueError(f"only {free / 1e6:.0f} MB of disk is free here")
    return fetch_files(get_host(run["remote"]["host_name"]), run_id, paths, limit, ws)


# -- commands that work wherever a run lives ---------------------------------------------------


def inspect(store: Store, run_id: str) -> dict[str, Any]:
    run = _run(store, run_id)
    workspace = inspect_workspace(Path(run["workspace_path"]))
    if run.get("remote"):
        name = run["remote"]["host_name"]
        if not workspace["exists"]:
            try:
                workspace = _contact(store, get_host(name), "inspect", run_id=run_id, timeout=20)["workspace"]
            except (RemoteError, ValueError) as exc:
                workspace = {"exists": None, "problem": str(exc)}
            workspace["on"] = name
        run = _run(store, run_id)
    return {"run": store.to_dashboard_doc(run), "workspace": workspace, "events": store.list_events(run_id)}


def _send_cancel(store: Store, host: Host, run_id: str) -> int:
    try:
        left = int(_contact(store, host, "cancel", run_id=run_id, timeout=60)["left"])
    except RemoteError as exc:
        if exc.kind != "finished":
            raise
        left = 0
    store.update_remote_run(run_id, cancel_requested=0)
    return left


def cancel(store: Store, run_id: str) -> dict[str, Any]:
    run = _run(store, run_id)
    if not run.get("remote"):
        return supervisor.cancel_run(store, run_id)
    if not is_active(run):
        raise ValueError(f"Run {run_id} already finished (status={run['status']}); nothing to cancel")
    host = get_host(run["remote"]["host_name"])
    store.update_remote_run(run_id, cancel_requested=1)
    try:
        until = time.monotonic() + 60
        while not run["remote"]["confirmed"] and not _settle(store, host, run):
            run = _run(store, run_id)
            if not is_active(run):
                return run  # it never arrived there, or the dispatch delivered our cancel
            if time.monotonic() > until:
                raise RemoteError(host.name, "timeout", "the run is still being sent there")
            time.sleep(0.2)
        left = _send_cancel(store, host, run_id)
        sync_host(store, host, [_run(store, run_id)])
    except RemoteError as exc:
        if not exc.offline:
            store.update_remote_run(run_id, cancel_requested=0)
            raise
        ensure_follower(store, host.name)
        raise RemoteError(
            host.name, exc.kind, f"{exc.reason}. The run is NOT stopped yet; the cancel is saved and is sent when {host.name} answers"
        ) from None
    ensure_follower(store, host.name)
    if left:
        raise RuntimeError(f"{run_id} is cancelled, but {left} of its processes on {host.name} did not end")
    return _run(store, run_id)


def steer(store: Store, run_id: str, message: str) -> dict[str, Any]:
    """Follow-up turn where the session lives. Blocks until the turn ends, as it does for a local run."""
    run = _run(store, run_id)
    if not run.get("remote"):
        return supervisor.steer_run(store, run_id, message)
    if is_active(run):
        raise ValueError(f"Run {run_id} is still active; wait for turn completion or cancel first")
    host = get_host(run["remote"]["host_name"])
    lost: RemoteError | None = None
    try:
        _contact(store, host, "steer", run_id=run_id, message=message, timeout=60)
    except RemoteError as exc:
        if exc.kind not in ("lost", "timeout"):
            raise
        lost = exc  # the turn may be working there: follow the run either way, the host tells
    store.update_run(run_id, status="starting", current_step="Applying steering message", ended_at="", error="")
    store.update_remote_run(run_id, pulled_at="", pull_error="", pull_attempts=0)
    ensure_follower(store, host.name)
    if lost:
        raise RemoteError(
            host.name, lost.kind,
            f"{lost.reason}. The message may have arrived; `orch status` shows it, so look there before you send it again",
        )
    return wait_finished(store, run_id)


def wait_finished(store: Store, run_id: str, timeout: float | None = None) -> dict[str, Any]:
    """Wait for the end of a remote run and for its branch. The follower does the work."""
    until = None if timeout is None else time.monotonic() + timeout
    grace = None
    while True:
        run = _run(store, run_id)
        if not is_active(run):
            grace = grace or time.monotonic() + 120
            if not needs_pull(run) or run["remote"]["pull_error"] or time.monotonic() > grace:
                return run
        if until is not None and time.monotonic() > until:
            return run
        ensure_follower(store, run["remote"]["host_name"])
        time.sleep(0.2)


def verify(store: Store, run_id: str, command: list[str] | None = None, host: str | None = None) -> dict[str, Any]:
    """The gate: in the local workspace if there is one, else where the run lives, or on ``host``."""
    run = _run(store, run_id)
    here = Path(run["workspace_path"]).is_dir()
    if host and not (host == "local" or (host == default_host() and host not in [h.name for h in configured_hosts()])):
        if not here:
            raise ValueError(f"{run_id} has no workspace on this machine yet; `orch pull {run_id}` first")
        return _verify_on(store, run, get_host(host), command)
    if here or not run.get("remote"):
        return supervisor.verify_run(store, run_id, command=command)
    owner = get_host(run["remote"]["host_name"])
    result = _contact(store, owner, "verify", run_id=run_id, command=command, timeout=2000)["gate"]
    gate = {**result, "host": owner.name}
    store.update_run(run_id, gate=gate)
    return gate


def _verify_on(store: Store, run: dict[str, Any], host: Host, command: list[str] | None) -> dict[str, Any]:
    ws, run_id = Path(run["workspace_path"]), run["run_id"]
    gate_cmd = command or (["sh", "tools/gate.sh"] if (ws / "tools" / "gate.sh").is_file() else ["git", "status", "--short"])
    state = workspace_state(ws, keep=True)
    if state["wipProblem"]:
        raise ValueError(state["wipProblem"])
    shown = " ".join(gate_cmd)
    store.update_run(run_id, gate={"status": "running", "command": shown, "host": host.name, "checkedAt": utc_now()})
    store.add_event(run_id, "gate", f"Running verification on {host.name}: {shown}", actor="verifier")
    tail: list[bytes] = [b""]

    def keep(_kind: str, data: bytes) -> None:
        tail[0] = (tail[0] + data)[-16384:]

    started = time.monotonic()
    try:
        # The files as they are now, uncommitted ones included: the same thing a local verify checks.
        code, note = exec_on(store, host, ws, state["wip"] or state["head"], gate_cmd, timeout=1800, out=keep)
    except BaseException:
        store.update_run(run_id, gate=run["gate"])  # no verdict: keep the previous one
        raise
    elapsed = round(time.monotonic() - started, 2)
    lines = tail[0].decode(errors="replace").strip().splitlines()[-8:] + ([note] if note else [])
    gate = {
        "status": "pass" if code == 0 else "fail",
        "exitCode": code,
        "command": shown,
        "seconds": elapsed,
        "summary": "\n".join(lines)[:800],
        "checkedAt": utc_now(),
        "host": host.name,
    }
    store.update_run(run_id, gate=gate)
    store.add_event(run_id, "gate", f"Gate {gate['status']} on {host.name} ({elapsed}s)", actor="verifier")
    return gate


def exec_on(
    store: Store,
    host: Host,
    repo: Path,
    sha: str,
    argv: list[str],
    *,
    timeout: float = 7200,
    out: Callable[[str, bytes], None] = write_out,
) -> tuple[int, str]:
    """Run a command on one commit in a clean clone on a host; returns (its exit code, remark)."""
    if not host.enabled:
        raise ValueError(f"{host.name} is disabled (orch hosts enable {host.name})")
    if not argv:
        raise ValueError("No command given: orch exec --host NAME --repo R --commit C -- COMMAND")
    mirror = _mirror_key(repo)
    admitted = _contact(store, host, "admit", mirror=mirror, timeout=60)
    exec_id = f"exec-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
    _push_commit(host, repo, sha, admitted["mirrorPath"], exec_id)
    params = {
        "exec_id": exec_id, "argv": argv, "sha": sha, "mirror": mirror, "timeout": timeout,
        "base_name": _base_name(repo), "identity": _identity(repo),
    }
    return exec_stream(host, params, out)


def open_command(store: Store, run: dict[str, Any]) -> tuple[list[str], str]:
    """(argv that opens the run's native session on its machine, the command it runs there)."""
    host = get_host(run["remote"]["host_name"])
    there = drill_in_info(run["provider"], run["run_id"], run.get("session_id") or "")["command"]
    if run["model"].startswith("mock"):
        there = "git log --oneline -5"
    path = run["remote"]["remote_workspace"]
    if not path:
        raise ValueError(f"{host.name} has not confirmed this run yet")
    # Session ids come from agent output: split and quote again, never paste into a shell line.
    inner = shlex.join(shlex.split(there))
    script = _path_setup(host) + f"cd {shlex.quote(path)} && exec {inner}"
    return [*ssh_argv(tty=True), host.ssh, _sh(script)], inner


# -- prune -------------------------------------------------------------------------------------


def prune_hosts(
    store: Store, *, statuses: tuple[str, ...], older_than_days: float | None, dry_run: bool, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Delete remote workspaces whose every branch is here, and mirrors nobody needs."""
    now_dt = now or datetime.now(timezone.utc)
    hosts = configured_hosts()
    plans: dict[str, dict[str, Any]] = {h.name: {"ask": [], "skipped": []} for h in hosts}
    for run in store.list_remote_runs():
        remote = run["remote"]
        plan = plans.get(remote["host_name"])
        if plan is None or remote["pruned_at"] or not remote["confirmed"]:
            continue
        ended = parse_utc(run["ended_at"])
        reason = ""
        if is_active(run):
            reason = "run is active"
        elif not remote["pulled_at"]:
            reason = f"its branch has not been pulled (orch pull {run['run_id']}); never deleted before that"
        elif run["status"] not in statuses:
            reason = f"status {run['status']} not selected"
        elif older_than_days is not None and (ended is None or now_dt - ended < timedelta(days=older_than_days)):
            reason = f"finished less than {older_than_days:g} day(s) ago"
        if reason:
            plan["skipped"].append({"runId": run["run_id"], "status": run["status"], "reason": reason})
        else:
            pulled = remote["pulled"]
            plan["ask"].append({"run_id": run["run_id"], "refs": pulled.get("refs"), "tree": pulled.get("tree")})

    def clean(host: Host) -> dict[str, Any]:
        plan = plans[host.name]
        out: dict[str, Any] = {"host": host.name, "pruned": [], "skipped": plan["skipped"], "mirrors": [], "leftovers": 0}
        try:
            res = _contact(
                store, host, "prune", runs=plan["ask"], dry_run=dry_run,
                mirror_age=(older_than_days or 0) * 86400, timeout=300,
            )
        except RemoteError as exc:
            return {**out, "problem": exc.reason}
        if not dry_run:
            for item in res["pruned"]:
                store.update_remote_run(item["runId"], pruned_at=utc_now())
                store.add_event(item["runId"], "pruned", f"Workspace on {host.name} deleted by orch prune", actor="orch")
        return {**out, "pruned": res["pruned"], "skipped": plan["skipped"] + res["skipped"],
                "mirrors": res["mirrors"], "leftovers": res["leftovers"]}

    if not hosts:
        return []
    with ThreadPoolExecutor(max_workers=min(16, len(hosts))) as pool:
        return list(pool.map(clean, hosts))


def format_prune(reports: list[dict[str, Any]], dry_run: bool) -> str:
    lines = []
    for rep in reports:
        if rep.get("problem"):
            lines.append(f"{rep['host']}: nothing deleted: {rep['problem']}")
            continue
        verb = "would prune" if dry_run else "pruned"
        size = sum(i["freedBytes"] for i in rep["pruned"]) / 1e6
        lines.append(
            f"{rep['host']}: {verb} {len(rep['pruned'])} workspace(s) ({size:.1f} MB), "
            f"{len(rep['mirrors'])} mirror(s), {rep['leftovers']} exec leftover(s)"
        )
        lines.extend(f"  - {i['runId']}" for i in rep["pruned"])
        lines.extend(f"  - kept {i['runId']}: {i['reason']}" for i in rep["skipped"])
    return "\n".join(lines)


# -- `orch hosts` ------------------------------------------------------------------------------


def ago(stamp: str | None) -> str:
    """'3m ago' for a stored timestamp, 'never' without one."""
    at = parse_utc(stamp or "")
    if at is None:
        return "never"
    sec = max(0, int((datetime.now(timezone.utc) - at).total_seconds()))
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if sec >= size:
            return f"{sec // size}{unit} ago"
    return f"{sec}s ago"


def overview(store: Store, only: str | None = None) -> list[dict[str, Any]]:
    """What `orch hosts` shows. Asks all enabled hosts at once and spends no tokens."""
    hosts = [h for h in configured_hosts() if only in (None, h.name)]
    answers = probe_hosts(store, [h for h in hosts if h.enabled or only], lambda h: [p for p in h.providers if p != "mock"])
    states = store.host_states()
    out = []
    for host in hosts:
        info = answers.get(host.name)
        item: dict[str, Any] = {
            "name": host.name, "enabled": host.enabled, "note": host.note, "maxRuns": host.max_runs,
            "providers": host.providers, "lastContact": (states.get(host.name) or {}).get("last_contact") or None,
        }
        if info is None:
            item["state"] = "disabled"
        elif isinstance(info, RemoteError):
            item.update(state="unreachable" if info.offline else info.kind, problem=info.reason)
        else:
            item.update({k: v for k, v in info.items() if not k.startswith("_")})
            item["version"] = info["_version"]
            item["sameBuild"] = info["_build"] == build_id()
            item["state"] = "full" if info["roomProblem"] else "ready"
        out.append(item)
    return out


def _gib(value: int | None) -> str:
    return "?" if value is None else f"{value / 1024**3:.1f}G"


def format_hosts(items: list[dict[str, Any]]) -> str:
    if not items:
        return 'No other machines configured. Add "hosts" to config.json (README: "Other machines").'
    lines = []
    for it in items:
        head = f"{it['name']:<16} {it['state']:<13}"
        if "problem" in it:
            lines.append(f"{head} {it['problem']}; last contact: {ago(it['lastContact'])}")
        elif it["state"] == "disabled":
            lines.append(f"{head} last contact: {ago(it['lastContact'])}")
        else:
            build = "" if it["sameBuild"] else f" (other build; `orch hosts setup {it['name']}` updates it)"
            lines.append(
                f"{head} {it['system']}  python {it['python']}  orch {it['version']}{build}\n"
                f"    runs {it['activeRuns']}/{it['maxRuns']}  load {it['load']} on {it['cpus']} cpus  "
                f"free memory {_gib(it['freeMemory'])}  free disk {_gib(it['freeDisk'])}"
                + (f"\n    no room: {it['roomProblem']}" if it["roomProblem"] else "")
                + ("" if it["git"] else "\n    git is missing there")
                + f"\n    containment: {it['containment']}"
            )
            lines.extend(f"    {name}: {login['detail']}" for name, login in it["logins"].items())
        if it["note"]:
            lines.append(f"    note: {it['note']}")
    return "\n".join(lines)


def setup(store: Store, name: str) -> dict[str, Any]:
    """Install or update orch there from this checkout, then look at the result."""
    host = get_host(name)
    try:
        install(host)
    except RemoteError as exc:
        if exc.offline:
            store.note_host(name, error=exc.reason)
        raise
    return overview(store, only=name)[0]


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--follow", required=True, metavar="HOST")
    follow(Store(), ap.parse_args(argv).follow)
    return 0


if __name__ == "__main__":
    sys.exit(main())
