"""`orch watch-events`: event-driven coordinator wakeup for run completion and watch dirs.

Watches two event sources without busy-spinning:

* Read-only SQLite queries against ``state.db`` for terminal run transitions
  (``run_ended``), keyed by ``(run_id, ended_at)`` so steered runs emit again when a new
  turn finishes.
* Directory scans (``file_ready``) for newly created non-hidden, non-underscore files
  (such as agent outboxes or alert queues), tracked by ``(path, st_ino)`` with absent
  entries pruned on poll so multi-chunk writes/edits fire once while deleted-and-recreated
  files fire again cleanly. Any ``--state-file`` (and its temp siblings) placed inside a
  watched directory is excluded by canonical path.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import json
import os
from pathlib import Path
import signal
import sqlite3
import threading
import time
from typing import Any

from .store import FINISHED_STATUSES, utc_now

DEFAULT_INTERVAL_SEC = 5.0
TERMINAL_STATUSES = FINISHED_STATUSES
STATE_VERSION = 3
_DB_RETRY_DELAYS = (0.05, 0.1, 0.2)

FileKey = tuple[str, int]


def _is_missing_table_error(exc: sqlite3.OperationalError) -> bool:
    return "no such table" in str(exc).lower()


def _is_transient_db_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def read_runs_readonly(
    db_path: Path,
    *,
    run_ids: Sequence[str] = (),
    all_runs: bool = False,
    retries: int = len(_DB_RETRY_DELAYS),
) -> list[dict[str, Any]]:
    """Read runs from ``state.db`` strictly read-only without creating or mutating the file.

    Only a missing ``runs`` table (an uninitialized DB) is treated as empty. Transient lock
    errors are retried briefly; persistent SQLite errors raise ``RuntimeError`` so callers
    never initialize an empty baseline on failure.
    """
    if not db_path.is_file() or (not run_ids and not all_runs):
        return []
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    attempts = max(1, retries + 1)
    last_exc: sqlite3.Error | None = None
    for attempt in range(attempts):
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            if all_runs:
                rows = conn.execute("SELECT * FROM runs ORDER BY started_at ASC").fetchall()
            else:
                placeholders = ", ".join("?" for _ in run_ids)
                rows = conn.execute(
                    f"SELECT * FROM runs WHERE run_id IN ({placeholders}) ORDER BY started_at ASC",
                    list(run_ids),
                ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.OperationalError as exc:
            if _is_missing_table_error(exc):
                return []
            last_exc = exc
            if _is_transient_db_error(exc) and attempt + 1 < attempts:
                delay = _DB_RETRY_DELAYS[min(attempt, len(_DB_RETRY_DELAYS) - 1)]
                time.sleep(delay)
                continue
            raise RuntimeError(f"Failed to read {db_path}: {exc}") from exc
        except sqlite3.Error as exc:
            raise RuntimeError(f"Failed to read {db_path}: {exc}") from exc
        finally:
            if conn is not None:
                conn.close()
    raise RuntimeError(f"Failed to read {db_path}: {last_exc}")


def _is_excluded_state_file(entry_path: Path, state_path: Path | None) -> bool:
    if state_path is None:
        return False
    try:
        real = entry_path.resolve()
    except OSError:
        real = entry_path
    if real == state_path:
        return True
    if real.parent == state_path.parent:
        if real.name.startswith(f"{state_path.name}.") and real.name.endswith(".tmp"):
            return True
    return False


def scan_watch_dir(
    directory: Path,
    *,
    exclude_state_path: Path | None = None,
) -> list[tuple[Path, FileKey, int]]:
    """Return ``(path, (path_str, st_ino), size_bytes)`` for qualifying files in ``directory``."""
    if not directory.is_dir():
        return []
    found: list[tuple[Path, FileKey, int]] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name.startswith((".", "_")):
                    continue
                path = directory / entry.name
                if _is_excluded_state_file(path, exclude_state_path):
                    continue
                try:
                    if entry.is_file():
                        st = entry.stat()
                        key: FileKey = (str(path), st.st_ino)
                        found.append((path, key, st.st_size))
                except OSError:
                    continue
    except OSError:
        return []
    found.sort(key=lambda item: item[0].name)
    return found


def load_state(path: Path) -> tuple[set[tuple[str, str]], set[FileKey]]:
    """Load persisted ``(seen_runs, seen_files)`` from a JSON state file."""
    if not path.is_file():
        return set(), set()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read watch-events state file {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid watch-events state file {path}: expected a JSON object")
    seen_runs = {
        (str(item[0]), str(item[1]))
        for item in (raw.get("seenRuns") or [])
        if isinstance(item, (list, tuple)) and len(item) == 2
    }
    seen_files: set[FileKey] = set()
    for item in raw.get("seenFiles") or []:
        if isinstance(item, (list, tuple)) and len(item) in (2, 4):
            try:
                seen_files.add((str(item[0]), int(item[1])))
            except (TypeError, ValueError):
                continue
        elif isinstance(item, str):
            # Upgrade legacy path-only entries cleanly if the file still exists on disk.
            try:
                st = Path(item).stat()
                seen_files.add((item, st.st_ino))
            except OSError:
                continue
    return seen_runs, seen_files


def save_state(path: Path, seen_runs: set[tuple[str, str]], seen_files: set[FileKey]) -> None:
    """Persist ``(seen_runs, seen_files)`` atomically using a hidden sibling temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": STATE_VERSION,
        "seenRuns": sorted([rid, ended] for rid, ended in seen_runs),
        "seenFiles": sorted([p, ino] for p, ino in seen_files),
    }
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _run_ended_key(run: dict[str, Any]) -> tuple[str, str]:
    ended = str(run.get("ended_at") or run.get("updated_at") or "")
    return str(run["run_id"]), ended


