"""Push privacy-safe agent & swarm records (and orch-run usage) to the optional status webhook."""

from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
from typing import Any

from .config import hash_salt, setting
from .store import Store, utc_now
from .usage_sync import (
    PROVIDER_TO_USAGE,
    local_day_of_iso,
    resolve_usage_account,
    sanitize_doc_id,
    sync_usage_to_dashboard,
)
from .webhook import post_batch, resolve_webhook


def build_usage_payload(
    store: Store,
    *,
    limit: int = 500,
    include_codex: bool = False,
    fetch_limits: bool = True,
    home: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Aggregate completed orch runs into usage + account documents.

    Uses the same salted account identities as :mod:`orch.usage_sync`, so Claude runs
    credit the active Claude account and Antigravity runs appear under the active Google
    account with live quota windows. Codex rows are omitted by default because
    ``orch sync-usage`` already counts them from the Codex rollout logs.
    """
    runs = store.list_runs(limit=limit)
    salt = hash_salt(home)
    buckets: dict[tuple[str, str, str, str, str, str], dict[str, Any]] = defaultdict(
        lambda: {
            "input": 0,
            "output": 0,
            "cacheRead": 0,
            "cacheWrite": 0,
            "turns": 0,
            "usd": 0.0,
            "hasUsd": False,
            "unpriced": 0,
        }
    )
    accounts: dict[str, dict[str, Any]] = {}
    resolved_cache: dict[tuple[str, str, str], dict[str, Any]] = {}
    now_iso = utc_now()
    machine_override = setting("machine", None, home=home)

    for run in runs:
        if run["status"] in ("starting", "running"):
            continue
        prov_raw = run["provider"]
        if prov_raw not in PROVIDER_TO_USAGE:
            continue
        if prov_raw == "codex" and not include_codex:
            continue
        metrics = run.get("metrics") or {}
        in_tok = int(metrics.get("newInputTokens") or 0)
        out_tok = int(metrics.get("outputTokens") or 0)
        cache_r = int(metrics.get("cacheReadTokens") or 0)
        cache_w = int(metrics.get("cacheWriteTokens") or 0)
        if in_tok + out_tok + cache_r + cache_w <= 0:
            continue

        usage_prov = PROVIDER_TO_USAGE[prov_raw]
        day = local_day_of_iso(run.get("started_at")) or now_iso[:10]
        machine = str(machine_override or run["host"])
        lane = f"orch:{run['repo']}"
        cache_key = (usage_prov, run["operator"], machine)
        if cache_key not in resolved_cache:
            resolved_cache[cache_key] = resolve_usage_account(
                usage_prov,
                operator=run["operator"],
                machine=machine,
                fetch_limits=fetch_limits,
                home=home,
                salt=salt,
            )
        acct_doc = resolved_cache[cache_key]
        acct_id = acct_doc["id"]
        model = run.get("model") or prov_raw

        b = buckets[(machine, day, lane, acct_id, usage_prov, model)]
        b["input"] += in_tok
        b["output"] += out_tok
        b["cacheRead"] += cache_r
        b["cacheWrite"] += cache_w
        b["turns"] += 1
        cost = metrics.get("costUsd")
        if isinstance(cost, (int, float)) and cost > 0:
            b["usd"] += float(cost)
            b["hasUsd"] = True
        else:
            b["unpriced"] += 1

        accounts.setdefault(acct_id, acct_doc)

    usage_rows: list[dict[str, Any]] = []
    for (machine, day, lane, acct_id, usage_prov, model), b in sorted(buckets.items()):
        row: dict[str, Any] = {
            "id": sanitize_doc_id(f"orch|{machine}|{day}|{lane}|{acct_id}|{model}"),
            "at": day,
            "machine": machine,
            "day": day,
            "lane": lane,
            "account": acct_id,
            "provider": usage_prov,
            "model": model,
            "input": b["input"],
            "output": b["output"],
            "cacheRead": b["cacheRead"],
            "cacheWrite": b["cacheWrite"],
            "turns": b["turns"],
            "unpriced": b["unpriced"],
        }
        if b["hasUsd"]:
            row["apiUsd"] = round(b["usd"], 4)
        usage_rows.append(row)
    return usage_rows, list(accounts.values())


def push_usage_to_dashboard(
    store: Store,
    *,
    limit: int = 500,
    include_codex: bool = False,
    fetch_limits: bool = True,
    status_url: str | None = None,
    write_secret: str | None = None,
) -> dict[str, Any]:
    """POST aggregated orch-run usage & account rows to the usage/accounts batch endpoints."""
    hook = resolve_webhook(url=status_url, token=write_secret)
    usage_rows, account_rows = build_usage_payload(
        store,
        limit=limit,
        include_codex=include_codex,
        fetch_limits=fetch_limits,
    )
    written_accounts = post_batch(hook, "accounts", account_rows, timeout=20)
    written_usage = post_batch(hook, "usage", usage_rows, timeout=20)
    return {
        "writtenUsage": written_usage,
        "writtenAccounts": written_accounts,
        "url": hook.endpoint("usage"),
    }


def push_usage_best_effort(store: Store) -> bool:
    """Sync unified local usage & quotas without ever raising into a live supervisor loop."""
    try:
        sync_usage_to_dashboard(store, days=2)
        return True
    except Exception:
        return False


def should_push_run(store: Store, run_id: str, *, default_auto_push: bool) -> bool:
    """Respect per-run spec auto_push choice and global auto_push setting (fail closed)."""
    spec_path = store.root / "runs" / run_id / "spec.json"
    if not spec_path.is_file():
        return default_auto_push
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(spec, dict):
        return False
    if spec.get("auto_push_explicit"):
        return bool(spec.get("auto_push"))
    if "auto_push_explicit" not in spec and bool(spec.get("auto_push")):
        return True
    return default_auto_push


def push_run_best_effort(
    store: Store,
    run_id: str,
    *,
    status_url: str | None = None,
    write_secret: str | None = None,
) -> bool:
    """Push a single run doc without ever raising into a live supervisor loop."""
    try:
        run = store.get_run(run_id)
        if not run:
            return False
        hook = resolve_webhook(url=status_url, token=write_secret)
        post_batch(hook, "agents", [store.to_dashboard_doc(run)], timeout=8)
        return True
    except Exception:
        return False


def push_to_dashboard(
    store: Store,
    *,
    limit: int = 100,
    status_url: str | None = None,
    write_secret: str | None = None,
) -> dict[str, Any]:
    """POST grouped agent/swarm records (chunks of 200) to the agents batch endpoint."""
    hook = resolve_webhook(url=status_url, token=write_secret)
    docs = store.grouped_snapshot(limit=limit)["docs"]
    endpoint = hook.endpoint("agents")
    if not docs:
        return {"written": 0, "url": endpoint}
    return {"written": post_batch(hook, "agents", docs, timeout=20), "url": endpoint}
