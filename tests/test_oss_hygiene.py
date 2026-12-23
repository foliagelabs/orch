"""Open-source hygiene guard: the published tree must not leak private data.

Every tracked file (plus untracked files that are not ignored, i.e. anything the next
commit could publish) and every file *name* is checked for:

* personal home-directory paths (``/home/<user>``, ``/Users/<user>``, ``C:\\Users\\<user>``);
* email addresses outside the reserved example domains and GitHub noreply addresses;
* strings shaped like live credentials (API keys, access tokens, private key blocks);
* private network addresses (RFC 1918, link-local, VPN mesh range, IPv6 unique-local and
  link-local) and LAN host names; loopback and the documentation ranges are fine;
* ssh material: known_hosts entries, public keys, key fingerprints and ``user@host`` targets
  whose user is not a placeholder;
* em dashes (the character or its HTML entity);
* pre-release private configuration (the old environment-variable prefix and hash salt);
* private terms: maintainer usernames and hostnames, internal repositories and endpoints.

Private terms are stored as salted SHA-256 fingerprints instead of plaintext, so the guard
does not itself advertise what it protects. Fingerprints deter casual discovery; they are
not secrets. Extend the list locally, without committing anything, by pointing
``ORCH_HYGIENE_DENYLIST`` at a text file (one term per line, ``#`` starts a comment).
Terms match case-insensitively against tokens of letters and digits joined by ``-``,
``.``, ``/`` or ``_`` (for example ``acme-internal``, ``corp.example.dev``, ``dev/acme``).
To add a fingerprint to this file::

    printf '%s' 'orch-hygiene:<term in lowercase>' | sha256sum | cut -c1-16
"""

from __future__ import annotations

import functools
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import tomllib
import unittest
from unittest import mock

import orch

REPO_ROOT = Path(__file__).resolve().parent.parent
FINGERPRINT_SALT = "orch-hygiene:"
MAX_TERM_WORDS = 5
SKIP_DIRS = frozenset(
    {".git", "__pycache__", ".venv", "venv", "build", "dist", ".mypy_cache", ".pytest_cache", ".ruff_cache", "node_modules"}
)

# sha256(FINGERPRINT_SALT + term)[:16] for lowercase terms that must never ship.
PRIVATE_TERM_FINGERPRINTS = frozenset(
    {
        "709222ff3cc54d6c",
        "1231f04278d33147",
        "439cb868bc539433",
        "be26d3e9a3694837",
        "e20be6a7c3f31410",
        "95f52251aa3e8de4",
        "436b13d05d39c40e",
        "0f7120bed144cb16",
        "ad93a0084d3eb04d",
        "5d116f120607529b",
        "cf199131efb3833c",
        "f5fe05cb92f69dbe",
        "f7b10218cffb457e",
        "a5f364e50c02394c",
        "0ef998231f01b4a0",
        "35f480ddda826663",
        "91091eea951dc14e",
        "4d6e0682fd8274d1",
        "c6f49f9f66260a13",
        "61763b98a98212a6",
        "f6e94a054ce8f26f",
        "9a844bca3cfe2dd0",
        "ef69a84a16c31913",
        "758e9cc03eab49fd",
        "9f538709239e4ee5",
        "2585d1420b4fa485",
        "226eee45c53a5a7f",
        "cef3bbc901612df0",
        "4355a44477cbd882",
        "69924bffe0a26b12",
        "5149fdd9b9d0f3a8",
        "c4c466e999b3e724",
        "646c2f18ee11e13f",
        "ba3096ed66205f76",
        "25a6f1e21bfc4c67",
        "85be9b5709963824",
        "3ba987c34e274266",
        "89e1dc53f62d166c",
        "7757a49d35620387",
        "e095ab7c8e09549a",
        "bbdd083e36d362ee",
        "895b43208bc8a853",
        "6c54a261d166194d",
        "b3edd845c8c98a37",
    }
)

