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
import math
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
_DRIVE_KEYS = {"name", "path", "role", "write_cap_gb", "free"}
# The name goes to systemd-run as one "--slice=<name>" argument, so nothing else may fit in it.
_SLICE_NAME = re.compile(r"[A-Za-z0-9@._-]+\.slice")
SLICE_NAME_MAX = 255


class ConfigError(ValueError):
    """Raised when config.json exists but is unreadable or malformed (fail closed)."""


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


def valid_slice_name(name: Any) -> bool:
    """Whether ``name`` is safe to hand to systemd as a slice: plain characters, ends in ``.slice``."""
    return (
        isinstance(name, str)
        and len(name) <= SLICE_NAME_MAX
        and not name.startswith("-")
        and _SLICE_NAME.fullmatch(name) is not None
    )


def _drives_problem(drives: Any) -> str | None:
    """Why the ``drives`` setting is not usable, or None.

    Unknown keys are refused: a misspelled ``free`` would wake a disk that should stay asleep.
    """
    if not isinstance(drives, list) or not all(isinstance(d, dict) for d in drives):
        return '"drives" must be a list of objects like {"name": "data", "path": "/srv/data"}'
    names: set[str] = set()
    for i, drive in enumerate(drives):
        where = f'"drives[{i}]"'
        unknown = sorted(drive.keys() - _DRIVE_KEYS)
        if unknown:
            return f'{where} has an unknown key "{unknown[0]}" (allowed: {", ".join(sorted(_DRIVE_KEYS))})'
        for key in ("name", "path"):
            if not isinstance(drive.get(key), str) or not drive[key].strip():
                return f'{where} needs a "{key}" (a non-empty string)'
        try:
            absolute = expand_path(drive["path"]).is_absolute()
        except RuntimeError:  # "~someone" for an unknown user
            absolute = False
        if not absolute:
            return f'{where}: "path" must be an absolute path or start with "~"'
        if drive["name"] in names:
            return f'{where}: the name "{drive["name"]}" is used twice'
        names.add(drive["name"])
        if "role" in drive and not isinstance(drive["role"], str):
            return f'{where}: "role" must be a string'
        if "free" in drive and not isinstance(drive["free"], bool):
            return f'{where}: "free" must be true or false'
        if "write_cap_gb" in drive:
            cap = drive["write_cap_gb"]
            if isinstance(cap, bool) or not isinstance(cap, (int, float)) or not math.isfinite(cap) or cap <= 0:
                return f'{where}: "write_cap_gb" must be a number above 0'
    return None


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
    files = clean.get("keep_files", [])
    if not isinstance(files, list) or not all(isinstance(f, str) and f.strip() for f in files):
        raise bad('"keep_files" must be a list of file paths')
    for name in files:
        try:
            if not expand_path(name).is_absolute():
                raise bad('"keep_files" paths must be absolute or start with "~"')
        except RuntimeError as exc:
            raise bad('Cannot expand a "keep_files" path') from exc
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
    if limits is not None:
        ok = isinstance(limits, dict) and all(
            isinstance(v, list) and len(v) == 2 and all(isinstance(x, str) and x for x in v) for v in limits.values()
        )
        if not ok:
            raise bad('"memory_limits" must look like {"solo": ["4G", "8G"], "swarm": ["12G", "16G"]}')
    slice_name = clean.get("systemd_slice")
    if slice_name not in (None, "") and not valid_slice_name(slice_name):
        raise bad(
            '"systemd_slice" must be a systemd slice name such as "foliage-agents.slice" (letters, digits, '
            '"@", ".", "_" and "-", ending in ".slice"), or "" to turn it off'
        )
    if clean.get("drives") is not None:
        problem = _drives_problem(clean["drives"])
        if problem:
            raise bad(problem)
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
        "//keep_files": "Workspace keep lists for prune. Use absolute paths or paths starting with ~.",
        "keep_files": [],
        "//project_map": 'Optional path-prefix -> label overrides for usage rows, e.g. {"~/code/monorepo": "mono"}.',
        "project_map": {},
    }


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
