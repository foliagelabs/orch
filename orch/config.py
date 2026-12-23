"""Paths and settings: XDG directories, ``config.json``, and ``ORCH_*`` overrides.

Resolution order for every setting is: explicit argument > environment variable >
``config.json`` > built-in default. Secrets (webhook tokens) are never read from
``config.json``; they come from the environment or from a ``chmod 600`` env file
(see :mod:`orch.webhook`).

Locations (both XDG-aware):

* data/store: ``$ORCH_HOME`` > ``$XDG_DATA_HOME/orch`` > ``~/.local/share/orch``
* config dir: ``$ORCH_CONFIG_DIR`` > ``$XDG_CONFIG_HOME/orch`` > ``~/.config/orch``
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any

APP_NAME = "orch"
DEFAULT_HASH_SALT = "orch:"
DEFAULT_BOARD_TITLE = "orch · Multi-LLM Agents & Swarms"
DOC_URL = "https://github.com/foliagelabs/orch#configuration"

# Setting key -> environment variable that overrides it.
ENV_OVERRIDES: dict[str, str] = {
    "workspace_root": "ORCH_WORKSPACE_ROOT",
    "default_provider": "ORCH_DEFAULT_PROVIDER",
    "operator": "ORCH_OPERATOR",
    "host": "ORCH_HOST",
    "machine": "ORCH_MACHINE",
    "status_url": "ORCH_STATUS_URL",
    "status_env_file": "ORCH_STATUS_ENV_FILE",
    "status_preview_header": "ORCH_STATUS_PREVIEW_HEADER",
    "hash_salt": "ORCH_HASH_SALT",
    "auto_push": "ORCH_PUSH_DASHBOARD",
    "board_title": "ORCH_BOARD_TITLE",
    "legacy_usage_state_dir": "ORCH_LEGACY_USAGE_STATE_DIR",
}

_STRING_KEYS = {
    "workspace_root",
    "default_provider",
    "operator",
    "host",
    "machine",
    "status_url",
    "status_env_file",
    "status_preview_header",
    "hash_salt",
    "board_title",
    "legacy_usage_state_dir",
}
# Keys that must never live in config.json (they belong in env vars or the status env file).
_SECRET_KEYS = {"status_token", "token", "write_secret", "status_write_secret", "cf_access_client_secret"}

# Other machines orch may use over ssh (``hosts`` in config.json); see orch/hosts.py.
HOST_DEFAULTS: dict[str, Any] = {
    "workspace_root": "",  # empty = <orch_home>/workspaces on that machine
    "orch_home": "~/.local/share/orch",
    "providers": ["claude", "codex", "agy"],
    "max_runs": 2,
    "nice": 10,
    "min_free_memory": "2G",
    "min_free_disk": "5G",
    "memory_limits": {},
    "path": [],
    "note": "",
    "enabled": True,
}
RESERVED_HOST_NAMES = ("auto", "local")
_HOST_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,40}")
# No colon, no space, no leading dash: a port or an IPv6 address belongs in ~/.ssh/config under an alias.
_SSH_TARGET_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*(?:@[A-Za-z0-9_][A-Za-z0-9_.-]*)?")
_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([KMGT]?)(?:i?B)?", re.IGNORECASE)


class ConfigError(ValueError):
    """Raised when config.json exists but is unreadable or malformed (fail closed)."""


def parse_size(value: Any) -> int | None:
    """Bytes for ``"512M"``, ``"4G"`` or a plain number; None when it is not an absolute size."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if value >= 0 else None
    match = _SIZE_RE.fullmatch(str(value or "").strip())
    if not match:
        return None
    return int(float(match.group(1)) * 1024 ** " KMGT".index(match.group(2).upper() or " "))


def _host_path_ok(raw: Any) -> bool:
    return (
        isinstance(raw, str)
        and (raw.startswith("/") or raw.startswith("~/"))
        and ".." not in raw.split("/")
        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in raw)
    )


def _memory_limits_ok(limits: Any) -> bool:
    return isinstance(limits, dict) and all(
        isinstance(v, list) and len(v) == 2 and all(isinstance(x, str) and x for x in v) for v in limits.values()
    )


