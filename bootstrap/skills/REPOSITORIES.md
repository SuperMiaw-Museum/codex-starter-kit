# External repository access — conditional instructions for ChatGPT

Select an existing directory by its single basename directly under the worker
account's `HOME`. For example, select `schemas` for `$HOME/schemas`. The
canonical directory must be strictly inside the worker's HOME. Report missing
or invalid repositories.

Declare each authorized external dependency explicitly. After the primary
project path and before the prompt source, repeat `--repo-ro NAME` for
inspection and `--repo-rw NAME` for scoped edits. For a version 4 batch,
declare `repositories_ro` and `repositories_rw` arrays on each relevant task.
Omitting the selectors or arrays gives the mission only its RW primary project.
Declare each name and canonical root at most once per task. The primary
project is already declared by its path.

Re-declare the required names and modes when resuming a Codex session.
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
