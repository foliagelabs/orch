"""Command-line interface for orch, the local multi-LLM Agents & Swarms orchestrator."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time

from . import __version__, hosts
from .board import create_server, is_loopback_host
from .clients import PROVIDERS, REAL_PROVIDERS, preflight
from .config import (
    ConfigError,
    config_path,
    parse_size,
    set_host_enabled,
    setting,
    starter_config,
    tilde,
    write_starter_config,
)
from .doctor import format_checks, run_checks, summarize
from .mcp_server import serve_stdio
from .prune import DEFAULT_OLDER_THAN_DAYS, format_report, parse_statuses, prune_workspaces
from .push import push_to_dashboard, push_usage_to_dashboard
from .store import Store
from .usage_sync import sync_usage_to_dashboard
from .webhook import InsecureWebhook, WebhookNotConfigured, resolve_webhook
from .workspace import resolve_repo_path


def render_terminal_table(snapshot: dict) -> str:
    totals = snapshot["totals"]
    lines = [
        f"orch · Agents & Swarms   "
        f"[active: {totals['active']} | swarms: {totals['swarms']} | total: {totals['runs']} | hosts: {totals['hosts']}]",
        "=" * 92,
    ]
    groups = snapshot["groups"]
    if not groups:
        lines.append("No agent or swarm runs recorded yet. Try: orch dispatch ...")
        return "\n".join(lines)
    for grp in groups:
        tag = " (this machine)" if (
            grp["operator"] == snapshot["localOperator"] and grp["host"] == snapshot["localHost"]
        ) else ""
        machine = grp.get("machine") or {}
        if machine.get("reachable") is False:
            tag = f"  UNREACHABLE, last contact {hosts.ago(machine['lastContact'])}: {machine['error']}"
        elif machine:
            tag = f"  last contact {hosts.ago(machine['lastContact'])}"
        lines.append(f"\n@{grp['operator']} · {grp['host']}{tag}  ({grp['activeCount']} active)")
        lines.append("-" * 92)
        for r in grp["runs"]:
            elapsed = f"{int(r['metrics'].get('elapsedSec', 0))}s"
            gate = f" gate:{r['gate']['status']}" if r.get("gate", {}).get("status") else ""
            lines.append(
                f"  [{r['status']:<9}] {r['provider']:<7} {r['mode']:<5}  {r['repo']:<14}  "
                f"{r['title'][:30]:<30}  {elapsed:>5}{gate}"
            )
            lines.append(f"      id={r['runId']}  step={r['currentStep'] or r['error'] or '-'}")
            where = _machine_line(r.get("machine"), r["status"])
            if where:
                lines.append(f"      {where}")
            for sub in r.get("subagents") or []:
                lines.append(f"        └─ [{sub.get('state','?'):<7}] {sub.get('name','worker')}: {sub.get('step','')}")
            drill = r.get("drillIn") or {}
            if drill.get("command"):
                lines.append(f"      drill-in: {drill['command']}" + (f"  |  {drill['url']}" if drill.get("url") else ""))
    return "\n".join(lines)


def _machine_line(machine: dict | None, status: str) -> str:
    """One plain sentence when a run on another machine is in a state worth knowing."""
    if not machine:
        return ""
    name = machine["name"]
    if status in ("starting", "running"):
        if machine.get("cancelRequested"):
            return f"on {name}: the cancel is saved and is sent when the machine answers"
        if machine["reachable"] is False:
            return f"on {name}: last known state, the run may go on there"
        return f"on {name}" + ("" if machine["confirmed"] else ": not confirmed yet")
    if machine["pulled"]:
        return f"on {name}: branch pulled"
    if not machine["confirmed"]:
        return f"on {name}: never started there"
    return f"on {name}: branch not pulled yet" + (f" ({machine['pullError']})" if machine.get("pullError") else "")


def wait_for_runs(store: Store, run_ids: list[str], timeout_sec: float = 60.0) -> list[dict]:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        runs = [store.get_run(rid) for rid in run_ids]
        if all(r and r["status"] not in ("starting", "running") for r in runs):
            return [r for r in runs if r]
        time.sleep(0.15)
    return [r for rid in run_ids if (r := store.get_run(rid))]


def _self_argv() -> list[str]:
    """How to re-invoke orch (source checkout script, installed entry point, or -m)."""
    script = Path(__file__).resolve().parent.parent / "bin" / "orch"
    if script.is_file():
        return [str(script)]
    found = shutil.which("orch")
    return [found] if found else [sys.executable, "-m", "orch"]


def _default_init_provider() -> str:
    return next((p for p in REAL_PROVIDERS if shutil.which(p)), "mock")


def _default_front_door() -> str:
    """tmux front door: configured default provider's CLI if installed, else first installed CLI, else bash."""
    preferred = setting("default_provider", None)
    candidates = ([preferred] if preferred in REAL_PROVIDERS else []) + list(REAL_PROVIDERS)
    return next((p for p in candidates if shutil.which(p)), "bash")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="orch",
        description="Local orchestrator for Claude Code, Codex, and Antigravity agents and native swarms.",
    )
    ap.add_argument("--version", action="version", version=f"orch {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="<command>")

    p_init = sub.add_parser("init", help="Write a documented starter config (~/.config/orch/config.json)")
    p_init.add_argument("--workspace-root", help="Directory containing your git repos (default: current directory)")
    p_init.add_argument("--provider", choices=PROVIDERS, help="Default provider (default: first installed CLI, else mock)")
    p_init.add_argument("--status-url", default="", help="Optional status webhook base URL")
    p_init.add_argument("--force", action="store_true", help="Overwrite an existing config")
    p_init.add_argument("--print", dest="print_only", action="store_true", help="Print the config instead of writing it")

    p_doc = sub.add_parser("doctor", help="Check Python, git, disk, containment, config, and provider CLIs")
    p_doc.add_argument("--auth", action="store_true", help="Also check provider logins (zero tokens, slower)")
    p_doc.add_argument("--json", action="store_true")

    p_pre = sub.add_parser("preflight", help="Check installed CLI logins without spending tokens")
    p_pre.add_argument("providers", nargs="*", choices=PROVIDERS)
    p_pre.add_argument("--json", action="store_true")

    p_disp = sub.add_parser("dispatch", help="Launch an isolated solo agent or native swarm")
    p_disp.add_argument("--repo", required=True, help="Repo name under the workspace root, or a path")
    p_disp.add_argument("--provider", choices=PROVIDERS, help="Defaults to default_provider from config")
    p_disp.add_argument("--title", required=True)
    p_disp.add_argument("--prompt", required=True)
    p_disp.add_argument("--mode", choices=("solo", "swarm"), default="swarm")
    p_disp.add_argument("--isolation", choices=("dev", "strict"), default="dev")
    p_disp.add_argument("--model")
    p_disp.add_argument("--effort")
    p_disp.add_argument("--max-subagents", type=int, default=4)
    p_disp.add_argument("--timeout", type=int, default=2400, help="Seconds before the run is stopped (default: 2400)")
    p_disp.add_argument("--yolo", action="store_true", help="Bypass the provider CLI's approvals/sandbox (use with care)")
    p_disp.add_argument("--claude-teams", action="store_true")
    p_disp.add_argument("--operator")
    p_disp.add_argument(
        "--host",
        help="Run on this configured machine, or `auto` / `local` (without configured hosts: a label for the board)",
    )
    p_disp.add_argument("--dispatched-by", help="Orchestrator label shown on the board (e.g. 'Claude Code')")
    p_disp.add_argument("--simulate", choices=REAL_PROVIDERS, help="With --provider mock: which CLI's stream to imitate")
    p_disp.add_argument("--mock-duration", type=float, default=1.2)
    p_disp.add_argument("--push", action="store_true", help="Stream status snapshots to the ORCH_STATUS_URL webhook")
    p_disp.add_argument("--wait", action="store_true")
    p_disp.add_argument("--json", action="store_true")

    p_st = sub.add_parser("status", help="Show active & recent agents/swarms grouped by operator and host")
    p_st.add_argument("--json", action="store_true")
    p_st.add_argument("--limit", type=int, default=50)

    p_watch = sub.add_parser("watch", help="Live terminal monitor for agents & swarms")
    p_watch.add_argument("--interval", type=float, default=1.5)

    p_ins = sub.add_parser("inspect", help="Inspect a run's summary, git diffstat, and events")
    p_ins.add_argument("run_id")

    p_steer = sub.add_parser("steer", help="Send a follow-up prompt to a finished/paused run")
    p_steer.add_argument("run_id")
    p_steer.add_argument("message")

    p_ver = sub.add_parser("verify", help="Run the workspace's tools/gate.sh under the local build lock")
    p_ver.add_argument("run_id")
    p_ver.add_argument("--host", help="Run the check on this configured machine instead")
    p_ver.add_argument("--command", dest="verify_cmd", nargs="+", help="Optional override verification command")

    p_hosts = sub.add_parser("hosts", help="Other machines orch may use over ssh: list, set up, enable, disable")
    p_hosts.add_argument("action", nargs="?", choices=("list", "setup", "enable", "disable"), default="list")
    p_hosts.add_argument("name", nargs="?", help="Host name from config.json")
    p_hosts.add_argument("--json", action="store_true")

    p_pull = sub.add_parser("pull", help="Fetch a finished remote run's branch into the usual local workspace")
    p_pull.add_argument("run_id")
    p_pull.add_argument(
        "--files", action="append", default=[], metavar="PATH", help="Also copy git-ignored results under PATH (repeatable)"
    )
    p_pull.add_argument(
        "--max-size", default=hosts.DEFAULT_FILES_LIMIT, help=f"Refuse --files above this size (default: {hosts.DEFAULT_FILES_LIMIT})"
    )
    p_pull.add_argument("--json", action="store_true")

    p_exec = sub.add_parser(
        "exec",
        help="Run a command on one commit in a clean clone on another machine",
        usage="orch exec --host NAME --repo R [--commit C] [--timeout SEC] -- COMMAND ...",
    )
    p_exec.add_argument("--host", required=True)
    p_exec.add_argument("--repo", required=True, help="Repo name under the workspace root, or a path")
    p_exec.add_argument("--commit", default="HEAD", help="Commit, branch or tag of the local repo (default: HEAD)")
    p_exec.add_argument("--timeout", type=int, default=7200, help="Seconds before the command is stopped (default: 7200)")

    p_can = sub.add_parser("cancel", help="Stop an active agent or swarm cleanly")
    p_can.add_argument("run_id")

    p_prune = sub.add_parser("prune", help="Delete finished runs' isolated workspaces to reclaim disk")
    p_prune.add_argument(
        "--older-than-days",
        type=float,
        default=DEFAULT_OLDER_THAN_DAYS,
        help=f"Only runs that finished at least this long ago (default: {DEFAULT_OLDER_THAN_DAYS:g})",
    )
    p_prune.add_argument("--status", help="Comma list of done,failed,cancelled,deadline (default: all four)")
    p_prune.add_argument("--all-finished", action="store_true", help="Ignore age: every finished run qualifies")
    p_prune.add_argument("--dry-run", action="store_true", help="Show what would be deleted")
    p_prune.add_argument("--force", action="store_true", help="Also delete workspaces with uncommitted or unpushed work")
    p_prune.add_argument("--json", action="store_true")

    p_open = sub.add_parser("open", help="Show or launch the native CLI drill-in for a run")
    p_open.add_argument("run_id")
    p_open.add_argument("--exec", dest="do_exec", action="store_true")

    p_board = sub.add_parser("board", help="Serve the local read-only Agents & Swarms web board")
    p_board.add_argument("--host", default="127.0.0.1")
    p_board.add_argument("--port", type=int, default=4410)

    p_ui = sub.add_parser("ui", help="Launch a tmux layout (orchestrator pane + live watch pane)")
    p_ui.add_argument("--session", default="orch")
    p_ui.add_argument(
        "--front-door",
        choices=("agy", "claude", "codex", "bash"),
        help="CLI for the main pane (default: default_provider if installed, else first installed CLI, else bash)",
    )

    p_exp = sub.add_parser("export-dashboard", help="Print agent status records as webhook-shaped JSON (offline)")
    p_exp.add_argument("--out", help="Optional output file path")

    p_push = sub.add_parser("push-dashboard", help="POST agent & swarm records to the ORCH_STATUS_URL webhook")
    p_push.add_argument("--url", help="Override the webhook base URL")
    p_push.add_argument("--limit", type=int, default=100)

    p_usage = sub.add_parser("push-usage", help="POST aggregated orch-run usage to the ORCH_STATUS_URL webhook")
    p_usage.add_argument("--url", help="Override the webhook base URL")
    p_usage.add_argument(
        "--include-codex",
        action="store_true",
        help="Also emit Codex rows (off by default: sync-usage already counts Codex from its rollout logs)",
    )
    p_usage.add_argument("--limit", type=int, default=500)

    p_sync = sub.add_parser("sync-usage", help="Collect local Claude Code / Codex / Antigravity usage (and POST it)")
    p_sync.add_argument("--dry-run", action="store_true", help="Collect and print a masked summary; never send or cache")
    p_sync.add_argument("--days", type=float, default=2, help="Days of usage to emit (default: 2; 0 for full history)")
    p_sync.add_argument("--machine", help="Override machine name (default: ORCH_MACHINE / config machine / hostname)")
    p_sync.add_argument("--no-limits", action="store_true", help="Skip the live `agy usage --json` quota lookup")
    p_sync.add_argument("--url", help="Override the webhook base URL")
    p_sync.add_argument("--limit", type=int, default=500)
    p_sync.add_argument(
        "--json",
        action="store_true",
        help="Print the full privacy-safe payload (works offline when no webhook is configured)",
    )

    sub.add_parser("mcp", help="Run the stdio MCP server for single-window orchestration")
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    command: list[str] = []
    if argv[:1] == ["exec"] and "--" in argv:
        # Everything after the first `--` belongs to the command, further dashes included.
        cut = argv.index("--")
        argv, command = argv[:cut], argv[cut + 1 :]
    args = build_parser().parse_args(argv)
    args.command = command
    try:
        return _run(args)
    except ConfigError as exc:
        print(f"orch: config error: {exc}", file=sys.stderr)
        return 2
    except WebhookNotConfigured as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except InsecureWebhook as exc:
        print(f"orch: {exc}", file=sys.stderr)
        return 2
    except (ValueError, RuntimeError, FileExistsError) as exc:
        print(f"orch: {exc}", file=sys.stderr)
        return 1


def _run(args: argparse.Namespace) -> int:
    if args.cmd == "init":
        root = Path(args.workspace_root).expanduser().resolve() if args.workspace_root else Path.cwd().resolve()
        cfg = starter_config(
            workspace_root=tilde(root),
            default_provider=args.provider or _default_init_provider(),
            status_url=args.status_url.strip(),
        )
        if args.print_only:
            print(json.dumps(cfg, indent=2, ensure_ascii=False))
            return 0
        path = write_starter_config(config_path(), cfg, force=args.force)
        print(f"Wrote {tilde(path)} (mode 600)")
        print(f"  workspace_root    {cfg['workspace_root']}")
        print(f"  default_provider  {cfg['default_provider']}")
        print(f"  status_url        {cfg['status_url'] or '(none: fully local)'}")
        print("Next: `orch doctor`, then `orch dispatch --repo <name> --title ... --prompt ...`")
        return 0

    if args.cmd == "doctor":
        checks = run_checks(auth=args.auth)
        print(json.dumps(summarize(checks), indent=2) if args.json else format_checks(checks))
        return 0 if summarize(checks)["ok"] else 1

    if args.cmd == "preflight":
        targets = args.providers or list(REAL_PROVIDERS)
        results = [preflight(p) for p in targets]
        if args.json:
            print(json.dumps(results, indent=2))
        else:
            for r in results:
                mark = "OK" if r.get("ok") else "FAIL"
                print(f"[{mark}] {r['provider']:<7} {r.get('version',''):<26} auth={r.get('auth', r.get('error',''))} swarm={r.get('swarmCapable')}")
        return 0 if all(r.get("ok") for r in results) else 1

    if args.cmd == "mcp":
        return serve_stdio(Store())

    store = Store()

    if args.cmd == "hosts":
        return _hosts(store, args)

    if args.cmd == "pull":
        return _pull(store, args)

    if args.cmd == "exec":
        host = hosts.get_host(args.host)
        _, repo = resolve_repo_path(args.repo)
        sha = hosts._resolve_commit(repo, args.commit)
        try:
            code, note = hosts.exec_on(store, host, repo, sha, args.command, timeout=args.timeout)
        except hosts.RemoteError as exc:
            print(f"orch: {exc}", file=sys.stderr)
            return 255 if exc.offline else 1  # 255: no verdict, as ssh itself says it
        except KeyboardInterrupt:
            print("orch: stopped; the command is ended there too", file=sys.stderr)
            return 130
        if note:
            print(f"orch: {host.name}: {note}", file=sys.stderr)
        return code

    if args.cmd == "dispatch":
        run, remarks = hosts.dispatch(
            store,
            repo=args.repo,
            provider=args.provider,
            title=args.title,
            prompt=args.prompt,
            mode=args.mode,
            isolation=args.isolation,
            model=args.model,
            effort=args.effort,
            max_subagents=args.max_subagents,
            timeout_sec=args.timeout,
            yolo=args.yolo,
            claude_teams=args.claude_teams,
            operator=args.operator,
            host=args.host,
            dispatched_by=args.dispatched_by,
            simulate_provider=args.simulate,
            mock_duration=args.mock_duration,
            auto_push=True if args.push else None,
        )
        for remark in remarks:
            print(f"orch: {remark}", file=sys.stderr)
        if args.wait and run.get("remote"):
            run = hosts.wait_finished(store, run["run_id"], timeout=args.timeout + 60)
        elif args.wait:
            done = wait_for_runs(store, [run["run_id"]], timeout_sec=args.timeout + 15)
            run = done[0] if done else run
        if args.json:
            print(json.dumps(store.to_dashboard_doc(run), indent=2))
        else:
            place = f" @ {run['remote']['host_name']}" if run.get("remote") else ""
            print(f"Dispatched {run['run_id']} ({run['provider']} {run['mode']}) on {run['repo']} [{run['branch']}]{place} -> {run['status']}")
        return 0 if run["status"] not in ("failed", "deadline") else 1

    if args.cmd == "status":
        hosts.refresh(store, wait=1.5)
        snap = store.grouped_snapshot(limit=args.limit)
        print(json.dumps(snap, indent=2) if args.json else render_terminal_table(snap))
        return 0

    if args.cmd == "watch":
        try:
            while True:
                hosts.refresh(store)
                sys.stdout.write("\033[2J\033[H")
                sys.stdout.write(render_terminal_table(store.grouped_snapshot()) + "\n")
                sys.stdout.flush()
                time.sleep(args.interval)
        except KeyboardInterrupt:
            return 0

    if args.cmd == "inspect":
        print(json.dumps(hosts.inspect(store, args.run_id), indent=2))
        return 0

    if args.cmd == "steer":
        updated = hosts.steer(store, args.run_id, args.message)
        print(json.dumps(store.to_dashboard_doc(updated), indent=2))
        return 0

    if args.cmd == "verify":
        res = hosts.verify(store, args.run_id, command=args.verify_cmd, host=args.host)
        print(json.dumps(res, indent=2))
        return 0 if res["status"] == "pass" else 1

    if args.cmd == "cancel":
        res = hosts.cancel(store, args.run_id)
        print(f"Cancelled {res['run_id']} -> {res['status']}")
        return 0

    if args.cmd == "prune":
        report = prune_workspaces(
            store,
            statuses=parse_statuses(args.status),
            older_than_days=None if args.all_finished else args.older_than_days,
            dry_run=args.dry_run,
            force=args.force,
        )
        remote = hosts.prune_hosts(
            store,
            statuses=parse_statuses(args.status),
            older_than_days=None if args.all_finished else args.older_than_days,
            dry_run=args.dry_run,
        )
        if remote:
            report["hosts"] = remote
        print(json.dumps(report, indent=2) if args.json else format_report(report))
        if remote and not args.json:
            print(hosts.format_prune(remote, args.dry_run))
        return 0

    if args.cmd == "open":
        run = store.get_run(args.run_id)
        if not run:
            raise ValueError(f"Unknown run_id: {args.run_id}")
        if run.get("remote"):
            argv, there = hosts.open_command(store, run)
            print(f"Machine: {run['remote']['host_name']}")
            print(f"Command: {there}")
            print(f"From here: {shlex.join(argv)}")
            return subprocess.call(argv) if args.do_exec else 0
        drill = run.get("drill_in") or {}
        cmd_str = drill.get("command", "")
        if drill.get("url"):
            print(f"Web UI: {drill['url']}")
        print(f"Command: {cmd_str}")
        if args.do_exec and cmd_str:
            # Never through a shell: session ids originate from agent output. Run inside the
            # workspace because some CLIs (Claude Code) look sessions up per directory.
            workspace = Path(run.get("workspace_path") or "")
            cwd = str(workspace) if run.get("workspace_path") and workspace.is_dir() else None
            return subprocess.call(shlex.split(cmd_str), cwd=cwd)
        return 0

    if args.cmd == "board":
        if not is_loopback_host(args.host):
            print(
                f"warning: the board has no authentication and shows prompts and summaries; "
                f"binding to {args.host or 'all interfaces'} exposes it to your network",
                file=sys.stderr,
            )
        srv = create_server(store, host=args.host, port=args.port)
        print(f"orch board -> http://{args.host or '0.0.0.0'}:{srv.server_address[1]}/agents", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
        return 0

    if args.cmd == "ui":
        tmux = shutil.which("tmux")
        if not tmux:
            raise RuntimeError("tmux is not installed")
        watch_cmd = shlex.join([*_self_argv(), "watch"])
        front_door = args.front_door or _default_front_door()
        subprocess.run([tmux, "new-session", "-d", "-s", args.session, front_door], check=True)
        subprocess.run([tmux, "split-window", "-h", "-t", args.session, watch_cmd], check=True)
        subprocess.run([tmux, "select-pane", "-t", f"{args.session}:0.0"], check=True)
        return subprocess.call([tmux, "attach-session", "-t", args.session])

    if args.cmd == "export-dashboard":
        docs = store.grouped_snapshot()["docs"]
        text = json.dumps(docs, indent=2) + "\n"
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
            print(f"Wrote {len(docs)} agent status records to {args.out}")
        else:
            sys.stdout.write(text)
        return 0

    if args.cmd == "push-dashboard":
        try:
            res = push_to_dashboard(store, limit=args.limit, status_url=args.url)
        except OSError as exc:
            print(f"orch: webhook request failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "push-usage":
        try:
            res = push_usage_to_dashboard(store, limit=args.limit, include_codex=args.include_codex, status_url=args.url)
        except OSError as exc:
            print(f"orch: webhook request failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "sync-usage":
        return _sync_usage(store, args)

    return 1


def _hosts(store: Store, args: argparse.Namespace) -> int:
    if args.action == "list":
        items = hosts.overview(store, only=hosts.get_host(args.name).name if args.name else None)
        print(json.dumps(items, indent=2) if args.json else hosts.format_hosts(items))
        return 0
    if not args.name:
        raise ValueError(f"Which one? orch hosts {args.action} NAME")
    if args.action == "setup":
        item = hosts.setup(store, args.name)
        print(json.dumps(item, indent=2) if args.json else hosts.format_hosts([item]))
        return 0 if item["state"] in ("ready", "full") and item.get("git") else 1
    hosts.get_host(args.name)
    set_host_enabled(args.name, args.action == "enable")
    print(f"{args.name}: {args.action}d" + ("" if args.action == "enable" else " (runs already there go on)"))
    return 0


def _pull(store: Store, args: argparse.Namespace) -> int:
    limit = parse_size(args.max_size)
    if limit is None:
        raise ValueError(f"--max-size must be a size such as 200M or 2G (got {args.max_size!r})")
    result = hosts.pull(store, args.run_id)
    files = hosts.pull_files(store, args.run_id, args.files, limit) if args.files else {}
    if args.json:
        print(json.dumps({**result, "files": files}, indent=2))
        return 0
    print(f"Pulled {args.run_id} into {tilde(result['workspace'])} at {result['head'][:12]}")
    if result["uncommitted"]:
        print(f"  {result['uncommitted']} uncommitted file(s) there")
    for note in result["notes"]:
        print(f"  note: {note}")
    if files:
        print(f"  copied {len(files)} file(s), {sum(files.values()) / 1e6:.1f} MB")
    return 0


def _sync_usage(store: Store, args: argparse.Namespace) -> int:
    dry_run = args.dry_run
    if not dry_run:
        try:
            resolve_webhook(url=args.url)
        except WebhookNotConfigured:
            if not args.json:
                raise
            dry_run = True
            print("orch: no status webhook configured; printing the local payload only (nothing was sent).", file=sys.stderr)
    try:
        res = sync_usage_to_dashboard(
            store,
            dry_run=dry_run,
            days=args.days,
            machine=args.machine,
            fetch_limits=not args.no_limits,
            limit=args.limit,
            status_url=args.url,
        )
    except OSError as exc:
        print(f"orch: webhook request failed: {exc}", file=sys.stderr)
        return 1
    if dry_run:
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            compact = {
                "dryRun": True,
                "machine": res["machine"],
                "since": res["since"],
                "summary": res["summary"],
                "current": res["current"],
                "accounts": res["accounts"],
                "usageSample": res["usage"][:20],
                "usageRows": len(res["usage"]),
            }
            print(json.dumps(compact, indent=2, ensure_ascii=False))
    elif args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        s = res["summary"]
        lim = [k for k, ok in s["limitsCaptured"].items() if ok]
        print(
            f"{res['machine']}: accounts={res['writtenAccounts']} machines={res['writtenMachines']} "
            f"usage={res['writtenUsage']} byProvider={s['byProvider']} limits={','.join(lim) or 'none'}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
