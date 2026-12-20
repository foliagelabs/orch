---
name: orch
description: >-
  Orchestrate isolated coding agents and native multi-agent swarms across local
  git repositories using the orch MCP server (orch_preflight, orch_dispatch,
  orch_status, orch_inspect, orch_steer, orch_verify, orch_cancel) or the orch
  CLI. Load whenever delegating isolated repo edits, running Claude Code, Codex,
  or Antigravity workers or swarms in parallel, or verifying branches under the
  local build lock.
---
# Orchestrating agents and swarms with `orch`

`orch` runs real coding CLIs (`claude`, `codex`, `agy`, plus zero-token `mock`)
as isolated `solo` agents or native `swarm` sessions from one window over the
`orch` MCP server (`orch mcp`) or the `orch` CLI. Every run operates inside its
own hardlinked `git clone --local` on an `orch/<run-id>` branch with a
`pre-push` hook blocking `main`/`master`, so source checkouts are never touched.

## MCP tools

| Tool | Required args | Purpose |
| --- | --- | --- |
| `orch_preflight` | *(none; optional `provider`)* | Check installed CLIs and logins without spending tokens. |
| `orch_dispatch` | `repo`, `title`, `prompt` | Launch an isolated `solo` or native `swarm` run on `orch/<run-id>`. Optional: `provider` (`codex\|claude\|agy\|mock`), `mode` (`swarm\|solo`, default `swarm`), `model`, `effort`, `max_subagents` (default `4`), `timeout_sec` (default `2400`), `isolation` (`dev\|strict`), `yolo` (default `false`), `claude_teams` (default `false`), `push` (bool), `dispatched_by`, `simulate_provider`. |
| `orch_status` | *(none; optional `run_id`, `limit`)* | Active and recent runs grouped by `@operator · host`, or one run by `run_id`. |
| `orch_inspect` | `run_id` | Run summary, subagent states, workspace git diffstat/status/commits, and recent events. |
| `orch_steer` | `run_id`, `message` | Send a follow-up turn to a finished or paused run session (blocks until the turn completes). |
| `orch_verify` | `run_id` | Run the workspace's `tools/gate.sh` under the local `flock` build lock. |
| `orch_cancel` | `run_id` | Stop an active run and its entire systemd cgroup scope or process group. |

## CLI reference

```sh
orch doctor                                    # check Python, git, cgroups, config, CLIs
orch preflight                                 # check CLI logins (zero tokens)
orch dispatch --repo <name> --provider claude --mode swarm \
  --title "<short title>" --prompt "<clear task + acceptance checks>"
orch status                                    # active and recent runs by @operator · host
orch watch                                     # live terminal monitor
orch inspect <run-id>                          # summary, diffstat, events (JSON)
orch steer <run-id> "<follow-up>"              # resume finished run with steering prompt
orch verify <run-id>                           # run tools/gate.sh under the build lock
orch cancel <run-id>                           # stop an active run's whole process tree
orch open <run-id> [--exec]                    # print or launch native CLI resume command
orch prune --dry-run                           # inspect reclaimable finished workspaces
orch board                                     # read-only local web board (127.0.0.1:4410)
```

`--repo` / `repo` accepts a repository name under `workspace_root` (configured
in `~/.config/orch/config.json` or `ORCH_WORKSPACE_ROOT`) or a path to any local
git repository.

## Isolation, cgroups, and memory limits

- **Git isolation:** every run creates a hardlinked `git clone --local` under
  `<ORCH_HOME>/workspaces/<run-id>` (default `~/.local/share/orch/workspaces/`),
  checks out `orch/<run-id>` from `origin/main` (even when local `main` lags),
  and installs a `pre-push` hook that refuses `main`/`master`.
- **Containment (Linux systemd):** each run executes in a transient
  `systemd-run --user --scope` cgroup with memory caps (`solo`: `MemoryHigh=4G`,
  `MemoryMax=8G`; `swarm`: `MemoryHigh=12G`, `MemoryMax=16G`;
  `MemorySwapMax=512M`; configurable via `memory_limits` in
  `~/.config/orch/config.json`). Elsewhere `orch` uses a dedicated process group.
- **Node/bundler builds inside a cgroup:** prefix heavy JavaScript builds or
  typechecks with `NODE_OPTIONS="--max-old-space-size=1536"` (especially in
  `solo` 4G/8G scopes or parallel swarms) so V8 heap growth stays safely below
  the cgroup limit.
- **Serialize heavy verification:** prefer `orch_verify` over running heavy
  builds concurrently across workers so `tools/gate.sh` runs under the local
  `flock` build lock.

## Workflow

1. Run `orch_preflight` if provider logins have not been verified in this
   session (or rehearse with `provider: "mock"` for zero tokens).
2. Call `orch_dispatch` with explicit scope, constraints, and acceptance checks
   in `prompt`.
3. Track progress via `orch_status` / `orch_inspect` without busy-polling.
4. Use `orch_steer` for follow-up turns or `orch_cancel` to terminate a stuck
   run cleanly.
5. Run `orch_verify`, review the diff on `orch/<run-id>`, open a PR (never push
   directly to `main`), and reclaim old clones with `orch prune`.