ALLOWED_EMAIL_DOMAINS = ("example.com", "example.org", "example.net", "users.noreply.github.com")
RESERVED_EMAIL_TLDS = (".example", ".test", ".invalid", ".localhost")  # RFC 2606 / RFC 6761
ALLOWED_EMAILS = frozenset({"git@github.com"})

# Each pattern is written so that its own source text cannot match it; the positive
# controls below build real-looking samples at runtime instead of storing them.
HOME_PATH_RE = re.compile(r"(?<![\w.-])/(?:home|Users)/[A-Za-z0-9_][A-Za-z0-9_.-]*|\b[A-Za-z]:\\+Users\\+[A-Za-z0-9_]")
EMAIL_RE = re.compile(r"([\w.%+-]+)@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})\b")
CREDENTIAL_RES = {
    "Anthropic API key": re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
    "OpenAI API key": re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{32,}"),
    "GitHub token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"),
    "AWS access key id": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "Google API key": re.compile(r"\bAIza[0-9A-Za-z_-]{35}"),
    "Slack token": re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    "private key block": re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"),
    "hard-coded bearer token": re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{32,}"),
}
LEGACY_RES = {
    "pre-release environment variable prefix": re.compile(r"\bFOLIAGE_[A-Z]"),
    "pre-release hash salt": re.compile(r"""(?i)["']foliage:"""),
}
# 10/8, 172.16/12, 192.168/16, 169.254/16 and 100.64/10. Four full octets, so version strings pass.
PRIVATE_IPV4_RE = re.compile(
    r"(?<![\w.])(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168|169\.254|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))"
    r"\.\d{1,3}\.\d{1,3}(?!\w|\.\d)"
)
# Unique-local (fc00, 7 bits) and link-local (fe80, 10 bits): a full first group followed by at least two more colon-separated parts.
PRIVATE_IPV6_RE = re.compile(r"(?i)(?<![\w:])(?:f[cd][0-9a-f]{2}|fe[89ab][0-9a-f]):(?:[0-9a-f]{0,4}:)+[0-9a-f]{0,4}(?![\w:])")
# A label before the suffix is required, so ``~/.local/share`` and ``.local/bin`` are not host names.
LAN_HOST_RE = re.compile(
    r"(?i)(?<![\w.-])[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9-]+)*\.(?:local|lan|home\.arpa|internal|ts\.net)(?![\w(-]|\.\w)"
)
SSH_RES = {
    "ssh public key or known_hosts entry": re.compile(
        r"\b(?:ssh-(?:ed25519|rsa)|ecdsa-sha2-nistp\d+)(?:@openssh\.com)?\s+AAAA[A-Za-z0-9+/]{20,}"
    ),
    "ssh key fingerprint": re.compile(r"\bSHA256:[A-Za-z0-9+/]{43}(?![A-Za-z0-9+/])"),
}
# ``user@host`` without a dot (dotted ones are caught as email addresses). Not preceded by characters
# of npm scopes, paths or longer words; not followed by what makes it a version, ref or path.
SSH_TARGET_RE = re.compile(r"(?<![\w.@/+%{}$-])([a-z_][a-z0-9_-]*)@([A-Za-z][A-Za-z0-9-]*)(?![\w@/({-]|\.\w)")
PLACEHOLDER_USERS = frozenset({"alice", "bob", "carol", "git"})
ALLOWED_TARGETS = frozenset({"user@host", "orch@localhost"})  # the generic form, and orch's own commit author
EM_DASH_RE = re.compile("\\u2014|&" + "mdash;")
TOKEN_RE = re.compile(r"[a-z0-9]+(?:[-./_][a-z0-9]+)*")
JOINER_RE = re.compile(r"([-./_])")


@functools.lru_cache(maxsize=None)
def fingerprint(term: str) -> str:
    return hashlib.sha256((FINGERPRINT_SALT + term.strip().lower()).encode("utf-8")).hexdigest()[:16]


