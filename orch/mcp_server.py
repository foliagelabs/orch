"""Minimal stdio JSON-RPC 2.0 MCP server so Claude Code, Codex, or Antigravity can be the main window."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

from . import __version__
from .clients import PROVIDERS, REAL_PROVIDERS, preflight
from .store import Store
from .supervisor import cancel_run, dispatch_background, record_status_run, steer_run, verify_run
from .workspace import inspect_workspace

SERVER_NAME = "orch"
FALLBACK_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)

GUARD_OPTIONS = {
    "guard_override": {"type": "string", "minLength": 1, "description": "Owner words for an audited hold or WIP override"},
    "non_heavy": {"type": "boolean", "description": "Declare lightweight work during hold"},
    "paths": {"type": "array", "items": {"type": "string"}, "description": "Repository-relative WIP paths"},
}


TOOLS = [
    {
        "name": "orch_preflight",
        "description": "Check installed LLM CLIs (codex, claude, agy, mock) without spending tokens.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "enum": list(PROVIDERS)},
            },
        },
    },
    {
        "name": "orch_dispatch",
        "description": (
            "Launch an isolated solo agent or native multi-agent swarm on a local git repo "
            "(cloned onto an orch/<run-id> branch; the source checkout is never modified)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["repo", "title", "prompt"],
            "properties": {
                "repo": {"type": "string", "description": "Repo name under the workspace root, or a path"},
                "provider": {
                    "type": "string",
                    "enum": list(PROVIDERS),
                    "description": "Defaults to default_provider from ~/.config/orch/config.json",
                },
                "title": {"type": "string"},
                "prompt": {"type": "string"},
                **GUARD_OPTIONS,
                "mode": {"type": "string", "enum": ["solo", "swarm"], "default": "swarm"},
                "model": {"type": "string"},
                "effort": {"type": "string"},
                "max_subagents": {"type": "integer", "default": 4},
                "timeout_sec": {"type": "integer", "default": 2400},
                "isolation": {"type": "string", "enum": ["dev", "strict"], "default": "dev"},
                "yolo": {
                    "type": "boolean",
                    "default": False,
                    "description": "Bypass interactive CLI approvals/sandboxing for headless runs",
                },
                "claude_teams": {"type": "boolean", "default": False},
                "push": {"type": "boolean", "description": "Stream status snapshots to the configured ORCH_STATUS_URL webhook"},
                "dispatched_by": {"type": "string", "description": "Optional orchestrator label (defaults to MCP client name)"},
                "simulate_provider": {"type": "string", "enum": list(REAL_PROVIDERS)},
            },
        },
    },
    {
        "name": "orch_status",
        "description": "Return active and recent agents/swarms grouped by operator and host.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "limit": {"type": "integer", "default": 50},
            },
        },
    },
    {
        "name": "orch_inspect",
        "description": "Inspect a run's summary, subagent states, git diffstat, and recent events.",
        "inputSchema": {
            "type": "object",
            "required": ["run_id"],
            "properties": {"run_id": {"type": "string"}},
        },
    },
    {
        "name": "orch_steer",
        "description": (
            "Send a follow-up steering turn to a completed/paused agent or swarm session, to finish or fix the same "
            "piece of work. A new piece of work deserves a new run with its own title."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["run_id", "message"],
            "properties": {
                "run_id": {"type": "string"},
                "message": {"type": "string"},
                **GUARD_OPTIONS,
                "title": {"type": "string", "description": "Optional new title for the run"},
            },
        },
    },
    {
        "name": "orch_verify",
        "description": "Run the repository's tools/gate.sh check inside the run workspace under the build lock "
                       "of its tier, or record a gate already posted to GitHub for the workspace HEAD.",
        "inputSchema": {
            "type": "object",
            "required": ["run_id"],
            "properties": {
                "run_id": {"type": "string"},
                "tier": {"type": "integer", "enum": [0, 1, 2],
                         "description": "0 holds no build lock, 1 and 2 share the two CPU slots (unstated: as 2)"},
                "gpu": {"type": "boolean", "description": "The gate uses the GPU or a browser: hold its single slot"},
                "record_status": {"type": "boolean",
                                  "description": "Run nothing: record the commit status posted on the HEAD if it "
                                                 "is success"},
                "repo": {"type": "string", "description": "With record_status: OWNER/REPO (default: the origin)"},
                "context": {"type": "string", "description": "With record_status: status name (default: check)"},
            },
        },
    },
    {
        "name": "orch_cancel",
        "description": "Stop an active agent or swarm and its whole cgroup scope / process group.",
        "inputSchema": {
            "type": "object",
            "required": ["run_id"],
            "properties": {"run_id": {"type": "string"}},
        },
    },
]
_TOOLS_BY_NAME = {t["name"]: t for t in TOOLS}


def _check_required(name: str, args: dict[str, Any]) -> None:
    tool = _TOOLS_BY_NAME.get(name)
    if tool is None:
        raise ValueError(f"Unknown tool: {name}")
    missing = [k for k in tool["inputSchema"].get("required", []) if args.get(k) in (None, "")]
    if missing:
        raise ValueError(f"Missing required argument(s) for {name}: {', '.join(missing)}")


def handle_tool(store: Store, name: str, args: dict[str, Any], default_dispatcher: str = "") -> Any:
    _check_required(name, args)
    if name == "orch_preflight":
        prov = args.get("provider")
        return preflight(prov) if prov else [preflight(p) for p in REAL_PROVIDERS]
    if name == "orch_dispatch":
        auto_push = args.get("push")
        return dispatch_background(
            store,
            repo=args["repo"],
            provider=args.get("provider"),
            title=args["title"],
            prompt=args["prompt"],
            guard_override=args.get("guard_override"),
            non_heavy=args.get("non_heavy", False),
            paths=args.get("paths"),
            mode=args.get("mode", "swarm"),
            isolation=args.get("isolation", "dev"),
            model=args.get("model"),
            effort=args.get("effort"),
            max_subagents=int(args.get("max_subagents", 4)),
            timeout_sec=int(args.get("timeout_sec", 2400)),
            yolo=bool(args.get("yolo", False)),
            claude_teams=bool(args.get("claude_teams", False)),
            dispatched_by=args.get("dispatched_by") or default_dispatcher or None,
            simulate_provider=args.get("simulate_provider"),
            auto_push=bool(auto_push) if auto_push is not None else None,
        )
    if name == "orch_status":
        run_id = args.get("run_id")
        if run_id:
            run = store.get_run(run_id)
            if not run:
                raise ValueError(f"Unknown run_id: {run_id}")
            return store.to_dashboard_doc(run)
        return store.grouped_snapshot(limit=int(args.get("limit", 50)))
    if name == "orch_inspect":
        run = store.get_run(args["run_id"])
        if not run:
            raise ValueError(f"Unknown run_id: {args['run_id']}")
        return {
            "run": store.to_dashboard_doc(run),
            "workspace": inspect_workspace(Path(run["workspace_path"])),
            "events": store.list_events(args["run_id"]),
        }
    if name == "orch_steer":
        run = steer_run(store, args["run_id"], args["message"], title=args.get("title"),
                        guard_override=args.get("guard_override"), non_heavy=args.get("non_heavy", False),
                        paths=args.get("paths"))
        return store.to_dashboard_doc(run)
    if name == "orch_verify":
        if args.get("record_status"):
            if args.get("gpu"):
                raise ValueError("record_status runs no gate: leave out gpu")
            return record_status_run(store, args["run_id"], repo=args.get("repo"),
                                     context=args.get("context") or "check", tier=args.get("tier"))
        if args.get("repo") or args.get("context"):
            raise ValueError("repo and context belong to record_status")
        return verify_run(store, args["run_id"], tier=args.get("tier"), gpu=bool(args.get("gpu")))
    if name == "orch_cancel":
        return store.to_dashboard_doc(cancel_run(store, args["run_id"]))
    raise ValueError(f"Unknown tool: {name}")


def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def handle_request(store: Store, req: Any, state: dict[str, str] | None = None) -> dict[str, Any] | None:
    if not isinstance(req, dict):
        return _error(None, -32600, "Invalid Request")
    has_id = "id" in req and req.get("id") is not None
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}
    if not isinstance(method, str) or not method:
        return _error(req_id, -32600, "Invalid Request: missing method") if has_id else None
    # JSON-RPC 2.0 notifications (no id, or notifications/*) must never receive a response.
    if not has_id or method.startswith("notifications/"):
        return None
    if method == "ping":
        return _result(req_id, {})
    if method == "initialize":
        client_info = params.get("clientInfo") or {}
        if isinstance(client_info, dict) and state is not None:
            cname = str(client_info.get("name") or "").strip()
            cver = str(client_info.get("version") or "").strip()
            if cname:
                state["dispatcher"] = f"{cname} ({cver})" if cver else cname
        requested = str(params.get("protocolVersion") or "").strip()
        negotiated = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else FALLBACK_PROTOCOL_VERSION
        return _result(
            req_id,
            {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": __version__},
            },
        )
    if method == "tools/list":
        return _result(req_id, {"tools": TOOLS})
    if method == "resources/list":
        return _result(req_id, {"resources": []})
    if method == "resources/templates/list":
        return _result(req_id, {"resourceTemplates": []})
    if method == "prompts/list":
        return _result(req_id, {"prompts": []})
    if method == "tools/call":
        try:
            disp = (state or {}).get("dispatcher", "")
            raw_args = params.get("arguments")
            tool_args = raw_args if isinstance(raw_args, dict) else {}
            payload = handle_tool(store, str(params.get("name") or ""), tool_args, default_dispatcher=disp)
            return _result(req_id, {"content": [{"type": "text", "text": json.dumps(payload, indent=2)}], "isError": False})
        except Exception as exc:  # tool failures are reported in-band, per MCP
            return _result(req_id, {"content": [{"type": "text", "text": str(exc)}], "isError": True})
    return _error(req_id, -32601, f"Method not found: {method}")


def serve_stdio(store: Store) -> int:
    state: dict[str, str] = {}
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except ValueError:
            resp: dict[str, Any] | None = _error(None, -32700, "Parse error")
        else:
            resp = handle_request(store, req, state=state)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0
