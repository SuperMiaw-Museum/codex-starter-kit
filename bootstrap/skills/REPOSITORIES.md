# External repository access — conditional instructions for ChatGPT

Under the agent account's home, `~/.codex-starter-kit-repos-ro/` and
`~/.codex-starter-kit-repos-rw/` are reserved optional directories containing
symbolic links to external Git repositories. Use the symlink basename as the
alias. RO permits inspection only. RW permits inspection and scoped editing.
If a selected alias appears in both directories, both links must resolve to
the same canonical root. Any RO declaration for a selected root takes
precedence, including under a different alias. Report RO/RW conflicts. A
primary project declared RO is rejected by the runner.

Select every authorized external repository the handoff will use, including
for inspection. Pass one `--repo ALIAS` per repository after the project path
and before the prompt source. On session resume, pass the aliases again for
the new task. In a batch v3 manifest, list the aliases on each task in
`repositories`. With no selection, scope the task to its primary project.

The runner supplies Codex with the selected canonical paths and effective
modes. These instructions and reservations are cooperative. The runner
environment controls filesystem permissions. Carry applicable Git,
destructive-operation and remote-operation limits into the handoff. Change
the configuration directories or links only when requested.
