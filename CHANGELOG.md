# Changelog

All notable changes to this project are documented in this file. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Other machines (`hosts` in `config.json`): run work over ssh and bring the branch back. New commands
  `orch hosts`, `orch pull`, and `orch exec`; `--host` on `dispatch` and `verify`; `cancel`, `steer`,
  `status`, `open`, and `prune` work with remote runs.
- MCP tools `orch_hosts` and `orch_pull`, and a `host` argument on `orch_dispatch` and `orch_verify`, offered
  only when hosts are configured.
- An optional `machine` object on run documents for runs on another machine.

### Fixed

- A run cancelled before its agent was launched is no longer launched.
- Two processes that create the database at the same moment no longer fail with "database is locked".

## [0.1.0] - 2026-12-19

First public release, licensed under the Apache License 2.0 (Apache-2.0).

### Added

- Isolated solo agents and native multi-agent swarms for Claude Code (`claude`), Codex (`codex`), and
  Antigravity (`agy`), plus an offline `mock` provider that imitates each CLI's stream for zero-token
  rehearsals.
- Per-run `git clone --local` workspaces on `orch/<run-id>` with a POSIX `pre-push` hook that blocks pushes
  to `main` and `master`.
- Containment in transient `systemd-run --user --scope` units with cgroup v2 memory caps (configurable via
  `memory_limits`), with an automatic process-group fallback on macOS, containers, and CI.
- Stdio MCP server (`orch mcp`) with protocol negotiation (`2024-11-05` through `2025-11-25`),
  spec-compliant notification handling, in-band tool errors, and the `orch_preflight`, `orch_dispatch`,
  `orch_status`, `orch_inspect`, `orch_steer`, `orch_verify`, and `orch_cancel` tools.
- CLI commands `init`, `doctor`, `preflight`, `dispatch`, `status`, `watch`, `inspect`, `steer`, `verify`,
  `cancel`, `prune`, `open`, `board`, `ui`, `sync-usage`, `export-dashboard`, `push-dashboard`,
  `push-usage`, and `mcp`, plus `orch --version` and `python -m orch`.
- `orch prune` reclaims disk from finished runs (`--older-than-days`, `--status`, `--all-finished`,
  `--dry-run`, `--force`), reports the megabytes freed, and never deletes active runs, uncommitted work, or
  unpushed commits unless forced.
- Non-interactive approval defaults (`claude --permission-mode auto`, `codex --approve-for-me`,
  `agy --mode auto`), with `--yolo` opting into each CLI's bypass flag.
- Read-only local web board with a DNS-rebinding guard, a strict Content-Security-Policy, and a
  configurable title (`ORCH_BOARD_TITLE`).
- Unified usage collection for Claude Code, Codex, and Antigravity with salted account hashes
  (`ORCH_HASH_SALT`), masked emails, owner labels, and configurable project scoping (`include_roots`,
  `project_map`).
- Optional status webhook (`ORCH_STATUS_URL`, no default) with batched upserts, bearer tokens from the
  environment or a `chmod 600` env file, optional Cloudflare Access service tokens, a configurable preview
  header, no redirect following, and refusal to send credentials over plaintext HTTP.
- XDG-aware paths (`ORCH_HOME`, `ORCH_CONFIG_DIR`), a validated `~/.config/orch/config.json` that fails
  closed, and user systemd units (`systemd/orch-usage.service`, `systemd/orch-usage.timer`).
- CI on Python 3.11, 3.12, and 3.13 with an install smoke test, an offline CLI smoke test, and an
  open-source hygiene guard.

### Known limitations

- `--isolation strict` is recorded on runs but does not change behavior yet.
- `orch steer` and the `orch_steer` MCP tool run the follow-up turn synchronously.
- Memory caps require Linux with a systemd user session; other platforms get process-group containment.
- Native Windows is not supported.

[Unreleased]: https://github.com/foliagelabs/orch/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/foliagelabs/orch/releases/tag/v0.1.0
