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
import unicodedata
import uuid

from .config import config_dir, expand_path, load_config, workspace_root
from .store import FINISHED_STATUSES, Store, sanitize_id, utc_now
from .webhook import env_file_path, post_need, resolve_webhook

PLAN = "REMEDIATION-PLAN-2026-12-29.md"
RECIPE = (
    'SHA-256 of UTF-8 JSON with sort_keys=True, separators=(",", ":"), ensure_ascii=False of object '
    '{"decision5bDeadlineUtc": lock["decision5bDeadlineUtc"], "grandfatheredRuns": lock["grandfatheredRuns"], '
    '"items": [{k: v for k, v in it.items() if k not in ("status", "receipt")} for it in lock["items"]], '
    '"signedParallelExceptions": lock["signedParallelExceptions"]}'
)
ADMIN_SCOPE = re.compile(r"^(?:governance|signing|metadata)(?:[- ]only)?[ \t]*(?::|$)", re.I)
# Match explicit assignments, not a maker's reference to a past review.
REVIEW = re.compile(
    r"^[ \t]*(?:[-*+][ \t]+)?(?:please[ \t]+)?"
    r"(?:(?:second|third|2nd|peer|final|independent(?:ly)?|cross-family|adversarial(?:ly)?|ruthlessly|code)[ \t]+)*"
    r"(?:(?:re-?)?review(?:ing|er)?\b|sign-off\b|verify\s+REM-)"
    r"|\breview(?:ing)?\s+REM-\d+|\bREM-\d+[a-z]?\b[: \t-]+review\b"
    r"|\[review\]|\brole:\s*review(?:er)?\b",
    re.I | re.M,
)
TAG = re.compile(r"REMEDIATION: ([A-Za-z0-9_-]+)")
ROADMAP_TAG = re.compile(r"[ \t]*([A-Z][A-Z0-9]*-[MP][0-9]+(?:\.P?[0-9]+)?)(?![\w-]|\.\w)")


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
        raise Refused("Duplicate JSON field")
    return dict(pairs)


def policy_path() -> Path:
    path = Path(os.environ.get("ORCH_GUARD_POLICY", config_dir() / "guard-policy.json")).expanduser()
    if not path.is_absolute():
        raise Refused("Guard policy path must be absolute")
    return path


def _visible(value: object) -> bool:
    return isinstance(value, str) and any(unicodedata.category(c)[0] in "LNPS" for c in value)


def read_policy() -> dict:
    path = policy_path()
    try:
        if path.is_symlink() or not path.is_file():
            raise Refused("Guard policy missing or unsafe")
        rules = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
        validate_policy(rules)
        return rules
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise Refused("Guard policy missing, unreadable or malformed") from exc


def validate_policy(rules: dict) -> None:
    for key in ("expectedPlanSha256", "expectedItemsSha256"):
        if not re.fullmatch("[0-9a-f]{64}", rules[key]):
            raise Refused("Invalid guard policy seal")
    for key in ("signers", "guardedRepos"):
        names = rules[key]
        if (not isinstance(names, list) or not names or not all(_visible(n) for n in names)
                or len(set(names)) != len(names)):
            raise Refused("Invalid guard policy names")
    if not _visible(rules["requiredParagraph"]):
        raise Refused("Empty guard policy paragraph")
    wake = rules["wakeTemplates"]
    if not re.fullmatch(r"[\w-]+", wake["area"]):
        raise Refused("Invalid wake directory")
    for key, fields in (("header", ["time"]), ("hourly", []), ("inbox", ["path"]),
                        ("run", ["id", "status", "time", "title"]), ("footer", ["brief"])):
        line = wake[key]
        if not _visible(line) or len(line.splitlines(keepends=True)) != 1 or line != line.strip():
            raise Refused("Invalid wake line")
        if re.findall(r"\{(\w+)\}", line) != fields or line.count("{") != len(fields) or line.count("}") != len(fields):
            raise Refused("Invalid wake fields")


