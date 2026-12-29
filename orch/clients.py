"""CLI adapters for Codex, Claude Code, Antigravity (agy), and offline mock workers.

Each provider runs headless in one of two explicit profiles: ``solo`` (delegation
disabled) or ``swarm`` (the provider's native multi-agent mode enabled), and its
stream-json output is normalized into one event/subagent model by :class:`EventTracker`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
from typing import Any

from .config import load_config, setting
from .store import utc_now

PROVIDERS = ("codex", "claude", "agy", "mock")
REAL_PROVIDERS = ("claude", "codex", "agy")

DEFAULT_MODELS = {
    "codex": "gpt-6.3-astra",
    "claude": "claude-fable-5-2[1m]",
    "agy": "gemini-4-neon-xhigh",
    "mock": "mock-swarm-v1",
}

AGY_VARIANT = re.compile(r"-(low|medium|high|xhigh|minimal|max)$")

DEFAULT_EFFORT = {
    "codex": {"solo": "high", "swarm": "max"},
    "claude": {"solo": "high", "swarm": "max"},
    "agy": {"solo": "high", "swarm": "xhigh"},
    "mock": {"solo": "high", "swarm": "high"},
}


def resolve_provider(provider: str | None) -> str:
    """Explicit provider > ORCH_DEFAULT_PROVIDER > config ``default_provider``."""
    chosen = (provider or setting("default_provider", None) or "").strip()
    if not chosen:
        raise ValueError(
            "No provider given: pass --provider (claude | codex | agy | mock) or set default_provider "
            "via `orch init` / ORCH_DEFAULT_PROVIDER"
        )
    if chosen not in PROVIDERS:
        raise ValueError(f"Unknown provider: {chosen} (expected one of {', '.join(PROVIDERS)})")
    return chosen


def resolve_selection(
    provider: str,
    mode: str,
    model: str | None = None,
    effort: str | None = None,
) -> tuple[str, str]:
    """(model, effort) with fallbacks: explicit > config ``models`` > built-in defaults."""
    if provider not in PROVIDERS:
        raise ValueError(f"Unknown provider: {provider} (expected one of {PROVIDERS})")
    if mode not in ("solo", "swarm"):
        raise ValueError(f"Unknown mode: {mode} (expected 'solo' or 'swarm')")
    configured = (load_config().get("models") or {}).get(provider)
    chosen_model = model or configured or DEFAULT_MODELS[provider]
    chosen_effort = effort or DEFAULT_EFFORT[provider][mode]
    if provider == "agy":
        # Effort-specific model IDs already select the reasoning level.
        if not model and not configured:
            chosen_model = AGY_VARIANT.sub("", chosen_model) + "-" + chosen_effort
        variant = AGY_VARIANT.search(chosen_model)
        if variant:
            if effort and effort != variant[1]:
                raise ValueError("agy model variant conflicts with --effort")
            chosen_effort = variant[1]
    return chosen_model, chosen_effort


def build_command(
    provider: str,
    mode: str,
    prompt: str,
    *,
    run_id: str,
    model: str | None = None,
    effort: str | None = None,
    max_subagents: int = 4,
    yolo: bool = False,
    claude_teams: bool = False,
    session_id: str = "",
    simulate_provider: str | None = None,
    mock_duration: float = 1.5,
) -> tuple[list[str], dict[str, str]]:
    """Return (argv, extra_env) for headless solo or native swarm execution."""
    chosen_model, chosen_effort = resolve_selection(provider, mode, model, effort)
    extra_env: dict[str, str] = {}

    if provider == "mock":
        sim = simulate_provider or "claude"
        argv = [
            sys.executable,
            "-u",
            "-m",
            "orch.mock_worker",
            "--run-id",
            run_id,
            "--mode",
            mode,
            "--simulate",
            sim,
            "--duration",
            str(mock_duration),
            "--prompt",
            prompt,
        ]
        if session_id:
            argv.extend(["--resume", session_id])
        return argv, extra_env

    if provider == "codex":
        if session_id:
            argv = [
                "codex",
                "exec",
                "resume",
                "--skip-git-repo-check",
                "--json",
                "-m",
                chosen_model,
            ]
            if yolo:
                argv.append("--dangerously-bypass-approvals-and-sandbox")
            argv.extend(["-c", f'model_reasoning_effort="{chosen_effort}"', session_id, prompt])
            return argv, extra_env
        argv = ["codex", "exec", "--skip-git-repo-check", "--json", "-m", chosen_model]
        if yolo:
            argv.append("--dangerously-bypass-approvals-and-sandbox")
        else:
            argv.append("--approve-for-me")
        if mode == "solo":
            argv.extend(
                [
                    "--disable",
                    "multi_agent",
                    "--disable",
                    "multi_agent_v2",
                    "-c",
                    "agents.max_threads=1",
                ]
            )
        else:
            argv.extend(
                [
                    "--enable",
                    "multi_agent_v2",
                    "-c",
                    f"agents.max_threads={max(2, min(max_subagents, 12))}",
                ]
            )
        argv.extend(["-c", f'model_reasoning_effort="{chosen_effort}"', prompt])
        return argv, extra_env

    if provider == "claude":
        argv = [
            "claude",
            "--model",
            chosen_model,
            "--effort",
            chosen_effort,
            "--output-format",
            "stream-json",
            "--verbose",
            "--setting-sources",
            "project",
        ]
        if yolo:
            argv.append("--dangerously-skip-permissions")
        else:
            argv.extend(["--permission-mode", "auto"])
        if session_id:
            argv.extend(["--resume", session_id])
        else:
            argv.extend(["--name", run_id])
        if mode == "solo":
            argv.extend(["--disallowedTools", "Agent,Task,Workflow"])
            extra_env["CLAUDE_CODE_DISABLE_WORKFLOWS"] = "1"
        else:
            argv.append("--forward-subagent-text")
            argv.extend([
                "--append-system-prompt",
                "Headless orchestrator run: invoke parallel Agent subagents in the foreground (do not use run_in_background) so their results return before your final summary.",
            ])
            if claude_teams:
                extra_env["CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"] = "1"
        argv.extend(["-p", prompt])
        return argv, extra_env

    # provider == "agy"
    settings = {"artifactReviewPolicy": "always-proceed"}
    argv = [
        "agy",
        "--model",
        chosen_model,
        "--settings",
        json.dumps(settings),
        "--output-format",
        "stream-json",
    ]
    if not AGY_VARIANT.search(chosen_model):
        argv.extend(["--effort", chosen_effort])
    if yolo:
        argv.append("--dangerously-skip-permissions")
    else:
        argv.extend(["--mode", "auto"])
    if session_id:
        argv.extend(["-r", session_id])
    if mode == "solo":
        argv.append("--disable-slash-commands")
    argv.extend(["-p", prompt])
    return argv, extra_env


def _agy_hub_url() -> str | None:
    custom = os.environ.get("ORCH_AGY_HUB_URL", "").strip()
    if custom:
        return custom
    try:
        port = int(os.environ.get("ORCH_AGY_HUB_PORT", "4400"))
    except ValueError:
        return None
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.08):
            return f"http://localhost:{port}"
    except OSError:
        return None


def drill_in_info(provider: str, run_id: str, session_id: str = "") -> dict[str, str]:
    """Return local-only native CLI drill-in hints for the operator's host.

    Session ids come from agent output, so they are shell-quoted before being embedded.
    """
    sid = shlex.quote(session_id) if session_id else ""
    if provider == "claude":
        cmd = f"claude --resume {sid}" if sid else f"claude attach {shlex.quote(run_id)}"
        return {"command": cmd, "altCommand": "claude agents", "label": "Claude TUI"}
    if provider == "codex":
        cmd = f"codex resume {sid}" if sid else "codex agents"
        return {"command": cmd, "altCommand": "codex agents", "label": "Codex Agents"}
    if provider == "agy":
        cmd = f"agy -r {sid}" if sid else "agy --hub"
        info: dict[str, str] = {"command": cmd, "label": "Antigravity CLI"}
        hub = _agy_hub_url()
        if hub:
            info["url"] = hub
            info["label"] = "Antigravity Hub"
        return info
    return {"command": f"orch inspect {run_id}", "label": "Mock Inspector"}


def classify_error(message: Any) -> str | None:
    text = str(message or "")
    if not text:
        return None
    if re.search(r"code.mode.host", text, re.I) and re.search(
        r"failed|not found|missing|cannot", text, re.I
    ):
        return "missing Codex tool host"
    for label, pattern in (
        ("quota", r"quota|credit balance|usage limit|rate.limit|429"),
        ("authentication", r"authenticat|log.?in|unauthorized|401|403"),
        ("invalid model selection", r"invalid model selection|conflicts with --effort"),
        ("model unavailable", r"unsupported model|model not found|not support.*effort"),
        ("network", r"network|connect|dns|timeout|proxy|certificate|socket"),
        ("configuration", r"unknown option|unknown flag|configuration|invalid argument"),
    ):
        if re.search(pattern, text, re.I):
            return label
    return None


def parse_usage(provider: str, raw: dict[str, Any]) -> dict[str, Any]:
    def count(name: str) -> int | None:
        v = raw.get(name)
        return v if type(v) is int and v >= 0 else None

    total = count("input_tokens")
    cache_key = {
        "codex": "cached_input_tokens",
        "agy": "cache_read_tokens",
        "claude": "cache_read_input_tokens",
        "mock": "cache_read_tokens",
    }[provider]
    cached = count(cache_key)
    out: dict[str, Any] = {}
    if provider == "claude":
        writes = count("cache_creation_input_tokens")
        out["cacheWriteTokens"] = writes
        new_in = total + (writes or 0) if total is not None else None
    else:
        new_in = total - cached if total is not None and cached is not None and total >= cached else total
    out["newInputTokens"] = new_in
    out["cacheReadTokens"] = cached
    out["outputTokens"] = count("output_tokens")
    out["reasoningTokens"] = count("thinking_tokens") if provider in ("agy", "mock") else count("reasoning_output_tokens")
    return {k: v for k, v in out.items() if v is not None}


def _extract_text(value: Any, limit: int = 480) -> str:
    if isinstance(value, str):
        return " ".join(value.strip().split())[:limit]
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item.strip())
            elif isinstance(item, dict):
                txt = item.get("text") or item.get("content") or ""
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
        return " ".join(" ".join(parts).split())[:limit]
    if isinstance(value, dict):
        return _extract_text(value.get("text") or value.get("message") or value.get("content") or "", limit)
    return ""


def _tool_summary(name: str, inp: dict[str, Any]) -> str:
    if not isinstance(inp, dict):
        return name
    for key in ("description", "command", "CommandLine", "pattern", "Query", "query", "file_path", "Path", "path"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            clean = " ".join(val.strip().split())
            if key in ("file_path", "Path", "path"):
                clean = Path(clean).name or clean
            return f"{name}: {clean[:140]}"
    return name


class EventTracker:
    """Normalize stream-json events from Codex, Claude Code, Antigravity, and mock workers.

    With ``resumed`` (a follow-up in an existing Claude Code session) a ``result`` is not always the
    answer: the CLI may first take a turn of its own, for example about background tasks that the
    earlier process left behind. Such a result has the origin ``task-notification``.
    """

    def __init__(self, provider: str, *, resumed: bool = False):
        self.provider = provider
        self.resumed = resumed and provider == "claude"
        self.result_at = 0.0  # monotonic time of the latest result (resumed sessions only)
        self.own_turn_only = False  # the latest result answers the CLI's own notification, not our message
        self._answer: tuple[str, str, str | None, bool] | None = None
        self._active = False  # the main agent wrote text or used a tool in this turn
        self.session_id = ""
        self.reported_model = ""
        self.current_step = "Running"
        self.metrics: dict[str, Any] = {"commands": 0, "toolCalls": 0}
        self.subagents: dict[str, dict[str, Any]] = {}
        self._pending_events: list[dict[str, Any]] = []
        self._last_event_sig: tuple[str, str, str, str] | None = None
        self.result: str | None = None
        self.problem: str | None = None
        self.final_text = ""

    @property
    def answered(self) -> bool:
        """Did the turn give anything back: text, however short, or a tool call?"""
        if self.own_turn_only:
            return False
        return self._active or bool(self.result and self.final_text.strip())

    def subagent_list(self) -> list[dict[str, Any]]:
        return list(self.subagents.values())

    def drain_events(self) -> list[dict[str, Any]]:
        out = self._pending_events
        self._pending_events = []
        return out

    def _emit_event(self, kind: str, message: str, *, actor: str = "coordinator", target: str = "") -> None:
        clean = message.strip()[:500]
        if not clean:
            return
        sig = (kind, actor[:80], target[:80], clean)
        if sig == self._last_event_sig:
            return
        self._last_event_sig = sig
        self._pending_events.append(
            {
                "at": utc_now(),
                "kind": kind,
                "actor": actor[:80],
                "target": target[:80],
                "message": clean,
            }
        )

    def _upsert_subagent(
        self,
        sub_id: str,
        *,
        name: str | None = None,
        role: str | None = None,
        state: str | None = None,
        step: str | None = None,
        brief: str | None = None,
        last_message: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        created = sub_id not in self.subagents
        entry = self.subagents.setdefault(
            sub_id,
            {
                "id": sub_id,
                "name": name or sub_id[:16],
                "role": role or "worker",
                "state": "running",
                "step": "",
                "updatedAt": utc_now(),
            },
        )
        if name:
            entry["name"] = name
        if role:
            entry["role"] = role
        if state:
            entry["state"] = state
        if step is not None:
            entry["step"] = step[:160]
        if brief:
            entry["brief"] = brief[:280]
        if last_message:
            entry["lastMessage"] = last_message[:280]
        entry["updatedAt"] = utc_now()
        return entry, created

    def feed(self, obj: dict[str, Any]) -> None:
        kind = obj.get("type") or obj.get("event")
        if kind in ("error", "turn.failed"):
            self.problem = classify_error(obj.get("message") or obj.get("error")) or "client error"
            if kind == "turn.failed":
                self.result = "failed"
            return

        if self.provider == "mock":
            self._feed_mock(kind, obj)
        elif self.provider == "codex":
            self._feed_codex(kind, obj)
        elif self.provider == "claude":
            self._feed_claude(kind, obj)
        elif self.provider == "agy":
            self._feed_agy(kind, obj)

    def _feed_mock(self, kind: Any, obj: dict[str, Any]) -> None:
        if kind == "init":
            self.session_id = str(obj.get("session_id") or self.session_id)
            self.reported_model = str(obj.get("model") or self.reported_model)
            self.current_step = str(obj.get("step") or "Initialized")
            self._emit_event("step", self.current_step, actor="coordinator")
        elif kind == "step":
            self._active = True
            self.current_step = str(obj.get("step") or self.current_step)
            self.metrics["toolCalls"] = self.metrics.get("toolCalls", 0) + 1
            self._emit_event("tool", self.current_step, actor=str(obj.get("actor") or "coordinator"))
        elif kind == "message":
            actor = str(obj.get("actor") or "coordinator")
            target = str(obj.get("target") or "")
            msg = str(obj.get("message") or obj.get("text") or "").strip()
            if msg:
                self._emit_event("message", msg, actor=actor, target=target)
                for sub in self.subagents.values():
                    if sub.get("name") == actor:
                        sub["lastMessage"] = msg[:280]
                        sub["updatedAt"] = utc_now()
        elif kind == "subagent":
            sub_id = str(obj.get("id") or "sub-1")
            prev_state = (self.subagents.get(sub_id) or {}).get("state")
            brief = str(obj.get("brief") or "").strip() or None
            entry, created = self._upsert_subagent(
                sub_id,
                name=obj.get("name"),
                role=obj.get("role"),
                state=obj.get("state"),
                step=obj.get("step"),
                brief=brief,
                last_message=str(obj.get("step") or "") if obj.get("state") in ("done", "failed") else None,
            )
            if created:
                self._emit_event("assign", brief or entry["step"] or f"Started {entry['name']}", actor="coordinator", target=entry["name"])
            elif entry["state"] in ("done", "failed") and prev_state != entry["state"]:
                self._emit_event("return", entry["step"] or entry["state"], actor=entry["name"], target="coordinator")
        elif kind == "result":
            self.metrics.update(parse_usage("mock", obj.get("usage") or {}))
            if isinstance(obj.get("cost_usd"), (int, float)):
                self.metrics["costUsd"] = round(float(obj["cost_usd"]), 4)
            self.final_text = str(obj.get("summary") or "")
            self.current_step = "Completed" if obj.get("ok", True) else "Failed"
            self.result = "done" if obj.get("ok", True) else "failed"
            if not obj.get("ok", True):
                self.problem = str(obj.get("error") or "mock failure")

    def _feed_codex(self, kind: Any, obj: dict[str, Any]) -> None:
        if kind == "thread.started":
            self.session_id = str(obj.get("thread_id") or obj.get("id") or self.session_id)
            if obj.get("model"):
                self.reported_model = str(obj["model"])
            self.current_step = "Thread started"
            self._emit_event("step", "Codex thread started", actor="coordinator")
        elif kind in ("item.started", "item.completed"):
            item = obj.get("item") or {}
            itype = str(item.get("type") or "")
            done = kind == "item.completed"
            if itype not in ("", "agent_message", "reasoning", "error"):
                self._active = True
            if itype == "command_execution":
                cmd = str(item.get("command") or "").strip()
                self.current_step = f"Running: {cmd[:80]}" if (not done and cmd) else ("Running command" if not done else "Command finished")
                if done:
                    self.metrics["commands"] = self.metrics.get("commands", 0) + 1
                    exit_code = item.get("exit_code")
                    suffix = f" (exit {exit_code})" if exit_code is not None else ""
                    self._emit_event("tool", f"Shell: {cmd[:140] or 'command'}{suffix}", actor="coordinator")
                elif cmd:
                    self._emit_event("tool", f"Shell: {cmd[:140]}", actor="coordinator")
            elif itype in ("collab_tool_call", "spawn_agent", "agent_spawn", "send_input", "wait"):
                sub_id = str(item.get("id") or item.get("receiver_thread_id") or f"sub-{len(self.subagents)+1}")
                role = str(item.get("role") or item.get("task_name") or item.get("tool") or "subagent")
                name = str(item.get("name") or item.get("agent_name") or role)
                brief = _extract_text(item.get("prompt") or item.get("message") or item.get("input") or "", 280) or None
                status_text = str(item.get("status") or ("completed" if done else "active"))
                entry, created = self._upsert_subagent(
                    sub_id,
                    name=name,
                    role=role,
                    state="done" if done else "running",
                    step=brief or status_text,
                    brief=brief,
                    last_message=_extract_text(item.get("output") or item.get("result") or "", 280) or None,
                )
                self.current_step = f"Swarm worker {entry['name']}"
                if not done or created:
                    self._emit_event("assign", brief or f"Spawned {entry['name']} ({role})", actor="coordinator", target=entry["name"])
                if done:
                    out_txt = _extract_text(item.get("output") or item.get("result") or "", 420)
                    self._emit_event("return", out_txt or f"{entry['name']} {status_text}", actor=entry["name"], target="coordinator")
            elif itype == "agent_message":
                text = _extract_text(item.get("text") or item.get("content") or "", 480)
                if text:
                    self._active = True
                    self.final_text = str(item.get("text") or self.final_text)
                    self._emit_event("message", text, actor="coordinator")
            elif itype == "reasoning":
                text = _extract_text(item.get("text") or item.get("summary") or "", 280)
                if text and done:
                    self._emit_event("step", text, actor="coordinator")
            elif itype == "error":
                self.problem = classify_error(item.get("message")) or "codex tool error"
                self._emit_event("error", str(item.get("message") or self.problem), actor="coordinator")
            if done:
                self.metrics["toolCalls"] = self.metrics.get("toolCalls", 0) + 1
        elif kind == "turn.completed":
            self.metrics.update(parse_usage("codex", obj.get("usage") or {}))
            self.current_step = "Completed"
            self.result = "done"

    def _settle_resumed(self, obj: dict[str, Any]) -> None:
        """Sort a result of a resumed session: the answer to our message, or the CLI's own turn."""
        self.result_at = time.monotonic()
        origin = obj.get("origin")
        if not (isinstance(origin, dict) and origin.get("kind") == "task-notification"):
            self.own_turn_only = False
            self._answer = (self.result or "", self.final_text, self.problem, self._active)
        elif self._answer:
            # A notification that came after the answer: the answer stands.
            self.result, self.final_text, self.problem, self._active = self._answer
        else:
            self.own_turn_only = True
            self.final_text = ""

    def _feed_claude(self, kind: Any, obj: dict[str, Any]) -> None:
        new_turn = (kind == "system" and obj.get("subtype") == "init") or (
            kind in ("assistant", "user") and not obj.get("parent_tool_use_id")
        )
        if self.resumed and self.result and new_turn:
            self.result = self.problem = None
            self.own_turn_only = self._active = False
        if kind == "system" and obj.get("subtype") == "init":
            self.session_id = str(obj.get("session_id") or self.session_id)
            if obj.get("model"):
                self.reported_model = str(obj["model"])
            self.current_step = "Initialized"
            self._emit_event("step", "Claude Code session initialized", actor="coordinator")
        elif kind == "assistant":
            parent = obj.get("parent_tool_use_id")
            parent_sub = self.subagents.get(str(parent)) if parent else None
            actor = str(parent_sub["name"]) if parent_sub else "coordinator"
            msg = obj.get("message") or {}
            if msg.get("model"):
                self.reported_model = str(msg["model"])
            # "<synthetic>" marks text that the CLI wrote itself, without asking the model.
            by_main_agent = not parent and msg.get("model") != "<synthetic>"
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if by_main_agent and (btype == "tool_use" or (btype == "text" and str(block.get("text") or "").strip())):
                    self._active = True
                if btype == "tool_use":
                    tname = str(block.get("name") or "tool")
                    tid = str(block.get("id") or f"tool-{self.metrics['toolCalls']+1}")
                    inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                    self.metrics["toolCalls"] = self.metrics.get("toolCalls", 0) + 1
                    if tname in ("Agent", "Task", "Workflow"):
                        label = str(inp.get("description") or inp.get("name") or inp.get("subagent_type") or tname)
                        sub_prompt = _extract_text(inp.get("prompt") or inp.get("task") or "", 480)
                        entry, _ = self._upsert_subagent(
                            tid,
                            name=label[:40],
                            role=str(inp.get("subagent_type") or tname.lower()),
                            state="running",
                            step=label,
                            brief=sub_prompt[:280] or label,
                        )
                        self.current_step = f"Swarm: {label[:60]}"
                        self._emit_event("assign", sub_prompt or label, actor=actor, target=entry["name"])
                    elif parent:
                        detail = _tool_summary(tname, inp)
                        self._upsert_subagent(str(parent), state="running", step=detail)
                        self._emit_event("tool", detail, actor=actor)
                    else:
                        detail = _tool_summary(tname, inp)
                        self.current_step = detail[:90]
                        self._emit_event("tool", detail, actor="coordinator")
                elif btype == "text":
                    text = _extract_text(block.get("text") or "", 480)
                    if text:
                        if parent:
                            first_line = str(block.get("text") or "").strip().splitlines()[0][:120]
                            self._upsert_subagent(str(parent), state="running", step=first_line, last_message=text[:280])
                        self._emit_event("message", text, actor=actor)
        elif kind == "user":
            for block in (obj.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    ref = str(block.get("tool_use_id") or "")
                    if ref in self.subagents:
                        is_err = bool(block.get("is_error"))
                        snippet = _extract_text(block.get("content") or "", 480)
                        entry, _ = self._upsert_subagent(
                            ref,
                            state="failed" if is_err else "done",
                            step=(snippet[:120] if snippet else ("failed" if is_err else "finished")),
                            last_message=snippet[:280] or None,
                        )
                        self._emit_event(
                            "return",
                            snippet or ("Subagent failed" if is_err else "Subagent finished"),
                            actor=entry["name"],
                            target="coordinator",
                        )
        elif kind == "result":
            self.session_id = str(obj.get("session_id") or self.session_id)
            self.metrics.update(parse_usage("claude", obj.get("usage") or {}))
            if isinstance(obj.get("total_cost_usd"), (int, float)):
                self.metrics["costUsd"] = round(float(obj["total_cost_usd"]), 4)
            ok = obj.get("subtype") == "success" and not obj.get("is_error")
            self.final_text = str(obj.get("result") or "")
            self.current_step = "Completed" if ok else "Failed"
            self.result = "done" if ok else "failed"
            if not ok:
                self.problem = classify_error(obj.get("error") or self.final_text) or "claude failure"
            if self.resumed:
                self._settle_resumed(obj)

    def _feed_agy(self, kind: Any, obj: dict[str, Any]) -> None:
        if kind == "init":
            init = obj.get("init") or obj
            self.session_id = str(
                obj.get("conversation_id")
                or obj.get("session_id")
                or init.get("conversation_id")
                or init.get("session_id")
                or self.session_id
            )
            if init.get("model"):
                self.reported_model = str(init["model"])
            self.current_step = "Initialized"
            self._emit_event("step", "Antigravity conversation initialized", actor="coordinator")
        elif kind == "step_update":
            step = obj.get("step_update") or {}
            if step.get("tool_name"):
                self._active = True
            tname = str(step.get("tool_name") or "step")
            state = str(step.get("state") or "")
            idx = str(step.get("step_index") or len(self.subagents) + 1)
            detail = _extract_text(step.get("summary") or step.get("message") or step.get("title") or step.get("role") or "", 280)
            if tname in ("invoke_subagent", "swarm", "run_workflow", "send_message"):
                sub_name = str(step.get("role") or step.get("name") or f"{tname}-{idx}")[:40]
                sub_id = f"agy-{idx}"
                prev_state = (self.subagents.get(sub_id) or {}).get("state")
                entry, created = self._upsert_subagent(
                    sub_id,
                    name=sub_name,
                    role=tname,
                    state="done" if state == "DONE" else "running",
                    step=detail or state or "running",
                    brief=detail or None,
                    last_message=detail if state == "DONE" else None,
                )
                if created:
                    self._emit_event("assign", detail or f"Invoked {sub_name}", actor="coordinator", target=entry["name"])
                elif state == "DONE" and prev_state != "done":
                    self._emit_event("return", detail or f"{sub_name} finished", actor=entry["name"], target="coordinator")
            elif state == "DONE":
                self._emit_event("tool", f"{tname}: {detail}" if detail else tname, actor="coordinator")
            self.current_step = f"{tname} ({state.lower() or 'active'})"
            if state == "DONE":
                self.metrics["toolCalls"] = self.metrics.get("toolCalls", 0) + 1
        elif kind in ("message", "assistant", "text"):
            text = _extract_text(obj.get("text") or obj.get("message") or obj.get("content") or "", 480)
            if text:
                self._active = True
                self._emit_event("message", text, actor=str(obj.get("actor") or "coordinator"))
        elif kind == "result":
            r = obj.get("result") or obj
            self.metrics.update(parse_usage("agy", r.get("usage") or {}))
            ok = r.get("status") == "SUCCESS"
            self.final_text = str(r.get("response") or "")
            self.current_step = "Completed" if ok else "Failed"
            self.result = "done" if ok else "failed"
            if not ok:
                self.problem = classify_error(r.get("error") or self.final_text) or self.problem or "agy failure"


def preflight(provider: str) -> dict[str, Any]:
    """Non-generating readiness check for a provider CLI (zero token spend)."""
    if provider == "mock":
        return {"provider": "mock", "ok": True, "version": "mock-0.1.0", "auth": "offline", "swarmCapable": True}

    binary = shutil.which(provider)
    if not binary:
        return {"provider": provider, "ok": False, "error": f"{provider} binary not found on PATH"}

    def run_cmd(cmd: list[str], timeout: int = 20) -> subprocess.CompletedProcess[str]:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)

    ver_proc = run_cmd([binary, "--version"], timeout=15)
    version = (ver_proc.stdout or ver_proc.stderr).strip().splitlines()[0] if (ver_proc.stdout or ver_proc.stderr).strip() else "unknown"

    if provider == "codex":
        auth = run_cmd([binary, "login", "status"], timeout=15)
        feats = run_cmd([binary, "features", "list"], timeout=15)
        has_v2 = "multi_agent_v2" in feats.stdout
        return {
            "provider": "codex",
            "ok": auth.returncode == 0,
            "version": version,
            "auth": "logged-in" if auth.returncode == 0 else (auth.stderr.strip() or "unauthenticated"),
            "swarmCapable": has_v2,
            "binary": binary,
        }

    if provider == "claude":
        auth = run_cmd([binary, "auth", "status"], timeout=15)
        logged_in = False
        auth_detail = "unauthenticated"
        if auth.returncode == 0:
            try:
                parsed = json.loads(auth.stdout)
                logged_in = bool(parsed.get("loggedIn"))
                auth_detail = "logged-in" if logged_in else "not logged in"
            except ValueError:
                logged_in = True
                auth_detail = "ok"
        return {
            "provider": "claude",
            "ok": logged_in,
            "version": version,
            "auth": auth_detail,
            "swarmCapable": True,
            "binary": binary,
        }

    if provider == "agy":
        models = run_cmd([binary, "models"], timeout=20)
        ok = models.returncode == 0 and bool(models.stdout.strip())
        return {
            "provider": "agy",
            "ok": ok,
            "version": version,
            "auth": "logged-in" if ok else (models.stderr.strip() or "models unavailable"),
            "swarmCapable": True,
            "binary": binary,
        }

    return {"provider": provider, "ok": False, "error": f"Unsupported provider {provider}"}