def _make_run_event(run: dict[str, Any], at: str) -> dict[str, Any]:
    return {
        "type": "run_ended",
        "at": at,
        "runId": run["run_id"],
        "status": run["status"],
        "repo": run.get("repo") or "",
        "provider": run.get("provider") or "",
        "mode": run.get("mode") or "",
        "title": run.get("title") or "",
        "operator": run.get("operator") or "",
        "host": run.get("host") or "",
        "branch": run.get("branch") or "",
        "startedAt": run.get("started_at") or "",
        "turnStartedAt": run.get("turn_started_at") or run.get("started_at") or "",
        "endedAt": run.get("ended_at") or "",
        "error": (run.get("error") or "")[:400],
        "summary": (run.get("summary") or "")[:1000],
    }


def _make_file_event(directory: Path, file_path: Path, size: int, at: str) -> dict[str, Any]:
    return {
        "type": "file_ready",
        "at": at,
        "dir": str(directory),
        "path": str(file_path),
        "name": file_path.name,
        "sizeBytes": size,
    }


def watch_events(
    *,
    db_path: Path,
    run_ids: Sequence[str] = (),
    all_runs: bool = False,
    watch_dirs: Sequence[Path | str] = (),
    state_file: Path | str | None = None,
    interval: float = DEFAULT_INTERVAL_SEC,
    timeout: float | None = None,
    once: bool = False,
    stream: bool = False,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_batch: Callable[[list[dict[str, Any]]], None] | None = None,
    stop_event: threading.Event | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Watch runs and/or directories and return ``(emitted_events, interrupted)``."""
    target_run_ids = tuple(dict.fromkeys(r.strip() for r in run_ids if r and r.strip()))
    target_dirs = tuple(Path(d).expanduser().resolve() for d in watch_dirs)
    if not target_run_ids and not all_runs and not target_dirs:
        raise ValueError("Specify at least one of --run-id, --all-runs, or --watch-dir")
    if interval <= 0:
        raise ValueError("--interval must be above 0")
    if timeout is not None and timeout <= 0:
        raise ValueError("--timeout must be above 0")

    state_path = Path(state_file).expanduser().resolve() if state_file else None
    if state_path is not None:
        seen_runs, seen_files = load_state(state_path)
    else:
        seen_runs, seen_files = set(), set()
        # Without --once or --state-file, snapshot already-present items at startup so
        # --all-runs and --watch-dir wake on new transitions/files rather than old history.
        # Explicitly named --run-id targets are never baselined out so fast runs cannot race.
        if not once:
            if all_runs:
                explicit = set(target_run_ids)
                for run in read_runs_readonly(db_path, all_runs=True):
                    if run.get("status") in TERMINAL_STATUSES and run["run_id"] not in explicit:
                        seen_runs.add(_run_ended_key(run))
            for directory in target_dirs:
                for _path, fkey, _size in scan_watch_dir(directory, exclude_state_path=state_path):
                    seen_files.add(fkey)

    stopper = stop_event if stop_event is not None else threading.Event()
    interrupted = False
    installed_signals: list[tuple[int, Any]] = []

    if threading.current_thread() is threading.main_thread():
        def _on_signal(_signum: int, _frame: Any) -> None:
            nonlocal interrupted
            interrupted = True
            stopper.set()

        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                prev = signal.getsignal(sig)
                signal.signal(sig, _on_signal)
                installed_signals.append((sig, prev))

    def collect_pending() -> tuple[list[tuple[dict[str, Any], str, Any]], set[FileKey]]:
        now = utc_now()
        pending: list[tuple[dict[str, Any], str, Any]] = []
        pruned_files: set[FileKey] = set()
        if target_run_ids or all_runs:
            rows = read_runs_readonly(db_path, run_ids=target_run_ids, all_runs=all_runs)
            for run in rows:
                if run.get("status") not in TERMINAL_STATUSES:
                    continue
                key = _run_ended_key(run)
                if key in seen_runs:
                    continue
                pending.append((_make_run_event(run, now), "run", key))
        for directory in target_dirs:
            if not directory.is_dir():
                continue
            scanned = scan_watch_dir(directory, exclude_state_path=state_path)
            current_keys = {fkey for _path, fkey, _size in scanned}
            # Prune entries removed from this directory so recreating a deleted filename fires again
            # even if the filesystem reuses the same inode.
            for existing in seen_files:
                if Path(existing[0]).parent == directory and existing not in current_keys:
                    pruned_files.add(existing)
            for file_path, fkey, size in scanned:
                if fkey in seen_files:
                    continue
                pending.append((_make_file_event(directory, file_path, size, now), "file", fkey))
        return pending, pruned_files

    def record_key(kind: str, key: Any) -> None:
        if kind == "run":
            seen_runs.add(key)
        else:
            seen_files.add(key)

    def deliver_pending(
        pending: list[tuple[dict[str, Any], str, Any]],
        pruned_files: set[FileKey],
    ) -> list[dict[str, Any]]:
        """Deliver events BEFORE updating and persisting state so failed output never drops events."""
        batch = [ev for ev, _kind, _key in pending]
        if on_batch is not None:
            on_batch(batch)
            seen_files.difference_update(pruned_files)
            for _ev, kind, key in pending:
                record_key(kind, key)
            if state_path is not None:
                save_state(state_path, seen_runs, seen_files)
            return batch

        if on_event is not None:
            delivered: list[dict[str, Any]] = []
            try:
                for ev, kind, key in pending:
                    on_event(ev)
                    record_key(kind, key)
                    delivered.append(ev)
                seen_files.difference_update(pruned_files)
            finally:
                if delivered and state_path is not None:
                    save_state(state_path, seen_runs, seen_files)
            return delivered

        seen_files.difference_update(pruned_files)
        for _ev, kind, key in pending:
            record_key(kind, key)
        if state_path is not None:
            save_state(state_path, seen_runs, seen_files)
        return batch

    emitted: list[dict[str, Any]] = []
    deadline = (time.monotonic() + timeout) if timeout is not None else None
    try:
        while True:
            pending, pruned_files = collect_pending()
            if pending:
                batch = deliver_pending(pending, pruned_files)
                emitted.extend(batch)
                if not stream:
                    break
            elif pruned_files:
                seen_files.difference_update(pruned_files)
                if state_path is not None:
                    save_state(state_path, seen_runs, seen_files)
            if once or stopper.is_set():
                break
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                wait_sec = min(interval, remaining)
            else:
                wait_sec = interval
            stopper.wait(wait_sec)
            if stopper.is_set():
                break
    finally:
        for sig, prev in installed_signals:
            signal.signal(sig, prev)

    return emitted, interrupted
