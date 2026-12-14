# Advanced usage

These features are optional. Complete the [requirements](requirements.md) and choose a startup mode before configuring them.

See [command restrictions](command-restrictions.md) for authorization,
NO_GIT, and optional native Codex rules.

## Cloned repositories

On the worker, select each external repository by its single directory
basename directly under the worker account's `HOME`. The directory must exist
and resolve to a canonical path strictly inside HOME.

Select every external dependency before the prompt source. Repeat
`--repo-ro NAME` for inspection and `--repo-rw NAME` for scoped edits. With
no selectors, the primary project is the only repository in scope and is RW.
Duplicate names, multiple declarations of the same canonical root, and
overlapping roots are rejected. In this example, the external directories
are `$HOME/schemas` and `$HOME/shared-types`.

```bash
./bootstrap/orchestration/run-codex.sh /absolute/project \
  --repo-ro schemas --repo-rw shared-types \
  --task "Read the schemas and update the shared types to match."
```

ChatGPT and delegated agents report missing or invalid repositories. The
runner supplies canonical paths and modes to Codex and takes cooperative
reservations. RO is enforced through instructions and cooperative locking.
Git and destructive-operation safeguards still apply. See the
[repository access instructions](../bootstrap/skills/REPOSITORIES.md).

For a nested handoff, choose a primary project within the parent mission's
writable scope and declare dependencies within that mission's access limits.
For example, the parent can hand off `shared-types` as the primary project
and declare `schemas` again in RO mode. Launch after the parent reservation
has been released to avoid lock contention.

```bash
./bootstrap/orchestration/run-codex.sh "$HOME/shared-types" \
  --repo-ro schemas --task "Review the shared types against the schemas."
```

A `BUSY` diagnostic (exit 75) identifies the conflicting canonical root or
coordination scope.

**Recommendation:** Prefer public repositories cloned without credentials, so the agent can inspect and edit files locally without being able to push changes. If remote write access is necessary, use narrowly scoped credentials restricted to the intended repositories. Keep Git push and publication operations on your trusted machine whenever possible.

## Primary project write scopes

Repeat `--write-scope /DIR` before the prompt to declare which directories
a direct task may write. In a version 4 batch manifest, use the per-task
`"write_scopes": ["/src/api", "/tests/api"]` field. A leading slash refers
to the primary project root. Omitting the option or field, or specifying
`/` alone, reserves the entire primary project. The manifest field takes a
nonempty array. Root-level file edits and shared Git metadata require a
whole-project reservation. Scoped tasks must skip Git commands and discovery.
The launcher still checks metadata layout during admission. See
[command restrictions](command-restrictions.md).

```bash
./bootstrap/orchestration/run-codex.sh /absolute/project \
  --write-scope /src/api --write-scope /tests/api \
  --task "Update the API implementation and its tests."
```

Codex starts at the primary project root and can read the entire project.
Write scopes are cooperative declarations. The runner does not apply
filesystem permissions. Use directory paths. Duplicate scopes and
descendants already covered by a declared parent are collapsed. The runner
rejects traversal components, files, symbolic links along retained paths,
and unsupported mounts or filesystems. A missing directory can be reserved
through its existing ancestors. A task may create missing ancestor
directories as needed, accepting directories that another task creates
first. Do not replace or modify those ancestors. Changes to existing
ancestor identities invalidate the claim.

Disjoint write scopes can run concurrently. Parent and descendant scopes
conflict in either direction. A whole-project RO reservation conflicts with
writers in any of its directories. External repository selections still
cover their full canonical roots. The batch reserves the union before
launching any task and holds it for the entire batch. `WAITING` reports a
task blocked by another task in that batch. `BUSY` reports an admission
refusal. Crash fences can block overlapping scopes with `UNKNOWN`.

## Batch tasks

Use manifest version 4 and declare external dependencies per task in
`repositories_ro` and `repositories_rw`. Omit both fields or use empty arrays
for a primary-only task. Batch resume reuses the saved declarations and checks
for drift. Versions 1 through 3 are rejected. See the [batch manifest example and commands](../bootstrap/skills/BATCH.md).

## Host parallelism

`CODEX_STARTER_KIT_HOST_MAX_PARALLEL` defaults to 8. It accepts a decimal
integer from 1 through 999999999. Direct runs (including `--resume` and live
inspection) and batch tasks share this limit across projects under the same
UID and coordination directory. Each admitted Codex task holds one slot,
including during automatic quota recovery. Manual task tracking and Codex
launched outside the starter kit are outside this limit.

A direct run returns `BUSY` (exit 75) when all slots are occupied. Batches
wait for slots and also respect their manifest's `max_parallel`, which
defaults to 1. When `max_parallel` exceeds the host cap, the scheduler
prints the effective batch limit. Concurrent runs and batches must agree
on the cap. A conflicting policy returns `BUSY` and reports the active
and requested values.

Remove `CODEX_STARTER_KIT_BATCH_HOST_MAX_PARALLEL` from the environment and
set `CODEX_STARTER_KIT_HOST_MAX_PARALLEL` if you need a value other than 8.
The retired variable is rejected even if both variables have the same
value. To retain an explicit old cap of 1, set the new variable to 1.
Drain old direct runs and upgrade their launchers before relying on the
shared cap. Existing batch policy and slot files are reused, so older
batches using the same cap still share their reservations while held.
Older launchers lack the new descriptor inheritance for orphaned Codex
processes. Drain those processes too before relying on the shared cap.

## Specification-first workflow

Ask ChatGPT to activate [SPEC_FIRST](../bootstrap/skills/SPEC_FIRST.md) for
the current conversation. ChatGPT directly integrates and verifies required
specification changes before delegating implementation to Codex. Workers report
specification conflicts rather than silently rewriting them. Tasks that require
no specification changes do not need new documents. Activation does not grant
edit or execution authorization.