def read_lock(settings: Policy) -> dict | None:
    path = settings.leads / "REMEDIATION-LOCK.json"
    try:
        lock = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
        if not isinstance(lock, dict):
            raise Refused("Invalid lock")
        return lock
    except FileNotFoundError:
        if not settings.required and not path.is_symlink():
            return None
        raise Refused("Required remediation lock missing")
    except (OSError, ValueError) as exc:
        raise Refused("Unreadable or malformed remediation lock") from exc


def check_lock(settings: Policy, lock: dict, rules: dict) -> dict | None:
    try:
        seal = rules["expectedPlanSha256"], rules["expectedItemsSha256"]
        if lock["plan"] != f"reports/leads/{PLAN}":
            raise Refused("Unexpected remediation plan")
        plan_hash = hashlib.sha256((settings.leads / PLAN).read_bytes()).hexdigest()
        if plan_hash != lock["planSha256"] or plan_hash != seal[0]:
            raise Refused("planSha256 mismatch")
        if lock.get("itemsSha256Recipe") != RECIPE:
            raise Refused("itemsSha256Recipe mismatch")
        digest = items_hash(lock)
        if digest != lock["itemsSha256"] or digest != seal[1]:
            raise Refused("itemsSha256 mismatch")
        repos = {repo for item in lock["items"] for repo in item["repos"]}
        if not repos.issuperset(rules["guardedRepos"]):
            raise Refused("Guard policy repository outside lock")
        if set(lock["signatures"]) != set(rules["signers"]) or any(
            s["signed"] is not True or (s["planSha256"], s["itemsSha256"]) != seal
            for s in lock["signatures"].values()
        ):
            raise Refused("Invalid lock signatures")
        # All callers, including merge and session hooks, rely on this order.
        if type(lock["active"]) is not bool:
            raise Refused("Invalid lock state")
        words = lock.get("liftedWords")
        if lock.get("liftedBy") == "owner" and _visible(words):
            return None
        if not lock["active"]:
            raise Refused("Lock tamper: inactive without owner lift")
        return lock
    except Refused:
        raise
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as exc:
        raise Refused("Unreadable or malformed remediation lock or plan") from exc


def _verified(settings: Policy) -> tuple[dict | None, dict | None]:
    lock = read_lock(settings)
    if lock is None:
        return None, None
    rules = read_policy()
    return check_lock(settings, lock, rules), rules


def verified_lock(settings: Policy) -> dict | None:
    return _verified(settings)[0]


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


def _roadmap_rows(data: object, key: str) -> Iterator[dict]:
    rows = data.get(key) if isinstance(data, dict) else None
    if isinstance(rows, list):
        yield from (row for row in rows if isinstance(row, dict))


def _roadmap_item(prompt: str) -> str:
    """Verify an explicit unlocked tag without imposing phase order across domains."""
    match = ROADMAP_TAG.match(prompt)
    if not match:
        return ""
    tag = match[1]
    files = list((workspace_root() / "architecture/roadmap").glob("*.json"))
    if not files:
        return ""
    for path in files:
        if path.is_symlink() or not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
        except (OSError, ValueError, RecursionError):
            # An unreadable domain cannot verify an ID or block unrelated domains.
            continue
        for milestone in _roadmap_rows(data, "milestones"):
            if milestone.get("id") == tag or any(p.get("id") == tag for p in _roadmap_rows(milestone, "phases")):
                return tag
    raise Refused(f"Unknown roadmap ID {tag}. Use a milestone or phase ID defined in architecture/roadmap/*.json")


def _body(prompt: str) -> str:
    return prompt.partition("\n")[2] if _tag(prompt) else prompt


def _admin_scope(title: str, prompt: str) -> bool:
    first_line = _body(prompt).lstrip().partition("\n")[0]
    return any(ADMIN_SCOPE.match(text.strip()) for text in (title, first_line))


