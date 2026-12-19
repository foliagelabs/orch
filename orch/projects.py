"""Map working directories to short project labels for usage rows.

Resolution order for a directory (Claude Code transcript ``cwd`` or Codex rollout ``cwd``):

1. orch run workspaces (from the store, or any ``<ORCH_HOME>/workspaces/<run_id>``) -> ``orch:<repo>``
2. ``project_map`` entries (longest path prefix wins) -> the configured label
3. ``include_roots`` (or ``workspace_root`` when no roots are configured) -> first path
   component below the root, i.e. ``<root>/<repo>/...`` -> ``<repo>``
4. no ``include_roots`` configured: the enclosing git repository's directory name
   (linked worktrees resolve to their main repository); otherwise the project is
   **excluded** from usage reporting.

Labels are bare directory names, never full paths, so usernames and home directories
do not leak into usage rows.
"""

from __future__ import annotations

from collections.abc import Iterable
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any

ORCH_PREFIX = "orch:"
OTHER_LABEL = "other"
HOME_LABEL = "home"

_CLAUDE_PATH_ENCODE_RE = re.compile(r"[^A-Za-z0-9-]")
_CLAUDE_WORKTREE_MARKER = "--claude-worktrees-"
_RUN_ID_TS_RE = re.compile(r"^([A-Za-z0-9._-]+?)-(?:claude|codex|agy|mock)-\d{8}-\d{6}-[0-9a-fA-F]+$")
_RUN_ID_PROV_RE = re.compile(r"^([A-Za-z0-9._-]+?)-(?:claude|codex|agy|mock)(?:-.*)?$")


def encode_claude_project_dir(path: str | Path) -> str:
    """Encode a path the way Claude Code names ``~/.claude/projects/<dir>``."""
    return _CLAUDE_PATH_ENCODE_RE.sub("-", str(path))


def repo_from_run_id(run_id: str) -> str:
    """``app-claude-20261216-234416-ccbe`` -> ``app``."""
    for pattern in (_RUN_ID_TS_RE, _RUN_ID_PROV_RE):
        m = pattern.match(run_id)
        if m:
            return m.group(1)
    return run_id


def _norm(path: str | Path) -> str:
    return os.path.normpath(os.path.expanduser(os.path.expandvars(str(path))))


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix.rstrip(os.sep) + os.sep)


def _first_component_below(path: str, root: str) -> str:
    rest = path[len(root.rstrip(os.sep)) :].lstrip(os.sep)
    return rest.split(os.sep, 1)[0] if rest else (os.path.basename(root.rstrip(os.sep)) or root)


def _encoded_match(name: str, encoded: str) -> bool:
    return name == encoded or name.startswith(encoded + "-")