def candidate_terms(text: str) -> set[str]:
    """All runs of 1..MAX_TERM_WORDS consecutive words inside each joined token."""
    terms: set[str] = set()
    for match in TOKEN_RE.finditer(text.lower()):
        parts = JOINER_RE.split(match.group(0))
        words, joiners = parts[0::2], parts[1::2]
        for start in range(len(words)):
            term = words[start]
            terms.add(term)
            for end in range(start + 1, min(len(words), start + MAX_TERM_WORDS)):
                term += joiners[end - 1] + words[end]
                terms.add(term)
    return terms


def email_allowed(local: str, domain: str) -> bool:
    domain = domain.lower()
    if f"{local.lower()}@{domain}" in ALLOWED_EMAILS or domain.endswith(RESERVED_EMAIL_TLDS):
        return True
    return any(domain == allowed or domain.endswith("." + allowed) for allowed in ALLOWED_EMAIL_DOMAINS)


def scan_line(line: str, fingerprints: frozenset[str] = PRIVATE_TERM_FINGERPRINTS) -> list[str]:
    """Problems found in one line. Never echoes credential values (CI logs are public)."""
    problems: list[str] = []
    if HOME_PATH_RE.search(line):
        problems.append("personal home-directory path")
    for match in EMAIL_RE.finditer(line):
        local, domain = match.group(1), match.group(2)
        if not email_allowed(local, domain):
            problems.append(f"email address ({local[:2]}…@{domain})")
    problems.extend(f"possible {kind}" for kind, rx in CREDENTIAL_RES.items() if rx.search(line))
    problems.extend(kind for kind, rx in LEGACY_RES.items() if rx.search(line))
    if PRIVATE_IPV4_RE.search(line) or PRIVATE_IPV6_RE.search(line):
        problems.append("private network address")
    if LAN_HOST_RE.search(line):
        problems.append("LAN host name")
    problems.extend(kind for kind, rx in SSH_RES.items() if rx.search(line))
    if any(m.group(1) not in PLACEHOLDER_USERS and m.group(0) not in ALLOWED_TARGETS for m in SSH_TARGET_RE.finditer(line)):
        problems.append("ssh target with a non-placeholder user")
    if EM_DASH_RE.search(line):
        problems.append("em dash")
    hits = {fingerprint(term) for term in candidate_terms(line)} & fingerprints
    problems.extend(f"private term (fingerprint {fp})" for fp in sorted(hits))
    return problems


def local_denylist() -> frozenset[str]:
    raw = os.environ.get("ORCH_HYGIENE_DENYLIST", "").strip()
    if not raw:
        return frozenset()
    lines = Path(raw).expanduser().read_text(encoding="utf-8").splitlines()
    return frozenset(fingerprint(t) for t in (line.strip() for line in lines) if t and not t.startswith("#"))


def _walk_files() -> set[str]:
    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.endswith(".egg-info")]
        for name in filenames:
            if not name.endswith((".pyc", ".pyo")):
                found.add((Path(dirpath) / name).relative_to(REPO_ROOT).as_posix())
    return found


def repo_files() -> list[str]:
    """Tracked plus untracked-but-not-ignored files; falls back to a tree walk outside git."""
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return sorted(_walk_files())
    return sorted({name for name in proc.stdout.decode("utf-8", "surrogateescape").split("\0") if name})


def read_text(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8192]:
        return None  # binary files are not scanned; keep binaries out of the repo
    return data.decode("utf-8", errors="replace")


