# Advanced usage

These features are optional. Complete the [requirements](requirements.md) and choose a startup mode before configuring them.

## Cloned repositories

To make cloned Git repositories available to the agent, create symlinks under these optional directories in the VM account's home:

- `~/.codex-starter-kit-repos-ro/`: repositories for inspection only.
- `~/.codex-starter-kit-repos-rw/`: repositories for inspection and scoped editing.

Use the symlink basename as the alias. An RO link takes precedence for the
same canonical root even if the RW link has a different basename. The runner
reserves the selected roots and includes their canonical paths and modes in
the task instructions. These reservations and instructions are cooperative.
The runner environment controls filesystem permissions. Git and destructive-operation
safeguards still apply. See the [repository access instructions](../bootstrap/skills/REPOSITORIES.md).

Select every external repository the handoff needs, including for inspection.
Repeat `--repo ALIAS` after the project path and before the task file,
`--task-file` or `--task`. With no selectors, the reservation and task scope
cover only the primary project. This example uses the configured `schemas`
and `shared-types` aliases.

```bash
./bootstrap/orchestration/run-codex.sh /absolute/project \
  --repo schemas --repo shared-types \
  --task "Check the project against the schemas and shared types. Do not edit files."
```

A `BUSY` diagnostic (exit 75) identifies the conflicting canonical root or
coordination scope.

**Recommendation:** Prefer public repositories cloned without credentials, so the agent can inspect and edit files locally without being able to push changes. If remote write access is necessary, use narrowly scoped credentials restricted to the intended repositories. Keep Git push and publication operations on your trusted machine whenever possible.

## Batch tasks

Use manifest version 3 and declare `repositories` separately on each task
that uses external repositories. Omit the field or use an empty array for
a primary-only task. See the [batch manifest example and commands](../bootstrap/skills/BATCH.md).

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

Select the external repositories needed for the new task again. Replace the
example UUID with the session ID from the END notification.

```bash
./bootstrap/orchestration/run-codex.sh /absolute/project \
  --resume 01234567-89ab-cdef-0123-456789abcdef \
  --repo schemas --task "Continue reviewing the schema integration."
```

## Cancel automatic quota retries

After an eligible 5-hour quota failure, the Codex runner can wait and resume
the same session. The wait notice shows the scheduled resume time and the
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
## Prompt shortcuts

Use `!status` for a short project report, `!status complete` for a detailed
report, `!commit` for a suggested commit subject, or `!remaining` for remaining
work. Combine them in one request, for example `!status !commit !remaining`.
These shortcuts are read-only and activate automatically when requested.