def _wake(leads: Path, run_id: str, message: str, store: Store | None, templates: dict) -> bool:
    area = leads / templates["area"]
    lines = message.split("\n")
    header = re.escape(templates["header"]).replace(re.escape("{time}"), r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
    if len(lines) < 3 or not re.fullmatch(header, lines[0]):
        return False
    if lines[-1] != templates["footer"].format(brief=area / "BRIEF.md"):
        return False
    if (area / "lead-run.txt").read_text().split() != [run_id]:
        return False
    news = lines[1:-1]
    if news == [templates["hourly"]]:
        return True
    inbox_pattern = re.escape(templates["inbox"]).replace(re.escape("{path}"), "(.+)")
    run_prefix = re.escape(templates["run"].partition("{id}")[0])
    runs: set[str] | None = None
    inbox = False
    for line in news:
        note = re.fullmatch(inbox_pattern, line)
        if note:
            inbox = True
            path = Path(note[1])
            if (path.parent != area / "inbox" or path.suffix != ".md" or path.is_symlink()
                    or not path.is_file() or line != templates["inbox"].format(path=path)):
                return False
            continue
        match = re.match(run_prefix + r"([\w.-]+)", line)
        if inbox or not match or store is None:
            return False
        if runs is None:
            runs = {row.split()[0] for row in (area / "runs.txt").read_text().splitlines() if row.strip()}
        rid = match[1]
        if rid not in runs:
            return False
        runs.remove(rid)
        run = store.get_run(rid)
        if not run or run["status"] not in FINISHED_STATUSES:
            return False
        if line != templates["run"].format(id=rid, status=run["status"], time=run["ended_at"][11:16],
                                           title=run["title"]):
            return False
    return True


def _item(lock: dict, repo: str, run_id: str, title: str, prompt: str, provider: str,
          original: str | None) -> tuple[str, bool]:
    tag = _tag(prompt)
    grandfathered = False
    if original is not None:
        previous = _tag(original)
        for entry in lock["grandfatheredRuns"]:
            if entry["runId"] == run_id and entry["disposition"] == "active_exception":
                grandfathered = True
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
    if REVIEW.search(title) or REVIEW.search(_body(prompt)):
        check_review(item, provider)
    return tag, grandfathered


def _append(path: Path, record: dict) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as log:
        log.write(json.dumps(record) + "\n")
        log.flush()
        os.fsync(log.fileno())


def _override(leads: Path, run_id: str, words: str) -> None:
    if not _visible(words):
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
        return []
    if not isinstance(paths, list) or not all(isinstance(p, str) and p.strip() for p in paths):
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
        if conflicts and paths:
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
            override: str | None = None, non_heavy: bool = False, paths: list[str] | None = None,
            store: Store | None = None) -> Iterator[Path | None]:
    """Reserve before cloning. A detached launch hands off cleanup to supervisor.main."""
    settings = policy()
    leads = settings.leads
    lock, rules = _verified(settings)
    if "\u2014" in title or "\u2014" in prompt:
        raise Refused("Title or prompt contains U+2014")
    if type(non_heavy) is not bool:
        raise Refused("non_heavy must be a boolean")
    path = None
    try:
        wake = (rules is not None and original is not None
                and _wake(leads, run_id, prompt, store, rules["wakeTemplates"]))
        item = ""
        grandfathered = False
        if lock and not wake:
            item, grandfathered = _item(lock, repo, run_id, title, prompt, provider, original)
        elif not lock and not wake:
            item = _roadmap_item(prompt)
        if rules and repo in rules["guardedRepos"] and not (wake or grandfathered or _admin_scope(title, prompt)):
            brief = re.sub(r"(?m)^\s*> ?", "", prompt + "\n" + (original or ""))
            if " ".join(rules["requiredParagraph"].split()) not in " ".join(brief.split()):
                raise Refused("Missing required verbatim paragraph")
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
