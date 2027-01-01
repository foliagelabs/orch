"""Check PR metadata and the reviewer's head-bound family attestation before merging.

An active remediation lock applies its own item, phase and listed-family rules. With the lock lifted
the check still refuses a merge unless the attested commits equal the live PR head and the reviewer's
family differs from the maker's.
"""

import json
import re
import subprocess

from .guard import Refused, allowed_item, check_review, family, policy, verified_lock

FAMILIES = ("claude", "codex", "gemini")
TIERS = (0, 1, 2)
# orch branch names include the effective provider. A shared GitHub login
# alone carries no model attribution. Require explicit evidence for other refs.
RUN_SEGMENT = r"-(claude|codex|agy|gemini)-\d{8}-\d{6}-[0-9a-f]+"
ORCH_BRANCH = re.compile(r"orch/.+" + RUN_SEGMENT)


def _known_family(value: object, role: str) -> str:
    name = family(value.strip().lower()) if isinstance(value, str) else ""
    if name not in FAMILIES:
        raise Refused(f"Missing or unknown {role} family")
    return name


def _branch_maker(branch: str) -> str:
    """Maker family named by an orch branch, or "" for other refs.

    Every run segment in the name counts, not only the last one, so a second segment appended to a
    real run name cannot replace its maker. A name whose segments disagree is refused outright.
    """
    if not branch.startswith("orch/"):
        return ""
    found = {family(provider) for provider in re.findall(RUN_SEGMENT, branch)}
    if len(found) > 1:
        raise Refused("Ambiguous orch branch: run segments name different makers")
    return found.pop() if found else ""


def _check_unlocked(oid: str, branch: str, head: str, tested_head: str | None, reviewer: str, maker: str,
                    tier: int) -> None:
    """Rails that hold with no active lock: exact head and cross-family review."""
    if not isinstance(oid, str) or not re.fullmatch("[0-9a-f]{40}", oid) or not isinstance(branch, str):
        raise Refused("Cannot verify pull request metadata")
    # Tier 0 (docs, lists, manifests) merges on the cross-family lead's own read of the diff, so one
    # pinned commit is enough. Higher tiers need the reviewer's commit and the helper's tested commit.
    if tier != 0 and not (head and tested_head):
        raise Refused("Tier 1 and Tier 2 merges require both --head and --tested-head")
    pins = ([head] if head else []) + ([tested_head] if tested_head is not None else [])
    if not pins:
        raise Refused("Merge check requires the reviewed or tested head")
    if len(set(pins)) != 1:
        raise Refused("Reviewed and tested commits differ")
    if pins[0] != oid:
        raise Refused("Reviewed head must match the PR head")
    named = _branch_maker(branch)
    if named:
        if maker and _known_family(maker, "maker") != named:
            raise Refused("Maker conflicts with orch branch")
        maker = named
    if _known_family(reviewer, "reviewer") == _known_family(maker, "maker"):
        raise Refused("Cross-family review required: reviewer and maker share a family")


def merge_check(repo: str, pr: int, *, head: str = "", reviewer: str = "", maker: str = "",
                tested_head: str | None = None, tier: int = 2) -> None:
    settings = policy()
    if not settings.required:
        raise Refused("Merge guard requires a configured lock")
    lock = verified_lock(settings)
    if type(tier) is not int or tier not in TIERS:
        raise Refused("Tier must be 0, 1 or 2")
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
    if not lock:
        # A lifted lock drops the item and phase rules only. The tier never relaxes an active lock.
        _check_unlocked(oid, branch, head, tested_head, reviewer, maker, tier)
        return
    if len(tags) != 1:
        raise Refused("PR title must carry exactly one remediation item ID")
    item = allowed_item(lock, tags[0], repo.split("/")[1])
    if tested_head is not None and tested_head != head:
        raise Refused("Reviewed and tested commits differ")
    if not re.fullmatch("[0-9a-f]{40}", head) or head != oid:
        raise Refused("Reviewed head must match the PR head")
    match = ORCH_BRANCH.fullmatch(branch)
    if match:
        if maker and family(maker) != family(match[1]):
            raise Refused("Maker conflicts with orch branch")
        maker = match[1]
    check_review(item, reviewer, maker)
