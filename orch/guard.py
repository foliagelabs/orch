"""Local dispatch policy shared by the supervisor, merge checks and session hooks."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Iterator
import uuid

from .config import expand_path, load_config, workspace_root
from .store import sanitize_id, utc_now
from .webhook import env_file_path, post_need, resolve_webhook

# Rev 2.2. Replacing both the lock and its self-reported signatures must fail too.
PLAN = "REMEDIATION-PLAN-2026-12-29.md"
SEAL = (
    "04602ee36157d51af59b6ea2adc980ebc174ba11d7b5d1526f95021c74ab13b6",
    "ace15778f640ad8f294c6769dcf3381254081a64c2fa9ab5d5f5b780ddcf6a67",
)
RECIPE = (
    'SHA-256 of UTF-8 JSON with sort_keys=True, separators=(",", ":"), ensure_ascii=False of object '
    '{"decision5bDeadlineUtc": lock["decision5bDeadlineUtc"], "grandfatheredRuns": lock["grandfatheredRuns"], '
    '"items": [{k: v for k, v in it.items() if k not in ("status", "receipt")} for it in lock["items"]], '
    '"signedParallelExceptions": lock["signedParallelExceptions"]}'
)
SIGNERS = {"orgLead", "plantsLead", "codexAstra63", "claudeGovernance"}
PARAGRAPH = (
    'Nothing borrowed, nothing made up. Show a species only if its shape, leaves, '
    'bark, leaf colour, season and size are all its own, each with a measured, '
    'fitted or cited origin. No donor, no relative, no generic scan, no fallback, '
    'also not for now. Missing means empty or the "in the works" marker, and '
    '"unknown" in the data. New work is written in World\'s own code and tried at a '
    'real place there; there are no separate Labs. Say "in World" only with a dated '
    'picture pair. Snow, water and sound only from the place itself. Sand, soil '
    'and rock from the place itself, or a scan of the same material that is proven '
    'to match photographs and measurements of that place, recorded as "matched"; '
    'similar is not a match. Clouds are grown by our simulation, never '
    'pictures. Delete nothing that draws something before World draws it at least as '
    'well, shown by a dated picture pair.'
)
SUBJECT = re.compile(r"\b(world|plants?|catalog(?:ue)?s?|vegetation|botany|atlas|seed[-_ ]?banks?|[\w]+-engine)\b", re.I)
TAG = re.compile(r"REMEDIATION: ([A-Za-z0-9_-]+)")


class Refused(ValueError):
    """Safe for display on either front door."""


@dataclass(frozen=True)
class Policy:
    leads: Path
    required: bool
    conflicts: bool
    script: Path | None


def policy() -> Policy:
    cfg = load_config()
    setting = cfg.get("dispatch_guard", {})
    if isinstance(setting, str):
        setting = {"script": setting}
    if not isinstance(setting, dict) or set(setting) - {"leads_dir", "conflicts", "script"}:
        raise Refused("Invalid dispatch_guard configuration")
    conflicts = setting.get("conflicts", True)
    if type(conflicts) is not bool:
        raise Refused("Invalid dispatch_guard.conflicts")
    for key in ("leads_dir", "script"):
        if key in setting and (not isinstance(setting[key], str) or not setting[key].strip()):
            raise Refused("Invalid dispatch_guard path")
    if "leads_dir" in setting:
        leads = expand_path(setting["leads_dir"])
    elif cfg.get("workspace_root"):
        leads = expand_path(cfg["workspace_root"]).resolve() / "reports/leads"
    else:
        leads = workspace_root() / "reports/leads"
    script = expand_path(setting["script"]) if "script" in setting else None
    if not leads.is_absolute() or (script and not script.is_absolute()):
        raise Refused("Guard paths must be absolute")
    return Policy(leads, "dispatch_guard" in cfg or (leads / PLAN).exists(), conflicts, script)


def items_hash(lock: dict) -> str:
    payload = {k: lock[k] for k in ("decision5bDeadlineUtc", "grandfatheredRuns", "signedParallelExceptions")}
    payload["items"] = [{k: v for k, v in row.items() if k not in ("status", "receipt")} for row in lock["items"]]
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _unique(pairs: list) -> dict:
    if len(dict(pairs)) != len(pairs):
        raise Refused("Duplicate lock field")
    return dict(pairs)


def verified_lock(settings: Policy) -> dict | None:
    path = settings.leads / "REMEDIATION-LOCK.json"
    try:
        try:
            lock = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
        except FileNotFoundError:
            if not settings.required and not path.is_symlink():
                return None
            raise Refused("Required remediation lock missing")
        if type(lock["active"]) is not bool:
            raise Refused("Invalid lock state")
        words = lock.get("liftedWords")
        if lock.get("liftedBy") == "owner" and isinstance(words, str) and words.strip():
            return None
        if not lock["active"]:
            return None
        if lock["plan"] != f"reports/leads/{PLAN}":
            raise Refused("Unexpected remediation plan")
        plan_hash = hashlib.sha256((settings.leads / PLAN).read_bytes()).hexdigest()
        if plan_hash != lock["planSha256"] or plan_hash != SEAL[0]:
            raise Refused("planSha256 mismatch")
        if lock.get("itemsSha256Recipe") != RECIPE:
            raise Refused("itemsSha256Recipe mismatch")
        digest = items_hash(lock)
        if digest != lock["itemsSha256"] or digest != SEAL[1]:
            raise Refused("itemsSha256 mismatch")
        if set(lock["signatures"]) != SIGNERS or any(
            s["signed"] is not True or (s["planSha256"], s["itemsSha256"]) != SEAL
            for s in lock["signatures"].values()
        ):
            raise Refused("Invalid lock signatures")
        return lock
    except Refused:
        raise
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as exc:
        raise Refused("Unreadable or malformed remediation lock or plan") from exc


def allowed_item(lock: dict, tag: str, repo: str) -> dict:
    rows = lock["items"]
    item = next((row for row in rows if row["id"] == tag), None)
    if not item or repo not in item["repos"]:
        raise Refused("Unknown remediation item or repository outside item scope")
    current = min((i["phase"] for i in rows if i.get("status") != "verified_live"), default=0)
    if item["phase"] > current and not any(e["itemId"] == tag for e in lock["signedParallelExceptions"]):
        raise Refused("Remediation item out of phase")
    return item


def family(provider: str) -> str:
    return {"agy": "gemini", "antigravity": "gemini"}.get(provider, provider)


def check_review(item: dict, reviewer: str, maker: str | None = None) -> None:
    makers = {m["family"] for m in item["makers"]}
    reviewers = {r["family"] for r in item["reviewers"]}
    if makers & reviewers or family(reviewer) not in reviewers or (maker is not None and family(maker) not in makers):
        raise Refused("Cross-family review required by lock")


def _tag(text: str) -> str:
    match = TAG.fullmatch(text.partition("\n")[0].removesuffix("\r"))
    return match[1] if match else ""


def _wake(leads: Path, run_id: str, message: str) -> bool:
    plants = leads / "plants"
    if not re.fullmatch(r"WAKE \d\d:\d\dZ", message.partition("\n")[0]):
        return False
    if not message.endswith(f'\nFollow "Each time you are woken" in {plants / "BRIEF.md"}. End the turn when nothing is runnable.'):
        return False
    news = message.splitlines()[1:-1]
    if not news or not all(line == "- hourly check, nothing new" or line.startswith(
            ("- run ", "- message from the organisation lead: ")) for line in news):
        return False
    return (plants / "lead-run.txt").read_text().split()[:1] == [run_id]


def _item(lock: dict, repo: str, run_id: str, title: str, prompt: str, provider: str, original: str | None) -> str:
    tag = _tag(prompt)
    if original is not None:
        previous = _tag(original)
        for entry in lock["grandfatheredRuns"]:
            if entry["runId"] == run_id and entry["disposition"] == "active_exception":
                previous = entry["itemId"]
                tag = tag or previous
        if previous and tag and tag != previous:
            raise Refused("Steer cannot switch remediation items")
        if not tag and previous and not prompt.lstrip().startswith("REMEDIATION:"):
            if allowed_item(lock, previous, repo).get("status") == "in_progress":
                tag = previous
    if not tag:
        raise Refused("First line must be REMEDIATION: <item-id>")
    item = allowed_item(lock, tag, repo)
    body = prompt.partition("\n")[2] if _tag(prompt) else prompt
    review = r"^\s*(?:please\s+)?(?:independent(?:ly)?\s+)?review(?:ing)?\b|\breview(?:ing)?\s+REM-\d+"
    if re.search(review, title, re.I) or re.search(review, body, re.I):
        check_review(item, provider)
    return tag


def _append(path: Path, record: dict) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as log:
        log.write(json.dumps(record) + "\n")
        log.flush()
        os.fsync(log.fileno())


def _override(leads: Path, run_id: str, words: str) -> None:
    if not isinstance(words, str) or not words.strip():
        raise Refused("Guard override requires owner words")
    leads.mkdir(mode=0o700, parents=True, exist_ok=True)
    audit = {"at": utc_now(), "run": run_id, "ownerWordsSha256": hashlib.sha256(words.encode()).hexdigest()}
    _append(leads / "guard-overrides.log", audit)
    need = {"id": "guard-" + uuid.uuid4().hex, "at": audit["at"], "open": True, "lane": "orch",
            "title": "Orch guard override", "priority": "needed-now", "text": "Check the local guard override log."}
    try:
        env = env_file_path()
        if env.exists() and env.stat().st_mode & 0o077:
            raise Refused("Status env file is not private")
        post_need(resolve_webhook(), need)
    except Exception:
        need["delivery"] = "failed"
        print("ALARM: guard override Dashboard delivery failed", file=sys.stderr)
    _append(leads / "health-alerts.log", need)


def _paths(paths: list[str] | None) -> list[Path]:
    if paths is None:
        return [Path(".")]
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p.strip() for p in paths):
        raise Refused("Invalid WIP paths")
    result = [Path(p) for p in paths]
    if any(p.is_absolute() or ".." in p.parts for p in result):
        raise Refused("WIP paths must be repository relative")
    return result


@contextmanager
def _exclusive(directory: Path) -> Iterator[None]:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / ".lock").open("a") as mutex:
        fcntl.flock(mutex, fcntl.LOCK_EX)
        yield


def claim_path(settings: Policy, repo: str, run_id: str) -> Path:
    return settings.leads / "wip" / f"{sanitize_id(repo)}--{sanitize_id(run_id)}.json"


def _claim(path: Path, repo: str, item: str, paths: list[Path], conflicts: bool) -> None:
    with _exclusive(path.parent):
        if conflicts:
            for other in path.parent.glob(f"{sanitize_id(repo)}--*.json"):
                held = _paths(json.loads(other.read_text()).get("paths"))
                if any(a.is_relative_to(b) or b.is_relative_to(a) for a in held for b in paths):
                    raise Refused("Conflicting WIP lock")
        with path.open("x") as claim:
            json.dump({"item": item, "repo": repo, "since": utc_now(), "pid": os.getpid(),
                       "paths": list(map(str, paths))}, claim)


def adopt(path: Path) -> None:
    with _exclusive(path.parent):
        data = json.loads(path.read_text())
        data["pid"] = os.getpid()
        path.write_text(json.dumps(data))


def release(path: Path | None) -> None:
    if path and path.parent.exists():
        with _exclusive(path.parent):
            path.unlink(missing_ok=True)


@contextmanager
def reserve(*, repo: str, run_id: str, title: str, prompt: str, provider: str, original: str | None = None,
          override: str | None = None, non_heavy: bool = False, paths: list[str] | None = None) -> Iterator[Path | None]:
    """Reserve before cloning. A detached launch hands off cleanup to supervisor.main."""
    settings = policy()
    leads = settings.leads
    lock = verified_lock(settings)
    if "\u2014" in prompt:
        raise Refused("Prompt contains U+2014")
    if type(non_heavy) is not bool:
        raise Refused("non_heavy must be a boolean")
    path = None
    try:
        wake = original is not None and _wake(leads, run_id, prompt)
        item = ""
        if lock and not wake:
            item = _item(lock, repo, run_id, title, prompt, provider, original)
        if not wake and SUBJECT.search(f"{repo} {title} {prompt}"):
            brief = re.sub(r"(?m)^\s*> ?", "", prompt + "\n" + (original or ""))
            if PARAGRAPH not in " ".join(brief.split()):
                raise Refused("Missing verbatim 23 Dec paragraph")
        if override is not None:
            _override(leads, run_id, override)
        hold = Path.home() / ".foliage-lanes/hold"
        if not (non_heavy or wake or override) and (hold.exists() or hold.is_symlink()):
            raise Refused("Heavy work on hold")
        requested = _paths(paths)
        if settings.script:
            request = {"repo": repo, "run_id": run_id, "title": title, "prompt": prompt, "provider": provider,
                       "item": item, "steer": original is not None}
            result = subprocess.run([str(settings.script)], input=json.dumps(request), text=True,
                                    capture_output=True, timeout=10)
            if result.returncode:
                raise Refused("Configured dispatch_guard refused")
        if not wake and (settings.required or leads.is_dir()):
            path = claim_path(settings, repo, run_id)
            _claim(path, repo, item, requested, settings.conflicts and not override)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, AttributeError) as exc:
        raise Refused("Guard could not verify local policy or reserve work") from exc
    try:
        yield path
    except BaseException:
        release(path)
        raise
    else:
        if original is not None:
            release(path)
