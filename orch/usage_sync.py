"""Unified local usage collector for Claude Code, Codex, and Antigravity.

Scans local CLI logs incrementally and builds privacy-safe documents for the optional
status webhook (``/api/status/{accounts,machines,usage}/_batch``):

* Claude Code: ``~/.claude/projects/**/*.jsonl`` (per-turn usage; orch runs are
  deduplicated by session id)
* Codex: ``~/.codex/sessions/**/rollout-*.jsonl`` (usage plus live 5-hour / weekly
  rate-limit windows)
* Antigravity: completed orch ``agy`` runs plus live quota windows from
  ``agy usage --json`` (zero token spend)

Privacy contract:

* Accounts are identified only by salted hashes, ``sha256(salt + raw_id)[:12]`` (bare
  for Anthropic, ``openai:`` / ``google:`` prefixed otherwise). The salt comes from
  ``ORCH_HASH_SALT`` / config ``hash_salt`` (default ``"orch:"``).
* Emails are always masked (``al…@example.com``). If the owner sets a label for an
  account in ``<config dir>/usage-labels.json``, the email is blanked and only the
  owner-provided ``label`` / ``tier`` are sent.
* Organization names, full emails, auth tokens and webhook secrets are never emitted,
  logged, or returned.
* Project labels are directory names (see :mod:`orch.projects`), never full paths.
"""

from __future__ import annotations

import base64
import collections
from datetime import datetime, timezone
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any

from .config import config_dir, expand_path, hash_salt, load_config, setting
from .projects import OTHER_LABEL, ProjectResolver
from .store import Store, default_host, default_operator, parse_utc
from .usage_prices import cost as anthropic_cost, openai_cost, prices_metadata
from .webhook import post_batch, resolve_webhook

PROVIDER_TO_USAGE = {
    "claude": "anthropic",
    "codex": "openai",
    "agy": "google",
}
CACHE_META_KEY = "__meta__"
CLAUDE_CACHE_VERSION = 2
CODEX_CACHE_VERSION = 2

_DOC_ID_INVALID_RE = re.compile(r"[^A-Za-z0-9_.:@+~|<>-]")


def default_machine() -> str:
    """Machine name used in usage docs: ORCH_MACHINE > config ``machine`` > host name."""
    return str(setting("machine", None) or default_host())


def account_key(provider: str, raw_id: str, *, salt: str | None = None, home: Path | None = None) -> str:
    """Provider-scoped salted hash of an account identifier (never the raw id)."""
    prefix = hash_salt(home) if salt is None else salt
    digest = hashlib.sha256((prefix + raw_id).encode("utf-8")).hexdigest()[:12]
    return digest if provider == "anthropic" else f"{provider}:{digest}"


def mask_email(email: str) -> str:
    """Mask an email to ``al…@domain`` (full emails are never emitted)."""
    if not email or "@" not in email:
        return ""
    user, dom = email.split("@", 1)
    return f"{user[:2]}…@{dom}"


def sanitize_doc_id(raw_id: str) -> str:
    """Constrain document ids to ``/^[A-Za-z0-9_.:@+~|<>-]{1,200}$/`` (webhook protocol)."""
    cleaned = _DOC_ID_INVALID_RE.sub("-", raw_id.strip())
    return (cleaned or "x")[:200]


def _resolve_home(home: Path | None) -> Path:
    return home.expanduser() if home is not None else Path.home()


def labels_path(home: Path | None = None) -> Path:
    return config_dir(home) / "usage-labels.json"


