# External repository access — conditional instructions for ChatGPT

Use symlink basenames from the worker account's
`~/.codex-starter-kit-repos/` registry. ChatGPT may create missing registry
directories and symlinks for explicitly authorized external repositories after
verifying their absolute paths and alias availability. Report invalid or
conflicting aliases; never overwrite, remove or retarget existing entries
without separate authorization. Never bypass the registry with a direct path.
Registry links identify repositories only; mission modes are declared separately.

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
