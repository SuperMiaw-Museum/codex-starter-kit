# External repository access — conditional instructions for ChatGPT

Use preconfigured symlink basenames from the worker account's
`~/.codex-starter-kit-repos/` registry. The human administers this registry
separately from missions. Report missing or invalid aliases to the human.
Never bypass the registry with a direct path, or create, move, remove or
retarget a registry symlink to grant access or set a mission's mode.

Declare each authorized external dependency explicitly. After the primary
project path and before the prompt source, repeat `--repo-ro ALIAS` for
inspection and `--repo-rw ALIAS` for scoped edits. For a version 4 batch,
declare `repositories_ro` and `repositories_rw` arrays on each relevant task.
Omitting the selectors or arrays gives the mission only its RW primary project.
Declare each alias and canonical root at most once per task. The primary
project is already declared by its path.

Re-declare the required aliases and modes when resuming a Codex session.
Batch resume uses the original declarations and verifies the saved bindings
and root identities. Automatic quota recovery retains the current mission's
scope and checks for drift before resuming.

Apply the same rules when delegating again. Use only dependencies already
authorized for the current task and preserve their access limits. A nested
mission's primary project must be within the current writable scope. Include
applicable Git, destructive-operation and remote-operation limits in its task.
The runner passes the selected canonical paths and modes to Codex. RO relies
on cooperative instructions and locking. Filesystem permissions are controlled
by the runner environment.
