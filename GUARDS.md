# REM-01a activation and review

The shared supervisor checks CLI and MCP dispatch before cloning and checks steering before retitling or launching. The lock is read fresh on each call. The approved Rev 2.2 plan and item digests are pinned in `orch/guard.py`. A new seal requires a reviewed pin update. Each of the four named signatures must affirm both digests. The guard checks local approval records. It does not authenticate the signers with public keys.

## Governance runbook

From the reviewed branch, run these offline self-tests and the read-only preflight. The tests use a temporary home, local HTTP and mock workers. The preflight checks the actual seal and both merge helper layouts without changing files.

```sh
python3 -B -W error::ResourceWarning -m unittest discover -s tests -p test_guard.py -v
sh tools/gate.sh
python3 -I tools/activate-guard.py
```

After independent approval and merge, arrange a quiet window before updating the checkout behind the PATH symlink. Pause new dispatch and the wake scheduler, let current turns finish and confirm there are no active runs. Updating that checkout already affects new CLI invocations. Leave the existing PATH symlink pointing to the reviewed checkout's `bin/orch`. Use the same config and state database as the running service.

1. Back up the two helper scripts and the three settings files privately. Check the engine helper has no pending edits. Run the following from the merged workspace `orch` checkout, outside any worker.

   ```sh
   python3 -I tools/activate-guard.py
   python3 -I tools/activate-guard.py --activate
   ```

2. Inspect the installed changes. Activation refuses a busy database, an unexpected checkout or symlink target, and unknown helper layouts. It atomically replaces each changed file, preserves existing settings and unrelated hooks, and can be rerun after interruption. It leaves the live binary and symlink alone. It updates the local engine helper in its own checkout. Keep that change under review in its owning repository.
3. Restart the existing MCP server from the same checkout, reload both session clients, and confirm the hooks are enabled and trusted. Rerun the offline tests. From the workspace root try `git push --dry-run` through each session client and confirm a hook refusal. Resume scheduling only after checking the guard. Leave the lock in place for the independent receipt.

### Installed settings

`~/.config/orch/config.json` gets a `dispatch_guard` object with an absolute `leads_dir` pointing at `reports/leads` under the workspace root. A configured guard requires the lock even if its file goes missing. Unconfigured workspaces discover the lock in the same location. Set `conflicts` to false only for a workspace that records claims without enforcing overlaps. An optional absolute executable `script` receives JSON on stdin with `repo`, `run_id`, `title`, `prompt`, `provider`, `item` and `steer`. Missing, timed-out or nonzero scripts refuse. A string `dispatch_guard` is shorthand for this extra script. Keep that script private and never log the input.

The installer appends this entry to `hooks.BeforeTool` in `~/.gemini/settings.json` and `hooks.PreToolUse` in the workspace's `.claude/settings.json`. For manual installation, substitute the absolute reviewed script path, shell-quoted for the local workspace. Preserve existing entries.

```json
{
  "matcher": ".*",
  "hooks": [{
    "type": "command",
    "command": "python3 -I /workspace/acme/orch/tools/session-guard.py || exit 2"
  }]
}
```

The hook reads the [Gemini BeforeTool](https://geminicli.com/docs/hooks/reference/) or [Claude PreToolUse](https://code.claude.com/docs/en/hooks) event on stdin. Exit 2 blocks the action. In the workspace, it checks the seal, rejects direct merges, common publication tools and compound push commands, and permits a simple tagged branch push such as `ORCH_ITEM=REM-01a git -C orch push origin HEAD:orch/topic`. Invoke the patched helpers directly. The hook inspects visible commands. It cannot enforce policy inside arbitrary programs, aliases, other clients or remote systems. Keep repository protections in force.

## Dispatch and steering

Start a brief with exactly `REMEDIATION: REM-01a` (replace with the relevant item). The current phase is the first phase with a status other than `verified_live`. Only signed exceptions may start later work. The repository must belong to the item. Use `Review:` for review titles. The reviewer must be listed and independent of all makers. Antigravity maps to Gemini.

A short steer inherits the original in-progress tag or an active signed grandfather mapping. It cannot switch items. The registered Plants Lead wake format is a lightweight control message. A dispatch title cannot claim this exemption. World, plants and catalogue briefs require the complete `PARAGRAPH` in `orch/guard.py` with only wrapping and Markdown quote prefixes normalized. A steer can reuse the original paragraph. U+2014 is forbidden.

* Work is heavy by default. During hold use `--non-heavy` (alias `--read-only`, MCP `non_heavy: true`) only as an explicit workload declaration. This flag does not sandbox the worker.
* The default WIP claim covers the repository. Repeat `--path src` or pass MCP `paths` to narrow it. Parent and child paths conflict. The detached supervisor owns the claim through completion. A successful local reap drops it too.
* An owner-authorized `--guard-override` (MCP `guard_override`) lifts hold and conflicting claims only. It cannot authorize a broken seal or invalid brief. Supply nonempty owner words without credentials. The local append-only audit records the run, UTC time and SHA-256 of the words for comparison, keeping private text out of logs, specs and Dashboard. The status webhook immediately receives a `needed-now` need. Delivery failure is recorded locally in `health-alerts.log` and on stderr. Use the existing private status env file or environment for authentication.

## Merge check

The independent reviewer supplies `ORCH_REVIEWER_FAMILY` and `ORCH_REVIEWED_HEAD` (the full SHA they reviewed) in the helper environment. For non-orch branches also supply `ORCH_MAKER_FAMILY` from the verified author record. These are trusted family attestations. A shared GitHub account does not establish model identity. A provider encoded in an orch branch must agree with any explicit maker.

```sh
orch merge-check --repo acme/app --pr 42 --head "$ORCH_REVIEWED_HEAD" \
  --reviewer "$ORCH_REVIEWER_FAMILY" --maker "$ORCH_MAKER_FAMILY"
```

The check reads the current GitHub PR via REST and refuses missing or ambiguous item IDs, wrong repositories, unauthorized phases, mismatched heads and invalid families. It never merges. Activation inserts this check with `--tested-head` immediately before the lead squash and both engine merge calls. Existing CI and head pins remain in place. The lead helper preserves the supplied body without adding a fixed co-author.
