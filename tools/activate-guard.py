#!/usr/bin/env python3
"""Governance activation from the reviewed checkout. Default is read-only."""

import argparse
import ast
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from orch.config import config_path, data_dir, load_config, workspace_root
from orch.guard import Policy, Refused, check_lock, policy, policy_path, read_lock, read_policy, validate_policy


def wake_templates(leads: Path) -> dict:
    """Extract only literals from the local scheduler. Never import or execute it."""
    tree = ast.parse((leads / "lead-wake.py").read_text(encoding="utf-8"))
    areas = [p.parent.name for p in leads.glob("*/lead-run.txt") if (p.parent / "runs.txt").is_file()]
    if len(areas) != 1:
        raise Refused("Expected one registered wake directory")
    templates = {"area": areas[0]}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "news.append":
            value, = node.args
            if not isinstance(value, ast.JoinedStr):
                raise Refused("Unexpected wake entry")
            fields = [v for v in value.values if isinstance(v, ast.FormattedValue)]
            if len(fields) == 4:
                key, names = "run", iter(("{id}", "{status}", "{time}", "{title}"))
            elif len(fields) == 1:
                key, names = "inbox", iter(("{path}",))
            else:
                raise Refused("Unexpected wake fields")
            if key in templates:
                raise Refused("Duplicate wake entry")
            templates[key] = "".join(v.value if isinstance(v, ast.Constant) else next(names) for v in value.values)
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "text":
            parts = []
            expr = node.value
            while isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
                parts.insert(0, expr.right)
                expr = expr.left
            if not isinstance(expr, ast.JoinedStr) or "header" in templates:
                raise Refused("Unexpected wake header")
            prefix, clock, suffix = expr.values
            news, before, brief, after = parts
            if (not isinstance(clock, ast.FormattedValue) or not isinstance(clock.format_spec, ast.JoinedStr)
                    or [v.value for v in clock.format_spec.values] != ["%H:%M"]
                    or not isinstance(news, ast.IfExp) or ast.unparse(brief) != "str(L / 'BRIEF.md')"):
                raise Refused("Unexpected wake format")
            templates["header"] = prefix.value + "{time}" + suffix.value.removesuffix("\n")
            templates["hourly"] = news.orelse.value
            templates["footer"] = before.value.removeprefix("\n") + "{brief}" + after.value
    return templates


def candidate_policy(settings: Policy) -> dict:
    lock = read_lock(settings)
    if not lock or len(lock["signatures"]) != 4:
        raise Refused("Expected a lock with four signatures")
    skill = Path.home() / ".codex/skills/foliage-orch/SKILL.md"
    quoted = re.findall(r"(?m)(?:^[ \t]*> [^\n]+(?:\n|$))+", skill.read_text(encoding="utf-8"))
    if len(quoted) != 1:
        raise Refused("Expected one canonical skill paragraph")
    paragraph = " ".join(re.sub(r"(?m)^[ \t]*> ", "", quoted[0]).split())
    # Rev 2.2 scopes product work to phases after setup, excluding
    # architecture and web. Refuse a changed layout on initial enrollment.
    repos = {repo for item in lock["items"] if item["phase"] > 0 for repo in item["repos"]}
    repos -= {"architecture", "web"}
    if len(repos) != 5:
        raise Refused("Unexpected guarded repository scope")
    rules = {
        "expectedPlanSha256": lock["planSha256"], "expectedItemsSha256": lock["itemsSha256"],
        "signers": sorted(lock["signatures"]), "requiredParagraph": paragraph,
        "guardedRepos": sorted(repos), "wakeTemplates": wake_templates(settings.leads),
    }
    validate_policy(rules)
    if not check_lock(settings, lock, rules):
        raise Refused("Expected the active sealed plan")
    path = policy_path()
    if path.resolve().is_relative_to(ROOT):
        raise Refused("Keep guard policy outside the reviewed checkout")
    if path.exists() or path.is_symlink():
        if read_policy() != rules:
            raise Refused("Installed guard policy disagrees with local sources")
        if path.stat().st_mode & 0o077:
            raise Refused("Guard policy must be private")
    return rules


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
        if stripped.startswith(target):
            pin = "-f sha=$SHA " if engine else '--match-head-commit "$sha" '
            if pin not in line:
                raise Refused("Merge command is no longer pinned")
            count += 1
            if not output or output[-1].strip() != check:
                output.append(line[:len(line) - len(stripped)] + check + "\n")
        output.append(line)
    if count != (2 if engine else 1):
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


def install(path: Path, text: str, *, enroll: bool = False) -> None:
    if path.exists() and path.read_bytes() == text.encode("utf-8"):
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as fh:
        tmp = Path(fh.name)
        fh.write(text)
    try:
        if path.suffix == ".sh":
            tmp.chmod(path.stat().st_mode & 0o777)
        if enroll:
            # Atomic first enrollment only. Never replace an existing trust anchor.
            os.link(tmp, path)
        else:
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
    rules = candidate_policy(settings)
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
        lead: patch_helper(lead.read_bytes().decode("utf-8"), False),
        engine: patch_helper(engine.read_bytes().decode("utf-8"), True),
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
    if not policy_path().exists():
        install(policy_path(), json.dumps(rules, indent=2) + "\n", enroll=True)
    if read_policy() != rules:
        raise Refused("Guard policy changed during activation")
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
