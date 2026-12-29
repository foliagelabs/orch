"""`orch prune`: reclaim disk from finished runs' isolated clone workspaces.

Safety rules:

* Only directories directly inside ``<store>/workspaces`` are ever deleted (symlinks and
  anything resolving outside that directory are refused).
* Active runs (``starting`` / ``running``) are never pruned; cancel them first.
* Workspaces with uncommitted/untracked changes, or with branch tips that do not exist
  in the source repository (unpushed agent work), are skipped unless ``force=True``.
* Run records and events stay in the store; a ``pruned`` event is appended.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import shutil
import stat
import subprocess
from typing import Any

from .config import ConfigError, expand_path, load_config
from .store import ACTIVE_STATUSES, FINISHED_STATUSES, Store, parse_utc

DEFAULT_OLDER_THAN_DAYS = 7.0
KEEP_REASON = "protected by keep list"


def keep_patterns(text: str) -> set[str]:
    """One workspace name or fragment per line. Ignore notes and comments."""
    patterns = set()
    for line in text.splitlines():
        fields = line.partition("#")[0].split()
        if fields:
            pattern = fields[0]
            if "/" in pattern or "*" in pattern.strip("*") or "**" in pattern:
                raise ValueError("Invalid workspace pattern in keep file")
            patterns.add(pattern)
    return patterns


def kept(name: str, patterns: set[str]) -> bool:
    for pattern in patterns:
        if pattern.startswith("*") and pattern.endswith("*"):
            if pattern.strip("*") in name:
                return True
        elif pattern.startswith("*"):
            if name.endswith(pattern[1:]):
                return True
        elif pattern.endswith("*"):
            if name.startswith(pattern[:-1]):
                return True
        elif name.startswith(pattern) or name.endswith(pattern):
            return True
    return False


def configured_keeps() -> set[str]:
    patterns: set[str] = set()
    for raw in load_config().get("keep_files", []):
        path = expand_path(raw)
        try:
            if not path.is_file():
                raise ConfigError(f"Missing or invalid keep file: {path}")
            patterns.update(keep_patterns(path.read_text(encoding="utf-8")))
        except (OSError, UnicodeError) as exc:
            raise ConfigError(f"Cannot read keep file: {path}") from exc
    return patterns


def parse_statuses(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return FINISHED_STATUSES
    chosen = tuple(dict.fromkeys(s.strip().lower() for s in raw.split(",") if s.strip()))
    bad = [s for s in chosen if s not in FINISHED_STATUSES]
    if bad or not chosen:
        raise ValueError(f"--status accepts a comma list of {', '.join(FINISHED_STATUSES)} (got {raw!r})")
    return chosen


def _git(ws: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(ws), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def workspace_dirty(ws: Path) -> bool:
    """Uncommitted or untracked changes (git errors count as dirty: fail safe)."""
    proc = _git(ws, "status", "--porcelain", "--untracked-files=normal")
    return proc.returncode != 0 or bool(proc.stdout.strip())


def unpushed_branches(ws: Path, source_repo: Path | None) -> list[str]:
    """Local branches whose tip commit is unknown to the source repo (git errors count as unpushed)."""
    refs = _git(ws, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads")
    if refs.returncode != 0:
        return ["<unreadable>"]
    tips = [line.split(" ", 1) for line in refs.stdout.splitlines() if " " in line]
    if not tips:
        return []
    if source_repo is not None and (source_repo / ".git").exists():
        query = "".join(f"{sha}^{{commit}}\n" for _, sha in tips)
        check = _git(source_repo, "cat-file", "--batch-check", stdin=query)
        if check.returncode != 0:
            return ["<unreadable>"]
        results = check.stdout.splitlines()
        return [name for (name, _), line in zip(tips, results) if line.endswith(" missing")] + (
            [name for name, _ in tips[len(results) :]]
        )
    # Source repo gone: fall back to commits not on any remote-tracking branch of the clone.
    ahead = _git(ws, "rev-list", "--count", "--branches", "--not", "--remotes")
    if ahead.returncode != 0:
        return ["<unreadable>"]
    return ["<local commits>"] if int(ahead.stdout.strip() or "0") > 0 else []


def reclaimable_bytes(path: Path) -> tuple[int, int]:
    """(bytes actually freed, apparent bytes). Hardlinked objects shared with the source repo aren't freed."""
    freed = apparent = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                apparent += st.st_size
                if st.st_nlink <= 1:
                    freed += st.st_size
    return freed, apparent


