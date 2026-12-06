# Batch orchestration — conditional instructions for ChatGPT

Read this skill only when evaluating a potentially multi-task Codex workflow. It supplements `bootstrap/SYSTEM_PROMPT.md`; all its authorization and safety boundaries remain in force.

Use a batch when multiple tasks can be specified in advance and require no human decisions between tasks. Propose the batch and obtain explicit human approval before launching it. Use the normal direct runner for ordinary single-task requests. The batch uses existing Codex authentication.

## Prepare a manifest

Each task needs a unique `id` and **exactly one** of `prompt` (inline text) or `prompt_file` (path to a UTF-8 text file). The task list must not be empty. Relative project and prompt-file paths are resolved relative to the manifest's directory. The project directory must already exist.

Write generated temporary manifests under `/tmp/codex-starter-kit-batches/`
using unique filenames created by `mktemp`. Set `umask 077`, create the
directory with mode 0700 if absent, and verify that it is a real directory
owned by the launching UID with mode 0700 before writing there. Stop if
that check fails. Keep generated manifests and any generated prompt files
private (mode 0600) and retain them for postmortem review. Use absolute
paths for projects and existing prompt files when generating a manifest
there. Keep permanent user manifests at their existing paths.

For longer instructions, use `"prompt_file": "prompts/implement.txt"` instead of `prompt`. The batch snapshots the prompt contents when it starts; later edits to those files do not change an existing batch.

Keep each task independently understandable. A later task may rely on files created by an earlier one, but it is not automatically a continuation of the same Codex conversation.

Set `version` to 4 and put `project` on every task. Use `depends_on` for task IDs whose success is required before a task can start. Independent tasks can overlap when their declared resources are compatible and both parallel limits permit it.

```json
{
  "version": 4,
  "max_parallel": 2,
  "tasks": [
    {"id": "generate", "project": "./api", "write_scopes": ["/src/api"], "prompt_file": "prompts/generate.txt", "repositories_ro": ["schemas"], "repositories_rw": ["shared-types"]},
    {"id": "lint", "project": "./frontend", "prompt": "Run the frontend lint checks."},
    {"id": "verify", "project": "./api", "prompt": "Verify that the shared types match the schemas.", "depends_on": ["generate"], "repositories_ro": ["schemas", "shared-types"]}
  ]
}
```

Declare every authorized external dependency per task using `repositories_ro` for inspection and `repositories_rw` for scoped edits. Omit both arrays or leave them empty for a primary-only task. Use directory basenames under the worker account's HOME and report missing or invalid repositories. Nested handoffs also require explicit modes within the current task's scope. See [Repository access](REPOSITORIES.md).

The manifest's `max_parallel` defaults to 1. Direct runs and batch tasks
share the host setting `CODEX_STARTER_KIT_HOST_MAX_PARALLEL`, which defaults
to 8 per UID and coordination directory. Concurrent launchers must agree
on the host cap. See [Host parallelism](../../docs/advanced-usage.md#host-parallelism)
for contention and migration behavior.

Declare `write_scopes` only when the task can confine its primary-project writes
to the listed directories. Use a nonempty array of paths rooted at the primary
project. Omission or `["/"]` reserves the whole project. Tasks retain the whole
project as read context and start at its root. Scoped tasks skip Git commands
and discovery. Root-level file edits require `"/"`. See
[Primary project write scopes](../../docs/advanced-usage.md#primary-project-write-scopes).

## Run and inspect

After explicit approval, from the starter-kit checkout:

```bash
bootstrap/orchestration/batch.sh run /path/to/batch.json
```

The command prints `BATCH_ID=<id>` once the batch has been created. Save this ID to inspect or resume the batch:

```bash
bootstrap/orchestration/batch.sh status <id>
bootstrap/orchestration/batch.sh resume <id>
```

`status` prints JSON with the overall status and each task's status. It does not start Codex. `resume` checks durable results and continues from confirmed successes. A failed or ambiguous task anywhere in the batch blocks resume.

Batch state is stored under `~/.codex-starter-kit-batches/<id>/`, separately from the project. Do not edit the state files or receipts by hand. Version 1 through 3 manifests and states are rejected with exit code 2. Existing files are preserved without migration or deletion.

## Failures and recovery

| Result | Meaning | What to do |
| --- | --- | --- |
| `succeeded` | Task completed successfully, with a verified receipt. | No action needed. |
| `running` | The batch worker is verified alive and a receipt has yet to appear. | Wait for the worker and check status again. |
| `pending` | Task has not been started. | Use `resume` if its dependencies succeeded and the batch has no failed or ambiguous attempts. |
| `failed` | A task ended with a confirmed failure or cancellation. | Inspect the project and output; create a **new manifest** for the remaining work. |
| `unknown` | An attempt was started, but its outcome cannot be established safely. | Inspect the project, running processes, and receipts before planning a new batch. Never assume the task did nothing. |
| `BUSY` (exit 75) | The diagnostic identifies the conflicting canonical root or coordination scope. | Wait for the competing run to finish. |
| `UNKNOWN` (exit 76) | The project is fenced or an attempt is inconclusive. | Investigate the running descendants and project state; do not bypass the fence or delete coordination files. |

A batch **stops admitting tasks at the first observed failure**. Active tasks drain and can still publish results. HUP, INT and TERM are forwarded to active supervisors. Failed or ambiguous attempts are never retried automatically. Re-running `resume` is not a way to force a retry. A terminated supervisor may leave an `unknown` attempt, and a forced kill can prevent the usual END notification.

If a task failed or is unknown, first review its partial edits. When it is safe to proceed, prepare a **new batch** with only the work that still needs doing; avoid blindly repeating non-idempotent changes.

## Scope and limitations

The batch holds the union of its tasks' resources across task boundaries, using the strongest requested mode for each root. Each task declares its primary-project write scope and applies the common HOME and mode rules. A writable external dependency can prevent otherwise independent tasks from overlapping. The batch saves each task's selected repository names, canonical roots, effective modes, and identities. Resume reuses the saved declarations and checks the current bindings and root identities before continuing pending tasks. A resource change detected before execution stops the affected task before Codex starts. An unconfirmed descendant can leave a protective fence. See [Repository access](REPOSITORIES.md).

This is **not a security sandbox**: another terminal, an external Codex launcher, or a process with the same user permissions can still modify the files. Use cooperating launchers and declare compatible scopes for concurrent work.

Batches use direct mode. Ambiguous nested roots, linked Git worktrees and unsupported mount layouts are refused. RO expresses cooperation among launchers and does not enforce filesystem permissions.

For implementation details and technical guarantees, see the [batch execution contract](../../specs/batch-execution.md).
