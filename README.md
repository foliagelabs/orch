<div align="center">

# orch

**One window. Every coding CLI. Isolated agents and native swarms.**

`orch` is a zero-dependency local orchestrator that runs **Claude Code**, **Codex**, and **Antigravity** as
isolated solo agents or *native* multi-agent swarms, and lets whichever agent you are talking to dispatch,
steer, verify, and cancel the others over MCP.

[![CI](https://github.com/foliagelabs/orch/actions/workflows/ci.yml/badge.svg)](https://github.com/foliagelabs/orch/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.11 | 3.12 | 3.13](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-3776AB.svg)](pyproject.toml)
[![Runtime dependencies: 0](https://img.shields.io/badge/runtime%20dependencies-0-brightgreen.svg)](pyproject.toml)
[![MCP server](https://img.shields.io/badge/MCP-stdio%20server-6f42c1.svg)](#drive-everything-from-one-window-mcp)

</div>

---

- **Real CLIs, native swarms.** Each run is the vendor's own CLI in headless mode, in an explicit `solo`
  profile (delegation off) or `swarm` profile (the CLI's own subagents on). Your logins, plans, tools, and
  MCP servers keep working.
- **Isolated by default.** Every run gets its own `git clone --local` on an `orch/<run-id>` branch, with a
  `pre-push` hook that refuses `main`/`master`. Your checkout is never touched.
- **Contained.** On Linux each run sits in a `systemd-run --user --scope` cgroup with memory caps; elsewhere
  it gets its own process group. Cancel and timeouts kill the whole tree.
- **One window.** `orch mcp` is a stdio MCP server, so Claude Code, Codex, or Antigravity can drive a
  mixed fleet of the other two from your main session.
- **Live status everywhere.** Terminal table, `orch watch`, a local web board, and an optional webhook,
  all grouped by `@operator · host`.
- **Unified usage telemetry.** `orch sync-usage` reads local Claude Code, Codex, and Antigravity logs and
  quota windows, with salted account hashes and masked emails.
- **Boring to run.** Pure Python 3.11+ standard library, SQLite WAL state, no daemon, works offline, and a
  mock provider rehearses the whole pipeline for zero tokens.

> **Status:** v0.1.0, alpha. The CLI surface and webhook schema may still change before 1.0; see the
> [changelog](CHANGELOG.md).

## Contents

- [Why we built orch](#why-we-built-orch)
- [How it works](#how-it-works)
- [Install](#install)
- [60-second quickstart](#60-second-quickstart)
- [Drive everything from one window (MCP)](#drive-everything-from-one-window-mcp)
- [Command reference](#command-reference)
- [Providers and swarm profiles](#providers-and-swarm-profiles)
- [Configuration](#configuration)
- [Safety model](#safety-model)
- [Usage tracking and privacy contract](#usage-tracking-and-privacy-contract)
- [Machine readings](#machine-readings)
- [Webhook protocol](#webhook-protocol)
- [Platform support](#platform-support)
- [Development](#development)
- [License](#license)

## Why we built orch

At Foliage Labs we write software with several coding agents every day: Claude Code, Codex, and
Antigravity, often on the same repository in the same afternoon. Each CLI is excellent on its own, and each
now ships its own multi-agent mode. What we could not find was a harness that treats those CLIs as
first-class workers:

- **Agent frameworks** (LangGraph, CrewAI, AutoGen, and friends) are built for *authoring* agents on model
  APIs. Using one for day-to-day coding means re-creating the tools, permissions, context management, and
  MCP integrations that the vendor CLIs already have, and paying per token instead of using the plans you
  already have.
- **Worktree + tmux scripts** run the real CLIs, but stop there: no structured status, no memory caps for a
  runaway swarm, no clean cancel, and no way for one agent to supervise another.
- **Single-vendor orchestration** (one CLI's own subagents or cloud tasks) works well inside one
  ecosystem, but you cannot put Claude, Codex, and Gemini on the same problem, compare them, or see all of
  their usage and quotas in one place.

So we built the small tool we wanted: a local, dependency-free supervisor that runs each CLI natively,
isolates and contains every run, and exposes the whole fleet to whichever agent you are talking to.

|                                                                    | **orch**                         | Agent frameworks                 | Worktree / tmux scripts         | Single-vendor orchestration |
| ------------------------------------------------------------------ | -------------------------------- | -------------------------------- | ------------------------------- | --------------------------- |
| Uses the vendor CLIs you already run (logins, plans, tools, MCP)   | ✅                               | ❌ rebuilds agents on APIs       | ✅                              | ✅                          |
| Claude Code, Codex, and Antigravity side by side                   | ✅                               | ➖ via model adapters            | ➖ by hand                      | ❌                          |
| Native swarm modes (each CLI's own subagents)                      | ✅ `solo` / `swarm` per run      | ❌ the framework's own loop      | ➖                              | ✅ one vendor               |
| Isolated clone per run with a `main`/`master` push guard           | ✅                               | ❌                               | ➖ worktrees share refs & hooks | ➖ varies                   |
| Memory caps, whole-tree cancel, and deadlines                      | ✅ cgroup v2 or process group    | ❌                               | ❌                              | ➖ cloud only               |
| One agent dispatches, steers, verifies, and cancels the others     | ✅ MCP stdio server              | ➖ in your own code              | ❌                              | ➖ same vendor only         |
| Live status by operator and host (terminal, web board, webhook)    | ✅                               | ➖ tracing services              | ❌                              | ➖ vendor UI                |
| Unified, privacy-safe usage and quota telemetry across vendors     | ✅                               | ❌                               | ❌                              | ❌                          |
| Local-first, zero runtime dependencies                             | ✅ standard library only         | ➖ library plus provider SDKs    | ✅                              | ❌ hosted                   |
| Zero-token rehearsal of the whole pipeline                         | ✅ mock provider                 | ➖                               | ❌                              | ❌                          |

<sub>✅ built in · ➖ partial or do-it-yourself · ❌ not a goal</sub>

**When orch is not the right tool:** if you are building an agent *product* with custom tools and
memory, use a framework. If you only ever use one vendor's CLI, its built-in subagents may be all you need.

## How it works

```mermaid
flowchart LR
    you(["You"]) --> main["Main window<br/>Claude Code, Codex, Antigravity, or a terminal"]
    main -->|MCP stdio or orch CLI| api
    subgraph local["orch on your machine (standard-library Python)"]
        api["dispatch / steer / verify / cancel"] --> sup["Detached supervisor per run<br/>cgroup v2 caps or process group"]
        sup <--> store[("SQLite WAL store")]
    end
    sup --> w1["claude · swarm<br/>isolated clone on orch/run-id"]
    sup --> w2["codex · solo<br/>isolated clone on orch/run-id"]
    sup --> w3["agy · swarm<br/>isolated clone on orch/run-id"]
    store --> views["orch status / orch watch / web board"]
    store -.->|optional webhook| hook["Your status endpoint"]
```

1. `orch dispatch` (or the `orch_dispatch` MCP tool) resolves the repository, makes a hardlinked
   `git clone --local` under `~/.local/share/orch/workspaces/<run-id>`, checks out `orch/<run-id>`, and
   installs the push guard.
2. A detached supervisor launches the provider CLI headless inside the clone, wrapped in a transient cgroup
   scope when available, and normalizes the CLI's stream-json output (steps, subagents, messages, token
   usage, cost) into one event model in SQLite.
3. Every view reads the same store: `orch status`, `orch watch`, the web board, the MCP tools, and the
   optional webhook push.
4. You review the branch, `orch steer` the session with follow-ups, `orch verify` it with the repository's
   `tools/gate.sh`, and merge it yourself. `orch prune` reclaims the disk later.

```mermaid
stateDiagram-v2
    [*] --> starting: dispatch
    starting --> running: supervisor launches the CLI
    state "done-unverified" as unverified
    running --> unverified: successful turn
    unverified --> done: orch verify passes
    unverified --> running: orch steer
    done --> unverified: recheck starts
    running --> failed: error, non-zero exit, or unanswered follow-up
    running --> deadline: timeout exceeded
    running --> cancelled: orch cancel
    done --> running: orch steer
    failed --> running: orch steer
```

Every new successful turn, including a review, finishes as `done-unverified`. This is a terminal
status. A passing `orch verify RUN_ID` records the full Git HEAD and promotes it to `done`. Without
`tools/gate.sh`, supply a check with `--command`. A failed check or a HEAD change during the check
leaves the turn unverified. A steer clears the prior gate. Views flag a pass as stale if the workspace
moves to another commit. Historical rows keep their original status. Check the recorded gate and SHA
before relying on older results. If you open a PR before verification, put `done-unverified` on the
first line of its description.

The recorded gate carries `head`, `treeSha` (`git rev-parse HEAD^{tree}`), `tier`, `tierSource`, `status`,
`command`, `seconds` and `summary`. `--tier 0|1|2` states the tier of the change and decides the lock
before the gate starts: Tier 0 (docs, lists, manifests) holds no build lock, Tier 1 and Tier 2 share two
CPU slots, and an unstated tier is locked as Tier 2. When the gate prints a `tier=` token in its stdout
summary, that value is recorded (`tierSource` is `gate`, else `flag`, or empty when nobody stated one). A
Tier 0 verify fails if the gate reports Tier 1 or 2, because that work ran outside the lock. Every `tier=`
token in the output must name the same tier of 0, 1 or 2: a gate that names two tiers, or an unknown one,
fails whatever was stated, and a second `--tier` that names another tier is refused before anything runs.
Add `--gpu` for a gate that uses the GPU or a browser: it also holds their single slot.

A run has one verification at a time (`runs/RUN_ID/verify.lock`). A second `orch verify` of the same run,
with or without `--record-status`, is refused at once while the first still runs, so the running gate
keeps its marker, its workspace stays out of `orch prune`, and its own result is the one recorded.

When a gate already ran elsewhere and posted its result to GitHub (for example `gh api
repos/OWNER/REPO/statuses/SHA -f state=success -f context=check`, or a GitHub Actions job), record it in
place of a second run:

```bash
orch verify RUN_ID --record-status                       # OWNER/REPO read from the origin, status "check"
orch verify RUN_ID --record-status --repo acme/app --context check --tier 1
```

`orch` asks GitHub (`gh api`) for the commit statuses and check runs of the full workspace HEAD. It records
a pass only if at least one of them carries that name and every one that does is `success` for exactly
that commit. Names are compared without regard to case, as GitHub does for a status context, and every
page of both lists is read. Anything else (pending, failed, missing, another commit, no answer, a list
that stops short of its own count) is refused and nothing is written. No gate runs and no build lock is
held. The tier comes from a `tier=` token in the status description, else from `--tier`.

## Install

Requirements: Python 3.11+, git, and a POSIX system (Linux, macOS, or WSL2). For real runs, install and
log in to at least one provider CLI: `claude` (Claude Code), `codex` (Codex CLI), or `agy` (Antigravity).
The `mock` provider needs none of them.

```bash
# Recommended: an isolated tool install (puts `orch` on your PATH)
pipx install "git+https://github.com/foliagelabs/orch"
# or
uv tool install "git+https://github.com/foliagelabs/orch"

# Or run straight from a checkout, no install at all
git clone https://github.com/foliagelabs/orch
./orch/bin/orch --help
```

`orch` has no runtime dependencies, so `python -m orch` works anywhere the package is importable.

## 60-second quickstart

```bash
# 1. Point orch at the directory that holds your git repos, then check the machine (zero tokens)
orch init --workspace-root ~/code
orch doctor

# 2. Rehearse a full swarm with the offline mock provider (zero tokens)
orch dispatch --repo my-app --provider mock --simulate claude --mode swarm \
  --title "First swarm" --prompt "Map the repo" --wait
orch status

# 3. Dispatch real agents side by side (your existing CLI logins)
orch dispatch --repo my-app --provider claude --mode swarm \
  --title "Parser hardening" --prompt "Add property tests for the parser and fix what they find"
orch dispatch --repo my-app --provider codex --mode solo \
  --title "Parser hardening (codex)" --prompt "Add property tests for the parser and fix what they find"

# 4. Watch them
orch watch          # live terminal view
orch board          # http://127.0.0.1:4410/agents
```

`--repo` accepts a name under your workspace root or any path to a git repository. Every run works on its
own clone; review the result with `orch inspect <run-id>` and `git -C <workspace> log -p`, then push or
merge the `orch/<run-id>` branch yourself.

### Follow-ups

`orch steer <run-id> "<message>"` sends one more message to the session of a finished run and waits for the
answer. `--title "<new title>"` also gives the run a new title.

- A follow-up is for finishing or fixing the same piece of work. A new piece of work deserves a new run with
  its own title.
- Each follow-up updates `turn_started_at` (serialized as `turnStartedAt`, with `metrics.turnElapsedSec` while
  active) while preserving the run's original `started_at`. `orch status` displays both the current turn
  duration and total span when a run has been steered (for example `6m (span 21h)`).
- A run's background processes end with it. So a run should not end while its tests are still waiting: tell
  the agent to wait for them.
- A follow-up that gets no answer (no text, no tool call, no error) ends as `failed`. Send it again.
- A follow-up reports to the webhook if the run was dispatched with `--push`, and otherwise if `auto_push`
  is on now. A run dispatched over MCP with `push: false` stays silent.

## Drive everything from one window (MCP)

Register `orch mcp` once in the CLI you use as your main window, then ask it in plain language to
"dispatch a Codex solo run and a Claude swarm on my-app and compare the results".

```bash
# Claude Code (user scope: available in every repository)
claude mcp add -s user orch -- orch mcp

# Codex
codex mcp add orch -- orch mcp

# Antigravity
agy mcp add orch orch mcp
```

When running from a checkout, use the absolute path to `bin/orch` instead of `orch`. To stream live run
status to your webhook from MCP-dispatched runs, add `ORCH_PUSH_DASHBOARD=1` to the server's environment
(`-e` for Claude Code, `--env` for Codex and Antigravity).

| Tool             | What it does                                                                                  |
| ---------------- | --------------------------------------------------------------------------------------------- |
| `orch_preflight` | Checks installed CLIs and logins without spending tokens.                                     |
| `orch_dispatch`  | Starts an isolated solo agent or native swarm (`repo`, `title`, `prompt`, optional `provider`, `mode`, `model`, `effort`, `max_subagents`, `timeout_sec`, `isolation`, `yolo`, `claude_teams`, `push`). |
| `orch_status`    | Returns active and recent runs grouped by operator and host, or one run by `run_id`.          |
| `orch_inspect`   | Returns a run's summary, subagents, git diffstat, and recent events.                          |
| `orch_steer`     | Sends a follow-up turn to a finished run's session (blocks until the turn completes). Optional `title` renames the run. |
| `orch_verify`    | Runs the workspace's `tools/gate.sh` under the build lock of its tier (optional `tier`, `gpu`), or with `record_status` records a `success` status posted on the HEAD (optional `repo`, `context`). |
| `orch_cancel`    | Stops an active run and its whole cgroup scope or process group.                              |

The server speaks JSON-RPC 2.0 over stdio, negotiates MCP protocol versions `2024-11-05` through
`2025-11-25`, ignores notifications as the spec requires, and reports tool failures in-band (`isError`).
The client's name and version are recorded on each run as `dispatchedBy`.

## Command reference

Run `orch <command> --help` for every flag.

| Command | Purpose |
| --- | --- |
| `orch init [--workspace-root DIR] [--provider P] [--status-url URL] [--print] [--force]` | Write a commented starter `~/.config/orch/config.json` (mode 600). Refuses to overwrite without `--force`. |
| `orch doctor [--auth] [--json]` | Check Python, git, disk space, containment, machine readings, config, webhook, secrets file permissions, provider CLIs, and tmux. Output is safe to paste into issues. |
| `orch preflight [PROVIDER ...] [--json]` | Check CLI versions and logins without spending tokens. |
| `orch dispatch --repo R --title T --prompt P [...]` | Start a run. Key flags: `--provider claude\|codex\|agy\|mock`, `--mode solo\|swarm`, `--model`, `--effort`, `--max-subagents N`, `--timeout SEC`, `--yolo`, `--claude-teams`, `--simulate` (mock), `--push`, `--wait`, `--json`. |
| `orch status [--json] [--limit N]` | Active and recent runs grouped by `@operator · host`. |
| `orch watch [--interval SEC]` | Full-screen live terminal monitor. |
| `orch watch-events [--run-id ID ...] [--all-runs] [--watch-dir DIR ...] [--state-file FILE] [--interval SEC] [--timeout SEC] [--once] [--stream] [--json]` | Event-driven wakeup emitting `run_ended` (read-only on `state.db`) and `file_ready` JSON events. |
| `orch inspect RUN_ID` | Run document, workspace diffstat, and events as JSON. |
| `orch steer RUN_ID MESSAGE [--title TITLE]` | Resume a finished run's session with a [follow-up](#follow-ups) prompt, and optionally rename the run. |
| `orch verify RUN_ID [--command CMD ...] [--tier 0\|1\|2] [--gpu]` | Run `tools/gate.sh` (or a custom command) in the workspace. Tier 0 holds no build lock, Tier 1 and 2 (and an unstated tier) share two CPU slots, `--gpu` also holds the single GPU and browser slot. |
| `orch verify RUN_ID --record-status [--repo OWNER/REPO] [--context NAME] [--tier 0\|1\|2]` | Run nothing: record the commit status or check run `check` posted on the workspace HEAD, only if GitHub reports `success` for that exact commit. |
| `orch cancel RUN_ID` | Stop an active run (never signals finished runs). |
| `orch reap [--dry-run] [--json] [--grace-sec SEC] [--stale-sec SEC] [--no-push]` | Mark dead local-host active runs `failed` and report stale remote-host runs as `remote-stale` without mutating them. |
| `orch prune [--older-than-days N] [--status LIST] [--all-finished] [--dry-run] [--force] [--json]` | Delete finished runs' workspaces and report the MB freed. Always skips kept workspaces, active runs and running gates. `--force` overrides dirty and unpushed checks. |
| `orch open RUN_ID [--exec]` | Print (or launch) the native CLI command that resumes the run's session. |
| `orch board [--host H] [--port P]` | Serve the read-only web board (default `127.0.0.1:4410`). |
| `orch ui [--session NAME] [--front-door CLI]` | tmux layout: your main CLI on the left, `orch watch` on the right. |
| `orch sync-usage [--dry-run] [--json] [--days N] [--machine NAME] [--no-limits]` | Collect local usage and quotas; POST them when a webhook is configured. |
| `orch machine [--json]` | Show one reading of this machine: processor, memory, graphics cards, drives. Sends and changes nothing. |
| `orch report-machine [--dry-run] [--interval SEC]` | Take a reading, keep it in a short history, and POST one document to the webhook. |
| `orch export-dashboard [--out FILE]` | Print run documents exactly as the webhook would receive them (offline). |
| `orch push-dashboard` / `orch push-usage` | POST run documents / orch-run usage to the webhook. |
| `orch mcp` | Run the stdio MCP server. |

Exit codes: `0` success; `1` operational failure (failed run, failing gate, unknown run, invalid input);
`2` usage or configuration problem (bad flags, broken `config.json`, webhook missing or insecure).

## Providers and swarm profiles

Each run uses an explicit profile instead of whatever the CLI defaults to:

| Provider | `solo` (delegation off) | `swarm` (native multi-agent) | Default approvals | With `--yolo` |
| --- | --- | --- | --- | --- |
| Claude Code (`claude`) | `--disallowedTools Agent,Task,Workflow` | `--forward-subagent-text`; `--claude-teams` adds experimental agent teams | `--permission-mode auto` | `--dangerously-skip-permissions` |
| Codex (`codex`) | multi-agent features disabled, `agents.max_threads=1` | `--enable multi_agent_v2`, `agents.max_threads` from `--max-subagents` | `--approve-for-me` | `--dangerously-bypass-approvals-and-sandbox` |
| Antigravity (`agy`) | `--disable-slash-commands` | native subagents | `--mode auto` | `--dangerously-skip-permissions` |
| `mock` | Deterministic offline stream that imitates any of the above (`--simulate claude\|codex\|agy`) | same | n/a | n/a |

Default models and reasoning effort are defined in [`orch/clients.py`](orch/clients.py); override models
per provider with the `models` config key or per run with `--model` / `--effort`. `--yolo` hands the
agent your user account without confirmation prompts, so only use it in disposable environments.

Antigravity's default model variants encode effort in the model name. Solo uses high and swarm uses
xhigh. For a pinned variant, orch omits the redundant `--effort` flag and rejects explicit conflicts.
Preflight checks model listing, which can succeed even when a specific flag combination is invalid.

## Configuration

Before reclaiming clones, run `orch prune --dry-run --all-finished` and inspect the skips.
Configure `"keep_files": ["~/reports/keep.txt", "~/reports/team/keep.txt"]` to protect the union
of several lists. Each line starts with one workspace name or fragment. Bare entries match a prefix
or suffix. Use `app-*` for prefix only or `*-1234` for suffix only. Blank lines, `#` comments and notes
after whitespace are ignored. Unreadable configured lists stop pruning before any deletion.
Both `done` and `done-unverified` are eligible by default. Use `--status done` for only the former.
See [consolidating installations and keep lists](GUARDS.md#consolidating-installations).

See [dispatch, steering, merge and session guards](GUARDS.md) for sealed workspaces, policy configuration,
the offline self-test and the approval-time activation procedure.

Everything works with zero configuration. Settings resolve in this order: **command-line flag >
environment variable > `config.json` > built-in default.** `orch init` writes a commented starter file;
keys that start with `//` are comments.

```jsonc
// ~/.config/orch/config.json (never put secrets here; orch refuses token-like keys)
{
  "workspace_root": "~/code",           // where `--repo NAME` resolves (default: current directory)
  "default_provider": "claude",         // used when --provider is omitted
  "models": { "codex": "<model-id>" },  // per-provider model overrides
  "memory_limits": { "solo": ["4G", "8G"], "swarm": ["12G", "16G"] },  // [MemoryHigh, MemoryMax]
  "systemd_slice": "foliage-agents.slice",  // parent slice of every run scope; "" or null turns it off
  "operator": "alice",                  // board grouping (default: login name)
  "host": "dev-workstation",            // board grouping (default: short hostname)
  "machine": "dev-workstation",         // name used in usage rows (default: host)
  "board_title": "orch · Multi-LLM Agents & Swarms",
  "status_url": "",                     // optional webhook base URL; empty = fully local
  "status_env_file": "~/.config/orch/status.env",
  "status_preview_header": "X-Orch-Preview",
  "auto_push": false,                   // stream run snapshots during runs
  "hash_salt": "orch:",                 // salt for hashed account identities
  "include_roots": [],                  // usage scope; empty = every local project
  "keep_files": [],                     // absolute or ~/ paths to prune keep lists
  "project_map": { "~/code/monorepo/services": "services" },  // path prefix -> usage label
  "drives": [                           // drives in machine readings (default: home folder and /)
    { "name": "home", "path": "~", "role": "home", "write_cap_gb": 80 },
    { "name": "archive", "path": "/srv/archive", "role": "archive", "free": false }
  ]
}
```

| Environment variable | Purpose |
| --- | --- |
| `ORCH_HOME` | Data directory (default `$XDG_DATA_HOME/orch`, else `~/.local/share/orch`). |
| `ORCH_CONFIG_DIR` | Config directory (default `$XDG_CONFIG_HOME/orch`, else `~/.config/orch`). |
| `ORCH_WORKSPACE_ROOT`, `ORCH_DEFAULT_PROVIDER` | Override `workspace_root` / `default_provider`. |
| `ORCH_OPERATOR`, `ORCH_HOST`, `ORCH_MACHINE` | Override the board labels and the machine name in usage rows and machine readings. |
| `ORCH_DISPATCHED_BY` | Label recorded as `dispatchedBy` on CLI runs (MCP uses the client name). |
| `ORCH_STATUS_URL` | Webhook base URL. There is no default: publishing is strictly opt-in. |
| `ORCH_STATUS_TOKEN` | Bearer token for the webhook (environment or `status.env` only). |
| `ORCH_STATUS_ENV_FILE` | Path of the dotenv-style credentials file (default `<config dir>/status.env`). |
| `ORCH_STATUS_PREVIEW`, `ORCH_STATUS_PREVIEW_HEADER` | Optional preview-routing value and header name (default `X-Orch-Preview`). |
| `ORCH_CF_ACCESS_CLIENT_ID`, `ORCH_CF_ACCESS_CLIENT_SECRET` | Service-token headers for endpoints behind Cloudflare Access. |
| `ORCH_STATUS_ALLOW_INSECURE` | `1` allows credentials over plain `http` to non-loopback hosts (trusted networks only). |
| `ORCH_PUSH_DASHBOARD` | `1` streams run snapshots to the webhook while runs execute. |
| `ORCH_HASH_SALT` | Salt for hashed account identities (default `orch:`). |
| `ORCH_BOARD_TITLE` | Web board title. |
| `ORCH_LEGACY_USAGE_STATE_DIR` | Optional read-only directory with an earlier collector's `accounts.jsonl`, `sessions.json`, and `statusline.json`. |
| `ORCH_AGY_HUB_URL`, `ORCH_AGY_HUB_PORT` | Antigravity hub link for drill-ins (default probe: `localhost:4400`). |

Files orch reads and writes:

| Path | Contents |
| --- | --- |
| `~/.config/orch/config.json` | Settings (mode 600, no secrets). |
| `~/.config/orch/status.env` | Optional webhook credentials (`ORCH_STATUS_TOKEN=...`; keep it `chmod 600`). |
| `~/.config/orch/usage-labels.json` | Optional display labels for hashed accounts: `{"<account-id>": {"label": "Work", "tier": "max"}}`. |
| `~/.local/share/orch/state.db` | SQLite (WAL) run and event store. |
| `~/.local/share/orch/workspaces/<run-id>/` | Isolated clones (reclaim with `orch prune`). |
| `~/.local/share/orch/runs/<run-id>/` | Run spec and supervisor log. |
| `~/.local/share/orch/usage/` | Incremental usage offsets and the local account timeline. |
| `~/.local/share/orch/machine.json` | The last 15 machine readings and today's write counters (mode 600, written by `orch report-machine`). |

A broken `config.json` is an error, never silently ignored: settings such as `include_roots` limit what
data may leave your machine, so orch fails closed (exit code 2) instead of falling back to defaults.

## Safety model

orch runs autonomous agents with your user account. It layers guardrails, but it is not a sandbox;
read this before you use `--yolo`.

- **Isolation.** Every run works in its own `git clone --local` (hardlinked objects, separate working tree,
  index, refs, config, and hooks) on `orch/<run-id>`. Unlike linked worktrees, an agent's checkouts,
  resets, or hook edits cannot change your main checkout. Nothing is merged or pushed for you.
- **Push guard.** Each clone gets a POSIX `pre-push` hook that rejects pushes to `main` and `master`. Hooks
  are a guardrail, not a security boundary (`git push --no-verify` skips them), so keep branch protection
  enabled on your remote.
- **Containment.** On Linux with a systemd user session, each run executes in a transient
  `systemd-run --user --scope` unit with `MemoryHigh`/`MemoryMax` (solo 4G/8G, swarm 12G/16G, configurable)
  and `MemorySwapMax=512M`, so a runaway swarm is throttled or OOM-killed alone. Elsewhere orch falls back
  to a dedicated process group with no memory caps; `orch doctor` tells you which one you have.
- **Shared ceiling.** Per-run caps do not stop many parallel runs from filling the machine together. When
  the slice `foliage-agents.slice` is installed (a unit file in `~/.config/systemd/user/` or
  `/etc/systemd/user/`, or any unit systemd already knows), every run scope starts with
  `--slice=foliage-agents.slice`, and the kernel enforces that slice's limits on all runs together as well
  as each run's own caps. Without the slice nothing changes. `systemd_slice` in `config.json` names another
  slice, which is then always used, and `""` or `null` turns this off. A name must end in `.slice` and use
  only letters, digits, `@`, `.`, `_` and `-`. The default slice is left out if systemd refuses it, and the
  run records why; a slice named in `config.json` is passed without any probe, so a run can never start
  outside it. systemd reads each `-` in a slice name as nesting, so this slice sits in `foliage.slice`, beside
  `app.slice`. Example unit (pick limits for your machine, then `systemctl --user daemon-reload`):

  ```ini
  # ~/.config/systemd/user/foliage-agents.slice
  [Slice]
  MemoryHigh=24G
  MemoryMax=28G
  MemorySwapMax=1G
  CPUQuota=1200%
  ```
- **Lifecycle.** `--timeout` (default 2400 s) ends runs as `deadline`; `orch cancel` stops the whole scope
  or process group. Finished runs are never signaled, because their PIDs may have been reused.
- **Approvals.** Without `--yolo`, each CLI runs in its non-interactive auto-approval mode (see
  [Providers](#providers-and-swarm-profiles)). With `--yolo`, the CLI's own sandbox and prompts are
  bypassed. `--isolation dev|strict` is currently recorded on the run as a label only and does not change
  behavior yet.
- **Build locks.** `orch verify` limits heavy `tools/gate.sh` runs with `flock`, so parallel agents do
  not thrash the machine with concurrent builds. Tier 1 and Tier 2 CPU gates share two slots
  (`locks/gate-slot-0.lock`, `locks/gate-slot-1.lock`) and a third waits for the first that frees. GPU and
  browser gates (`--gpu`) keep one slot of their own (`locks/gate-0.lock`). Tier 0 checks hold no lock and
  never queue behind a build.
- **Web board.** Read-only, bound to `127.0.0.1` by default, rejects foreign `Host` headers (DNS-rebinding
  guard), and sends a strict Content-Security-Policy. It shows prompts and summaries, so orch warns if you
  bind it to another interface.
- **Webhook.** Optional and off by default. Tokens come only from the environment or a `chmod 600` env file,
  redirects are never followed (they would forward the `Authorization` header), and credentials are refused
  over plain `http` to non-loopback hosts.

Found a security issue? Please follow [SECURITY.md](SECURITY.md).

## Usage tracking and privacy contract

`orch sync-usage` builds one privacy-safe view of what your agents consumed:

- **Claude Code:** `~/.claude/projects/**/*.jsonl`, per-turn tokens and list-price cost, attributed per
  project from each transcript line's working directory; orch runs are deduplicated by session id.
- **Codex:** `~/.codex/sessions/**/rollout-*.jsonl`, tokens plus live 5-hour and weekly rate-limit windows.
- **Antigravity:** completed orch `agy` runs plus live quota windows from `agy usage --json` (no tokens
  spent; skip it with `--no-limits`).

```bash
orch sync-usage --dry-run          # masked summary; sends nothing and writes no caches
orch sync-usage --dry-run --json   # the full privacy-safe payload, still local
orch sync-usage                    # POST to the configured webhook (offsets are saved only after success)
```

Rows are labeled by project: orch runs become `orch:<repo>`, `project_map` prefixes win next, then the
first directory below an `include_roots` entry (or below `workspace_root`). With no `include_roots`,
every local project is included under its git repository's directory name. Set `include_roots` to report
only selected trees; anything outside them is excluded.

**Privacy contract** (enforced in code and covered by tests):

1. Account identities are salted hashes, `sha256(salt + raw_id)[:12]`, prefixed `openai:` or `google:` for
   non-Anthropic providers. Set your own salt with `hash_salt` / `ORCH_HASH_SALT`.
2. Emails are always masked (`al…@example.com`). If you label an account in `usage-labels.json`, the email
   is dropped entirely and only your label and tier are sent.
3. Organization names, full emails, auth tokens, and webhook secrets are never emitted, logged, or returned.
4. Project labels are directory names, never full paths, and your home directory is never used as a label.
5. Nothing leaves the machine unless you configure a webhook; `--dry-run` never touches the network or
   on-disk caches.

## Machine readings

`orch machine` shows how the computer itself is doing, and `orch report-machine` sends the same reading to
your webhook, with the last 15 readings as a short history.

```bash
orch machine                       # table; "-" marks what could not be read
orch machine --json                # the same reading as JSON
orch report-machine --dry-run      # the exact document, sent and stored nowhere
orch report-machine                # keep the reading and POST it to the configured webhook
```

| Value | Linux | macOS |
| --- | --- | --- |
| Processor, load, memory, uptime | `/proc` | `sysctl`, `vm_stat`, `iostat` |
| AMD graphics cards | `/sys/class/drm` | not read |
| NVIDIA graphics cards | `nvidia-smi`, when installed | not read |
| Free space | `statvfs` | `statvfs` |
| Written today | `/proc/diskstats` | not read |

- **Left out, never 0.** A value that cannot be read is missing from the document. Every external tool and
  every look at a drive has a time limit, so a missing tool or a drive that does not answer cannot hang a
  reading; a look at a drive that cannot even be stopped is not repeated while it lives. A graphics card that
  is powered down is listed without its sensors, so a reading never wakes it. One reading takes about half a
  second on Linux and a little over one second on macOS.
- **Units.** Names ending in `Mb` are MiB (as in `free -m`), names ending in `Gb` are GiB (as in `df -h`).
  Used memory is total minus available on Linux; on macOS it is app, wired, and compressed memory.
- **Written today** counts what was written to the partition (or whole disk) since the first
  `orch report-machine` after local midnight, so it needs the scheduled command below. Until that
  report is stored the value is missing. It carries on across a reboot and a clock that was wrong for a while.
  Writes between the last reading before a shutdown and the shutdown itself are not seen.
- **Privacy.** The document holds the machine name, graphics card models, and the drive names and roles you
  choose. Paths, device names, and serial numbers are never sent.

By default the drives are the filesystem of your home folder, plus `/` when that is another filesystem. To
choose them yourself, set `drives` in `config.json`; an empty list reports none.

| Key | Meaning |
| --- | --- |
| `name` | Required and unique. Sent as is. |
| `path` | Required: any folder on the drive, absolute or starting with `~`. Never sent. For a drive that is not always mounted, choose a folder that exists only while it is, or you will read the disk underneath. |
| `role` | Optional label such as `system`, `data`, or `archive`. |
| `write_cap_gb` | Optional daily write budget, sent as `writeCapGb` for your endpoint to compare. orch does not enforce it. |
| `free` | `false` lists the drive without touching it, so a sleeping disk stays asleep: no free space and no written amount. |

### Every minute with systemd

```bash
orch report-machine --dry-run                 # check first
mkdir -p ~/.config/systemd/user
cp systemd/orch-machine.service systemd/orch-machine.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now orch-machine.timer
journalctl --user -u orch-machine.service -n 20 --no-pager   # problems only
```

If you change the timer, pass the new spacing with `--interval SEC`: it is sent as `intervalSec`, which tells
your endpoint when the next reading is due.

### Every minute with launchd (macOS)

Save this as `~/Library/LaunchAgents/com.example.orch-machine.plist`, then run
`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.orch-machine.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.orch-machine</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string>
    <string>-c</string>
    <string>PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin" exec orch report-machine</string>
  </array>
  <key>StartInterval</key><integer>60</integer>
  <key>ProcessType</key><string>Background</string>
  <key>LowPriorityIO</key><true/>
  <key>Nice</key><integer>15</integer>
</dict>
</plist>
```

## Webhook protocol

Any HTTPS endpoint you control can receive orch data; there is no hosted service. With `status_url` set,
orch sends:

```http
POST <status_url>/api/status/<collection>/_batch
Content-Type: application/json
User-Agent: orch/0.1.0 (+https://github.com/foliagelabs/orch)
Authorization: Bearer <ORCH_STATUS_TOKEN>        (when configured)
X-Orch-Preview: <ORCH_STATUS_PREVIEW>            (when configured; header name is configurable)
CF-Access-Client-Id / CF-Access-Client-Secret    (when configured)

[ {"id": "...", ...}, ... ]                       (a JSON array of at most 200 documents)
```

- Treat each document as an **upsert by `id`**. Ids match `^[A-Za-z0-9_.:@+~|<>-]{1,200}$`, and retries
  are idempotent.
- Reply with any `2xx`; an optional JSON body `{"written": <count>}` is reported back to the user.
  Redirects and non-`2xx` responses count as failures.

| Collection | Sent by | Document |
| --- | --- | --- |
| `agents` | `push-dashboard`, live runs with `--push` / `ORCH_PUSH_DASHBOARD=1` | One run (shape below; `orch export-dashboard` prints real examples). |
| `usage` | `sync-usage`, `push-usage` | Daily token totals per machine, project, account, and model. |
| `accounts` | `sync-usage`, `push-usage` | Hashed account with optional masked email or owner label, tier, and quota windows. |
| `machines` | `sync-usage` | Per-machine heartbeat with price metadata and the active Claude rate-limit windows. |
| `machine-readings` | `report-machine` | Latest reading of one machine with a short history (see [Machine readings](#machine-readings)). |

```jsonc
// agents
{
  "id": "alice@dev-workstation:my-app-claude-20261219-101500-1a2b",
  "runId": "my-app-claude-20261219-101500-1a2b",
  "operator": "alice", "host": "dev-workstation",
  "repo": "my-app", "branch": "orch/my-app-claude-20261219-101500-1a2b",
  "title": "Parser hardening", "prompt": "...", "summary": "...", "error": "",
  "provider": "claude", "model": "<model-id>", "effort": "max", "mode": "swarm", "isolation": "dev",
  "dispatchedBy": "Claude Code", "status": "running", "currentStep": "Coordinating 3 subagents",
  "sessionId": "...", "subagents": [{"id": "w-1", "name": "researcher", "state": "done", "step": "..."}],
  "events": [{"id": "12", "at": "2026-12-19T10:15:03.120Z", "kind": "started", "actor": "claude", "message": "..."}],
  "metrics": {"elapsedSec": 42.5, "turnElapsedSec": 42.5, "containment": "cgroup", "outputTokens": 1830},
  "gate": {}, "drillIn": {"command": "claude --resume <session-id>", "label": "Claude TUI"},
  "at": "2026-12-19T10:15:00.000Z", "startedAt": "2026-12-19T10:15:00.000Z",
  "turnStartedAt": "2026-12-19T10:15:00.000Z", "heartbeatAt": "...", "endedAt": null, "updatedAt": "..."
}

// usage
{
  "id": "dev-workstation|2026-12-19|my-app|a1b2c3d4e5f6|<model-id>",
  "at": "2026-12-19", "day": "2026-12-19", "machine": "dev-workstation", "lane": "my-app",
  "account": "a1b2c3d4e5f6", "provider": "anthropic", "model": "<model-id>",
  "input": 1200, "output": 3400, "cacheRead": 56000, "cacheWrite": 7800, "turns": 9,
  "apiUsd": 0.4132, "unpriced": 0
}

// accounts
{
  "id": "openai:0f1e2d3c4b5a", "provider": "openai", "email": "al…@example.com", "tier": "pro",
  "lastMachine": "dev-workstation", "lastSeen": "2026-12-19T10:20:00+00:00",
  "limits": {"windows": [{"key": "five_hour", "label": "5-hour", "used_percentage": 37, "resets_at": 1797683400}]}
}

// machine-readings (one document per machine; what cannot be read is left out)
{
  "id": "dev-workstation", "machine": "dev-workstation", "at": "2026-12-19T10:20:00Z", "os": "linux",
  "uptimeSec": 86400, "cpuPct": 12.5, "load1": 1.25,
  "memory": {"usedMb": 12000, "totalMb": 32000},
  "gpus": [{"name": "<card model>", "vramTotalMb": 16384, "vramUsedMb": 2048, "temperatureC": 51.0, "busyPct": 7.0}],
  "drives": [{"name": "home", "role": "home", "freePct": 41.5, "freeGb": 380.2, "writtenTodayGb": 12.31, "writeCapGb": 80}],
  "recent": [{"at": "2026-12-19T10:19:00Z", "gpuTemperatureC": 50.0, "vramUsedMb": 2040, "cpuPct": 9.8, "memoryUsedMb": 11950}],
  "reporter": {"version": "0.1.0", "intervalSec": 60}
}
```

In `machine-readings`, `recent` holds at most 15 rows, oldest first, and ends with the current reading; with
several graphics cards its rows follow the card with the most memory, also while that card is powered down
(the rows then have no graphics values).

`lane` is the project label described in [Usage tracking](#usage-tracking-and-privacy-contract). Run
documents contain prompts and summaries, so only publish them to an endpoint you trust.

### Scheduled usage sync (systemd)

```bash
orch sync-usage --dry-run                     # check first
mkdir -p ~/.config/systemd/user
cp systemd/orch-usage.service systemd/orch-usage.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now orch-usage.timer   # every 10 minutes
journalctl --user -u orch-usage.service -n 20 --no-pager
```

The units expect `orch` on `PATH` (for example `~/.local/bin` from pipx) and a configured webhook.

### Automatic stale-run reaper (`orch reap`) and event wakeup (`orch watch-events`)

`orch reap` scans active runs owned by the local host (`running`, `queued`, `starting`, `pending`), skips
runs inside the startup grace window (`--grace-sec`, default 30s) or active heartbeat window
(`--heartbeat-grace-sec`, default 120s), and checks whether each run's systemd user scope or PID is still
alive. Dead local runs are atomically marked `failed`, recorded with a `reaped` event, and pushed to the
configured status webhook only when `auto_push` permits it (unless `--no-push` or `--dry-run`). Active runs
owned by other hosts are never mutated; when their heartbeat age exceeds `--stale-sec` (default 3600s) they
are reported as `remote-stale`.

```bash
orch reap --dry-run                              # preview without modifying runs
orch reap --json                                 # structured report
mkdir -p ~/.config/systemd/user
cp systemd/orch-reap.service systemd/orch-reap.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now orch-reap.timer    # every 5 minutes
```

`orch watch-events` lets a coordinator wait for run completions (`run_ended`, read-only against `state.db`)
or new non-hidden, non-underscore files in watched directories (`file_ready`) without burning polling turns:

```bash
orch watch-events --run-id <run-id> --timeout 600 --json
orch watch-events --all-runs --watch-dir ./outbox --state-file ./watch-state.json --once --json
orch watch-events --all-runs --watch-dir ./outbox --interval 5 --stream
```

## Platform support

| Platform | Status |
| --- | --- |
| Linux with a systemd user session | Full support, including cgroup v2 memory caps. |
| Linux without systemd, containers, CI | Supported; process-group containment, no memory caps. |
| macOS | Supported; process-group containment, no memory caps. |
| WSL2 | Supported; memory caps when systemd is enabled in WSL. |
| Native Windows | Not supported (POSIX process groups, `fcntl`, and shell hooks are required). |

## Development

```bash
git clone https://github.com/foliagelabs/orch && cd orch
sh tools/gate.sh                         # compileall + the full offline test suite
python3 -m unittest discover -s tests -v # the same tests, directly
```

The suite is hermetic and spends zero tokens: it runs in a throwaway `HOME`, `ORCH_HOME`, and config
directory, uses the mock provider and synthetic fixtures, and includes an open-source hygiene guard
([`tests/test_oss_hygiene.py`](tests/test_oss_hygiene.py)) that fails on personal paths, real email
addresses, credential-shaped strings, or private names. CI runs the gate on Python 3.11, 3.12, and 3.13,
plus an install smoke test and an offline CLI smoke test.

Contributions are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md) and our
[Code of Conduct](CODE_OF_CONDUCT.md). Coding agents working in this repository should read
[AGENTS.md](AGENTS.md).

## License

Licensed under the [Apache License, Version 2.0](LICENSE) (Apache-2.0). See [NOTICE](NOTICE) for
attribution. Claude Code, Codex, Antigravity, and other product names are trademarks of their respective
owners; orch is an independent project and is not affiliated with or endorsed by them.

Copyright 2026 Foliage Labs.
