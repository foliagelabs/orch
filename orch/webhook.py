"""Optional status webhook client (agents, usage, accounts, machines, readings).

orch works fully offline. When a webhook is configured, snapshots are POSTed as JSON
arrays (chunks of 200) to ``<status_url>/api/status/<collection>/_batch``; see the
README "Webhook protocol" section for the document shapes.

Settings (first match wins):

* URL: explicit ``--url`` > ``ORCH_STATUS_URL`` > config ``status_url`` > env file
* token: ``ORCH_STATUS_TOKEN`` > env file (never config.json)
* env file: ``ORCH_STATUS_ENV_FILE`` > config ``status_env_file`` > ``<config dir>/status.env``

The env file is a dotenv-style ``KEY=value`` file (keep it ``chmod 600``). Besides the
``ORCH_*`` names it accepts the un-prefixed aliases ``STATUS_URL``,
``STATUS_WRITE_SECRET``, ``STATUS_PREVIEW``, ``CF_ACCESS_CLIENT_ID`` and
``CF_ACCESS_CLIENT_SECRET`` so an existing credentials file can be reused as-is.
"""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import __version__
from .config import config_dir, config_path, expand_path, setting, tilde

USER_AGENT = f"orch/{__version__} (+https://github.com/foliagelabs/orch)"
DEFAULT_PREVIEW_HEADER = "X-Orch-Preview"
BATCH_SIZE = 200

_ENV_VARS = {
    "url": "ORCH_STATUS_URL",
    "token": "ORCH_STATUS_TOKEN",
    "preview": "ORCH_STATUS_PREVIEW",
    "cf_id": "ORCH_CF_ACCESS_CLIENT_ID",
    "cf_secret": "ORCH_CF_ACCESS_CLIENT_SECRET",
}
_ENV_FILE_ALIASES = {
    "STATUS_URL": "url",
    "STATUS_WRITE_SECRET": "token",
    "STATUS_PREVIEW": "preview",
    "CF_ACCESS_CLIENT_ID": "cf_id",
    "CF_ACCESS_CLIENT_SECRET": "cf_secret",
}


class WebhookNotConfigured(RuntimeError):
    """No status webhook URL is configured (orch stays fully local)."""


class InsecureWebhook(RuntimeError):
    """Refused to send credentials over plaintext HTTP to a non-loopback host."""


def not_configured_help(home: Path | None = None) -> str:
    cfg = tilde(config_path(home))
    env_file = tilde(config_dir(home) / "status.env")
    return (
        "No status webhook is configured, so nothing was sent. The webhook is optional: orch works fully offline.\n"
        "To publish run and usage snapshots, either:\n"
        "  export ORCH_STATUS_URL=https://status.example.com   # plus ORCH_STATUS_TOKEN=... if your endpoint needs auth\n"
        f'  or set "status_url" in {cfg} and put ORCH_STATUS_TOKEN=... in {env_file} (chmod 600)\n'
        "Preview locally instead: `orch sync-usage --dry-run` or `orch export-dashboard`."
    )


def read_env_file(path: Path) -> dict[str, str]:
    """Parse a dotenv-style file into ``{field: value}`` (unknown keys are ignored)."""
    out: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        field = _ENV_FILE_ALIASES.get(key) or next((f for f, env in _ENV_VARS.items() if env == key), None)
        if field and value:
            # ORCH_* names win over legacy aliases regardless of order in the file.
            if key.startswith("ORCH_") or field not in out:
                out[field] = value
    return out


def env_file_path(home: Path | None = None) -> Path:
    raw = setting("status_env_file", None, home=home)
    return expand_path(raw) if raw else config_dir(home) / "status.env"


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost" or host.lower().endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class WebhookConfig:
    url: str
    token: str = ""
    preview: str = ""
    preview_header: str = DEFAULT_PREVIEW_HEADER
    cf_access_id: str = ""
    cf_access_secret: str = ""

    def endpoint(self, collection: str) -> str:
        return f"{self.url}/api/status/{collection}/_batch"

    def headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.cf_access_id:
            headers["CF-Access-Client-Id"] = self.cf_access_id
            headers["CF-Access-Client-Secret"] = self.cf_access_secret
        if self.preview:
            headers[self.preview_header] = self.preview
        return headers


def resolve_webhook(
    *,
    url: str | None = None,
    token: str | None = None,
    home: Path | None = None,
) -> WebhookConfig:
    """Resolve webhook settings or raise :class:`WebhookNotConfigured` / :class:`InsecureWebhook`."""
    from_file = read_env_file(env_file_path(home))
    vals = {field: os.environ.get(env, "").strip() or from_file.get(field, "") for field, env in _ENV_VARS.items()}
    base = (url or setting("status_url", None, home=home) or vals["url"] or "").strip().rstrip("/")
    if not base:
        raise WebhookNotConfigured(not_configured_help(home))
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"status_url must be an absolute http(s) URL, got {base!r}")
    cfg = WebhookConfig(
        url=base,
        token=(token or vals["token"]).strip(),
        preview=vals["preview"],
        preview_header=str(setting("status_preview_header", DEFAULT_PREVIEW_HEADER, home=home)),
        cf_access_id=vals["cf_id"],
        cf_access_secret=vals["cf_secret"],
    )
    sends_secret = bool(cfg.token or cfg.cf_access_secret)
    allow_insecure = os.environ.get("ORCH_STATUS_ALLOW_INSECURE", "").strip().lower() in ("1", "true", "yes")
    if parts.scheme == "http" and sends_secret and not _is_loopback(parts.hostname) and not allow_insecure:
        raise InsecureWebhook(
            f"Refusing to send webhook credentials over plaintext http to {parts.hostname}; "
            "use https (or set ORCH_STATUS_ALLOW_INSECURE=1 for a trusted private network)."
        )
    return cfg


def webhook_configured(home: Path | None = None) -> bool:
    try:
        resolve_webhook(home=home)
    except (WebhookNotConfigured, InsecureWebhook, ValueError):
        return False
    return True


class _NoRedirect(HTTPRedirectHandler):
    """Never follow redirects: urllib would forward the Authorization header to the new host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


_OPENER = build_opener(_NoRedirect)


def post_batch(cfg: WebhookConfig, collection: str, docs: list[dict[str, Any]], *, timeout: float = 30) -> int:
    """POST ``docs`` in chunks; return how many the receiver reports as written."""
    if not docs:
        return 0
    written = 0
    headers = cfg.headers()
    for i in range(0, len(docs), BATCH_SIZE):
        chunk = docs[i : i + BATCH_SIZE]
        req = Request(cfg.endpoint(collection), data=json.dumps(chunk).encode("utf-8"), headers=headers, method="POST")
        with _OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
        try:
            body = json.loads(raw) if raw.strip() else {}
        except ValueError:
            body = {}
        count = body.get("written") if isinstance(body, dict) else None
        written += count if isinstance(count, int) and count >= 0 else len(chunk)
    return written


def post_need(cfg: WebhookConfig, need: dict[str, Any]) -> None:
    """Create a single Dashboard need using the same no-redirect transport."""
    req = Request(f"{cfg.url}/api/status/needs", data=json.dumps(need).encode(), headers=cfg.headers(), method="POST")
    with _OPENER.open(req, timeout=5) as response:
        response.read()
