# Command restrictions

The starter kit ships no executable blocklist or blocklist configuration
file, variable, or editing command. Its authorization rules live in the
[conversation prompt](../bootstrap/SYSTEM_PROMPT.md) and
[optional skills](../bootstrap/skills/). Apply them to assistant actions
and carry them into each Codex handoff.

| Starter-kit restriction | Default and scope | Reason |
| --- | --- | --- |
| Committing, pushing, publishing (including deployment), and destructive actions | Require separate authorization. Initializing Git merely to perform a task is prohibited. | Keep lasting, remote, and destructive side effects under human control. |
| Git commands and metadata discovery under NO_GIT | Opt-in. Explicitly request `NO_GIT` to activate it for the conversation and explicitly request deactivation to remove it. Any other task or project restrictions still apply. | Preserve workspaces that must stay free of Git activity. |
| Git commands and discovery by directory-scoped tasks | Prohibited whenever a task reserves less than the entire primary project, regardless of NO_GIT. | Shared Git metadata falls outside the directory reservation. |
| Playground sudo and Docker | The playground workflow is opt-in by name and requires a dedicated, human-prepared VM and task authorization. | Keep privileged and container work within a separately authorized environment. |

The runner checks Git metadata layout when admitting resources, including
directory-scoped tasks. For whole-project Codex invocations it also probes with
`git rev-parse --show-toplevel`. Scoped invocations skip that subprocess and
pass `--skip-git-repo-check` to Codex. NO_GIT supplies assistant instructions.
There is no NO_GIT switch for launcher admission. If the task also forbids
launcher-side metadata discovery, use direct file work without the runner or batch.

## Optional native Codex rules

For local Codex CLI, the worker account's usual user rules file is
`~/.codex/rules/default.rules`. When the worker sets a custom `CODEX_HOME`,
use `$CODEX_HOME/rules/default.rules`. Create the file if needed, then add a
Starlark entry. This example denies matching `docker` requests under Codex's
execution policy.

```python
prefix_rule(
    pattern=["docker"],
    decision="forbidden",
    justification="Container work requires the authorized playground.",
)
```

To remove the example, delete that entire `prefix_rule(...)` entry. Restart
Codex after either edit. A more permissive matching rule cannot override a
matching `forbidden` rule. The starter kit installs no native rules. Codex
loads rules from its own active configuration layers, including trusted
project layers. [Native Codex rules reference](https://learn.chatgpt.com/docs/agent-configuration/rules)

## Troubleshooting

- For a native policy rejection, confirm the worker account, effective Codex
  home, and active rules layers. With a CLI version that supports the checker,
  inspect the decision without executing the target command.

  ```bash
  codex execpolicy check --pretty --rules ~/.codex/rules/default.rules -- docker version
  ```

  Substitute the actual file path for a custom Codex home. Pass multiple
  `--rules` flags to check multiple files. For an unexpected match or
  nonmatch, check the exact argument prefix and how Codex evaluates compound
  commands. Managed policy may independently restrict a request.
- For a conversation refusal, check the task authorization, active skills,
  and project instructions. Native rule edits grant no task authorization.
- For `BUSY` or `UNKNOWN`, see [host parallelism](advanced-usage.md#host-parallelism)
  and [batch recovery](../bootstrap/skills/BATCH.md#failures-and-recovery).
  `Protected execution unavailable` means the public direct CLI refused an
  internal reservation or receipt request because it has no verified
  isolation profile. Native rules have no effect on these admission decisions.

Native rules govern the command requests Codex evaluates under its execution
policy. Enforcement across scripts, other processes, and launchers requires
OS permissions and isolation. Removing a denial may expand what Codex can
request, subject to its active policy. Keep the unprivileged worker account and
VM and network isolation described in [requirements](requirements.md#codex-cli).
