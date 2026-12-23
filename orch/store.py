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
import time
from typing import Any, Iterator

from .config import data_dir, setting

STALE_SECONDS = 120
ACTIVE_STATUSES = ("starting", "running")
FINISHED_STATUSES = ("done", "failed", "cancelled", "deadline")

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

# Runs on other machines (orch/hosts.py). New tables only: supervisors started by an older orch
# keep using the same database, so ``runs`` and ``events`` must keep the shape they know.
REMOTE_SCHEMA = """
CREATE TABLE IF NOT EXISTS remote_runs (
    run_id TEXT PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
    host_name TEXT NOT NULL,
    remote_workspace TEXT NOT NULL DEFAULT '',
    base_sha TEXT NOT NULL DEFAULT '',
    mirror TEXT NOT NULL DEFAULT '',
    confirmed INTEGER NOT NULL DEFAULT 0,
    auto_push INTEGER NOT NULL DEFAULT 0,
    events_cursor INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    pulled_at TEXT NOT NULL DEFAULT '',
    pulled_json TEXT NOT NULL DEFAULT '{}',
    pull_error TEXT NOT NULL DEFAULT '',
    pull_attempts INTEGER NOT NULL DEFAULT 0,
    pruned_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_remote_runs_host ON remote_runs(host_name);

CREATE TABLE IF NOT EXISTS host_state (
    name TEXT PRIMARY KEY,
    last_try TEXT NOT NULL DEFAULT '',
    last_contact TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    info_json TEXT NOT NULL DEFAULT '{}'
);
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
        for attempt in range(50):
            try:
                self._create_schema()
                break
            except sqlite3.OperationalError as exc:
                # Two processes that create the database at once: sqlite does not wait for the switch to WAL.
                if "locked" not in str(exc) or attempt == 49:
                    raise
                time.sleep(0.1)

    def _create_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
            if "dispatched_by" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN dispatched_by TEXT NOT NULL DEFAULT ''")
            if "prompt" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN prompt TEXT NOT NULL DEFAULT ''")
            ev_cols = {row["name"] for row in conn.execute("PRAGMA table_info(events)").fetchall()}
            if "target" not in ev_cols:
                conn.execute("ALTER TABLE events ADD COLUMN target TEXT NOT NULL DEFAULT ''")
            tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if not {"remote_runs", "host_state"} <= tables:
                conn.executescript(REMOTE_SCHEMA)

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
                    current_step, drill_in_json, metrics_json, started_at, heartbeat_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'starting', 'Preparing workspace', ?, ?, ?, ?, ?)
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
            "model",
            "effort",
            "dispatched_by",
            "prompt",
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
        ended = parse_utc(d["ended_at"])
        heartbeat = parse_utc(d["heartbeat_at"])
        if started:
            ref = ended or now_dt
            d["elapsed_sec"] = max(0.0, round((ref - started).total_seconds(), 1))
        else:
            d["elapsed_sec"] = 0.0
        d["stale"] = bool(
            d["status"] in ("starting", "running")
            and heartbeat is not None
            and (now_dt - heartbeat).total_seconds() > STALE_SECONDS
        )
        return d

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            remote = self._remote_rows(conn, run_id) if row is not None else {}
        return self._attach_remote(self._decode(row), remote)

    def list_runs(
        self,
        *,
        status: str | None = None,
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
            remote = self._remote_rows(conn)
        return [item for r in rows if (item := self._attach_remote(self._decode(r), remote)) is not None]

    # -- runs on other machines ------------------------------------------------------------

    @staticmethod
    def _remote_rows(conn: sqlite3.Connection, run_id: str | None = None) -> dict[str, dict[str, Any]]:
        query = (
            "SELECT r.*, h.last_try, h.last_contact, h.error AS host_error FROM remote_runs r "
            "LEFT JOIN host_state h ON h.name = r.host_name"
        )
        rows = conn.execute(f"{query} WHERE r.run_id = ?", (run_id,)) if run_id else conn.execute(query)
        return {row["run_id"]: dict(row) for row in rows}

    @staticmethod
    def _attach_remote(run: dict[str, Any] | None, remote: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        info = remote.get(run["run_id"]) if run else None
        if run is None or info is None:
            return run
        info["pulled"] = json.loads(info.pop("pulled_json") or "{}")
        run["remote"] = info
        # The host itself decides whether a supervisor is gone; a silent network never does.
        run["stale"] = False
        return run

    def add_remote_run(self, run_id: str, **fields: Any) -> None:
        cols = ["run_id", *fields]
        with self._connect() as conn:
            conn.execute(
                f"INSERT INTO remote_runs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                (run_id, *fields.values()),
            )

    def update_remote_run(self, run_id: str, **fields: Any) -> None:
        if "pulled" in fields:
            fields["pulled_json"] = json.dumps(fields.pop("pulled"), sort_keys=True)
        sets = ", ".join(f"{key} = ?" for key in fields)
        with self._connect() as conn:
            conn.execute(f"UPDATE remote_runs SET {sets} WHERE run_id = ?", (*fields.values(), run_id))

    def delete_run(self, run_id: str) -> None:
        """Forget a run that never started (its host refused it)."""
        with self._connect() as conn:
            conn.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))

    def list_remote_runs(self, host_name: str | None = None) -> list[dict[str, Any]]:
        """Every run that lives on another machine, newest first (no limit: pulls must not be missed)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT runs.* FROM runs JOIN remote_runs r ON r.run_id = runs.run_id "
                "WHERE ? IS NULL OR r.host_name = ? ORDER BY runs.started_at DESC",
                (host_name, host_name),
            ).fetchall()
            remote = self._remote_rows(conn)
        return [item for r in rows if (item := self._attach_remote(self._decode(r), remote)) is not None]

    def merge_remote(self, run_id: str, fields: dict[str, Any], events: list[dict[str, Any]], cursor: int) -> None:
        """Apply a host's view of one run. Atomic, so two processes that sync at once never double events."""
        json_cols = {"subagents", "metrics", "gate", "drill_in"}
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT events_cursor FROM remote_runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None or cursor < row["events_cursor"]:
                return  # an older reply that arrived late
            for ev in events:
                if int(ev["id"]) > row["events_cursor"]:
                    conn.execute(
                        "INSERT INTO events (run_id, at, kind, actor, target, message) VALUES (?, ?, ?, ?, ?, ?)",
                        (run_id, ev["at"], ev["kind"], ev["actor"][:80], ev["target"][:80], ev["message"][:600]),
                    )
            conn.execute(
                "UPDATE remote_runs SET events_cursor = ?, confirmed = 1 WHERE run_id = ?", (cursor, run_id)
            )
            cols = [f"{key}_json" if key in json_cols else key for key in fields]
            vals = [json.dumps(v, sort_keys=True) if k in json_cols else v for k, v in fields.items()]
            conn.execute(
                f"UPDATE runs SET {', '.join(f'{c} = ?' for c in cols)}, updated_at = ? WHERE run_id = ?",
                (*vals, utc_now(), run_id),
            )

    def note_host(self, name: str, *, error: str = "", info: dict[str, Any] | None = None) -> None:
        """Record one attempt to reach a host; ``last_contact`` moves only when it answered."""
        now = utc_now()
        with self._connect() as conn:
            conn.execute("INSERT OR IGNORE INTO host_state (name) VALUES (?)", (name,))
            conn.execute("UPDATE host_state SET last_try = ?, error = ? WHERE name = ?", (now, error, name))
            if not error:
                conn.execute("UPDATE host_state SET last_contact = ? WHERE name = ?", (now, name))
            if info is not None:
                conn.execute("UPDATE host_state SET info_json = ? WHERE name = ?", (json.dumps(info), name))

    def host_states(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM host_state").fetchall()
        return {r["name"]: {**dict(r), "info": json.loads(r["info_json"] or "{}")} for r in rows}

    def events_after(self, run_id: str, cursor: int, limit: int = 500) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, at, kind, actor, target, message FROM events WHERE run_id = ? AND id > ? "
                "ORDER BY id LIMIT ?",
                (run_id, cursor, limit),
            ).fetchall()
        return [dict(r) for r in rows]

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
        machine = {"machine": self._machine_doc(run["remote"])} if run.get("remote") else {}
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
            "status": "stale" if run.get("stale") else run["status"],
            "currentStep": run["current_step"],
            "summary": (run["summary"] or "")[:4000],
            "error": run["error"],
            "sessionId": run["session_id"],
            "subagents": run["subagents"],
            "events": serialized_events,
            "metrics": {**run["metrics"], "elapsedSec": run["elapsed_sec"]},
            "gate": run["gate"],
            "drillIn": run["drill_in"],
            "at": run["started_at"],
            "heartbeatAt": run["heartbeat_at"],
            "endedAt": run["ended_at"] or None,
            "updatedAt": run["updated_at"],
            **machine,
        }

    @staticmethod
    def _machine_doc(remote: dict[str, Any]) -> dict[str, Any]:
        """Where a run lives. Only the configured name: never an address, user name or path."""
        tried = bool(remote.get("last_try"))
        return {
            "name": remote["host_name"],
            "reachable": not remote.get("host_error") if tried else None,
            "lastContact": remote.get("last_contact") or None,
            **({"error": remote["host_error"]} if remote.get("host_error") else {}),
            "confirmed": bool(remote["confirmed"]),
            "pulled": bool(remote["pulled_at"]),
            **({"pullError": remote["pull_error"]} if remote["pull_error"] else {}),
            **({"cancelRequested": True} if remote["cancel_requested"] else {}),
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
                    **(
                        {"machine": {k: v for k, v in doc["machine"].items() if k in ("name", "reachable", "lastContact", "error")}}
                        if doc.get("machine")
                        else {}
                    ),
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
