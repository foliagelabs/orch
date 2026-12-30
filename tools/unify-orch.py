#!/usr/bin/env python3
"""Check local orch launchers, project paths and keep lists. Read-only unless --apply."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from orch import guard
from orch.config import config_path, data_dir, expand_path, load_config, tilde
from orch.store import FINISHED_STATUSES
from orch.prune import KEEP_REASON, keep_patterns, kept


def missing_paths(mapping):
    for key in mapping:
        path = expand_path(key)
        if not path.is_absolute() or "$" in str(path):
            raise ValueError("Unresolved project path. Check project_map before applying.")
        try:
            path.stat()
        except FileNotFoundError:
            yield key


def merge_lists(original, sources):
    """Append new lines verbatim, including comments and distinct notes on a shared name."""
    seen = set(original.splitlines())
    for source in sources:
        for line in source.splitlines(keepends=True):
            body = line.rstrip("\r\n")
            if body not in seen:
                if original and not original.endswith(("\r", "\n")):
                    original += "\n"
                original += line
                seen.add(body)
    return original


def prove_keeps(texts, expected):
    """Exercise the real CLI in a scratch store, even for absent and remote names."""
    actual = set().union(*(keep_patterns(text) for text in texts))
    if not expected <= actual:
        raise ValueError("Merged list lost keep patterns")
    workspaces = data_dir() / "workspaces"
    candidates = workspaces.iterdir() if workspaces.exists() else []
    names = {p.name for p in candidates if p.is_dir() and kept(p.name, expected)}
    print(f"Keep patterns: {len(expected)}, matching local workspaces: {len(names)}")
    # One probe per literal or fragment, even if a matching clone has already gone.
    for pattern in expected:
        probe = pattern.replace("*", "sample")
        if probe in (".", "..") or "/" in probe:
            raise ValueError("Invalid workspace name")
        names.add(probe)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        files = []
        for i, text in enumerate(texts):
            path = root / f"keep-{i}"
            path.write_text(text, encoding="utf-8")
            files.append(str(path))
        (root / "config.json").write_text(json.dumps({"keep_files": files}))
        for name in names:
            (root / "workspaces" / name).mkdir(parents=True)
        env = dict(os.environ, ORCH_HOME=directory, ORCH_CONFIG_DIR=directory)
        cmd = [sys.executable, "-IB", str(ROOT / "bin/orch"), "prune", "--all-finished",
               "--force", "--dry-run", "--json"]
        report = json.loads(subprocess.check_output(cmd, env=env, text=True))
        protected = {row["runId"] for row in report["skipped"] if row["reason"] == KEEP_REASON}
        if not report["dryRun"] or report["pruned"] or protected != names:
            raise ValueError("Dry run did not protect every kept workspace")
        print(f"prune --dry-run verified {len(names)} workspace names (including probes)")


def plan_keeps(cfg, target, sources):
    paths = [expand_path(p) for p in cfg.get("keep_files", [])]
    if sources and not target:
        raise ValueError("--merge-from requires --keep-file")
    if not paths and not target:
        print("No keep list configured. Supply --keep-file before applying.")
        return {}, {}
    inputs = {p: p.read_bytes().decode("utf-8") for p in [*paths, *sources]}
    changes = {}
    if target:
        if target.is_symlink():
            raise ValueError("Resolve the keep file symlink first")
        original = target.read_bytes().decode("utf-8") if target.exists() else ""
        inputs[target] = original
        merged = merge_lists(original, [inputs[p] for p in sources])
        if not target.exists() or merged != original:
            changes[target] = merged
        # Other, unrelated keep files must remain in effect.
        paths = [target, *(p for p in paths if p != target and p not in sources)]
        cfg["keep_files"] = [str(p) for p in paths]
    expected = set().union(*(keep_patterns(text) for text in inputs.values()))
    prove_keeps([changes.get(p, inputs[p]) for p in paths], expected)
    return changes, inputs


def remote_launcher(path, binary):
    """Retire remote control explicitly. Never turn a remote dispatch into a local one."""
    if path.suffix == ".sh":
        return f"""#!/bin/sh
case "$1" in
  sync-usage|status) exec {shlex.quote(str(binary))} "$@" ;;
  *) echo 'Remote control retired. Use the guarded local CLI.' >&2; exit 2 ;;
esac
"""
    return f"""#!/usr/bin/env python3
import os
import sys
if sys.argv[1:2] not in (["sync-usage"], ["status"]):
    sys.exit("Remote control retired. Use the guarded local CLI.")