def validate_hosts(raw: Any) -> list[dict[str, Any]]:
    """Checked host entries with defaults filled in; raises ValueError with a plain reason."""
    if not isinstance(raw, list):
        raise ValueError('"hosts" must be a list of objects')
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f'"hosts" entry {idx + 1} must be an object')
        entry = {k: v for k, v in item.items() if not k.startswith("//")}
        name = entry.get("name")
        if not isinstance(name, str) or not _HOST_NAME_RE.fullmatch(name):
            raise ValueError(f'"hosts" entry {idx + 1} needs a "name" of letters, digits, "-", "_" or "."')
        where = f'host "{name}"'
        if name.lower() in RESERVED_HOST_NAMES:
            raise ValueError(f'{where}: this name is reserved (reserved: {", ".join(RESERVED_HOST_NAMES)})')
        if name.lower() in seen:
            raise ValueError(f"{where} is listed twice")
        seen.add(name.lower())
        unknown = sorted(set(entry) - set(HOST_DEFAULTS) - {"name", "ssh"})
        if unknown:
            raise ValueError(f'{where}: unknown key(s) {", ".join(unknown)}')
        target = entry.get("ssh")
        if not isinstance(target, str) or not _SSH_TARGET_RE.fullmatch(target):
            raise ValueError(
                f'{where}: "ssh" must be an ssh alias or user@host without spaces, colons or options '
                "(put ports and IPv6 addresses in ~/.ssh/config)"
            )
        host = {**HOST_DEFAULTS, **{k: v for k, v in entry.items() if v is not None}}
        if host["workspace_root"] and not _host_path_ok(host["workspace_root"]):
            raise ValueError(f'{where}: "workspace_root" must be an absolute path or start with ~/')
        if not _host_path_ok(host["orch_home"]):
            raise ValueError(f'{where}: "orch_home" must be an absolute path or start with ~/')
        if not isinstance(host["path"], list) or not all(_host_path_ok(p) and ":" not in p for p in host["path"]):
            raise ValueError(f'{where}: "path" must be a list of directories (absolute or starting with ~/)')
        provs = host["providers"]
        if not isinstance(provs, list) or not all(p in ("claude", "codex", "agy", "mock") for p in provs):
            raise ValueError(f'{where}: "providers" must be a list of claude, codex, agy')
        for key, low, high in (("max_runs", 1, 64), ("nice", 0, 19)):
            if type(host[key]) is not int or not low <= host[key] <= high:
                raise ValueError(f'{where}: "{key}" must be a whole number from {low} to {high}')
        for key in ("min_free_memory", "min_free_disk"):
            if parse_size(host[key]) is None:
                raise ValueError(f'{where}: "{key}" must be a size such as "4G" or "512M"')
        if not _memory_limits_ok(host["memory_limits"]):
            raise ValueError(f'{where}: "memory_limits" must look like {{"solo": ["4G", "8G"]}}')
        if not isinstance(host["note"], str):
            raise ValueError(f'{where}: "note" must be a string')
        if not isinstance(host["enabled"], bool):
            raise ValueError(f'{where}: "enabled" must be true or false')
        out.append(host)
    return out


def _env_path(name: str) -> Path | None:
    raw = os.environ.get(name, "").strip()
    return Path(raw).expanduser() if raw else None


def _xdg_dir(var: str, fallback: tuple[str, ...]) -> Path:
    raw = os.environ.get(var, "").strip()
    # The XDG spec says relative paths must be ignored.
    if raw and os.path.isabs(raw):
        return Path(raw) / APP_NAME
    return Path.home().joinpath(*fallback, APP_NAME)


def data_dir() -> Path:
    """Store root for state.db, run specs, logs, and isolated workspaces."""
    return (_env_path("ORCH_HOME") or _xdg_dir("XDG_DATA_HOME", (".local", "share"))).resolve()


def config_dir(home: Path | None = None) -> Path:
    """Directory holding config.json, usage-labels.json, and the optional status.env."""
    if home is not None:
        return Path(home).expanduser() / ".config" / APP_NAME
    return _env_path("ORCH_CONFIG_DIR") or _xdg_dir("XDG_CONFIG_HOME", (".config",))


def config_path(home: Path | None = None) -> Path:
    return config_dir(home) / "config.json"


def _validate(cfg: dict[str, Any], path: Path) -> dict[str, Any]:
    def bad(msg: str) -> ConfigError:
        return ConfigError(f"{path}: {msg} (see {DOC_URL})")

    clean = {k: v for k, v in cfg.items() if not k.startswith("//")}
    for key in sorted(_SECRET_KEYS & clean.keys()):
        raise bad(f'"{key}" looks like a secret; put it in the status env file or ORCH_STATUS_TOKEN instead')
    for key in _STRING_KEYS & clean.keys():
        if clean[key] is not None and not isinstance(clean[key], str):
            raise bad(f'"{key}" must be a string')
    if "auto_push" in clean and not isinstance(clean["auto_push"], bool):
        raise bad('"auto_push" must be true or false')
    roots = clean.get("include_roots")
    if roots is not None and not (isinstance(roots, list) and all(isinstance(r, str) for r in roots)):
        raise bad('"include_roots" must be a list of directory paths')
    for key in ("project_map", "models"):
        val = clean.get(key)
        if val is not None and not (
            isinstance(val, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in val.items())
        ):
            raise bad(f'"{key}" must map strings to strings')
    limits = clean.get("memory_limits")
    if limits is not None and not _memory_limits_ok(limits):
        raise bad('"memory_limits" must look like {"solo": ["4G", "8G"], "swarm": ["12G", "16G"]}')
    if clean.get("hosts") is not None:
        try:
            clean["hosts"] = validate_hosts(clean["hosts"])
        except ValueError as exc:
            raise bad(str(exc)) from exc
    return clean


