#!/usr/bin/env python3
"""Workspace PreToolUse / BeforeTool hook. Exit 2 blocks in both clients."""

import json
from pathlib import Path
import re
import shlex
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orch.guard import Refused, allowed_item, policy, verified_lock


def check(event: dict) -> None:
    settings = policy()
    workspace = settings.leads.resolve().parents[1]
    cwd = Path(event["cwd"])
    if not cwd.resolve().is_relative_to(workspace):
        return
    if not settings.required:
        raise Refused("Session guard requires a configured lock")
    lock = verified_lock(settings)
    if not lock:
        return
    tool = event["tool_name"]
    if tool not in ("Bash", "run_shell_command"):
        if re.search(r"merge|push|update_ref|create_commit", tool, re.I):
            raise Refused("Use the guarded workspace workflow")
        return
    command = event["tool_input"]["command"]
    words = shlex.split(command)
    if not words:
        return
    if not re.search(r"[;&|<>$()`\\\n]", command):
        helper = (cwd / words[0]).resolve()
        if helper == settings.leads / "lead-merge.sh" or (
            helper.match("*-engine/tools/lanes/merge-pr.sh") and helper.parents[3] == workspace
        ):
            if '"$HOME/.local/bin/orch" merge-check ' in helper.read_text():
                return
    # Deny compound commands containing publication operations too. Raw
    # merge commands have no evidence of review. Only the patched helpers
    # perform them, after checking the actual PR and its immutable head.
    if not re.search(r"\b(push|merge|send-pack|receive-pack)\b|git/refs|mergePullRequest", " ".join(words), re.I):
        return
    if not re.fullmatch(r"ORCH_ITEM=[\w-]+\s+git (?:-C [./\w-]+ )?push (?:-u )?origin HEAD:(?:refs/heads/)?orch/[\w./-]+",
                        command.strip()):
        raise Refused("Use a guarded merge helper or a single item-tagged orch branch push")
    if words[2] == "-C":
        cwd /= words[3]
    repo = cwd.resolve()
    if repo.parent != workspace:
        raise Refused("Push must target a workspace repository")
    allowed_item(lock, words[0].split("=", 1)[1], repo.name)


if __name__ == "__main__":
    try:
        check(json.load(sys.stdin))
    except Exception:
        print("Workspace guard refused action. Check the lock, item tag and guarded workflow.", file=sys.stderr)
        sys.exit(2)
