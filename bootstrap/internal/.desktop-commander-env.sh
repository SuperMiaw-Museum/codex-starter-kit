#!/usr/bin/env bash
# Source only for Desktop Commander and its service requirements.
export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
if [[ ! -s "$NVM_DIR/nvm.sh" ]]; then
  printf 'Desktop Commander: NVM script is missing at %s/nvm.sh.\n' "$NVM_DIR" >&2
  return 1
fi
if ! source "$NVM_DIR/nvm.sh" --no-use || ! nvm use --silent default; then
  printf 'Desktop Commander: could not activate the NVM default Node version.\n' >&2
  return 1
fi
export BUN_INSTALL="${BUN_INSTALL:-$HOME/.bun}"
export PATH="${NVM_BIN:?NVM default did not set NVM_BIN}:$BUN_INSTALL/bin:$PATH"
