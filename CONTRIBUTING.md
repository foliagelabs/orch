# Contributing to orch

Thanks for your interest in improving orch! It is deliberately small: one dependency-free Python package
that runs coding-agent CLIs safely. The best contributions keep it that way.

By participating you agree to follow our [Code of Conduct](CODE_OF_CONDUCT.md). Please report security
issues privately as described in [SECURITY.md](SECURITY.md), not in public issues.

## Ground rules

- **Zero runtime dependencies.** Standard library only, compatible with Python 3.11, 3.12, and 3.13.
- **Offline, zero-token tests.** The suite must never run a real `claude`, `codex`, or `agy` binary or
  reach the network. Use the `mock` provider, local HTTP servers, and patched `shutil.which`.
- **Privacy first.** Never log or emit secrets, tokens, raw account ids, or unmasked emails. Read the
  privacy contract in the [README](README.md#usage-tracking-and-privacy-contract) before touching
  `orch/usage_sync.py`, `orch/projects.py`, or `orch/webhook.py`.
- **Synthetic fixtures only.** Use names like `alice`, `bob`, `dev-workstation`, `/workspace/acme/app`, and
  `example.com`. The hygiene guard (`tests/test_oss_hygiene.py`) fails on personal paths, real email
  addresses, credential-shaped strings, and private names.
- **Safety defaults stay safe.** Changes must not weaken workspace isolation, the `pre-push` guard,
  containment fallbacks, the board's loopback default, or the webhook's TLS and redirect rules.

## Development setup

```bash
git clone https://github.com/foliagelabs/orch && cd orch
sh tools/gate.sh                     # compileall + the full offline suite (-W error::ResourceWarning)
./bin/orch --help                    # run from the checkout, no install needed

# Optional: an editable install in a virtual environment
python3 -m venv .venv && . .venv/bin/activate
pip install --no-deps -e .
```

Run a single module with `python3 -m unittest discover -s tests -p 'test_prune.py' -v`.

## Making a change

1. For anything beyond a small fix, open an issue first so we can agree on the approach.
2. Branch from `main` and keep commits focused, with messages that explain *why*.
3. Add or update tests. Base new tests on `HermeticTestCase` (from `tests/_support.py`), which isolates
   `HOME`, `ORCH_HOME`, and the config directory and clears every `ORCH_*` variable.
4. Close everything you open (files, sockets, subprocess pipes, `HTTPError` objects): the gate treats
   `ResourceWarning` as an error.
5. Run `sh tools/gate.sh` and make sure it passes.
6. Update the README for user-visible behavior and add an entry under `Unreleased` in
   [CHANGELOG.md](CHANGELOG.md).
7. Open a pull request that describes what changed, why, and how you tested it.

Coding agents are welcome contributors too; they should follow [AGENTS.md](AGENTS.md). You are responsible
for every line you submit, whoever or whatever wrote it.

## Adding or updating a provider

Provider behavior lives in [`orch/clients.py`](orch/clients.py):

- `build_command()` maps `solo` / `swarm` profiles, approval modes, models, and effort to CLI flags.
- `EventTracker` normalizes the CLI's stream-json output into steps, subagents, messages, and usage.
- `preflight()` and `drill_in_info()` cover zero-token health checks and session resume commands.

Teach [`orch/mock_worker.py`](orch/mock_worker.py) to imitate any new stream shape so that it stays
testable offline, and document the flags in the README's provider table.

## Reporting bugs

Please include the output of `orch doctor` (it collapses home paths to `~` and never prints webhook URLs or
secrets), your OS, your Python version, the provider CLI versions, and the smallest set of steps that
reproduces the problem.

## License

orch is licensed under the [Apache License 2.0](LICENSE) (Apache-2.0). Unless you explicitly state
otherwise, any contribution you intentionally submit for inclusion is licensed under Apache-2.0 as well,
without additional terms or conditions (see section 5 of the license). There is no CLA.
