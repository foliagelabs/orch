"""Deterministic offline mock worker for testing solo agents and multi-agent swarms at $0 spend."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time


def emit(obj: dict) -> None:
    print(json.dumps(obj), flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--mode", choices=("solo", "swarm"), default="swarm")
    ap.add_argument("--simulate", default="claude")
    ap.add_argument("--duration", type=float, default=1.2)
    ap.add_argument("--prompt", default="")
    ap.add_argument("--resume", default="")
    args = ap.parse_args()

    session_id = args.resume or f"mock-{args.simulate}-{args.run_id[-8:]}"
    emit(
        {
            "type": "init",
            "session_id": session_id,
            "model": f"mock-{args.simulate}",
            "step": "Resumed session" if args.resume else f"Starting {args.mode} ({args.simulate})",
        }
    )

    step_delay = max(0.05, args.duration / 4.0)
    cwd = Path.cwd()

    if args.mode == "swarm":
        workers = [
            ("w-1", "researcher", "explorer", "Scanning repo boundaries and tests"),
            ("w-2", "implementer", "coder", "Drafting isolated changes"),
            ("w-3", "verifier", "reviewer", "Checking edge cases and diff"),
        ]
        for wid, name, role, step in workers:
            emit({"type": "subagent", "id": wid, "name": name, "role": role, "state": "running", "step": step, "brief": f"{name}: {step}"})
        time.sleep(step_delay)
        emit({"type": "step", "step": f"Coordinating {len(workers)} {args.simulate} swarm subagents"})
        emit({"type": "message", "actor": "researcher", "target": "coordinator", "message": "Found 3 target modules and confirmed clean boundaries."})
        emit({"type": "subagent", "id": "w-1", "name": "researcher", "role": "explorer", "state": "done", "step": "Mapped 3 target modules"})
        time.sleep(step_delay)
        if "FAIL_MOCK" in args.prompt:
            emit({"type": "subagent", "id": "w-2", "name": "implementer", "role": "coder", "state": "failed", "step": "Simulated failure requested"})
            emit({"type": "result", "ok": False, "error": "simulated failure", "summary": "Simulated failure"})
            return 1
        marker = cwd / ".orch-mock-output.txt"
        marker.write_text(f"run={args.run_id}\nmode={args.mode}\nsim={args.simulate}\nprompt={args.prompt}\n")
        emit({"type": "message", "actor": "implementer", "target": "coordinator", "message": "Wrote .orch-mock-output.txt and handed off to verifier."})
        emit({"type": "subagent", "id": "w-2", "name": "implementer", "role": "coder", "state": "done", "step": "Wrote .orch-mock-output.txt"})
        time.sleep(step_delay)
        emit({"type": "subagent", "id": "w-3", "name": "verifier", "role": "reviewer", "state": "done", "step": "Verified diff clean"})
    else:
        emit({"type": "step", "step": f"Running single-agent {args.simulate} pass"})
        time.sleep(step_delay)
        if "FAIL_MOCK" in args.prompt:
            emit({"type": "result", "ok": False, "error": "simulated failure", "summary": "Simulated failure"})
            return 1
        marker = cwd / ".orch-mock-output.txt"
        marker.write_text(f"run={args.run_id}\nmode=solo\nsim={args.simulate}\nprompt={args.prompt}\n")
        time.sleep(step_delay)

    emit(
        {
            "type": "result",
            "ok": True,
            "summary": f"Offline {args.mode} ({args.simulate}) finished cleanly ({'steered' if args.resume else 'initial pass'}).",
            "usage": {"input_tokens": 2400, "cache_read_tokens": 1200, "output_tokens": 640, "thinking_tokens": 310},
            "cost_usd": 0.0,
        }
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
