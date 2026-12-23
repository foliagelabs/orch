"""Minimal stdio JSON-RPC 2.0 MCP server so Claude Code, Codex, or Antigravity can be the main window."""

from __future__ import annotations

import copy
import json
import sys
from typing import Any

from . import __version__, hosts
from .clients import PROVIDERS, REAL_PROVIDERS, preflight
from .config import parse_size
from .store import Store

SERVER_NAME = "orch"
FALLBACK_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)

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
        "description": "Send a follow-up steering turn to a completed/paused agent or swarm session.",
        "inputSchema": {
            "type": "object",
            "required": ["run_id", "message"],
            "properties": {
                "run_id": {"type": "string"},
                "message": {"type": "string"},
            },
        },
    },
    {
        "name": "orch_verify",
        "description": "Run the repository's tools/gate.sh check inside the run workspace under the build lock.",
        "inputSchema": {
            "type": "object",
            "required": ["run_id"],
            "properties": {"run_id": {"type": "string"}},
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
# Offered only when other machines are configured, so that nobody else pays for the extra text.
HOST_TOOLS = [
    {
        "name": "orch_hosts",
        "description": (
            "List the other machines orch may use: reachability, provider logins (zero tokens), free memory and disk, "
            "load, and runs there."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "orch_pull",
        "description": (
            "Fetch a finished remote run's branch into the usual local workspace (happens by itself when a run ends). "
            "`files` also copies git-ignored results."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["run_id"],
            "properties": {
                "run_id": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}, "description": "Paths inside the workspace"},
                "max_size": {"type": "string", "default": hosts.DEFAULT_FILES_LIMIT},
            },
        },
    },
]
_TOOLS_BY_NAME = {t["name"]: t for t in [*TOOLS, *HOST_TOOLS]}


def list_tools() -> list[dict[str, Any]]:
    """The tools this machine can offer: more of them when hosts are configured."""
    try:
        names = [h.name for h in hosts.configured_hosts() if h.enabled]
    except ValueError:
        names = []  # a broken config.json is reported by the tool that needs it
    if not names:
        return TOOLS
    tools = copy.deepcopy(TOOLS)
    for tool in tools:
        props = tool["inputSchema"]["properties"]
        if tool["name"] == "orch_dispatch":
            props["host"] = {
                "type": "string",
                "enum": ["local", "auto", *names],
                "description": "Where to run (default: this machine). GPU and browser work belongs on this machine.",
            }
        elif tool["name"] == "orch_verify":
            props["host"] = {"type": "string", "enum": names, "description": "Run the check on this machine instead"}
    return tools + HOST_TOOLS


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
        run, remarks = hosts.dispatch(
            store,
            host=args.get("host") or None,
            repo=args["repo"],
            provider=args.get("provider"),
            title=args["title"],
            prompt=args["prompt"],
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
        return {**run, "remarks": remarks} if remarks else run
    if name == "orch_hosts":
        return hosts.overview(store)
    if name == "orch_pull":
        limit = parse_size(args.get("max_size") or hosts.DEFAULT_FILES_LIMIT)
        if limit is None:
            raise ValueError("max_size must be a size such as 200M or 2G")
        result = hosts.pull(store, args["run_id"])
        paths = [str(p) for p in args.get("files") or []]
        return {**result, "files": hosts.pull_files(store, args["run_id"], paths, limit) if paths else {}}
    if name == "orch_status":
        hosts.refresh(store, wait=1.5)
        run_id = args.get("run_id")
        if run_id:
            run = store.get_run(run_id)
            if not run:
                raise ValueError(f"Unknown run_id: {run_id}")
            return store.to_dashboard_doc(run)
        return store.grouped_snapshot(limit=int(args.get("limit", 50)))
    if name == "orch_inspect":
        return hosts.inspect(store, args["run_id"])
    if name == "orch_steer":
        return store.to_dashboard_doc(hosts.steer(store, args["run_id"], args["message"]))
    if name == "orch_verify":
        return hosts.verify(store, args["run_id"], host=args.get("host") or None)
    if name == "orch_cancel":
        return store.to_dashboard_doc(hosts.cancel(store, args["run_id"]))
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
        return _result(req_id, {"tools": list_tools()})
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
