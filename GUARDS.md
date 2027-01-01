# REM-01a activation and review

The shared supervisor checks CLI and MCP dispatch before cloning and checks steering before retitling or launching. The guard reads the lock and local policy on each call. When a lock is present, a missing, malformed, unreadable or mismatched policy prevents work. Each signer listed in the policy must affirm both pinned digests. The guard checks local approval records. It does not authenticate the signers with public keys.

Dispatch, merge checks and session hooks verify the seal before honoring a lift. A lift requires `liftedBy` equal to `owner` and visible text in `liftedWords`. Control, format, combining and whitespace characters alone are insufficient. An inactive lock without both fields is treated as tampering.

## Governance runbook

From the reviewed branch, run these offline self-tests and the read-only preflight. The tests use a temporary home, local HTTP and mock workers. The preflight checks the actual seal and both merge helper layouts without changing files.

```sh
python3 -B -W error::ResourceWarning -m unittest discover -s tests -p test_guard.py -v
sh tools/gate.sh
python3 -I tools/activate-guard.py
```

After independent approval and merge, arrange a quiet window before updating the checkout behind the PATH symlink. Pause new dispatch and the wake scheduler, let current turns finish and confirm there are no active runs. Updating that checkout already affects new CLI invocations. Leave the existing PATH symlink pointing to the reviewed checkout's `bin/orch`. Use the same config and state database as the running service.

1. Back up the two helper scripts, the three settings files and any existing guard policy privately. Check the engine helper has no pending edits. Run the following from the merged workspace `orch` checkout, outside any worker.

   ```sh
   python3 -I tools/activate-guard.py
   python3 -I tools/activate-guard.py --activate
   ```

2. Inspect the installed changes. Activation refuses a busy database, an unexpected checkout or symlink target, and unknown helper layouts. It atomically replaces each changed file, preserves existing settings and unrelated hooks, and can be rerun after interruption. It leaves the live binary and symlink alone. It updates the local engine helper in its own checkout. Keep that change under review in its owning repository.
3. Restart the existing MCP server from the same checkout, reload both session clients, and confirm the hooks are enabled and trusted. Rerun the offline tests. From the workspace root try `git push --dry-run` through each session client and confirm a hook refusal. Resume scheduling only after checking the guard. Leave the lock in place for the independent receipt.

### Local policy

Keep `guard-policy.json` private and outside the repository. It defaults to the orch config directory (`~/.config/orch`), with an absolute `ORCH_GUARD_POLICY` override for isolated tests. Use the same path for every client. The file contains `expectedPlanSha256`, `expectedItemsSha256`, `signers`, `requiredParagraph`, `guardedRepos` and `wakeTemplates`.

Preflight builds a candidate in memory and checks any installed policy against it. Initial enrollment trusts the local sources. Independently verify the lock, four signer records, plan and skill before first activation. The installer recomputes both hashes, reads the single Markdown quote from `~/.codex/skills/foliage-orch/SKILL.md`, and parses the local `reports/leads/lead-wake.py` without executing it. For the current plan it selects the five repository labels from phases above zero excluding `architecture` and `web`. It requires one registered wake directory. Review these assumptions if the layout changes.

Only `--activate` creates the mode-0600 file. The installer refuses to replace an existing policy on drift. A new seal needs a separate, reviewed local policy update. Never commit the policy, its inputs or their contents.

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

