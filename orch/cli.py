"""Command-line interface for orch, the local multi-LLM Agents & Swarms orchestrator."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from http.client import HTTPException
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time

from . import __version__, merge_guard
from .board import create_server, is_loopback_host
from .clients import PROVIDERS, REAL_PROVIDERS, preflight
from .config import ConfigError, config_path, data_dir, setting, starter_config, tilde, write_starter_config
from .doctor import format_checks, run_checks, summarize
from .machine import COLLECTION as MACHINE_COLLECTION
from .machine import DEFAULT_INTERVAL_SEC, SEND_TIMEOUT_SEC, build_report, current_reading, format_reading
from .mcp_server import serve_stdio
from .prune import DEFAULT_OLDER_THAN_DAYS, format_report, parse_statuses, prune_workspaces
from .push import push_to_dashboard, push_usage_to_dashboard
from .reap import DEFAULT_GRACE_SEC, DEFAULT_HEARTBEAT_GRACE_SEC, DEFAULT_STALE_SEC, format_reap_report, reap_runs
from .store import Store, parse_utc
from .supervisor import cancel_run, dispatch_background, record_status_run, steer_run, verify_run
from .usage_sync import sync_usage_to_dashboard
from .watch_events import DEFAULT_INTERVAL_SEC as WATCH_INTERVAL_SEC
from .watch_events import watch_events
from .webhook import InsecureWebhook, WebhookNotConfigured, post_batch, resolve_webhook
from .workspace import inspect_workspace


def _format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m"
    if total < 86400:
        return f"{total // 3600}h"
    days = total // 86400
    hours = (total % 86400) // 3600
    return f"{days}d{hours}h" if hours else f"{days}d"


def _format_run_elapsed(run_doc: dict) -> str:
    metrics = run_doc.get("metrics") or {}
    span_sec = float(metrics.get("elapsedSec", 0))
    started_at = run_doc.get("startedAt") or run_doc.get("at") or ""
    turn_started_at = run_doc.get("turnStartedAt") or ""
    if turn_started_at and started_at and turn_started_at != started_at:
        turn_sec = metrics.get("turnElapsedSec")
        if turn_sec is None:
            turn_dt = parse_utc(turn_started_at)
            end_dt = parse_utc(run_doc.get("endedAt") or "") or datetime.now(timezone.utc)
            if turn_dt is not None:
                turn_sec = max(0.0, (end_dt - turn_dt).total_seconds())
        if turn_sec is not None:
            return f"{_format_duration(float(turn_sec))} (span {_format_duration(span_sec)})"
    return _format_duration(span_sec)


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
        lines.append(f"\n@{grp['operator']} · {grp['host']}{tag}  ({grp['activeCount']} active)")
        lines.append("-" * 92)
        for r in grp["runs"]:
            elapsed = _format_run_elapsed(r)
            gate = f" gate:{r['gate']['status']}" if r.get("gate", {}).get("status") else ""
            lines.append(
                f"  [{r['status']:<9}] {r['provider']:<7} {r['mode']:<5}  {r['repo']:<14}  "
                f"{r['title'][:30]:<30}  {elapsed:>5}{gate}"
            )
            lines.append(f"      id={r['runId']}  step={r['currentStep'] or r['error'] or '-'}")
            for sub in r.get("subagents") or []:
                lines.append(f"        └─ [{sub.get('state','?'):<7}] {sub.get('name','worker')}: {sub.get('step','')}")
            drill = r.get("drillIn") or {}
            if drill.get("command"):
                lines.append(f"      drill-in: {drill['command']}" + (f"  |  {drill['url']}" if drill.get("url") else ""))
    return "\n".join(lines)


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


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be above 0")
    return value


class _OneTier(argparse.Action):
    """Keep the tier, and refuse a second --tier that names another: the last must not win quietly."""

    def __call__(self, parser, namespace, values, option_string=None):
        stated = getattr(namespace, self.dest, None)
        if stated is not None and stated != values:
            parser.error(f"conflicting {option_string} values: {stated} and {values}")
        setattr(namespace, self.dest, values)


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

    merge = sub.add_parser("merge-check", help="Check head match and cross-family review for a PR, plus lock "
                                               "rules while a lock is active")
    merge.add_argument("--repo", required=True, help="OWNER/REPO")
    merge.add_argument("--pr", type=_positive_int, required=True)
    merge.add_argument("--head", default="", help="Full reviewed commit ID")
    merge.add_argument("--tested-head", help="Commit ID pinned by the merge helper")
    merge.add_argument("--reviewer", default="", help="Independent reviewer's provider family")
    merge.add_argument("--maker", default="", help="Maker family for branches without an orch provider")
    merge.add_argument("--tier", type=int, choices=(0, 1, 2), default=2,
                       help="Gate tier with no active lock: 0 (docs, lists, manifests) accepts one pinned head "
                            "read by the cross-family lead, 1 and 2 require --head and --tested-head (default: 2)")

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
    p_disp.add_argument("--host")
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

    p_wev = sub.add_parser("watch-events", help="Event-driven wakeup on run completion or new watch-dir files")
    p_wev.add_argument("--run-id", dest="run_ids", action="append", default=[], help="Watch a specific run id (repeatable)")
    p_wev.add_argument("--all-runs", action="store_true", help="Watch all runs in state.db read-only for terminal transitions")
    p_wev.add_argument("--state-file", help="Optional JSON file to persist seen (run_id, ended_at) and file keys")
    p_wev.add_argument("--watch-dir", dest="watch_dirs", action="append", default=[], help="Watch a directory for new files (repeatable)")
    p_wev.add_argument("--interval", type=float, default=WATCH_INTERVAL_SEC, help=f"Check interval in seconds (default: {WATCH_INTERVAL_SEC:g})")
    p_wev.add_argument("--timeout", type=float, default=None, help="Optional timeout in seconds")
    p_wev.add_argument("--once", action="store_true", help="Check once and exit 0 with events or exit 1 if none")
    p_wev.add_argument("--stream", action="store_true", help="Emit JSONL continuously instead of exiting on first batch")
    p_wev.add_argument("--json", action="store_true", help="Emit events as a JSON array (or JSONL with --stream)")

    p_reap = sub.add_parser("reap", help="Mark dead local-host active runs failed and report stale remote runs")
    p_reap.add_argument("--dry-run", action="store_true", help="Show what would be reaped without modifying state")
    p_reap.add_argument("--json", action="store_true", help="Print structured JSON report")
    p_reap.add_argument(
        "--grace-sec",
        type=float,
        default=DEFAULT_GRACE_SEC,
        help=f"Skip freshly-spawned runs younger than this many seconds (default: {DEFAULT_GRACE_SEC:g})",
    )
    p_reap.add_argument(
        "--heartbeat-grace-sec",
        type=float,
        default=DEFAULT_HEARTBEAT_GRACE_SEC,
        help=f"Protect local runs whose heartbeat is newer than this many seconds (default: {DEFAULT_HEARTBEAT_GRACE_SEC:g})",
    )
    p_reap.add_argument(
        "--stale-sec",
        type=float,
        default=DEFAULT_STALE_SEC,
        help=f"Flag remote-host active runs older than this many seconds as remote-stale (default: {DEFAULT_STALE_SEC:g})",
    )
    p_reap.add_argument("--no-push", action="store_true", help="Do not push reaped run updates to the status webhook")

    p_ins = sub.add_parser("inspect", help="Inspect a run's summary, git diffstat, and events")
    p_ins.add_argument("run_id")

    p_steer = sub.add_parser("steer", help="Send a follow-up prompt to a finished/paused run")
    p_steer.add_argument("run_id")
    p_steer.add_argument("message")
    p_steer.add_argument("--title", help="Also give the run a new title")

    for action in (p_disp, p_steer):
        action.add_argument("--guard-override", metavar="OWNER_WORDS", help="Audit and alarm a hold or WIP override")
        action.add_argument("--non-heavy", "--read-only", action="store_true", help="Declare lightweight work during hold")
        action.add_argument("--path", dest="paths", action="append", help="WIP path relative to repo (repeatable)")

    p_ver = sub.add_parser("verify", help="Run the workspace's tools/gate.sh under the build lock of its tier, "
                                          "or record a gate already posted to GitHub")
    p_ver.add_argument("run_id")
    p_ver.add_argument("--command", dest="verify_cmd", nargs="+", help="Optional override verification command")
    p_ver.add_argument("--tier", type=int, choices=(0, 1, 2), action=_OneTier,
                       help="Gate tier: 0 (docs, lists, manifests) holds no build lock, 1 and 2 share the two CPU "
                            "slots. Unstated means the lock of Tier 2. A tier= in the gate's output is what is "
                            "recorded")
    p_ver.add_argument("--gpu", action="store_true",
                       help="The gate uses the GPU or a browser: also hold the single GPU and browser slot")
    p_ver.add_argument("--record-status", action="store_true",
                       help="Run nothing: record the commit status (or check run) posted on the workspace HEAD, "
                            "only if GitHub reports success for that exact commit")
    p_ver.add_argument("--repo", dest="status_repo", metavar="OWNER/REPO",
                       help="With --record-status: the GitHub repository (default: read from the origin)")
    p_ver.add_argument("--context", dest="status_context", metavar="NAME",
                       help="With --record-status: the name of the status (default: check)")

    p_can = sub.add_parser("cancel", help="Stop an active agent or swarm cleanly")
    p_can.add_argument("run_id")

    p_prune = sub.add_parser("prune", help="Delete finished runs' isolated workspaces to reclaim disk")
    p_prune.add_argument(
        "--older-than-days",
        type=float,
        default=DEFAULT_OLDER_THAN_DAYS,
        help=f"Only runs that finished at least this long ago (default: {DEFAULT_OLDER_THAN_DAYS:g})",
    )
    p_prune.add_argument("--status", help="Comma list of done,done-unverified,failed,cancelled,deadline (default: all)")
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

    p_mach = sub.add_parser("machine", help="Show one reading of this machine (sends and changes nothing)")
    p_mach.add_argument("--json", action="store_true")

    p_rep = sub.add_parser("report-machine", help="Take a reading of this machine, keep it, and POST it")
    p_rep.add_argument("--dry-run", action="store_true", help="Print the document; never send or keep it")
    p_rep.add_argument(
        "--interval",
        type=_positive_int,
        default=DEFAULT_INTERVAL_SEC,
        metavar="SEC",
        help=f"How often you schedule this command, passed on as intervalSec (default: {DEFAULT_INTERVAL_SEC})",
    )

    sub.add_parser("mcp", help="Run the stdio MCP server for single-window orchestration")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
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
    if args.cmd == "merge-check":
        merge_guard.merge_check(args.repo, args.pr, head=args.head, reviewer=args.reviewer,
                                maker=args.maker, tested_head=args.tested_head, tier=args.tier)
        return 0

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

    if args.cmd == "machine":
        doc = current_reading()
        print(json.dumps(doc, indent=2, ensure_ascii=False) if args.json else format_reading(doc))
        return 0

    if args.cmd == "report-machine":
        return _report_machine(args)

    if args.cmd == "watch-events":
        return _watch_events(args)

    store = Store()

    if args.cmd == "dispatch":
        run = dispatch_background(
            store,
            repo=args.repo,
            provider=args.provider,
            title=args.title,
            prompt=args.prompt,
            guard_override=args.guard_override,
            non_heavy=args.non_heavy,
            paths=args.paths,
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
        if args.wait:
            done = wait_for_runs(store, [run["run_id"]], timeout_sec=args.timeout + 15)
            run = done[0] if done else run
        if args.json:
            print(json.dumps(store.to_dashboard_doc(run), indent=2))
        else:
            print(f"Dispatched {run['run_id']} ({run['provider']} {run['mode']}) on {run['repo']} [{run['branch']}] -> {run['status']}")
        return 0 if run["status"] not in ("failed", "deadline") else 1

    if args.cmd == "status":
        snap = store.grouped_snapshot(limit=args.limit)
        print(json.dumps(snap, indent=2) if args.json else render_terminal_table(snap))
        return 0

    if args.cmd == "watch":
        try:
            while True:
                sys.stdout.write("\033[2J\033[H")
                sys.stdout.write(render_terminal_table(store.grouped_snapshot()) + "\n")
                sys.stdout.flush()
                time.sleep(args.interval)
        except KeyboardInterrupt:
            return 0

    if args.cmd == "inspect":
        run = store.get_run(args.run_id)
        if not run:
            raise ValueError(f"Unknown run_id: {args.run_id}")
        payload = {
            "run": store.to_dashboard_doc(run),
            "workspace": inspect_workspace(Path(run["workspace_path"])),
            "events": store.list_events(args.run_id),
        }
        print(json.dumps(payload, indent=2))
        return 0

    if args.cmd == "steer":
        updated = steer_run(store, args.run_id, args.message, title=args.title, guard_override=args.guard_override,
                            non_heavy=args.non_heavy, paths=args.paths)
        print(json.dumps(store.to_dashboard_doc(updated), indent=2))
        return 0

    if args.cmd == "verify":
        if args.record_status:
            if args.verify_cmd or args.gpu:
                raise ValueError("--record-status runs no gate: leave out --command and --gpu")
            res = record_status_run(store, args.run_id, repo=args.status_repo,
                                    context=args.status_context or "check", tier=args.tier)
        elif args.status_repo or args.status_context:
            raise ValueError("--repo and --context belong to --record-status")
        else:
            res = verify_run(store, args.run_id, command=args.verify_cmd, tier=args.tier, gpu=args.gpu)
        print(json.dumps(res, indent=2))
        return 0 if res["status"] == "pass" else 1

    if args.cmd == "cancel":
        res = cancel_run(store, args.run_id)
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
        print(json.dumps(report, indent=2) if args.json else format_report(report))
        return 0

    if args.cmd == "reap":
        report = reap_runs(
            store,
            grace_sec=args.grace_sec,
            heartbeat_grace_sec=args.heartbeat_grace_sec,
            stale_sec=args.stale_sec,
            dry_run=args.dry_run,
            no_push=args.no_push,
        )
        if report.get("pushError"):
            print(f"orch: reap webhook push failed: {report['pushError']}", file=sys.stderr)
        print(json.dumps(report, indent=2) if args.json else format_reap_report(report))
        return 0

    if args.cmd == "open":
        run = store.get_run(args.run_id)
        if not run:
            raise ValueError(f"Unknown run_id: {args.run_id}")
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


def _watch_events(args: argparse.Namespace) -> int:
    db_path = data_dir() / "state.db"
    if args.stream:
        def _emit(event: dict) -> None:
            print(json.dumps(event, ensure_ascii=False), flush=True)

        events, interrupted = watch_events(
            db_path=db_path,
            run_ids=args.run_ids,
            all_runs=args.all_runs,
            watch_dirs=args.watch_dirs,
            state_file=args.state_file,
            interval=args.interval,
            timeout=args.timeout,
            once=args.once,
            stream=True,
            on_event=_emit,
        )
        if args.once and not events and not interrupted:
            return 1
        return 0

    def _emit_batch(batch: list[dict]) -> None:
        if args.json:
            print(json.dumps(batch, indent=2, ensure_ascii=False), flush=True)
        else:
            for ev in batch:
                print(json.dumps(ev, ensure_ascii=False), flush=True)

    events, interrupted = watch_events(
        db_path=db_path,
        run_ids=args.run_ids,
        all_runs=args.all_runs,
        watch_dirs=args.watch_dirs,
        state_file=args.state_file,
        interval=args.interval,
        timeout=args.timeout,
        once=args.once,
        stream=False,
        on_batch=_emit_batch,
    )
    if interrupted and not events:
        return 0
    if not events and args.json:
        print("[]", flush=True)
    return 0 if events else 1


def _report_machine(args: argparse.Namespace) -> int:
    hook = None if args.dry_run else resolve_webhook()
    doc, warning = build_report(interval_sec=args.interval, keep=hook is not None)
    if hook is None:
        print(json.dumps(doc, indent=2, ensure_ascii=False))
        return 0
    if warning:
        print(f"orch: {warning}", file=sys.stderr)
    try:
        written = post_batch(hook, MACHINE_COLLECTION, [doc], timeout=SEND_TIMEOUT_SEC)
    except (OSError, HTTPException) as exc:
        print(f"orch: webhook request failed: {exc}", file=sys.stderr)
        return 1
    print(f"{doc['machine']}: {MACHINE_COLLECTION}={written}")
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
