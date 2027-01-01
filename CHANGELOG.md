# Changelog

All notable changes to this project are documented in this file. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `orch machine` shows one reading of the computer it runs on: processor, load, memory, AMD and NVIDIA
  graphics cards, and drives. `orch report-machine` keeps the last 15 readings and sends one document to the
  status webhook (collection `machine-readings`). What cannot be read is left out, never sent as 0.
- `drives` setting in `config.json` to choose the drives in a reading, with an optional daily write budget
  and `"free": false` for a disk that should stay asleep.
- `systemd/orch-machine.service` and `systemd/orch-machine.timer` for a reading every minute, a launchd
  example in the README, and an `orch doctor` line that says whether readings can be taken.
- `orch steer --title "<new title>"`, and an optional `title` in the `orch_steer` MCP tool, give the run a new
  title. An event records the change.
- `orch reap` scans local active runs (`running`, `queued`, `starting`, `pending`), atomically marks dead
  local runs `failed` (protecting fresh heartbeats and startup grace windows), pushes updates only when
  `auto_push` allows it (unless `--no-push` or `--dry-run`), and reports stale remote-host runs as
  `remote-stale` without mutating them. Includes `systemd/orch-reap.service` and `systemd/orch-reap.timer`
  (every 5 minutes).
- `turn_started_at` on `runs` (migration-safe backfill on older stores, updated on every `orch steer`),
  serialized as `turnStartedAt` and `metrics.turnElapsedSec` while active, with turn and total span shown
  in `orch status` (for example `6m (span 21h)`).
- `orch watch-events` provides read-only `run_ended` transitions from `state.db` and `file_ready` directory
  watch events, with `--run-id`, `--all-runs`, `--watch-dir`, `--state-file`, `--interval`, `--timeout`,
  `--once`, `--stream`, and `--json`.
- `orch verify RUN_ID --record-status [--repo OWNER/REPO] [--context NAME]` (MCP: `record_status`) records
  a gate that another party ran and posted to GitHub, with no second run and no build lock. It asks
  `gh api` for the commit statuses and check runs of the full workspace HEAD and records a pass only if
  every one named `check` (or `--context`) is `success` for exactly that commit. Names are compared
  without regard to case and every page of both lists is read. Anything else is refused and nothing is
  written. Repositories whose gate posts a commit status no longer stay `done-unverified`.
- `systemd_slice` setting in `config.json` (default `"foliage-agents.slice"`): every `orch-*.scope` starts
  inside that slice with `systemd-run --slice=`, so parallel runs share the slice's memory, swap, and CPU
  ceiling on top of each run's own `MemoryHigh`/`MemoryMax`/`MemorySwapMax`. The default slice is used only
  where it is installed (a unit file in `~/.config/systemd/user/` or `/etc/systemd/user/`, or a unit known
  to systemd), so other machines start their scopes exactly as before. A slice named in `config.json` is
  always used, `""` or `null` turns it off, and a name that is not a plain `*.slice` name is a config
  error. The slice is recorded as `metrics.slice`, and `orch doctor` names it.

### Changed

- `orch verify` is tier-aware and no longer queues every gate behind one lock for the whole machine.
  `--tier 0` (docs, lists, manifests) holds no build lock. Tier 1, Tier 2 and an unstated tier share two
  CPU slots (`locks/gate-slot-0.lock`, `locks/gate-slot-1.lock`), and a waiting gate takes whichever frees
  first. The single slot `locks/gate-0.lock` is now held only by GPU and browser gates, which ask for it
  with `--gpu`. The recorded gate gains `tier`, `tierSource` and `treeSha` (`git rev-parse HEAD^{tree}`).
  A `tier=` token in the gate's stdout summary is what is recorded, and a Tier 0 verify fails when the gate
  reports Tier 1 or 2. Output that names two tiers, or an unknown one, fails the gate, and a second
  `--tier` that names another tier is refused. The `orch_verify` MCP tool takes the same `tier` and `gpu`.
- A run has one verification at a time (`runs/RUN_ID/verify.lock`). A second `orch verify` of the same run
  is refused at once while the first still runs. It used to write over the running gate's marker, which
  opened that workspace to `orch prune` and dropped the first gate's result.
- `orch merge-check` keeps its hard rails after the owner lifts the remediation lock. It used to return
  without reading the PR. It now refuses unless the supplied commits equal the live PR head and the reviewer
  family (`claude`, `codex` or `gemini`) differs from the maker family, which an `orch/<run-id>` branch name
  fixes regardless of `--maker`. The new `--tier` flag (`0`, `1`, `2`, default `2`) lets a Tier 0 change
  (docs, lists, manifests) merge on one pinned commit read by the cross-family lead. Tier 1 and Tier 2 need
  both `--head` and `--tested-head`. An active lock behaves as before.
- A follow-up now reports to the webhook according to the `auto_push` setting of now, unless the choice was
  made when the run was dispatched. Runs from before reporting was switched on therefore report again.

### Fixed

- A follow-up to a Claude Code session is no longer lost when the earlier turn left background tasks behind.
  Claude Code first takes a turn of its own about those tasks, and orch took the end of that turn for the
  answer.
- A follow-up that ends with no text, no tool call and no error is now `failed` and says so. It used to be
  `done` with an empty summary.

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
