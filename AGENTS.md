# AGENTS.md

Guidance for coding agents (and humans) working on `orch`, a local multi-LLM Agents & Swarms orchestrator
for Claude Code, Codex, and Antigravity. Architecture and user docs live in [README.md](README.md).

## Rules

1. **Standard library only, Python 3.11+.** No runtime dependencies, ever. Keep 3.11 compatibility (no
   PEP 695 generics, no nested same-quote f-strings or backslashes inside f-string expressions).
2. **Privacy fails closed.** Never commit or log secrets, tokens, or unmasked email addresses. Account
   identities are salted hashes (`sha256(salt + raw_id)[:12]`, prefixed `openai:` / `google:` for
   non-Anthropic providers), emails are masked (`ab…@domain`), and project labels are directory names,
   never full paths. Webhook credentials come only from the environment or the `chmod 600` status env file,
   never from `config.json`.
3. **No private data in the tree.** Use synthetic fixtures only (`alice`, `bob`, `dev-workstation`,
   `/workspace/acme/app`, `example.com`). `tests/test_oss_hygiene.py` fails on personal paths, real email
   addresses, credential-shaped strings, and private names.
4. **Isolation.** Worker runs operate in clones under `<ORCH_HOME>/workspaces/<run-id>` on `orch/<run-id>`
   with a `pre-push` hook blocking `main`/`master`. Never edit a source repository's own checkout from a
   worker, and never weaken the push guard or containment fallbacks.
5. **Offline, zero-token tests.** Tests must not run real provider CLIs or reach the network: use the
   `mock` provider, local HTTP servers, `HermeticTestCase` from `tests/_support.py`, and patched
   `shutil.which`. Everything must pass under `-W error::ResourceWarning`.
6. **Gate first.** Run `sh tools/gate.sh` before committing or opening a pull request.
7. **Branch discipline.** Never push directly to `main`, never force-push, never use `git add -A` (stage
   explicit paths), and never merge without maintainer approval.

## Layout

| Path | Purpose |
| --- | --- |
| `orch/cli.py` | argparse CLI and exit-code mapping |
| `orch/supervisor.py` | dispatch, detached supervisor loop, containment, cancel, steer, verify |
| `orch/clients.py` | provider command profiles (`solo` / `swarm`), stream-json normalization, preflight |
| `orch/workspace.py` | isolated clones, `pre-push` guard, build lock |
| `orch/store.py` | SQLite WAL store and run document serializer |
| `orch/mcp_server.py` | stdio JSON-RPC 2.0 MCP server |
| `orch/board.py` | read-only local web board |
| `orch/config.py` | XDG paths, `config.json`, `ORCH_*` overrides |
| `orch/webhook.py`, `orch/push.py` | optional status webhook client and pushers |
| `orch/usage_sync.py`, `orch/projects.py`, `orch/usage_prices.py` | unified usage collection, project labels, list prices |
| `orch/machine.py` | machine readings (`orch machine`, `orch report-machine`), history, written-today counters |
| `orch/doctor.py`, `orch/prune.py` | `orch doctor` and `orch prune` |
| `orch/reap.py` | `orch reap` local stale-run reaper and remote-stale reporter |
| `orch/watch_events.py` | `orch watch-events` read-only run-completion and watch-dir event watcher |
| `orch/mock_worker.py` | deterministic offline worker used by `--provider mock` |
| `tests/` | offline test suite, including the open-source hygiene guard |
| `systemd/` | user units for scheduled `orch sync-usage`, `orch report-machine`, and `orch reap` |