def load_config(home: Path | None = None) -> dict[str, Any]:
    """Return validated config.json contents, or ``{}`` when no config file exists.

    A present-but-broken file raises :class:`ConfigError` instead of being ignored:
    settings such as ``include_roots`` narrow what usage data may leave the machine,
    so silently falling back to defaults would fail open. (The file is tiny and read
    fresh on every call so edits apply immediately, even to a running board.)
    """
    path = config_path(home)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read config ({exc.strerror or exc})") from exc
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise ConfigError(f"{path}: invalid JSON ({exc})") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a JSON object")
    return _validate(raw, path)


def setting(key: str, default: Any = None, *, home: Path | None = None, config: dict[str, Any] | None = None) -> Any:
    """Resolve one setting: environment override > config.json > default."""
    env_name = ENV_OVERRIDES.get(key)
    if env_name:
        raw = os.environ.get(env_name, "").strip()
        if raw:
            return raw
    cfg = load_config(home) if config is None else config
    val = cfg.get(key)
    return default if val is None or val == "" else val


def setting_bool(key: str, default: bool = False, *, home: Path | None = None) -> bool:
    val = setting(key, None, home=home)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def expand_path(raw: str) -> Path:
    return Path(os.path.expandvars(raw)).expanduser()


def workspace_root(home: Path | None = None) -> Path:
    """Where `--repo NAME` is resolved: ORCH_WORKSPACE_ROOT > config workspace_root > cwd."""
    raw = setting("workspace_root", None, home=home)
    return (expand_path(raw) if raw else Path.cwd()).resolve()


def hash_salt(home: Path | None = None) -> str:
    """Salt for hashed account identities: ORCH_HASH_SALT > config hash_salt > "orch:"."""
    return str(setting("hash_salt", DEFAULT_HASH_SALT, home=home))


def board_title(home: Path | None = None) -> str:
    return str(setting("board_title", DEFAULT_BOARD_TITLE, home=home))


def tilde(path: Path | str) -> str:
    """Render a path with $HOME collapsed to ``~`` (safe to paste into bug reports)."""
    text = str(path)
    home = str(Path.home())
    if home not in ("", "/") and (text == home or text.startswith(home + os.sep)):
        return "~" + text[len(home) :]
    return text


def starter_config(
    *,
    workspace_root: str,
    default_provider: str,
    status_url: str = "",
) -> dict[str, Any]:
    """Documented starter config written by `orch init`. Keys starting with "//" are comments."""
    return {
        "//": f"orch configuration. Keys starting with '//' are comments and are ignored. Docs: {DOC_URL}",
        "//workspace_root": "Directory containing your git repos; `orch dispatch --repo NAME` resolves NAME here.",
        "workspace_root": workspace_root,
        "//default_provider": "Provider used when --provider is omitted: claude | codex | agy | mock.",
        "default_provider": default_provider,
        "//status_url": (
            "Optional webhook base URL for `push-dashboard` / `sync-usage` (orch POSTs to "
            "<status_url>/api/status/<collection>/_batch). Leave empty to stay fully local. Put the "
            "bearer token in status.env next to this file (ORCH_STATUS_TOKEN=...), never here."
        ),
        "status_url": status_url,
        "//include_roots": (
            "Usage tracking scope. Empty = every project found in local Claude Code / Codex logs, "
            "labelled by repo name. Non-empty = only projects under these directories (plus orch runs)."
        ),
        "include_roots": [],
        "//project_map": 'Optional path-prefix -> label overrides for usage rows, e.g. {"~/code/monorepo": "mono"}.',
        "project_map": {},
    }


def set_host_enabled(name: str, enabled: bool) -> None:
    """Change one host's ``enabled`` flag in config.json and leave everything else as it is."""
    load_config()  # refuse to rewrite a file that is not valid
    path = config_path()
    raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for item in raw.get("hosts") or []:
        if item.get("name") == name:
            item["enabled"] = enabled
            # Follow a symlinked config (dotfiles repo) instead of replacing the link.
            write_starter_config(path.resolve(), raw, force=True)
            return
    raise ValueError(f'No host "{name}" in {tilde(path)}')


def write_starter_config(path: Path, cfg: dict[str, Any], *, force: bool = False) -> Path:
    """Write a starter config with owner-only permissions; refuse to clobber unless forced."""
    path = Path(path).expanduser()
    if path.exists() and not force:
        raise FileExistsError(f"{tilde(path)} already exists (use --force to overwrite)")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    return path