## Dedicated playground VM

Ask ChatGPT to activate the [Playground skill](../bootstrap/skills/PLAYGROUND.md)
by name for tasks that need sudo or Docker. Prepare a separate, isolated,
SSH-accessible VM without user data or secrets, and explicitly authorize its use.

## Notification options

The Codex runner broadcasts START, END and ERROR notifications to SSH terminals on a best-effort basis. By default, START shows a one-line preview of the task (up to 120 characters, with `...` when truncated); END and ERROR include the duration and available model, token count and session ID. Verify task results independently of notifications.

| Variable | Default | Effect |
| --- | --- | --- |
| `CODEX_STARTER_KIT_SHOW_FULL_PROMPT` | `0` | Set to `1` to include the complete delegated prompt in START notifications. Be mindful of sensitive task text. |
| `CODEX_STARTER_KIT_LIMIT_REMINDER` | `0` | Set to `1` to show the snapshot age and remaining 5-hour and weekly quotas after Codex END or ERROR. Stale or expired snapshots show only their age and status. If no usable snapshot exists, the notice says `Codex usage: unavailable`. |
| `CODEX_STARTER_KIT_LIVE_INSPECT` | `0` | Set to `1` to run each Codex handoff in a dedicated tmux session for read-only live inspection. |

### Persistent service (systemd)

Edit the service override:

```bash
systemctl --user edit desktop-commander.service
```

For example, to enable full prompts and live inspection:

```ini
[Service]
Environment=CODEX_STARTER_KIT_SHOW_FULL_PROMPT=1
Environment=CODEX_STARTER_KIT_LIVE_INSPECT=1
```

Apply the changes:

```bash
systemctl --user daemon-reload
systemctl --user restart desktop-commander.service
```

Restarting the bridge disconnects its current ChatGPT session. Wait until no Codex mission is active before restarting. New handoffs inherit the environment from the restarted bridge.

With live inspection enabled, the runner prints a `tmux -S ... attach -r -t ...` command. Run it from another terminal on the same host to observe the active mission without interacting with Codex. Detach with `Ctrl+B`, then `D`. The inspection session disappears when the mission finishes; it is not a persistent log. The tmux session identifier is distinct from the Codex session ID used by `--resume`.

### One-shot session

Export the variables in the terminal before starting the bridge, for example:

```bash
CODEX_STARTER_KIT_SHOW_FULL_PROMPT=1 ./bootstrap/remote-control.sh --once
```

## Resume a Codex session

Ask ChatGPT to continue a previous Codex task and provide the session ID from
the END notification.

The session must already exist locally. An invalid or unavailable session fails rather than silently starting a new one. Omit `--resume` to start a fresh session.

Re-declare the external HOME directory names and access modes needed for the new task. Replace the
example UUID with the session ID from the END notification.

```bash
./bootstrap/orchestration/run-codex.sh /absolute/project \
  --resume 01234567-89ab-cdef-0123-456789abcdef \
  --repo-ro schemas --task "Continue reviewing the schema integration."
```

## Cancel automatic quota retries

After an eligible 5-hour quota failure, the Codex runner can wait and resume
the same session with its original repository access after checking for drift.
The wait notice shows the scheduled resume time and the
cancellation command with the full task ID.

Cancel one pending retry by copying that command or using the full task ID from
the notice. From the kit directory on the same host, run:

```bash
./bootstrap/orchestration/cancel-quota-wait.sh 0123456789abcdef0123456789abcdef
```

Cancel all pending automatic quota retries for your user account on that host:

```bash
./bootstrap/orchestration/cancel-quota-wait.sh --all
```

Both forms affect only pending automatic quota retries and leave actively
executing Codex tasks running. If there are no pending retries, `--all` prints
`No pending automatic quota retries.` and exits successfully.

## Project resources

Adapt an [AGENTS.md template](../templates/agents/) for project-specific instructions.

## ChatGPT commands

After loading the [system prompt](../bootstrap/SYSTEM_PROMPT.md), type `!help`
to see the available [commands](../bootstrap/skills/COMMANDS.md). A direct
request activates the command instructions for that conversation. Type the
commands and replies directly or use native buttons when the interface offers
them.

- `!status` or `!status short` gives a concise project report. Use
  `!status complete` for evidence, checks, risks, and decisions. Use Refresh
  when available or repeat the request to get a fresh report.
- `!commit` suggests a commit subject for changes made or delegated in the
  current conversation and project since the previous suggestion. Git is
  optional verification, not the scope of the suggestion. Under NO_GIT it
  uses non-Git evidence only. It checks known delegated executions not yet
  summarized before deciding whether new changes exist, retaining unresolved
  executions across checkpoints. With no new changes, it repeats the previous
  subject if available. It never stages, commits, or pushes.
- `!remaining` lists work and checks needed to finish the agreed scope.
- `!go` works like conversational GO. Use it after ChatGPT has made one explicit,
  unambiguous execution proposal that is still awaiting approval.
- `!abort` lists visible active executions using supported read-only status
  commands. If several could belong to the conversation, select one when asked.
  Confirm the identified target and action with `Y` or decline with `N` when
  prompted, even if there is only one matching target. With no match, nothing is
  stopped. The kit can cancel a specific pending quota retry with its full task
  ID. For running workers and batches the kit has no general targeted stop
  command. ChatGPT checks the outcome before reporting a stop and never rolls
  back work.

For example, type `!status complete !commit !remaining` for a detailed report,
a commit subject, and a list of remaining work in that order. These reports
are read-only and remain available under NO_GIT. Refresh and cancellation
verification never start automatic polling.
