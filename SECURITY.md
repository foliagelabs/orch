# Security Policy

orch runs autonomous coding agents with your user account, so we take security reports seriously.

## Supported versions

| Version | Supported |
| --- | --- |
| 0.1.x | ✅ |
| older | ❌ |

## Reporting a vulnerability

**Please do not open a public issue for security problems.**

Report vulnerabilities privately through GitHub's
[private vulnerability reporting](https://github.com/foliagelabs/orch/security/advisories/new) (the
**Security** tab, then **Report a vulnerability**). Include:

- the orch version (`orch --version`) and your platform;
- the output of `orch doctor` if relevant (it never prints secrets or webhook URLs);
- steps to reproduce, the impact you observed, and any suggested fix.

We aim to acknowledge reports within five business days, keep you updated while we investigate, and
coordinate a fix and disclosure date with you. We are happy to credit reporters who want to be named.

## Scope

In scope: orch's own code, including:

- workspace isolation and the `pre-push` guard;
- process containment, cancel, and timeout handling;
- the local web board (for example DNS rebinding, injection, or exposure beyond loopback);
- the MCP server;
- the webhook client (credential handling, TLS and redirect behavior);
- the usage privacy contract (account hashing, email masking, path redaction).

Out of scope:

- vulnerabilities in Claude Code, Codex, Antigravity, or other third-party tools; please report those to
  their vendors;
- actions an agent takes with the permissions you granted it, especially with `--yolo`, which disables
  the provider CLI's own sandbox and approval prompts by design;
- a `pre-push` hook bypassed with `git push --no-verify`: the hook is a guardrail, so protect important
  branches on your Git host as well.

## Hardening tips

- Keep `orch board` on `127.0.0.1` (the default); it has no authentication.
- Store webhook tokens in `~/.config/orch/status.env` with `chmod 600`, never in `config.json`.
- Use HTTPS webhook endpoints and rotate tokens if a machine is compromised.
- Enable branch protection on the remotes of repositories you dispatch agents to.
