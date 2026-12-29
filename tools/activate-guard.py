#!/usr/bin/env python3
"""Governance activation from the reviewed checkout. Default is read-only."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import shlex
import sqlite3
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from orch.config import config_path, data_dir, load_config, workspace_root
from orch.guard import Refused, policy, verified_lock


def patch_helper(source: str, engine: bool) -> str:
    """Only accept the inspected merge shapes. Preserve all CI and SHA checks."""
    target = "gh api -X PUT $R/pulls/$N/merge " if engine else 'gh pr merge "$pr" '
    args = '--repo "${R#repos/}" --pr "$N" --tested-head "$SHA"' if engine else (
        '--repo "foliagelabs/$repo" --pr "$pr" --tested-head "$sha"'
    )
    check = (
        '"$HOME/.local/bin/orch" merge-check ' + args +
        ' --head "${ORCH_REVIEWED_HEAD:-}" --maker "${ORCH_MAKER_FAMILY:-}" --reviewer "${ORCH_REVIEWER_FAMILY:-}" || exit 3'
    )
    lines = source.splitlines(keepends=True)
    output = []
    count = 0
    for line in lines:
        stripped = line.lstrip()
        if not engine and stripped.startswith('{ cat "$body";') and "Co-Authored-By:" in line:
            line = 'cat "$body" > "$R/reports/leads/$area/last-merge-body.md"\n'
        if stripped.startswith(target):
            pin = "-f sha=$SHA " if engine else '--match-head-commit "$sha" '
            if pin not in line:
                raise Refused("Merge command is no longer pinned")
            count += 1
            if not output or output[-1].strip() != check:
                output.append(line[:len(line) - len(stripped)] + check + "\n")
        output.append(line)
    if count != (2 if engine else 1) or (not engine and any("Co-Authored-By:" in x for x in output)):
        raise Refused("Unexpected merge helper revision")
    return "".join(output)


def hook_settings(path: Path, event: str) -> str:
    data = json.loads(path.read_text()) if path.exists() else {}
    hooks = data.setdefault("hooks", {}).setdefault(event, [])
    command = "python3 -I " + shlex.quote(str(ROOT / "tools/session-guard.py")) + " || exit 2"
    entry = {"matcher": ".*", "hooks": [{"type": "command", "command": command}]}
    if entry not in hooks:
        hooks.append(entry)
    return json.dumps(data, indent=2) + "\n"


def install(path: Path, text: str) -> None:
    if path.exists() and path.read_text() == text:
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as fh:
        tmp = Path(fh.name)
        fh.write(text)
    try:
        if path.suffix == ".sh":
            tmp.chmod(path.stat().st_mode & 0o777)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def check_quiet(db: Path) -> None:
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        active = conn.execute("SELECT 1 FROM runs WHERE status IN ('running','starting','queued','pending') LIMIT 1")
        if active.fetchone():
            raise Refused("Wait for active runs before activating")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--activate", action="store_true")
    args = parser.parse_args()
    settings = policy()
    lock = verified_lock(settings)
    if not lock:
        raise Refused("Expected the active sealed plan")
    workspace = workspace_root()
    if settings.leads.resolve() != workspace / "reports/leads":
        raise Refused("Workspace and lock directories disagree")
    lead = settings.leads / "lead-merge.sh"
    engines = list(workspace.glob("*-engine/tools/lanes/merge-pr.sh"))
    if len(engines) != 1:
        raise Refused("Expected exactly one engine merge helper")
    engine = engines[0]
    cfg = json.loads(config_path().read_text())
    load_config()
    old = cfg.get("dispatch_guard", {})
    cfg["dispatch_guard"] = dict(old if isinstance(old, dict) else {"script": old}, leads_dir=str(settings.leads))
    gemini = Path.home() / ".gemini/settings.json"
    claude = workspace / ".claude/settings.json"
    changes = {
        config_path(): json.dumps(cfg, indent=2) + "\n",
        lead: patch_helper(lead.read_text(), False),
        engine: patch_helper(engine.read_text(), True),
        claude: hook_settings(claude, "PreToolUse"),
        gemini: hook_settings(gemini, "BeforeTool"),
    }
    if any(p.is_symlink() for p in changes):
        raise Refused("Resolve symlinked settings or helper files before activating")
    if not args.activate:
        print("Seal and helper preflight passed. No files changed.")
        return
    if os.environ.get("ORCH_RUN_ID") or ROOT != workspace / "orch":
        raise Refused("Run outside workers from the approved workspace checkout")
    binary = Path.home() / ".local/bin/orch"
    if binary.resolve() != ROOT / "bin/orch":
        raise Refused("PATH installation must point to this reviewed checkout")
    check_quiet(data_dir() / "state.db")
    for path, text in changes.items():
        install(path, text)
    print("Guard active. Reload both hook clients and restart the orch MCP server.")


if __name__ == "__main__":
    try:
        main()
    except Refused as exc:
        sys.exit(str(exc))
    except Exception:
        sys.exit("Guard installation failed. Check files, settings and state database.")