class TestOpenSourceHygiene(unittest.TestCase):
    def test_published_tree_has_no_private_data(self) -> None:
        fingerprints = PRIVATE_TERM_FINGERPRINTS | local_denylist()
        files = repo_files()
        for required in ("LICENSE", "NOTICE", "README.md", "orch/cli.py", "tests/test_oss_hygiene.py"):
            self.assertIn(required, files, "file discovery is broken: the guard would scan nothing")
        problems: list[str] = []
        for rel in files:
            problems.extend(f"{rel} (file name): {p}" for p in scan_line(rel, fingerprints))
            path = REPO_ROOT / rel
            if path.is_symlink() or not path.is_file():
                continue  # deleted in the work tree, or a link we do not follow
            text = read_text(path)
            if text is None:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                problems.extend(f"{rel}:{lineno}: {p}" for p in scan_line(line, fingerprints))
        self.assertFalse(problems, "private data in the published tree:\n  " + "\n  ".join(problems))

    def test_scanner_catches_planted_leaks(self) -> None:
        canary = fingerprint("canary-term")
        self.assertEqual(canary, "614fb77790785fde")  # same scheme as the printf | sha256sum recipe
        planted = {
            "home path": "/".join(("", "home", "someone", "src")),
            "macOS home path": "see " + "/".join(("", "Users", "someone")),
            "Windows home path": "C:" + "\\" + "Users" + "\\" + "someone",
            "email": "someone" + "@" + "corp-mail.io",
            "GitHub token": "gh" + "p_" + "A1b2" * 9,
            "AWS access key id": "AKIA" + "Z" * 16,
            "Anthropic API key": "sk-" + "ant-" + "api03-" + "x" * 24,
            "private key block": "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
            "bearer token": "Authorization: " + "Bearer " + "Zm9v" * 10,
            "pre-release env var": "FOLIAGE" + "_MACHINE=box",
            "pre-release salt": "salt = '" + "foliage" + ":'",
            "private term": "see Canary-Term/notes for details",
            "10/8 address": "ssh to " + ".".join(("10", "1", "2", "3")),
            "172.16/12 address": ".".join(("172", "20", "0", "5")) + ":22",
            "192.168/16 address": "at " + ".".join(("192", "168", "1", "20")) + ".",
            "link-local address": ".".join(("169", "254", "3", "4")),
            "VPN mesh address": ".".join(("100", "101", "102", "103")),
            "unique-local IPv6": "[" + ":".join(("fd12", "3456", "", "1")) + "]",
            "link-local IPv6": ":".join(("fe80", "", "1c2d")) + "%eth0",
            ".local name": "ping nas" + ".local",
            ".lan name": "http://printer" + ".lan/status",
            ".home.arpa name": "box" + ".home" + ".arpa",
            ".internal name": "db.corp" + ".internal.",
            "tailnet name": "laptop.tail1234" + ".ts" + ".net",
            "public key": "ssh-" + "ed25519 " + "AAAA" + "C3Nz" * 10,
            "known_hosts entry": "box ecdsa-" + "sha2-nistp256 " + "AAAA" + "E2Vj" * 10,
            "rsa key": "ssh-" + "rsa " + "AAAA" + "B3Nz" * 10,
            "key fingerprint": "SHA" + "256:" + "a1B+" * 10 + "xyz",
            "ssh target": "ssh someone" + "@" + "buildbox",
            "em dash": "one " + chr(0x2014) + " two",
            "em dash entity": "one &" + "mdash; two",
        }
        for kind, text in planted.items():
            with self.subTest(kind=kind):
                self.assertTrue(scan_line(text, frozenset({canary})), f"{kind} slipped through")

    def test_scanner_allows_placeholders_and_examples(self) -> None:
        clean = [
            "contact alice@example.com, carol@status.example.org or 12345+bob@users.noreply.github.com",
            "export ORCH_STATUS_URL=https://status.example.com",
            "Authorization: Bearer $ORCH_STATUS_TOKEN",
            "~/.config/orch/config.json, ~/.local/share/orch and $HOME/code",
            "pip install foliage-orch && git clone https://github.com/foliagelabs/orch",
            "@contextlib.contextmanager",
            "the hash is 3b83ef96387f14655fc854ddc3c6bd57 and the salt defaults to 'orch:'",
            "listen on 127.0.0.1 or 0.0.0.0; try 192.0.2.7, 198.51.100.1 and 203.0.113.9",
            "version 10.4.1, Chrome/120.0.6099.109, build 1.10.0.0.1 and 100.200.1.1",
            "fd = os.open(path); std::fs, 12:34:56 and 2001:db8::1",
            "~/.local/share/orch-live-test, .local/bin/python3 and $HOME/.local; threading.local() is per thread",
            "ssh alice@build-box, bob@dev-workstation, carol@nas or git@github",
            "an ssh alias or user@host; commits by orch@localhost",
            "@property, @operator \u00b7 host, f\"@{grp['operator']}\", @types/node and npm i left-pad@latest/x",
            "uses: actions/checkout@" + "0" * 40,
            "ssh-ed25519 keys, SHA256:<fingerprint> and an en dash \u2013 are fine",
        ]
        for text in clean:
            with self.subTest(text=text):
                self.assertEqual(scan_line(text), [])

    def test_local_denylist_extends_the_fingerprints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            terms = Path(tmp) / "terms.txt"
            terms.write_text("# local only, never committed\nAcme-Internal\n\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"ORCH_HYGIENE_DENYLIST": str(terms)}):
                extra = local_denylist()
        self.assertEqual(extra, frozenset({fingerprint("acme-internal")}))
        self.assertTrue(scan_line("deploy to acme-internal.example.com", extra))
        self.assertEqual(scan_line("deploy to acme.example.com", extra), [])


class TestReleaseMetadata(unittest.TestCase):
    def test_apache_license_notice_and_metadata_agree(self) -> None:
        license_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("Apache License", license_text)
        self.assertIn("Version 2.0, January 2004", license_text)
        self.assertIn("END OF TERMS AND CONDITIONS", license_text)
        notice = (REPO_ROOT / "NOTICE").read_text(encoding="utf-8")
        self.assertEqual(
            notice.strip(),
            "orch\nCopyright 2026 Foliage Labs\n\n"
            "This product includes software developed at Foliage Labs (https://github.com/foliagelabs/orch).",
        )
        with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
            project = tomllib.load(fh)["project"]
        self.assertEqual(project["license"], "Apache-2.0")
        self.assertEqual(sorted(project["license-files"]), ["LICENSE", "NOTICE"])
        self.assertEqual(project["dependencies"], [])  # stdlib-only is a feature
        for doc in ("README.md", "CONTRIBUTING.md", "CHANGELOG.md"):
            self.assertIn("Apache-2.0", (REPO_ROOT / doc).read_text(encoding="utf-8"), doc)
        for name in ("AGENTS.md", "CODE_OF_CONDUCT.md", "SECURITY.md"):
            self.assertTrue((REPO_ROOT / name).is_file(), f"{name} is missing")

    def test_current_version_has_a_changelog_entry(self) -> None:
        changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn(f"## [{orch.__version__}]", changelog)

    def test_github_workflows_pin_actions_to_full_shas(self) -> None:
        workflows = sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml"))
        self.assertTrue(workflows, "expected GitHub Actions workflows")
        uses_re = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)")
        sha_ref_re = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
        unpinned: list[str] = []
        total_uses = 0
        for wf in workflows:
            rel = wf.relative_to(REPO_ROOT).as_posix()
            for lineno, line in enumerate(wf.read_text(encoding="utf-8").splitlines(), 1):
                match = uses_re.match(line)
                if not match:
                    continue
                ref = match.group(1)
                if ref.startswith("./"):
                    continue
                total_uses += 1
                if not sha_ref_re.match(ref):
                    unpinned.append(f"{rel}:{lineno}: {ref}")
        self.assertGreater(total_uses, 0, "expected at least one pinned action")
        self.assertFalse(unpinned, "unpinned GitHub Actions references:\n  " + "\n  ".join(unpinned))


if __name__ == "__main__":
    unittest.main()
