"""Check PR metadata and the reviewer's head-bound family attestation before merging."""

import json
import re
import subprocess

from .guard import Refused, allowed_item, check_review, family, policy, verified_lock


def merge_check(repo: str, pr: int, *, head: str = "", reviewer: str = "", maker: str = "",
                tested_head: str | None = None) -> None:
    settings = policy()
    if not settings.required:
        raise Refused("Merge guard requires a configured lock")
    lock = verified_lock(settings)
    if not lock:
        return
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or pr < 1:
        raise Refused("Expected OWNER/REPO and a positive PR number")
    try:
        result = subprocess.run(
            ["gh", "api", f"repos/{repo}/pulls/{pr}"],
            capture_output=True, text=True, check=True, timeout=20,
        )
        data = json.loads(result.stdout)
        tags = re.findall(r"(?<![\w-])REM-\d+[a-z]?(?![\w-])", data["title"])
        branch = data["head"]["ref"]
        oid = data["head"]["sha"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        raise Refused("Cannot verify pull request metadata") from exc
    if len(tags) != 1:
        raise Refused("PR title must carry exactly one remediation item ID")
    item = allowed_item(lock, tags[0], repo.split("/")[1])
    if tested_head is not None and tested_head != head:
        raise Refused("Reviewed and tested commits differ")
    if not re.fullmatch("[0-9a-f]{40}", head) or head != oid:
        raise Refused("Reviewed head must match the PR head")
    # orch branch names include the effective provider. A shared GitHub login
    # alone carries no model attribution. Require explicit evidence for other refs.
    match = re.fullmatch(r"orch/.+-(claude|codex|agy|gemini)-\d{8}-\d{6}-[0-9a-f]+", branch)
    if match:
        if maker and family(maker) != family(match[1]):
            raise Refused("Maker conflicts with orch branch")
        maker = match[1]
    check_review(item, reviewer, maker)
