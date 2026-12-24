> This project is no longer maintained and has been superseded by
> [few-chat2agent](https://github.com/FewFewSoft/few-chat2agent).
>
> Existing versions remain available for historical reference.

# codex-starter-kit

A lightweight workflow for agentic coding in an isolated Linux VM.

Discuss your project with ChatGPT, then let it orchestrate Codex through
[Remote Desktop Commander](https://github.com/wonderwhy-er/DesktopCommanderMCP).

## Workflow

![Chat workflow](assets/demo-chat.png)

![Terminal notifications](assets/demo-workflow.gif)

## Architecture

![Architecture](assets/architecture.svg)

## Getting started

1. [Prepare your environment](docs/requirements.md).
2. Choose a startup mode:
   - [One-shot](docs/one-shot-startup.md): temporary foreground session.
   - [Persistent](docs/persistent-setup.md): SSH reminder and systemd user service.

Once connected, give ChatGPT the [system prompt](bootstrap/SYSTEM_PROMPT.md)
using the absolute path displayed by the startup command.
You can then discuss your project and ask ChatGPT to coordinate implementation
with Codex.

For additional configuration and optional workflows, see
[advanced usage](docs/advanced-usage.md).