class ProjectResolver:
    """Deterministic, privacy-aware directory -> project label mapping."""

    def __init__(
        self,
        *,
        orch_home: Path,
        runs: Iterable[dict[str, Any]] = (),
        workspace_root: str | Path | None = None,
        include_roots: Iterable[str | Path] = (),
        project_map: dict[str, str] | None = None,
        home: Path | None = None,
    ) -> None:
        self.home = _norm(home if home is not None else Path.home())
        self.orch_workspaces = _norm(Path(orch_home) / "workspaces")
        self.include_roots = sorted({_norm(r) for r in include_roots}, key=len, reverse=True)
        self.restricted = bool(self.include_roots)
        if self.restricted:
            self.roots = self.include_roots
        else:
            self.roots = [_norm(workspace_root)] if workspace_root else []
        self.project_map = sorted(((_norm(k), v) for k, v in (project_map or {}).items()), key=lambda kv: len(kv[0]), reverse=True)

        run_paths: dict[str, str] = {}
        for run in runs:
            ws, repo = run.get("workspace_path") or "", run.get("repo") or ""
            if not ws or not repo:
                continue
            label = f"{ORCH_PREFIX}{repo}"
            run_paths[_norm(ws)] = label
            try:
                run_paths[_norm(Path(ws).resolve())] = label
            except OSError:
                pass
        self.run_paths = sorted(run_paths.items(), key=lambda kv: len(kv[0]), reverse=True)
        self._path_cache: dict[str, str | None] = {}
        self._dir_cache: dict[str, str | None] = {}
        self._encoded = self._build_encoded_prefixes()

    # -- configuration identity -------------------------------------------------
    def fingerprint(self, *extra: str) -> str:
        """Stable hash of everything that affects labels (used to invalidate usage caches)."""
        blob = json.dumps(
            {
                "v": 2,
                "restricted": self.restricted,
                "roots": self.roots,
                "map": self.project_map,
                "extra": list(extra),
            },
            sort_keys=True,
        )
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

    # -- real filesystem paths -------------------------------------------------
    def label_for_path(self, raw: str | None) -> str | None:
        """Label for a working directory, or ``None`` when it is out of scope."""
        if not raw or not isinstance(raw, str):
            return None
        path = _norm(raw)
        if path not in self._path_cache:
            self._path_cache[path] = self._resolve_path(path)
        return self._path_cache[path]

    def _resolve_path(self, path: str) -> str | None:
        for ws, label in self.run_paths:
            if _under(path, ws):
                return label
        if path != self.orch_workspaces and _under(path, self.orch_workspaces):
            run_id = _first_component_below(path, self.orch_workspaces)
            return f"{ORCH_PREFIX}{repo_from_run_id(run_id)}"
        for prefix, label in self.project_map:
            if _under(path, prefix):
                return label
        for root in self.roots:
            if _under(path, root):
                return _first_component_below(path, root)
        if self.restricted:
            return None
        return self._discovered_repo_label(path)

    def _discovered_repo_label(self, path: str) -> str:
        if path == self.home:
            return HOME_LABEL
        p = Path(path)
        for cand in (p, *p.parents):
            cand_str = str(cand)
            if cand_str in (self.home, os.sep):
                break  # never label by $HOME (a dotfiles repo would leak the username)
            dotgit = cand / ".git"
            try:
                if dotgit.is_dir():
                    return cand.name
                if dotgit.is_file():
                    return self._worktree_main_repo(cand, dotgit)
            except OSError:
                continue
        return p.name or OTHER_LABEL

    @staticmethod
    def _worktree_main_repo(cand: Path, dotgit: Path) -> str:
        """Linked worktrees have ``.git`` files pointing at ``<main>/.git/worktrees/<name>``."""
        try:
            text = dotgit.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return cand.name
        if not text.startswith("gitdir:"):
            return cand.name
        gitdir = Path(text[len("gitdir:") :].strip())
        if not gitdir.is_absolute():
            gitdir = cand / gitdir
        parts = gitdir.parts
        if ".git" in parts:
            idx = len(parts) - 1 - parts[::-1].index(".git")
            main = Path(*parts[:idx]) if idx else None
            if main is not None and main.name:
                return main.name
        return cand.name

    # -- Claude Code ~/.claude/projects/<encoded> directories --------------------
    def _build_encoded_prefixes(self) -> list[tuple[str, str, str]]:
        """(encoded path, kind, label) for matching Claude's lossy directory names."""
        out: list[tuple[str, str, str]] = []
        for ws, label in self.run_paths:
            out.append((encode_claude_project_dir(ws), "label", label))
        out.append((encode_claude_project_dir(self.orch_workspaces), "orch", ""))
        for prefix, label in self.project_map:
            out.append((encode_claude_project_dir(prefix), "label", label))
        for root in self.roots:
            try:
                children = [c for c in Path(root).iterdir() if c.is_dir()]
            except OSError:
                children = []
            for child in children:
                out.append((encode_claude_project_dir(child), "label", child.name))
            out.append((encode_claude_project_dir(root), "root", os.path.basename(root.rstrip(os.sep)) or root))
        return out

    def label_for_claude_dir(self, name: str) -> str | None:
        """Best-effort label from an encoded directory name; ``None`` if out of scope.

        Claude's encoding is lossy (``/``, ``.`` and ``_`` all become ``-``), so callers
        should prefer :meth:`label_for_path` on each transcript line's ``cwd`` and use
        this only to pre-filter directories and as a fallback label.
        """
        if name in self._dir_cache:
            return self._dir_cache[name]
        best: tuple[int, str] | None = None
        for encoded, kind, label in self._encoded:
            if not _encoded_match(name, encoded):
                continue
            if kind == "orch":
                rest = name[len(encoded) + 1 :].split(_CLAUDE_WORKTREE_MARKER, 1)[0]
                if not rest:
                    continue
                label = f"{ORCH_PREFIX}{repo_from_run_id(rest)}"
            elif kind == "root" and name != encoded:
                label = OTHER_LABEL  # below a root but the repo dir is gone / ambiguous
            if best is None or len(encoded) > best[0]:
                best = (len(encoded), label)
        result = best[1] if best else (None if self.restricted else OTHER_LABEL)
        self._dir_cache[name] = result
        return result