def _finished_at(run: dict[str, Any]) -> datetime | None:
    for key in ("ended_at", "updated_at", "started_at"):
        dt = parse_utc(run.get(key) or "")
        if dt is not None:
            return dt
    return None


def prune_workspaces(
    store: Store,
    *,
    statuses: tuple[str, ...] = FINISHED_STATUSES,
    older_than_days: float | None = DEFAULT_OLDER_THAN_DAYS,
    dry_run: bool = False,
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Plan (and unless ``dry_run``, execute) workspace deletion. ``older_than_days=None`` = any age."""
    patterns = configured_keeps()  # Read every file before considering any deletion.
    workspaces_dir = (store.root / "workspaces").resolve()
    now_dt = now or datetime.now(timezone.utc)
    cutoff = None if older_than_days is None else now_dt - timedelta(days=max(0.0, older_than_days))
    pruned: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    freed_total = 0

    entries = sorted(workspaces_dir.iterdir()) if workspaces_dir.is_dir() else []
    for ws in entries:
        if ws.is_symlink() or not ws.is_dir():
            continue
        if not ws.resolve().is_relative_to(workspaces_dir):
            skipped.append({"runId": ws.name, "reason": "resolves outside the store; refusing"})
            continue
        if kept(ws.name, patterns):
            skipped.append({"runId": ws.name, "reason": KEEP_REASON})
            continue
        run = store.get_run(ws.name)
        if run is None:
            skipped.append({"runId": ws.name, "reason": "no run record (orphan); inspect and delete manually"})
            continue
        status = run["status"]
        item: dict[str, Any] = {"runId": ws.name, "status": status, "repo": run["repo"]}
        if run.get("gate", {}).get("status") == "running":
            skipped.append({**item, "reason": "verification in progress"})
            continue
        if status in ACTIVE_STATUSES:
            skipped.append({**item, "reason": f"run is active; cancel it first (orch cancel {ws.name})"})
            continue
        if status not in statuses:
            skipped.append({**item, "reason": f"status {status} not selected"})
            continue
        finished = _finished_at(run)
        if finished is not None:
            item["ageDays"] = round((now_dt - finished).total_seconds() / 86400, 1)
        if cutoff is not None and (finished is None or finished > cutoff):
            skipped.append({**item, "reason": f"finished less than {older_than_days:g} day(s) ago"})
            continue
        dirty = workspace_dirty(ws)
        unpushed = unpushed_branches(ws, Path(run["repo_path"]) if run.get("repo_path") else None)
        if (dirty or unpushed) and not force:
            why = []
            if dirty:
                why.append("uncommitted changes")
            if unpushed:
                why.append(f"unpushed commits on {', '.join(unpushed)}")
            skipped.append({**item, "reason": f"{' and '.join(why)} (use --force to delete anyway)"})
            continue
        freed, apparent = reclaimable_bytes(ws)
        item.update(freedBytes=freed, apparentBytes=apparent, forced=bool(dirty or unpushed))
        if not dry_run:
            shutil.rmtree(ws)
            store.add_event(
                ws.name,
                "pruned",
                f"Workspace deleted by orch prune ({freed / 1e6:.1f} MB freed)",
                actor="orch",
            )
        freed_total += freed
        pruned.append(item)

    return {
        "dryRun": dry_run,
        "pruned": pruned,
        "skipped": skipped,
        "freedBytes": freed_total,
        "freedMB": round(freed_total / 1e6, 1),
    }


def format_report(report: dict[str, Any]) -> str:
    verb = "Would prune" if report["dryRun"] else "Pruned"
    lines = [f"{verb} {len(report['pruned'])} workspace(s), freeing {report['freedMB']} MB"]
    for item in report["pruned"]:
        age = f"{item['ageDays']}d" if "ageDays" in item else "?"
        forced = "  (forced)" if item.get("forced") else ""
        lines.append(f"  - {item['runId']:<48} {item['status']:<9} {age:>6}  {item['freedBytes'] / 1e6:8.1f} MB{forced}")
    if report["skipped"]:
        lines.append(f"Skipped {len(report['skipped'])}:")
        for item in report["skipped"]:
            lines.append(f"  - {item['runId']:<48} {item.get('status', '-'):<9} {item['reason']}")
    if report["dryRun"] and report["pruned"]:
        lines.append("Dry run: nothing was deleted. Re-run without --dry-run to apply.")
    return "\n".join(lines)