The hook reads the [Gemini BeforeTool](https://geminicli.com/docs/hooks/reference/) or [Claude PreToolUse](https://code.claude.com/docs/en/hooks) event on stdin. Exit 2 blocks the action. In the workspace, it checks the seal, rejects direct merges, common publication tools and compound push commands, and permits a simple tagged branch push such as `ORCH_ITEM=REM-01a git -C orch push origin HEAD:orch/topic`. Invoke the patched helpers directly with the attestation variables set inline, via `env`, or exported in the shell. Each command in a compound invocation is checked separately. The hook inspects visible commands. It cannot enforce policy inside arbitrary programs, aliases, other clients or remote systems. Keep repository protections in force.

## Dispatch and steering

When unlocked, you can start the first line with a milestone or phase ID such as `ACME-M1`, `ACME-M1.P2` or `ACME-P1.1`. If the workspace has `architecture/roadmap/*.json` files, the guard checks the ID against `milestones[].id` and `milestones[].phases[].id` before cloning. It rejects unknown IDs and records verified IDs as the work item. Domains can run in parallel regardless of phase order or status.

Unlocked briefs still accept `PRIORITY-1`, `PIPELINE-E2E`, `neither, because <reason>` and free-form prompts. Without roadmap files, the guard leaves the work item empty. A configured guard still requires its lock file and a verified owner lift to unlock.

While the lock is active, start a brief with exactly `REMEDIATION: REM-01a` (replace with the relevant item). The current phase is the first phase with a status other than `verified_live`. Only signed exceptions may start later work. The repository must belong to the item. Use `Review:` for review titles. Explicit assignments such as `REM-01a review`, `[review]`, `Role: reviewer`, `Re-review:`, `Second review`, `Final review:` and brief lines starting with `- Review` or `Reviewing` also require a listed reviewer independent of all makers. Antigravity maps to Gemini.

A short steer inherits the original in-progress tag or an active signed grandfather mapping. It cannot switch items. Only the run in the configured wake directory’s `lead-run.txt` can receive lightweight wake steers. The guard checks the hourly, completion and inbox templates against the registered run list, stored results and local inbox as applicable. U+2014 is forbidden in both titles and prompts.

Briefs for repositories in `guardedRepos` require the complete `requiredParagraph` from the local policy with only wrapping and Markdown quote prefixes normalized. A steer can reuse the original paragraph. Steers of signed `active_exception` runs are exempt. For purely administrative work, start the title or first brief line after the tag with `Governance:`, `Signing:` or `Metadata:`. An explicit label such as `Metadata-only:` also works. Reserve these labels for tasks confined to that scope.

* Work is heavy by default. During hold use `--non-heavy` (alias `--read-only`, MCP `non_heavy: true`) only as an explicit workload declaration. This flag does not sandbox the worker.
* WIP records without paths allow parallel work and read-only reviews. Use repeatable `--path` or MCP `paths` to claim specific paths. Equal paths and parent/child pairs conflict, including for reviews. Use `--path .` to claim the repository. The detached supervisor owns the record through completion. A successful local reap drops it too.
* An owner-authorized `--guard-override` (MCP `guard_override`) lifts hold and conflicting claims only. It cannot authorize a broken seal or invalid brief. Supply nonempty owner words without credentials. The local append-only audit records the run, UTC time and SHA-256 of the words for comparison, keeping private text out of logs, specs and Dashboard. The status webhook immediately receives a `needed-now` need. Delivery failure is recorded locally in `health-alerts.log` and on stderr. Use the existing private status env file or environment for authentication.

## Merge check

The independent reviewer supplies `ORCH_REVIEWER_FAMILY` and `ORCH_REVIEWED_HEAD` (the full SHA they reviewed) in the helper environment. For non-orch branches also supply `ORCH_MAKER_FAMILY` from the verified author record. These are trusted family attestations. A shared GitHub account does not establish model identity. A provider encoded in an orch branch must agree with any explicit maker.

```sh
orch merge-check --repo acme/app --pr 42 --head "$ORCH_REVIEWED_HEAD" \
  --reviewer "$ORCH_REVIEWER_FAMILY" --maker "$ORCH_MAKER_FAMILY"
```

While a lock is active, the check reads the current GitHub PR via REST and refuses missing or ambiguous item IDs, wrong repositories, unauthorized phases, mismatched heads and invalid families. It never merges. Activation inserts this check with `--tested-head` immediately before the lead squash and both engine merge calls. The installer preserves existing CI checks, head pins, merge body and co-author handling byte for byte.

### After an owner lift

A lifted lock removes the item, phase and listed-family rules only. The seal is still verified first, and the check still reads the live PR and refuses unless all of the following hold:

* Every supplied commit (`--head`, `--tested-head`) is the full SHA of the current PR head.
* The reviewer and maker families are each one of `claude`, `codex` or `gemini` (`agy` and `antigravity` map to `gemini`, case and surrounding whitespace are ignored) and they differ.
* An `orch/` branch that carries a run name (`orch/<repo>-<provider>-<date>-<time>-<id>`) names the maker. An explicit `--maker` that disagrees is refused, so the flag cannot relabel an orch branch. Every run segment in the name counts: a branch whose segments name different families is refused as ambiguous. Other branches need `--maker`.

`--tier` (`0`, `1` or `2`, default `2`) states the gate tier of the change. Tier 1 and Tier 2 require both `--head` from the independent reviewer and `--tested-head` from the merge helper. Tier 0 (docs, lists, manifests) has no separate review run: the lead who merges belongs to another family than the maker, reads the diff and supplies `--reviewer`, and one pinned commit is enough. The tier is the caller's statement and is not derived from the changed paths here. It never relaxes an active lock.

```sh
orch merge-check --repo acme/app --pr 42 --tier 0 --tested-head "$SHA" --reviewer gemini
```

## Consolidating installations

Run `tools/unify-orch.py` from the reviewed source checkout with the same config and store as the
services. Inventory PATH, timers, service overrides, wrappers and MCP launch commands first. The tool
checks every executable named `orch` on PATH. Supply every additional launcher explicitly, including
both a wrapper and the binary it calls. The example uses synthetic paths.

```sh
python3 -IB tools/unify-orch.py \
  --entry /workspace/acme/deploy/monitor/bin/orch \
  --remote-entry /workspace/acme/legacy/bin/orch \
  --remote-entry /workspace/acme/scripts/hosts.sh \
  --keep-file /workspace/acme/reports/keep.txt \
  --merge-from /workspace/acme/reports/team/keep.txt
```

Preflight lists missing project keys locally. Review them with all relevant volumes mounted.
It tests the combined lists with the real `orch prune --all-finished --force --dry-run` in a temporary
store containing matching workspace names and probes for absent entries. Every name must get a keep
reason. It leaves the installation, original lists and live database untouched.

The canonical CLI supports local `report-machine` and `sync-usage`. Its `--host` dispatch option labels
a local run. An SSH fork may also route work, follow remote agents, collect remote results or transfer
branches. Inventory those users before retirement. **Retiring the SSH entry points disables remote
control.** The replacement launchers forward only `sync-usage` and local `status` to the canonical CLI.
They reject dispatch and other operations. Check that the canonical config supplies the intended usage
settings. This tool does not install software on other machines or port an SSH backend.

After approval, back up the config, keep files, symlinks and launchers privately. Pause scheduling,
new dispatches, remote followers and maintenance jobs. Drain runs and gates. Activate the guard as
described above. Repeat the command with `--apply` and, for an approved SSH retirement,
`--retire-remote`. Apply refuses workers, an unverified lock, an unlisted PATH conflict and a busy
store. It holds a SQLite write reservation while replacing files atomically one at a time.

Local launchers become symlinks to the canonical `bin/orch`. Old checkout directories stay in place.
The destination keeps its original lines and gains distinct source lines, including notes and comments.
Imported lists stay on disk. Their configured entries are replaced by the destination. Unrelated lists
remain active. Direct future edits to the unified file. Only missing project paths are removed.

Rerun preflight, inspect `orch prune --dry-run --all-finished --json` and restart long-lived clients
from the canonical checkout before resuming scheduling. If interrupted, repeat the same apply command
or restore the private backups while scheduling is paused.
