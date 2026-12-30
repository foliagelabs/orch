"""SQLite WAL state store and webhook-compatible Agents & Swarms serializer."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import getpass
import json
from pathlib import Path
import secrets
import socket
import sqlite3
from typing import Any, Iterator

from .config import data_dir, setting
from .workspace import workspace_head

STALE_SECONDS = 120
ACTIVE_STATUSES = ("starting", "running")
FINISHED_STATUSES = ("done", "done-unverified", "failed", "cancelled", "deadline")

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL UNIQUE,
    operator TEXT NOT NULL,
    host TEXT NOT NULL,
    repo TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    workspace_path TEXT NOT NULL,
    branch TEXT NOT NULL,
    title TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    effort TEXT NOT NULL,
    mode TEXT NOT NULL,
    isolation TEXT NOT NULL,
    dispatched_by TEXT NOT NULL DEFAULT '',
    prompt TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    current_step TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    scope_unit TEXT NOT NULL DEFAULT '',
    pid INTEGER,
    pgid INTEGER,
    error TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    subagents_json TEXT NOT NULL DEFAULT '[]',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    gate_json TEXT NOT NULL DEFAULT '{}',
    drill_in_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    turn_started_at TEXT NOT NULL DEFAULT '',
    heartbeat_at TEXT NOT NULL,
    ended_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);
CREATE INDEX IF NOT EXISTS idx_runs_group ON runs(operator, host, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id, id DESC);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_utc(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def default_home() -> Path:
    """Store root: ORCH_HOME > $XDG_DATA_HOME/orch > ~/.local/share/orch."""
    return data_dir()


def default_operator() -> str:
    """Operator label: ORCH_OPERATOR > config ``operator`` > login name."""
    configured = setting("operator", None)
    if configured:
        return str(configured)
    try:
        return getpass.getuser() or "unknown"
    except (OSError, KeyError):  # containers without a passwd entry / USER
        return "unknown"


def default_host() -> str:
    """Host label: ORCH_HOST > config ``host`` > short host name."""
    return str(setting("host", None) or socket.gethostname().split(".")[0] or "localhost")


def sanitize_id(value: str, fallback: str = "x") -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "_.-" else "-" for ch in value.strip())
    return cleaned.strip("-") or fallback


def make_run_id(repo: str, provider: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    suffix = secrets.token_hex(2)
    return f"{sanitize_id(repo)[:18]}-{sanitize_id(provider)[:10]}-{stamp}-{suffix}"


def make_doc_id(operator: str, host: str, run_id: str) -> str:
    return f"{sanitize_id(operator)}@{sanitize_id(host)}:{sanitize_id(run_id)}"[:200]


class Store:
    """Thread/process-safe SQLite WAL store for agent & swarm runs."""

    def __init__(self, root: Path | None = None):
        self.root = (root or default_home()).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db_path = self.root / "state.db"
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
            if "dispatched_by" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN dispatched_by TEXT NOT NULL DEFAULT ''")
            if "prompt" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN prompt TEXT NOT NULL DEFAULT ''")
            if "turn_started_at" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN turn_started_at TEXT NOT NULL DEFAULT ''")
                conn.execute("UPDATE runs SET turn_started_at = started_at WHERE turn_started_at = ''")
            ev_cols = {row["name"] for row in conn.execute("PRAGMA table_info(events)").fetchall()}
            if "target" not in ev_cols:
                conn.execute("ALTER TABLE events ADD COLUMN target TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def create_run(
        self,
        *,
        run_id: str,
        repo: str,
        repo_path: str,
        workspace_path: str,
        branch: str,
        title: str,
        provider: str,
        model: str,
        effort: str,
        mode: str,
        isolation: str,
        dispatched_by: str = "",
        prompt: str = "",
        operator: str | None = None,
        host: str | None = None,
        drill_in: dict[str, Any] | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        op = operator or default_operator()
        hn = host or default_host()
        now = utc_now()
        doc_id = make_doc_id(op, hn, run_id)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, doc_id, operator, host, repo, repo_path, workspace_path,
                    branch, title, provider, model, effort, mode, isolation,
                    dispatched_by, prompt, status,
                    current_step, drill_in_json, metrics_json, started_at, turn_started_at, heartbeat_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'starting', 'Preparing workspace', ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    doc_id,
                    op,
                    hn,
                    repo,
                    repo_path,
                    workspace_path,
                    branch,
                    title,
                    provider,
                    model,
                    effort,
                    mode,
                    isolation,
                    dispatched_by,
                    prompt,
                    json.dumps(drill_in or {}, sort_keys=True),
                    json.dumps(metrics or {}, sort_keys=True),
                    now,
                    now,
                    now,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO events (run_id, at, kind, actor, message) VALUES (?, ?, 'created', ?, ?)",
                (run_id, now, provider, f"Queued {mode} agent on {repo} ({branch})"),
            )
        return self.get_run(run_id) or {}

    def update_run(self, run_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "status",
            "current_step",
            "session_id",
            "scope_unit",
            "pid",
            "pgid",
            "error",
            "summary",
            "ended_at",
            "heartbeat_at",
            "turn_started_at",
            "model",
            "effort",
            "dispatched_by",
            "prompt",
            "title",
        }
        json_map = {
            "subagents": "subagents_json",
            "metrics": "metrics_json",
            "gate": "gate_json",
            "drill_in": "drill_in_json",
        }
        cols: list[str] = []
        vals: list[Any] = []
        now = utc_now()
        for key, value in fields.items():
            if key in allowed:
                cols.append(f"{key} = ?")
                vals.append(value)
            elif key in json_map:
                cols.append(f"{json_map[key]} = ?")
                vals.append(json.dumps(value, sort_keys=True))
            else:
                raise ValueError(f"Unsupported run field: {key}")
        cols.append("updated_at = ?")
        vals.append(now)
        vals.append(run_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE runs SET {', '.join(cols)} WHERE run_id = ?", vals)
        return self.get_run(run_id)

    def record_gate(self, run: dict[str, Any], gate: dict[str, Any]) -> None:
        """Publish a gate and status together, only for the turn we checked."""
        status = run["status"]
        if status not in FINISHED_STATUSES:
            raise ValueError("Wait for the run to finish before verifying")
        if status in ("done", "done-unverified"):
            status = "done" if gate["status"] == "pass" and gate.get("head") else "done-unverified"
        with self._connect() as conn:
            cur = conn.execute(
                """UPDATE runs SET status = ?, gate_json = ?, updated_at = ?
                   WHERE run_id = ? AND status = ? AND updated_at = ?
                     AND COALESCE(NULLIF(turn_started_at, ''), started_at) = ?""",
                (status, json.dumps(gate, sort_keys=True), utc_now(), run["run_id"],
                 run["status"], run["updated_at"], run["turn_started_at"]),
            )
            if cur.rowcount != 1:
                raise ValueError("Run changed during verification. Verify the latest turn again.")

    def add_event(
        self,
        run_id: str,
        kind: str,
        message: str,
        actor: str = "",
        target: str = "",
        at: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO events (run_id, at, kind, actor, target, message) VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, at or utc_now(), kind, actor[:80], target[:80], message[:600]),
            )

    def reap_run_if_active(
        self,
        run_id: str,
        *,
        active_statuses: tuple[str, ...],
        error: str,
        now_iso: str,
    ) -> bool:
        """Atomically mark a run failed and append a reaped event only if still active."""
        placeholders = ", ".join("?" for _ in active_statuses)
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT subagents_json FROM runs WHERE run_id = ? AND status IN ({placeholders})",
                (run_id, *active_statuses),
            ).fetchone()
            if row is None:
                return False
            subs = json.loads(row["subagents_json"] or "[]")
            updated_subs = [
                {**sub, "state": "failed", "updatedAt": now_iso} if sub.get("state") == "running" else sub
                for sub in subs
            ]
            cur = conn.execute(
                f"""
                UPDATE runs
                SET status = 'failed',
                    current_step = ?,
                    error = ?,
                    subagents_json = ?,
                    ended_at = ?,
                    updated_at = ?
                WHERE run_id = ? AND status IN ({placeholders})
                """,
                (
                    error,
                    error,
                    json.dumps(updated_subs, sort_keys=True),
                    now_iso,
                    now_iso,
                    run_id,
                    *active_statuses,
                ),
            )
            if cur.rowcount != 1:
                return False
            conn.execute(
                "INSERT INTO events (run_id, at, kind, actor, target, message) VALUES (?, ?, 'reaped', 'orch', '', ?)",
                (run_id, now_iso, error[:600]),
            )
        return True

    def _decode(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        d["subagents"] = json.loads(d.pop("subagents_json") or "[]")
        d["metrics"] = json.loads(d.pop("metrics_json") or "{}")
        d["gate"] = json.loads(d.pop("gate_json") or "{}")
        d["drill_in"] = json.loads(d.pop("drill_in_json") or "{}")
        now_dt = datetime.now(timezone.utc)
        started = parse_utc(d["started_at"])
        turn_started_raw = d.get("turn_started_at") or d["started_at"]
        d["turn_started_at"] = turn_started_raw
        turn_started = parse_utc(turn_started_raw)
        ended = parse_utc(d["ended_at"])
        heartbeat = parse_utc(d["heartbeat_at"])
        if started:
            ref = ended or now_dt
            d["elapsed_sec"] = max(0.0, round((ref - started).total_seconds(), 1))
        else:
            d["elapsed_sec"] = 0.0
        if turn_started:
            ref = ended or now_dt
            d["turn_elapsed_sec"] = max(0.0, round((ref - turn_started).total_seconds(), 1))
        else:
            d["turn_elapsed_sec"] = d["elapsed_sec"]
        d["stale"] = bool(
            d["status"] in ("starting", "running")
            and heartbeat is not None
            and (now_dt - heartbeat).total_seconds() > STALE_SECONDS
        )
        return d

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return self._decode(row)

    def list_runs(
        self,
        *,
        status: str | None = None,
        statuses: tuple[str, ...] | None = None,
        operator: str | None = None,
        host: str | None = None,
        repo: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        args: list[Any] = []
        if status:
            where.append("status = ?")
            args.append(status)
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            where.append(f"status IN ({placeholders})")
            args.extend(statuses)
        if operator:
            where.append("operator = ?")
            args.append(operator)
        if host:
            where.append("host = ?")
            args.append(host)
        if repo:
            where.append("repo = ?")
            args.append(repo)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        args.append(max(1, min(limit, 500)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM runs {clause} ORDER BY started_at DESC LIMIT ?",
                args,
            ).fetchall()
        return [item for r in rows if (item := self._decode(r)) is not None]

    def list_events(self, run_id: str, limit: int = 80) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, run_id, at, kind, actor, target, message FROM events WHERE run_id = ? ORDER BY id DESC LIMIT ?",
                (run_id, max(1, min(limit, 200))),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def to_dashboard_doc(self, run: dict[str, Any], events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Status record for the board, `status --json`, and the webhook's agents batch."""
        raw_events = self.list_events(run["run_id"], limit=60) if events is None else events[-60:]
        serialized_events = [
            {
                "id": str(ev["id"]),
                "at": ev["at"],
                "kind": ev["kind"],
                "actor": ev.get("actor") or "",
                **({"target": ev["target"]} if ev.get("target") else {}),
                "message": (ev.get("message") or "")[:500],
            }
            for ev in raw_events
        ]
        status = "stale" if run.get("stale") else run["status"]
        gate = run["gate"]
        if status == "done" and gate.get("head"):
            # Preserve the recorded result for pruned workspaces. For a live clone
            # never display an old pass against a manually advanced branch.
            workspace = Path(run["workspace_path"])
            if workspace.is_dir() and workspace_head(workspace) != gate["head"]:
                status, gate = "done-unverified", {**gate, "status": "stale"}
        is_active = run["status"] not in FINISHED_STATUSES and not run.get("ended_at")
        metrics = {**run["metrics"], "elapsedSec": run["elapsed_sec"]}
        if is_active:
            metrics["turnElapsedSec"] = run.get("turn_elapsed_sec", run["elapsed_sec"])
        return {
            "id": run["doc_id"],
            "runId": run["run_id"],
            "operator": run["operator"],
            "host": run["host"],
            "repo": run["repo"],
            "branch": run["branch"],
            "title": run["title"],
            "provider": run["provider"],
            "model": run["model"],
            "effort": run["effort"],
            "mode": run["mode"],
            "isolation": run["isolation"],
            "dispatchedBy": run.get("dispatched_by") or "",
            "prompt": (run.get("prompt") or "")[:4000],
            "status": status,
            "currentStep": run["current_step"],
            "summary": (run["summary"] or "")[:4000],
            "error": run["error"],
            "sessionId": run["session_id"],
            "subagents": run["subagents"],
            "events": serialized_events,
            "metrics": metrics,
            "gate": gate,
            "drillIn": run["drill_in"],
            "at": run["started_at"],
            "startedAt": run["started_at"],
            "turnStartedAt": run.get("turn_started_at") or run["started_at"],
            "heartbeatAt": run["heartbeat_at"],
            "endedAt": run["ended_at"] or None,
            "updatedAt": run["updated_at"],
        }

    def grouped_snapshot(self, limit: int = 100) -> dict[str, Any]:
        """Group agent/swarm runs by operator -> host for the browser & terminal dashboards."""
        runs = self.list_runs(limit=limit)
        docs = [self.to_dashboard_doc(r) for r in runs]
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        active = 0
        swarms = 0
        for doc in docs:
            if doc["status"] in ("starting", "running"):
                active += 1
            if doc["mode"] == "swarm":
                swarms += 1
            key = (doc["operator"], doc["host"])
            grp = groups.setdefault(
                key,
                {
                    "operator": doc["operator"],
                    "host": doc["host"],
                    "activeCount": 0,
                    "swarmCount": 0,
                    "runs": [],
                },
            )
            if doc["status"] in ("starting", "running"):
                grp["activeCount"] += 1
            if doc["mode"] == "swarm":
                grp["swarmCount"] += 1
            grp["runs"].append(doc)
        ordered = sorted(
            groups.values(),
            key=lambda g: (-g["activeCount"], g["operator"], g["host"]),
        )
        return {
            "generatedAt": utc_now(),
            "localOperator": default_operator(),
            "localHost": default_host(),
            "totals": {
                "runs": len(docs),
                "active": active,
                "swarms": swarms,
                "hosts": len(ordered),
            },
            "groups": ordered,
            "docs": docs,
        }
