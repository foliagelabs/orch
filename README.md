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
- [Other machines](#other-machines)
- [Command reference](#command-reference)
- [Providers and swarm profiles](#providers-and-swarm-profiles)
- [Configuration](#configuration)
- [Safety model](#safety-model)
- [Usage tracking and privacy contract](#usage-tracking-and-privacy-contract)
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
    running --> done: result received
    running --> failed: error or non-zero exit
    running --> deadline: timeout exceeded
    running --> cancelled: orch cancel
    done --> running: orch steer
    failed --> running: orch steer
```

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
| `orch_steer`     | Sends a follow-up turn to a finished run's session (blocks until the turn completes).         |
| `orch_verify`    | Runs the workspace's `tools/gate.sh` under the local build lock.                              |
| `orch_cancel`    | Stops an active run and its whole cgroup scope or process group.                              |
| `orch_hosts`     | Lists [other machines](#other-machines) and their state (only when hosts are configured).     |
| `orch_pull`      | Fetches a finished remote run's branch, and optional `files` (only when hosts are configured). |

With hosts configured and enabled, `orch_dispatch` and `orch_verify` also accept `host`.

The server speaks JSON-RPC 2.0 over stdio, negotiates MCP protocol versions `2024-11-05` through
`2025-11-25`, ignores notifications as the spec requires, and reports tool failures in-band (`isError`).
The client's name and version are recorded on each run as `dispatchedBy`.

## Other machines

`orch hosts` lets orch run work on your other machines over ssh and bring the branch back. Use it to keep
long swarms going while your laptop is closed, or to run heavy tests somewhere else. A machine you list is
called a **host**; the machine you type on is the main machine.

```jsonc
// ~/.config/orch/config.json on the main machine
{
  "hosts": [
    {
      "name": "build-box",                 // required: the name you use in commands
      "ssh": "alice@build-box",            // required: ssh alias or user@host
      "providers": ["claude", "codex"],    // CLIs orch may use there (default: claude, codex, agy)
      "max_runs": 4,                       // runs and exec commands at once, 1-64 (default 2)
      "nice": 10,                          // CPU priority, 0-19; higher yields more (default 10)
      "min_free_memory": "4G",             // no new work below this (default 2G)
      "min_free_disk": "20G",              // no new work below this (default 5G)
      "memory_limits": { "swarm": ["12G", "16G"] },  // as the top-level key (default: that machine's own)
      "orch_home": "~/.local/share/orch",  // orch's data directory there (this is the default)
      "workspace_root": "~/orch-work",     // where clones go there (default: <orch_home>/workspaces)
      "path": ["~/.npm-global/bin"],       // extra PATH directories for Python and the CLIs
      "note": "desk machine",              // free text shown by `orch hosts`
      "enabled": true                      // false = start nothing new there
    },
    { "name": "fast-laptop", "ssh": "fast-laptop" },
    { "name": "old-laptop", "ssh": "old-laptop", "providers": ["claude"], "max_runs": 1, "enabled": false }
  ]
}
```

Names use letters, digits, `-`, `_` and `.`; `auto` and `local` are reserved. Paths must be absolute or
start with `~/`. An unknown key is an error.

### What to prepare on each machine

- **ssh key login and a known host key.** Connect once by hand and check the key. orch never accepts or
  changes one. Put ports and IPv6 addresses in `~/.ssh/config` and use the alias.
- **Python 3.11+ and git.** `orch hosts setup` copies orch itself; it needs no package index and no sudo.
- **Provider CLIs, logged in there by you.** orch never copies a login. On macOS, a login kept in the
  keychain (the system password store) may not be readable over ssh; orch says so.
- **On Linux, `loginctl enable-linger`.** Lingering keeps your user services alive after logout, so that
  systemd scopes (the memory-capped groups) outlive the ssh login. Without it orch watches the process tree
  itself.

### Commands

| Command | With other machines |
| --- | --- |
| `orch hosts [list [NAME]] [--json]` | Reachability, logins, free memory and disk, load, and runs. Spends no tokens. |
| `orch hosts setup NAME` | Install or update orch there from this checkout. |
| `orch hosts enable\|disable NAME` | Allow or stop new work there. Runs already there go on. |
| `orch dispatch --host NAME\|auto\|local` | Run there. `auto` picks the least busy host that is logged in and has room, else this machine. |
| `orch pull RUN_ID [--files PATH] [--max-size SIZE]` | Fetch a finished run's branch now. `--files` (repeatable) also copies git-ignored or untracked results, up to `--max-size` (default 200M). |
| `orch exec --host NAME --repo R [--commit C] [--timeout SEC] -- CMD ...` | Run a command on one commit (default `HEAD`) in a clean clone there, which is deleted afterwards. Returns the command's exit code; 255 means the host did not answer. |
| `orch verify RUN_ID [--host NAME]` | With `--host`: check the pulled workspace's current files on that host. Without it: here if the workspace is here, else on the run's host. |
| `orch cancel` / `steer` / `status` / `open RUN_ID` | Work for remote runs too. `open` prints the ssh command; `--exec` runs it. |
| `orch prune` | Also cleans hosts: pulled workspaces, unused mirrors (bare copies of your repos), and `exec` leftovers. |

### A worked example

```bash
# with "build-box" in config.json, and one manual `ssh alice@build-box` done before
orch hosts setup build-box
orch dispatch --repo my-app --host build-box --provider claude --mode swarm \
  --title "Parser hardening" --prompt "Add property tests for the parser and fix what they find"
orch status                 # the run, its machine, and its steps

# close the lid; the run goes on. Open it later:
orch status                 # catches up; a finished run's branch is pulled in the background
orch inspect <run-id>       # diffstat of the local workspace
orch exec --host build-box --repo ~/.local/share/orch/workspaces/<run-id> -- sh tools/gate.sh
```

The last line runs your test gate on the pulled commit. To include uncommitted files in the check, use
`orch verify <run-id> --host build-box`.

### How it behaves

- The run belongs to the machine that does it. It goes on when the connection drops.
- An unreachable host shows the last contact and never fails a run by itself. A run fails only on the
  host's own word, for example if it says the dispatch never arrived.
- A cancel for a silent host is saved and sent later. Until then the run is not stopped.
- A small background process (the follower) copies status and pulls the branch when a run ends. After
  24 hours of silence it stops; `orch status` starts it again.
- Uncommitted files come along as uncommitted files, up to 200 MB; above that they stay on the host.
  Git-ignored results come only with `--files`.
- A local workspace that you changed is left as it is; new work is kept under `refs/orch-host/`.
- `prune` deletes a remote workspace only when everything in it has been pulled, even with `--force`.
- Without a `hosts` entry nothing changes, and `--host X` stays a board label. With one, `--host` must be a
  configured name, `auto`, `local`, or this machine's own label.

### Limits

- Git LFS files (large files stored outside git) and submodule contents do not travel.
- Where no systemd scope holds a run (always on macOS), orch measures memory by adding up the resident
  memory of its processes every 2 seconds, so a very fast allocation can overshoot.
- `--host auto` knows nothing about GPUs or browsers. Keep that work on the main machine.
- The provider CLI on the host receives the prompt as an argument, as it does for a local run.
- `sync-usage` and `push-usage` here do not count remote runs. Run `orch sync-usage` on that machine.

## Command reference

Run `orch <command> --help` for every flag.

| Command | Purpose |
| --- | --- |
| `orch init [--workspace-root DIR] [--provider P] [--status-url URL] [--print] [--force]` | Write a commented starter `~/.config/orch/config.json` (mode 600). Refuses to overwrite without `--force`. |
| `orch doctor [--auth] [--json]` | Check Python, git, disk space, containment, config, webhook, secrets file permissions, provider CLIs, and tmux. Output is safe to paste into issues. |
| `orch preflight [PROVIDER ...] [--json]` | Check CLI versions and logins without spending tokens. |
| `orch dispatch --repo R --title T --prompt P [...]` | Start a run. Key flags: `--provider claude\|codex\|agy\|mock`, `--mode solo\|swarm`, `--model`, `--effort`, `--max-subagents N`, `--timeout SEC`, `--yolo`, `--claude-teams`, `--simulate` (mock), `--push`, `--host`, `--wait`, `--json`. |
| `orch status [--json] [--limit N]` | Active and recent runs grouped by `@operator · host`. |
| `orch watch [--interval SEC]` | Full-screen live terminal monitor. |
| `orch inspect RUN_ID` | Run document, workspace diffstat, and events as JSON. |
| `orch steer RUN_ID MESSAGE` | Resume a finished run's session with a follow-up prompt. |
| `orch verify RUN_ID [--command CMD ...] [--host NAME]` | Run `tools/gate.sh` (or a custom command) in the workspace under a `flock` build lock. |
| `orch cancel RUN_ID` | Stop an active run (never signals finished runs). |
| `orch prune [--older-than-days N] [--status LIST] [--all-finished] [--dry-run] [--force] [--json]` | Delete finished runs' workspaces and report the MB freed. Skips active runs, uncommitted work, and unpushed commits unless `--force`. Also cleans [other machines](#other-machines). |
| `orch open RUN_ID [--exec]` | Print (or launch) the native CLI command that resumes the run's session. |
| `orch board [--host H] [--port P]` | Serve the read-only web board (default `127.0.0.1:4410`). |
| `orch ui [--session NAME] [--front-door CLI]` | tmux layout: your main CLI on the left, `orch watch` on the right. |
| `orch sync-usage [--dry-run] [--json] [--days N] [--machine NAME] [--no-limits]` | Collect local usage and quotas; POST them when a webhook is configured. |
| `orch export-dashboard [--out FILE]` | Print run documents exactly as the webhook would receive them (offline). |
| `orch push-dashboard` / `orch push-usage` | POST run documents / orch-run usage to the webhook. |
| `orch hosts [list\|setup\|enable\|disable] [NAME]` | List, install, enable, or disable [other machines](#other-machines). |
| `orch pull RUN_ID [--files PATH] [--max-size SIZE]` | Fetch a finished remote run's branch. |
| `orch exec --host NAME --repo R [--commit C] -- CMD ...` | Run a command on one commit on another machine. |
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

## Configuration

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
  "operator": "alice",                  // board grouping (default: login name)
  "host": "dev-workstation",            // board grouping (default: short hostname)
  "machine": "dev-workstation",         // name used in usage rows (default: host)
  "board_title": "orch · Multi-LLM Agents & Swarms",
  "status_url": "",                     // optional webhook base URL; empty = fully local
  "status_env_file": "~/.config/orch/status.env",
  "status_preview_header": "X-Orch-Preview",
  "auto_push": false,                   // stream run snapshots during runs
  "hash_salt": "orch:",                 // salt for hashed account identities
  "hosts": [],                          // other machines over ssh, see "Other machines"
  "include_roots": [],                  // usage scope; empty = every local project
  "project_map": { "~/code/monorepo/services": "services" }  // path prefix -> usage label
}
```

| Environment variable | Purpose |
| --- | --- |
| `ORCH_HOME` | Data directory (default `$XDG_DATA_HOME/orch`, else `~/.local/share/orch`). |
| `ORCH_CONFIG_DIR` | Config directory (default `$XDG_CONFIG_HOME/orch`, else `~/.config/orch`). |
| `ORCH_WORKSPACE_ROOT`, `ORCH_DEFAULT_PROVIDER` | Override `workspace_root` / `default_provider`. |
| `ORCH_OPERATOR`, `ORCH_HOST`, `ORCH_MACHINE` | Override the board labels and the usage machine name. |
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
| `~/.local/share/orch/locks/` | Lock files; with hosts, also follower logs. |
| `<orch_home>/app/`, `<orch_home>/mirrors/` | On a host: the installed orch, and bare copies of the repos sent there. |
| `<orch_home>/bin/orch` | On a host: starts the installed orch by hand, for example `status` at that machine. |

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
- **Lifecycle.** `--timeout` (default 2400 s) ends runs as `deadline`; `orch cancel` stops the whole scope
  or process group. Finished runs are never signaled, because their PIDs may have been reused.
- **Approvals.** Without `--yolo`, each CLI runs in its non-interactive auto-approval mode (see
  [Providers](#providers-and-swarm-profiles)). With `--yolo`, the CLI's own sandbox and prompts are
  bypassed. `--isolation dev|strict` is currently recorded on the run as a label only and does not change
  behavior yet.
- **Build lock.** `orch verify` serializes heavy `tools/gate.sh` runs with `flock`, so parallel agents do
  not thrash the machine with concurrent builds.
- **Other machines.** ssh runs with strict host keys, no password prompts, and no agent or port forwarding. No
  login or token is copied. Listing a host lets orch run agents there with that account's rights.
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
  "metrics": {"elapsedSec": 42.5, "containment": "cgroup", "outputTokens": 1830},
  "gate": {}, "drillIn": {"command": "claude --resume <session-id>", "label": "Claude TUI"},
  "at": "2026-12-19T10:15:00.000Z", "heartbeatAt": "...", "endedAt": null, "updatedAt": "..."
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
```

A run on [another machine](#other-machines) also has a `machine` object: `name`, `reachable`,
`lastContact`, `pulled`, `confirmed` (the host has the run), and when they apply `error`, `pullError`, and
`cancelRequested`. It never contains an address, user name, or path.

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

## Platform support

| Platform | Status |
| --- | --- |
| Linux with a systemd user session | Full support, including cgroup v2 memory caps. |
| Linux without systemd, containers, CI | Supported; process-group containment, no memory caps. |
| macOS | Supported; process-group containment, no memory caps for local runs. As a [host](#other-machines), orch watches the process tree and enforces the memory limit. |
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