os.execv({str(binary)!r}, [{str(binary)!r}, *sys.argv[1:]])
"""


def plan_entries(local, remote):
    binary = ROOT / "bin/orch"
    if not os.access(binary, os.X_OK) or binary.is_symlink() or not (ROOT / "orch/guard.py").is_file():
        raise ValueError("Expected a guarded source checkout")
    found = {Path(d or ".").absolute() / "orch" for d in os.get_exec_path()}
    found = {p for p in found if p.is_file() and os.access(p, os.X_OK)}
    if not found:
        raise ValueError("orch missing from PATH")
    changes = {}
    for path in sorted(found | set(local) | set(remote)):
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError(f"Missing launcher: {tilde(path)}")
        if path in remote:
            if path in found or path in local or path.resolve() == binary:
                raise ValueError("Remote launcher overlaps the local installation")
            replacement = remote_launcher(path, binary)
            same = not path.is_symlink() and path.read_text() == replacement
        else:
            replacement = binary
            same = path.resolve() == binary
            if not same and path not in local:
                print(f"Divergent PATH launcher: {tilde(path)} -> {tilde(path.resolve())}")
                raise ValueError("List divergent PATH launchers explicitly with --entry")
            if not same and (path.resolve().parents[1] / "orch/hosts.py").exists():
                raise ValueError("Use --remote-entry for a host-enabled copy")
        print(f"{tilde(path)}: {'canonical' if same else 'divergent'} -> {tilde(binary)}")
        if not same:
            if path.name != "orch" and not (path in remote and path.suffix == ".sh"):
                raise ValueError("Expected an orch launcher or a remote shell wrapper")
            changes[path] = replacement
    return changes


def install(path, value, launcher=False):
    """Replace one file atomically. Leave old checkouts and open file handles intact."""
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        tmp = Path(folder) / "new"
        if isinstance(value, Path):
            tmp.symlink_to(value)
        else:
            tmp.write_bytes(value.encode("utf-8"))
            tmp.chmod(0o700 if launcher else 0o600)
        tmp.replace(path)


def require_quiet(conn):
    for status, gate in conn.execute("SELECT status, gate_json FROM runs"):
        if status not in FINISHED_STATUSES or json.loads(gate).get("status") == "running":
            raise ValueError("Wait for active runs and gates to finish")


def absolute(value):
    return expand_path(value).absolute()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--entry", type=absolute, action="append", default=[], help="Additional local bin/orch")
    parser.add_argument("--remote-entry", type=absolute, action="append", default=[], help="Old SSH launcher or wrapper")
    parser.add_argument("--retire-remote", action="store_true", help="Acknowledge retirement of SSH control")
    parser.add_argument("--keep-file", type=absolute, help="Unified destination")
    parser.add_argument("--merge-from", type=absolute, action="append", default=[], help="Additional list to import")
    args = parser.parse_args(argv)
    if args.apply and (os.environ.get("ORCH_RUN_ID") or ROOT.is_relative_to(data_dir() / "workspaces")):
        raise ValueError("Apply from the canonical installation outside workers")
    path = config_path()
    if path.is_symlink():
        raise ValueError("Resolve the config symlink first")
    load_config()
    raw = path.read_bytes()
    cfg = json.loads(raw, object_pairs_hook=guard._unique)
    mapping = cfg.get("project_map") or {}
    dead = list(missing_paths(mapping))
    for key in dead:
        print(f"Missing project: {tilde(key)}")
        del mapping[key]
    print(f"Missing projects: {len(dead)}, retained: {len(mapping)}")
    changes, inputs = plan_keeps(cfg, args.keep_file, args.merge_from)
    if path in inputs or {path, *inputs}.intersection([ROOT / "bin/orch", *args.entry, *args.remote_entry]):
        raise ValueError("Config, keep files and launchers must be separate")
    entries = plan_entries(args.entry, args.remote_entry)
    if args.remote_entry:
        print("SSH dispatch, control and refresh will stop. Only local status and usage forwarding remain.")
    db = data_dir() / "state.db"
    if not args.apply:
        try:
            if not guard.verified_lock(guard.policy()):
                raise ValueError("Local guard inactive")
        except ValueError as exc:
            print(f"Guard not ready: {exc}")
        # Avoid creating WAL sidecars in read-only preflight. Apply always
        # rechecks live state under a write reservation.
        if db.with_name("state.db-wal").exists():
            print("Live WAL present. Quiet window unconfirmed.")
        else:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
                try:
                    require_quiet(conn)
                except ValueError as exc:
                    print(exc)
        print("Preflight only. No installation changes.")
        return
    if not inputs:
        raise ValueError("Supply --keep-file or configure keep_files")
    if args.remote_entry and not args.retire_remote:
        raise ValueError("Review SSH dependencies and specify --retire-remote to retire them")
    if not guard.verified_lock(guard.policy()):
        raise ValueError("Activate and verify the local guard before applying")
    if cfg != json.loads(raw):
        changes[path] = json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"
    with closing(sqlite3.connect(db.as_uri() + "?mode=rw", uri=True, timeout=2)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        require_quiet(conn)
        if list(missing_paths(json.loads(raw).get("project_map") or {})) != dead:
            raise ValueError("Project paths changed during preflight")
        if path.is_symlink() or path.read_bytes() != raw:
            raise ValueError("Config changed during preflight")
        for source, text in inputs.items():
            if source.exists() and source.read_bytes() != text.encode("utf-8"):
                raise ValueError("Keep lists changed during preflight")
            if not source.exists() and source not in changes:
                raise ValueError("Keep file missing after preflight")
        for dest, value in changes.items():
            install(dest, value)
        for dest, value in entries.items():
            install(dest, value, launcher=True)
        if plan_entries(args.entry, args.remote_entry):
            raise ValueError("Launcher verification failed")
        if json.loads(path.read_bytes()) != cfg:
            raise ValueError("Config verification failed")
        plan_keeps(load_config(), None, [])
    print(f"Applied {len(changes) + len(entries)} file changes. Removed {len(dead)} missing projects.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        sys.exit(f"Unification failed: {exc}")