def account_settings(key: str, *, home: Path | None = None) -> dict[str, str]:
    """Read allowlisted owner display metadata (``label``, ``tier``) from usage-labels.json."""
    try:
        labels = json.loads(labels_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entry = labels.get(key) if isinstance(labels, dict) else None
    if isinstance(entry, str):
        entry = {"label": entry}
    if not isinstance(entry, dict):
        return {}
    return {k: v.strip() for k in ("label", "tier") if isinstance(v := entry.get(k), str)}


def utc_of(local: str | None) -> str:
    """Normalize local wall-clock or ISO timestamp to UTC ISO string."""
    try:
        if not isinstance(local, str) or not local:
            raise ValueError("empty")
        try:
            parsed = datetime.fromisoformat(local.replace("Z", "+00:00"))
        except ValueError:
            parsed = datetime.strptime(local, "%Y-%m-%dT%H:%M")
        return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_iso_epoch(value: str | None) -> int:
    if not value:
        return 0
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def local_day_of_iso(ts: str | None) -> str | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return None


def codex_windows(rate_limits: Any) -> list[dict[str, Any]]:
    """Normalize Codex rate-limit windows (Weekly first, 5-hour second)."""
    if not isinstance(rate_limits, dict):
        return []
    candidates = rate_limits.get("rate_limits") if isinstance(rate_limits.get("rate_limits"), list) else None
    if candidates is None:
        candidates = [v for v in rate_limits.values() if isinstance(v, dict)]
    picked: dict[str, dict[str, Any]] = {}
    for w in candidates:
        mins = w.get("window_minutes")
        if mins not in (300, 10080):
            continue
        key, label = ("five_hour", "5-hour") if mins == 300 else ("seven_day", "Weekly")
        picked[key] = {
            "key": key,
            "label": label,
            "used_percentage": w.get("used_percent", w.get("used_percentage", 0)),
            "resets_at": w.get("resets_at", 0),
        }
    return [picked[k] for k in ("seven_day", "five_hour") if k in picked]


def agy_quota_limits(*, timeout: int = 12) -> dict[str, Any] | None:
    """Read live Antigravity Weekly + 5-hour quota bars from `agy usage --json` (zero token spend)."""
    binary = shutil.which("agy")
    if not binary:
        return None
    try:
        proc = subprocess.run(
            [binary, "usage", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        payload = json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if not isinstance(payload, dict):
        return None
    groups = ((payload.get("command") or {}).get("data") or {}).get("groups") or []
    chosen = next(
        (g for g in groups if isinstance(g, dict) and "gemini" in str(g.get("name", "")).lower()),
        groups[0] if groups else None,
    )
    if not isinstance(chosen, dict):
        return None
    picked: dict[str, dict[str, Any]] = {}
    for bucket in chosen.get("buckets") or []:
        if not isinstance(bucket, dict):
            continue
        win = str(bucket.get("window") or "").lower()
        rem = bucket.get("remaining_fraction")
        if not isinstance(rem, (int, float)):
            continue
        used_pct = max(0, min(100, round((1.0 - float(rem)) * 100)))
        resets_at = parse_iso_epoch(bucket.get("reset_time"))
        if win in ("weekly", "7d", "seven_day"):
            picked["seven_day"] = {"key": "seven_day", "label": "Weekly", "used_percentage": used_pct, "resets_at": resets_at}
        elif win in ("5h", "five_hour"):
            picked["five_hour"] = {"key": "five_hour", "label": "5-hour", "used_percentage": used_pct, "resets_at": resets_at}
    windows = [picked[k] for k in ("seven_day", "five_hour") if k in picked]
    if not windows:
        return None
    return {"windows": windows, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def claude_account_now(*, home: Path | None = None, salt: str | None = None) -> dict[str, Any] | None:
    """Resolve the active Claude Code account from ~/.claude.json without leaking PII."""
    cfg_path = _resolve_home(home) / ".claude.json"
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        oa = raw.get("oauthAccount") if isinstance(raw, dict) else None
    except (OSError, ValueError):
        return None
    if not isinstance(oa, dict) or not oa.get("accountUuid"):
        return None
    key = account_key("anthropic", str(oa["accountUuid"]), salt=salt, home=home)
    settings = account_settings(key, home=home)
    if settings.get("label"):
        return {"key": key, **settings}
    return {
        "key": key,
        "email": mask_email(str(oa.get("emailAddress") or "")),
        "tier": settings.get("tier") or str(oa.get("organizationRateLimitTier") or ""),
    }


def codex_account_email(*, home: Path | None = None, salt: str | None = None) -> dict[str, str]:
    """Resolve the masked Codex email from ~/.codex/auth.json (only for the matching account id)."""
    auth_path = _resolve_home(home) / ".codex" / "auth.json"
    try:
        tokens = json.loads(auth_path.read_text(encoding="utf-8")).get("tokens") or {}
        id_tok = tokens.get("id_token") or ""
        parts = id_tok.split(".")
        if len(parts) < 2:
            return {}
        part = parts[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        account = (claims.get("https://api.openai.com/auth") or {}).get("chatgpt_account_id")
        if not isinstance(account, str) or not account or tokens.get("account_id") != account:
            return {}
        email = claims.get("email")
        key = account_key("openai", account, salt=salt, home=home)
        return {key: mask_email(email)} if isinstance(email, str) else {}
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        return {}


def google_account_now(*, home: Path | None = None, salt: str | None = None) -> dict[str, Any] | None:
    """Resolve the active Google/Antigravity account from ~/.gemini/google_accounts.json."""
    g_cfg = _resolve_home(home) / ".gemini" / "google_accounts.json"
    try:
        data = json.loads(g_cfg.read_text(encoding="utf-8"))
        active = str((data.get("active") if isinstance(data, dict) else "") or "").strip()
    except (OSError, ValueError):
        return None
    if not active:
        return None
    key = account_key("google", active.lower(), salt=salt, home=home)
    settings = account_settings(key, home=home)
    if settings.get("label"):
        return {"key": key, **settings}
    out: dict[str, Any] = {"key": key, "email": mask_email(active)}
    if settings.get("tier"):
        out["tier"] = settings["tier"]
    return out


def resolve_usage_account(
    usage_provider: str,
    *,
    operator: str,
    machine: str,
    fetch_limits: bool = True,
    home: Path | None = None,
    salt: str | None = None,
) -> dict[str, Any]:
    """Resolve a privacy-safe account document for one provider (shared with push.py)."""
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    acct_id = ""
    masked_email = ""
    tier = ""
    limits: dict[str, Any] | None = None

    if usage_provider == "anthropic":
        acct = claude_account_now(home=home, salt=salt)
        if acct:
            acct_id = acct["key"]
            masked_email = acct.get("email", "")
            tier = acct.get("tier", "")
    elif usage_provider == "openai":
        emails = codex_account_email(home=home, salt=salt)
        if emails:
            acct_id, masked_email = next(iter(emails.items()))
    elif usage_provider == "google":
        acct = google_account_now(home=home, salt=salt)
        if acct:
            acct_id = acct["key"]
            masked_email = acct.get("email", "")
            tier = acct.get("tier", "")
        if fetch_limits:
            limits = agy_quota_limits()

    if not acct_id:
        acct_id = account_key(usage_provider, f"local:{operator}", salt=salt, home=home)

    settings = account_settings(acct_id, home=home)
    doc: dict[str, Any] = {
        "id": acct_id,
        "at": now_iso[:16] + "Z",
        "provider": usage_provider,
        "lastMachine": machine,
        "lastSeen": now_iso,
    }
    if settings.get("label"):
        doc["label"] = settings["label"]
        doc["email"] = ""
    elif masked_email:
        doc["email"] = masked_email
    if settings.get("tier") or tier:
        doc["tier"] = settings.get("tier") or tier
    if limits:
        doc["limits"] = limits
    return doc


def _resolve_state_dirs(
    store: Store,
    *,
    home: Path | None,
    state_dir: Path | None,
    legacy_state_dir: Path | None,
) -> tuple[Path, Path | None]:
    """Primary state lives in ``<ORCH_HOME>/usage``; an optional read-only legacy dir is merged in."""
    primary = (state_dir or (store.root / "usage")).expanduser()
    if legacy_state_dir is not None:
        return primary, legacy_state_dir.expanduser()
    raw = setting("legacy_usage_state_dir", None, home=home)
    return primary, (expand_path(raw) if raw else None)


def _state_files(primary: Path, legacy: Path | None, name: str) -> list[Path]:
    return [d / name for d in (legacy, primary) if d is not None]


def _read_timeline_file(path: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if not path.is_file():
        return entries
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and isinstance(obj.get("at"), (int, float)) and isinstance(obj.get("key"), str):
                    entries.append({"at": float(obj["at"]), "key": obj["key"]})
    except OSError:
        return entries
    return entries


def _load_timeline(primary: Path, legacy: Path | None) -> list[dict[str, Any]]:
    seen: set[tuple[float, str]] = set()
    merged: list[dict[str, Any]] = []
    for path in _state_files(primary, legacy, "accounts.jsonl"):
        for item in _read_timeline_file(path):
            sig = (item["at"], item["key"])
            if sig not in seen:
                seen.add(sig)
                merged.append(item)
    merged.sort(key=lambda x: x["at"])
    return merged


def _load_sessions(primary: Path, legacy: Path | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    for path in _state_files(primary, legacy, "sessions.json"):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(k, str) and isinstance(v, str) and k and v:
                    merged[k] = v
    return merged


def _load_statusline(primary: Path, legacy: Path | None) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    best_utc = ""
    for path in _state_files(primary, legacy, "statusline.json"):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        stamp_utc = utc_of(data.get("at"))
        if best is None or stamp_utc >= best_utc:
            best = data
            best_utc = stamp_utc
    return best


def _load_cache(cache_path: Path) -> dict[str, Any]:
    if not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_cache(cache_path: Path, cache: dict[str, Any]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = cache_path.with_suffix(cache_path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(cache, fh)
    os.replace(tmp, cache_path)


def _append_timeline(timeline_path: Path, entry: dict[str, Any]) -> None:
    timeline_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with timeline_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def build_resolver(store: Store, runs: list[dict[str, Any]], *, home: Path | None = None) -> ProjectResolver:
    """Project resolver configured from ``config.json`` (include_roots, project_map, workspace_root)."""
    cfg = load_config(home)
    return ProjectResolver(
        orch_home=store.root,
        runs=runs,
        workspace_root=setting("workspace_root", None, home=home, config=cfg),
        include_roots=[expand_path(r) for r in cfg.get("include_roots") or []],
        project_map={str(expand_path(k)): v for k, v in (cfg.get("project_map") or {}).items()},
        home=_resolve_home(home),
    )


def collect_claude_usage(
    *,
    since: float,
    day0: str,
    tl: list[dict[str, Any]],
    sessions: dict[str, str],
    machine: str,
    cache: dict[str, Any],
    home: Path,
    resolver: ProjectResolver,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Incrementally scan ~/.claude/projects/**/*.jsonl for in-scope projects."""
    base = home / ".claude" / "projects"
    base_prefix = str(base) + os.sep
    times = [x["at"] for x in tl]

    if base.is_dir():
        for entry in sorted(base.iterdir()):
            if not entry.is_dir():
                continue
            dir_label = resolver.label_for_claude_dir(entry.name)
            if dir_label is None:
                continue  # out of scope: never even read the transcripts
            for f_str in sorted(glob.glob(str(entry / "**" / "*.jsonl"), recursive=True)):
                try:
                    st = os.stat(f_str)
                except OSError:
                    continue
                size = st.st_size
                c = cache.get(f_str)
                if not isinstance(c, dict) or c.get("claude_version") != CLAUDE_CACHE_VERSION or size < int(c.get("off") or 0):
                    # Skip uncached old transcripts outside the lookback window (+1d TZ buffer).
                    if since > 0 and st.st_mtime < since - 86400:
                        continue
                    c = {"claude_version": CLAUDE_CACHE_VERSION, "off": 0, "ids": [], "sids": [], "rows": {}}
                if size == c["off"]:
                    continue
                ids = set(c.get("ids") or [])
                sids = set(c.get("sids") or [])
                off = int(c["off"])
                try:
                    with open(f_str, "rb") as fh:
                        fh.seek(off)
                        while True:
                            raw = fh.readline()
                            if not raw or not raw.endswith(b"\n"):
                                break
                            off += len(raw)
                            if b'"usage"' not in raw:
                                continue
                            try:
                                o = json.loads(raw.decode("utf-8", "ignore"))
                            except ValueError:
                                continue
                            if not isinstance(o, dict):
                                continue
                            m = o.get("message") if isinstance(o.get("message"), dict) else {}
                            u = m.get("usage")
                            mid = m.get("id")
                            if (
                                o.get("type") != "assistant"
                                or not isinstance(u, dict)
                                or (mid is not None and mid in ids)
                                or m.get("model") == "<synthetic>"
                            ):
                                continue
                            cwd = o.get("cwd")
                            lane = resolver.label_for_path(cwd) if isinstance(cwd, str) and cwd else dir_label
                            if not lane:
                                continue
                            if mid is not None:
                                ids.add(mid)
                            sid = o.get("sessionId")
                            if isinstance(sid, str) and sid:
                                sids.add(sid)
                            ts_raw = o.get("timestamp")
                            if not isinstance(ts_raw, str):
                                continue
                            try:
                                t = datetime.fromisoformat(ts_raw.replace("Z", "+00:00")).timestamp()
                            except ValueError:
                                continue
                            acct = sessions.get(sid) if isinstance(sid, str) else None
                            if not acct:
                                idx = next((j for j in range(len(times) - 1, -1, -1) if times[j] <= t), None)
                                acct = tl[idx]["key"] if idx is not None else "unknown"
                            model = str(m.get("model") or "?")
                            day = datetime.fromtimestamp(t).strftime("%Y-%m-%d")
                            rkey = "|".join((day, lane, acct, model))
                            r = c["rows"].setdefault(rkey, [0] * 7)
                            usd = anthropic_cost(model, u)
                            vals = (
                                u.get("input_tokens"),
                                u.get("output_tokens"),
                                u.get("cache_read_input_tokens"),
                                u.get("cache_creation_input_tokens"),
                                1,
                                round((usd or 0.0) * 1e6),
                                int(usd is None),
                            )
                            for k, n in enumerate(vals):
                                r[k] += int(n or 0)
                except OSError:
                    continue
                c["off"] = off
                c["ids"] = list(ids)[-128:]
                c["sids"] = sorted(sids)
                cache[f_str] = c

    seen_sids: set[str] = set()
    rows: dict[str, list[int]] = collections.defaultdict(lambda: [0] * 7)
    for path, c in cache.items():
        if not path.startswith(base_prefix) or not isinstance(c, dict):
            continue
        for sid in c.get("sids") or []:
            if isinstance(sid, str) and sid:
                seen_sids.add(sid)
        for rkey, vals in (c.get("rows") or {}).items():
            if not day0 or rkey[:10] >= day0:
                rows[rkey] = [x + y for x, y in zip(rows[rkey], vals)]

    out: list[dict[str, Any]] = []
    for rkey, r in sorted(rows.items()):
        day, lane, acct, model = rkey.split("|", 3)
        out.append(
            {
                "id": sanitize_doc_id(f"{machine}|{rkey}"),
                "at": day,
                "lane": lane,
                "machine": machine,
                "day": day,
                "account": acct,
                "provider": "anthropic",
                "model": model,
                "input": r[0],
                "output": r[1],
                "cacheRead": r[2],
                "cacheWrite": r[3],
                "turns": r[4],
                "apiUsd": round(r[5] / 1e6, 4),
                "unpriced": r[6],
            }
        )
    return out, seen_sids


def collect_codex_usage(
    *,
    since: float,
    day0: str,
    machine: str,
    cache: dict[str, Any],
    home: Path,
    resolver: ProjectResolver,
    salt: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Incrementally scan ~/.codex/sessions/**/rollout-*.jsonl for Codex usage & rate limits."""
    root = home / ".codex" / "sessions"
    root_prefix = str(root) + os.sep
    all_files = sorted(glob.glob(str(root / "**" / "rollout-*.jsonl"), recursive=True)) if root.is_dir() else []
    unresolved_lane = None if resolver.restricted else OTHER_LABEL

    stat_map: dict[str, os.stat_result] = {}
    for f_str in all_files:
        try:
            stat_map[f_str] = os.stat(f_str)
        except OSError:
            continue

    # Always include the 5 most recently modified rollouts so live rate_limits stay fresh
    # even when Codex was idle longer than --days.
    recent_tail = set(sorted(stat_map, key=lambda p: stat_map[p].st_mtime, reverse=True)[:5])

    accounts_by_id: dict[str, dict[str, Any]] = {}
    rows: dict[str, list[int]] = collections.defaultdict(lambda: [0] * 7)

    for f_str in all_files:
        st = stat_map.get(f_str)
        if st is None:
            continue
        size = st.st_size
        c = cache.get(f_str)
        cached_valid = isinstance(c, dict) and c.get("codex_version") == CODEX_CACHE_VERSION and size >= int(c.get("off") or 0)
        if not cached_valid:
            if since > 0 and st.st_mtime < since - 86400 and f_str not in recent_tail:
                continue
            c = {"codex_version": CODEX_CACHE_VERSION, "off": 0, "rows": {}, "meta": {}}
        if size != c["off"]:
            meta = dict(c.get("meta") or {})
            off = int(c["off"])
            try:
                with open(f_str, "rb") as fh:
                    fh.seek(off)
                    while True:
                        raw = fh.readline()
                        if not raw or not raw.endswith(b"\n"):
                            break
                        off += len(raw)
                        if (
                            b'"session_meta"' not in raw
                            and b'"turn_context"' not in raw
                            and b'"token_count"' not in raw
                            and b'"rate_limits"' not in raw
                        ):
                            continue
                        try:
                            o = json.loads(raw.decode("utf-8", "ignore"))
                        except ValueError:
                            continue
                        if not isinstance(o, dict):
                            continue
                        typ = o.get("type")
                        payload = o.get("payload") or {}
                        if not isinstance(payload, dict):
                            continue
                        if typ == "session_meta":
                            raw_id = payload.get("creator_account_id")
                            cwd = str(payload.get("cwd") or "")
                            key = account_key("openai", str(raw_id), salt=salt, home=home) if raw_id else "openai:unknown"
                            meta.update(
                                account=key,
                                lane=resolver.label_for_path(cwd) if cwd else unresolved_lane,
                                plan=str(payload.get("plan_type") or ""),
                            )
                        elif typ == "turn_context":
                            meta["model"] = str(payload.get("model") or meta.get("model") or "?")
                        elif typ == "event_msg" and payload.get("type") == "token_count":
                            info = payload.get("info") or {}
                            if not isinstance(info, dict):
                                info = {}
                            rl = info.get("rate_limits") or payload.get("rate_limits")
                            if isinstance(rl, dict):
                                meta["rate_limits"] = rl
                                meta["limits_at"] = o.get("timestamp")
                                if rl.get("plan_type"):
                                    meta["plan"] = str(rl["plan_type"])
                            u = info.get("last_token_usage")
                            if not isinstance(u, dict):
                                continue
                            lane = meta["lane"] if "lane" in meta else unresolved_lane
                            if not lane:
                                continue  # project out of scope; account limits above still count
                            ts = o.get("timestamp") or payload.get("timestamp")
                            day = local_day_of_iso(ts)
                            if not day:
                                continue
                            key = str(meta.get("account") or "openai:unknown")
                            model = str(meta.get("model") or "?")
                            cached = int(u.get("cached_input_tokens") or u.get("cache_read_input_tokens") or 0)
                            cache_write = int(u.get("cache_write_input_tokens") or 0)
                            inp = max(0, int(u.get("input_tokens") or 0) - cached - cache_write)
                            out_tok = int(u.get("output_tokens") or 0)
                            rkey = "|".join((day, str(lane), key, model))
                            r = c["rows"].setdefault(rkey, [0] * 7)
                            r[0] += inp
                            r[1] += out_tok
                            r[2] += cached
                            r[3] += cache_write
                            r[4] += 1
                            usd = openai_cost(
                                model,
                                {
                                    "input_tokens": inp,
                                    "output_tokens": out_tok,
                                    "cache_read_input_tokens": cached,
                                    "cache_write_input_tokens": cache_write,
                                },
                            )
                            r[5] += round((usd or 0.0) * 1e6)
                            r[6] += int(usd is None)
                        elif typ == "event_msg" and payload.get("type") == "rate_limits":
                            rl = payload.get("rate_limits") or payload.get("rate_limit")
                            if isinstance(rl, dict):
                                meta["rate_limits"] = rl
                                meta["limits_at"] = o.get("timestamp")
            except OSError:
                continue
            c["meta"] = meta
            c["off"] = off
            cache[f_str] = c

    # Aggregate rows & newest rate_limits from cached Codex entries under root.
    for path, c in cache.items():
        if not path.startswith(root_prefix) or not isinstance(c, dict):
            continue
        meta = c.get("meta") or {}
        key = meta.get("account")
        if isinstance(key, str) and key and key != "openai:unknown":
            a = accounts_by_id.setdefault(key, {"id": key, "provider": "openai", "plan": str(meta.get("plan") or "")})
            if meta.get("plan"):
                a["plan"] = str(meta["plan"])
            windows = codex_windows(meta.get("rate_limits"))
            if windows:
                at = utc_of(meta.get("limits_at"))
                prev = a.get("limits")
                if not prev or at > prev.get("at", ""):
                    a["limits"] = {"windows": windows, "at": at}
        for rkey, vals in (c.get("rows") or {}).items():
            if not day0 or rkey[:10] >= day0:
                rows[rkey] = [x + y for x, y in zip(rows[rkey], vals)]

    emails = codex_account_email(home=home, salt=salt)
    account_docs: list[dict[str, Any]] = []
    for a in sorted(accounts_by_id.values(), key=lambda x: x["id"]):
        settings = account_settings(a["id"], home=home)
        a.update(settings)
        if settings.get("label"):
            a["email"] = ""
        elif emails.get(a["id"]):
            a["email"] = emails[a["id"]]
        if a.get("limits"):
            a.setdefault("lastMachine", machine)
        account_docs.append(a)

    out_rows: list[dict[str, Any]] = []
    for rkey, r in sorted(rows.items()):
        day, lane, acct, model = rkey.split("|", 3)
        out_rows.append(
            {
                "id": sanitize_doc_id(f"{machine}|openai|{rkey}"),
                "at": day,
                "lane": lane,
                "machine": machine,
                "day": day,
                "account": acct,
                "provider": "openai",
                "model": model,
                "input": r[0],
                "output": r[1],
                "cacheRead": r[2],
                "cacheWrite": r[3],
                "turns": r[4],
                "apiUsd": round(r[5] / 1e6, 4),
                "unpriced": r[6],
            }
        )
    return out_rows, account_docs


def _collect_orch_runs_usage(
    runs: list[dict[str, Any]],
    *,
    machine: str,
    day0: str,
    stamp: str,
    now_utc_iso: str,
    tl: list[dict[str, Any]],
    sessions: dict[str, str],
    active_claude: dict[str, Any] | None,
    seen_claude_sessions: set[str],
    google_acct: dict[str, Any] | None,
    agy_limits: dict[str, Any] | None,
    home: Path,
    salt: str,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Aggregate completed orch runs for Antigravity and non-transcript Claude fallbacks."""
    times = [x["at"] for x in tl]
    buckets: dict[tuple[str, str, str, str, str], dict[str, Any]] = collections.defaultdict(
        lambda: {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "turns": 0, "usd": 0.0, "unpriced": 0}
    )
    extra_accounts: dict[str, dict[str, Any]] = {}

    def ensure_google_doc(operator: str) -> str:
        if google_acct:
            key = google_acct["key"]
            if key not in extra_accounts:
                doc: dict[str, Any] = {
                    "id": key,
                    "at": stamp,
                    "provider": "google",
                    "lastMachine": machine,
                    "lastSeen": now_utc_iso,
                }
                if google_acct.get("label"):
                    doc["label"] = google_acct["label"]
                    doc["email"] = ""
                elif google_acct.get("email"):
                    doc["email"] = google_acct["email"]
                if google_acct.get("tier"):
                    doc["tier"] = google_acct["tier"]
                if agy_limits:
                    doc["limits"] = agy_limits
                extra_accounts[key] = doc
            return key
        doc = resolve_usage_account(
            "google",
            operator=operator,
            machine=machine,
            fetch_limits=False,
            home=home,
            salt=salt,
        )
        doc["at"] = stamp
        doc["lastSeen"] = now_utc_iso
        if agy_limits:
            doc["limits"] = agy_limits
        extra_accounts.setdefault(doc["id"], doc)
        return doc["id"]

    # Always emit the Google account doc with live quota limits when agy usage succeeds,
    # even if there are 0 new Antigravity runs today.
    if agy_limits is not None and google_acct is not None:
        ensure_google_doc(default_operator())

    for run in runs:
        if run.get("status") in ("starting", "running"):
            continue
        prov_raw = run.get("provider")
        if prov_raw not in ("agy", "claude"):
            continue
        if prov_raw == "claude":
            sid = str(run.get("session_id") or "")
            if sid and sid in seen_claude_sessions:
                continue  # Already counted turn-by-turn from ~/.claude/projects.

        metrics = run.get("metrics") or {}
        in_tok = int(metrics.get("newInputTokens") or 0)
        out_tok = int(metrics.get("outputTokens") or 0)
        cache_r = int(metrics.get("cacheReadTokens") or 0)
        cache_w = int(metrics.get("cacheWriteTokens") or 0)
        if in_tok + out_tok + cache_r + cache_w <= 0:
            continue

        day = local_day_of_iso(run.get("started_at")) or datetime.now().strftime("%Y-%m-%d")
        if day0 and day < day0:
            continue

        usage_prov = PROVIDER_TO_USAGE[prov_raw]
        lane = f"orch:{run['repo']}"
        model = str(run.get("model") or prov_raw)

        if usage_prov == "google":
            acct_id = ensure_google_doc(str(run.get("operator") or default_operator()))
        else:
            sid = str(run.get("session_id") or "")
            acct_id = sessions.get(sid) if sid else None
            if not acct_id:
                started_dt = parse_utc(str(run.get("started_at") or ""))
                if started_dt is not None and times:
                    t = started_dt.timestamp()
                    idx = next((j for j in range(len(times) - 1, -1, -1) if times[j] <= t), None)
                    if idx is not None:
                        acct_id = tl[idx]["key"]
            if not acct_id and active_claude:
                acct_id = active_claude["key"]
            if not acct_id:
                fallback_doc = resolve_usage_account(
                    "anthropic",
                    operator=str(run.get("operator") or default_operator()),
                    machine=machine,
                    fetch_limits=False,
                    home=home,
                    salt=salt,
                )
                acct_id = fallback_doc["id"]
                extra_accounts.setdefault(acct_id, fallback_doc)

        b = buckets[(day, lane, acct_id, usage_prov, model)]
        b["input"] += in_tok
        b["output"] += out_tok
        b["cacheRead"] += cache_r
        b["cacheWrite"] += cache_w
        b["turns"] += 1

        cost_val = metrics.get("costUsd")
        if isinstance(cost_val, (int, float)) and cost_val > 0:
            b["usd"] += float(cost_val)
        elif usage_prov == "anthropic":
            est = anthropic_cost(
                model,
                {
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "cache_read_input_tokens": cache_r,
                    "cache_creation_input_tokens": cache_w,
                },
            )
            if est is not None:
                b["usd"] += est
            else:
                b["unpriced"] += 1
        else:
            b["unpriced"] += 1

    out_rows: list[dict[str, Any]] = []
    for (day, lane, acct_id, usage_prov, model), b in sorted(buckets.items()):
        row_id = sanitize_doc_id(f"orch|{machine}|{day}|{lane}|{acct_id}|{model}")
        out_rows.append(
            {
                "id": row_id,
                "at": day,
                "lane": lane,
                "machine": machine,
                "day": day,
                "account": acct_id,
                "provider": usage_prov,
                "model": model,
                "input": b["input"],
                "output": b["output"],
                "cacheRead": b["cacheRead"],
                "cacheWrite": b["cacheWrite"],
                "turns": b["turns"],
                "apiUsd": round(b["usd"], 4),
                "unpriced": b["unpriced"],
            }
        )
    return out_rows, extra_accounts


def _collect_usage_state(
    store: Store,
    *,
    days: float = 2.0,
    machine: str | None = None,
    fetch_limits: bool = True,
    limit: int = 500,
    home: Path | None = None,
    state_dir: Path | None = None,
    legacy_state_dir: Path | None = None,
    now: float | None = None,
) -> tuple[dict[str, Any], dict[str, Any], Path, dict[str, Any] | None, Path]:
    resolved_home = _resolve_home(home)
    salt = hash_salt(home)
    primary_state, legacy_state = _resolve_state_dirs(
        store,
        home=home,
        state_dir=state_dir,
        legacy_state_dir=legacy_state_dir,
    )
    resolved_machine = machine or default_machine()
    now_ts = time.time() if now is None else float(now)
    now_local = datetime.fromtimestamp(now_ts)
    stamp = now_local.strftime("%Y-%m-%dT%H:%M")
    now_utc_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat(timespec="seconds")

    # Runs on other machines used that machine's logins: `orch sync-usage` there reports them.
    runs = [r for r in store.list_runs(limit=limit) if not r.get("remote")]
    resolver = build_resolver(store, runs, home=home)

    cache_path = primary_state / "files-v1.json"
    timeline_path = primary_state / "accounts.jsonl"
    cache = _load_cache(cache_path)
    fingerprint = resolver.fingerprint(salt)
    if (cache.get(CACHE_META_KEY) or {}).get("fingerprint") != fingerprint:
        cache = {}  # labels or account hashing changed: re-derive from the lookback window
    cache[CACHE_META_KEY] = {"fingerprint": fingerprint}

    active_claude = claude_account_now(home=resolved_home, salt=salt)
    tl = _load_timeline(primary_state, legacy_state)
    new_tl_entry: dict[str, Any] | None = None
    if active_claude and (not tl or tl[-1]["key"] != active_claude["key"]):
        new_tl_entry = {"at": now_ts, "key": active_claude["key"]}
        tl.append(new_tl_entry)

    sessions = _load_sessions(primary_state, legacy_state)
    statusline = _load_statusline(primary_state, legacy_state)

    if days and days > 0:
        since_dt = datetime.fromtimestamp(now_ts - days * 86400).replace(hour=0, minute=0, second=0, microsecond=0)
        since = since_dt.timestamp()
        day0 = since_dt.strftime("%Y-%m-%d")
        since_label = since_dt.isoformat()
    else:
        since = 0.0
        day0 = ""
        since_label = "all"

    claude_rows, seen_claude_sessions = collect_claude_usage(
        since=since,
        day0=day0,
        tl=tl,
        sessions=sessions,
        machine=resolved_machine,
        cache=cache,
        home=resolved_home,
        resolver=resolver,
    )
    codex_rows, codex_accounts = collect_codex_usage(
        since=since,
        day0=day0,
        machine=resolved_machine,
        cache=cache,
        home=resolved_home,
        resolver=resolver,
        salt=salt,
    )

    google_acct = google_account_now(home=resolved_home, salt=salt)
    agy_limits = agy_quota_limits() if fetch_limits else None

    orch_rows, orch_accounts = _collect_orch_runs_usage(
        runs,
        machine=resolved_machine,
        day0=day0,
        stamp=stamp,
        now_utc_iso=now_utc_iso,
        tl=tl,
        sessions=sessions,
        active_claude=active_claude,
        seen_claude_sessions=seen_claude_sessions,
        google_acct=google_acct,
        agy_limits=agy_limits,
        home=resolved_home,
        salt=salt,
    )

    # Assemble deduplicated accounts list across Codex, Claude, and Antigravity.
    accounts_by_id: dict[str, dict[str, Any]] = {}
    for a in codex_accounts:
        accounts_by_id[a["id"]] = dict(a)

    if active_claude:
        claude_doc: dict[str, Any] = {
            "id": active_claude["key"],
            "at": stamp,
            "provider": "anthropic",
            "lastMachine": resolved_machine,
            "lastSeen": now_utc_iso,
        }
        if active_claude.get("label"):
            claude_doc["label"] = active_claude["label"]
            claude_doc["email"] = ""
        elif active_claude.get("email"):
            claude_doc["email"] = active_claude["email"]
        if active_claude.get("tier"):
            claude_doc["tier"] = active_claude["tier"]
        accounts_by_id[claude_doc["id"]] = claude_doc

    machine_limits: dict[str, Any] | None = None
    if isinstance(statusline, dict):
        rl = statusline.get("rate_limits") or {}
        if isinstance(rl, dict) and (rl.get("five_hour") or rl.get("seven_day")):
            seen_acct = statusline.get("account") or (active_claude or {}).get("key") or ""
            machine_limits = {
                "id": sanitize_doc_id(resolved_machine),
                "at": statusline.get("at"),
                "machine": resolved_machine,
                "account": seen_acct,
                "fiveHour": rl.get("five_hour"),
                "sevenDay": rl.get("seven_day"),
            }
            if seen_acct:
                row = accounts_by_id.setdefault(
                    seen_acct,
                    {"id": seen_acct, "provider": "anthropic", "lastMachine": resolved_machine},
                )
                wins = [
                    {"key": k, "label": lab, **w}
                    for k, lab, w in (
                        ("seven_day", "Weekly", machine_limits["sevenDay"]),
                        ("five_hour", "5-hour", machine_limits["fiveHour"]),
                    )
                    if isinstance(w, dict)
                ]
                row["limits"] = {
                    "windows": wins,
                    "fiveHour": machine_limits["fiveHour"],
                    "sevenDay": machine_limits["sevenDay"],
                    "at": utc_of(machine_limits.get("at")),
                }

    for acct_id, doc in orch_accounts.items():
        if acct_id not in accounts_by_id:
            accounts_by_id[acct_id] = doc
        elif doc.get("limits") and not accounts_by_id[acct_id].get("limits"):
            accounts_by_id[acct_id]["limits"] = doc["limits"]

    for row in accounts_by_id.values():
        if row.get("limits"):
            row.setdefault("lastMachine", resolved_machine)

    accounts = list(accounts_by_id.values())
    usage_rows = claude_rows + codex_rows + orch_rows

    current = {
        "id": sanitize_doc_id(resolved_machine),
        "at": stamp,
        "machine": resolved_machine,
        "collectedAt": now_utc_iso,
        "prices": prices_metadata(),
        "account": (active_claude or {}).get("key", ""),
        "limits": machine_limits,
    }

    by_provider: dict[str, int] = collections.Counter(r["provider"] for r in usage_rows)
    limits_captured = {
        "anthropic": any(a.get("provider") == "anthropic" and bool(a.get("limits")) for a in accounts),
        "openai": any(a.get("provider") == "openai" and bool(a.get("limits")) for a in accounts),
        "google": any(a.get("provider") == "google" and bool(a.get("limits")) for a in accounts),
    }
    summary = {
        "machine": resolved_machine,
        "since": since_label,
        "scope": "include_roots" if resolver.restricted else "all-projects",
        "usageRows": len(usage_rows),
        "byProvider": dict(sorted(by_provider.items())),
        "accountsCount": len(accounts),
        "accounts": [
            {
                "id": a["id"],
                "provider": a.get("provider", "anthropic"),
                "hasLimits": bool(a.get("limits")),
                "windows": [w.get("key") for w in ((a.get("limits") or {}).get("windows") or [])],
                **({"label": a["label"]} if a.get("label") else {}),
                **({"email": a["email"]} if a.get("email") else {}),
            }
            for a in accounts
        ],
        "limitsCaptured": limits_captured,
        "dedupedClaudeSessions": len(seen_claude_sessions),
    }

    payload = {
        "machine": resolved_machine,
        "since": since_label,
        "current": current,
        "accounts": accounts,
        "usage": usage_rows,
        "summary": summary,
    }
    return payload, cache, cache_path, new_tl_entry, timeline_path


def collect_usage_payload(
    store: Store,
    *,
    days: float = 2.0,
    machine: str | None = None,
    fetch_limits: bool = True,
    limit: int = 500,
    home: Path | None = None,
    state_dir: Path | None = None,
    legacy_state_dir: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Side-effect-free collection of unified Claude, Codex, and Antigravity usage docs."""
    payload, _, _, _, _ = _collect_usage_state(
        store,
        days=days,
        machine=machine,
        fetch_limits=fetch_limits,
        limit=limit,
        home=home,
        state_dir=state_dir,
        legacy_state_dir=legacy_state_dir,
        now=now,
    )
    return payload


def sync_usage_to_dashboard(
    store: Store,
    *,
    dry_run: bool = False,
    days: float = 2.0,
    machine: str | None = None,
    fetch_limits: bool = True,
    limit: int = 500,
    status_url: str | None = None,
    write_secret: str | None = None,
    home: Path | None = None,
    state_dir: Path | None = None,
    legacy_state_dir: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Collect unified usage and POST it to the configured status webhook.

    ``dry_run`` never touches the network or the on-disk caches. Otherwise the
    incremental offset cache (``<ORCH_HOME>/usage/files-v1.json``) and the local Claude
    account timeline (``<ORCH_HOME>/usage/accounts.jsonl``) are written ONLY after every
    batch POST succeeded. Raises :class:`orch.webhook.WebhookNotConfigured` when no
    webhook URL is configured (checked before any scanning).
    """
    hook = None if dry_run else resolve_webhook(url=status_url, token=write_secret, home=home)
    payload, cache, cache_path, new_tl_entry, timeline_path = _collect_usage_state(
        store,
        days=days,
        machine=machine,
        fetch_limits=fetch_limits,
        limit=limit,
        home=home,
        state_dir=state_dir,
        legacy_state_dir=legacy_state_dir,
        now=now,
    )
    if hook is None:
        return {"dryRun": True, **payload}

    written_accounts = post_batch(hook, "accounts", payload["accounts"])
    written_machines = post_batch(hook, "machines", [payload["current"]])
    written_usage = post_batch(hook, "usage", payload["usage"])

    # Only persist cache & timeline after every batch POST succeeded.
    _save_cache(cache_path, cache)
    if new_tl_entry is not None:
        _append_timeline(timeline_path, new_tl_entry)

    return {
        "dryRun": False,
        "machine": payload["machine"],
        "url": hook.url,
        "writtenAccounts": written_accounts,
        "writtenMachines": written_machines,
        "writtenUsage": written_usage,
        "summary": payload["summary"],
    }
