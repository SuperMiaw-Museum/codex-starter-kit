# One-shot startup

After completing the [requirements](requirements.md), run this from the cloned checkout in your Linux VM:

```bash
./bootstrap/orchestration/update-desktop-commander.sh
./bootstrap/remote-control.sh --once
```

The command prints **COPY THIS PROMPT INTO CHATGPT** and launches Remote Desktop Commander in the same terminal. Use the displayed connection details to connect from ChatGPT, then paste the prompt into the conversation.

Keep the terminal open while using the bridge. Press **Ctrl-C** to stop it; run the command again to reconnect. There is no automatic restart.

The first command installs or updates Desktop Commander without interactive npm prompts. Run it again when you want to update, with the bridge stopped.

Run only one bridge instance at a time. Stop any existing instance before starting one-shot mode, and do not start
the persistent service while one-shot mode is running.
