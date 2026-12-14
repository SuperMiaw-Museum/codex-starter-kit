#!/usr/bin/env bash
# Prepare the local installation from the stable npm tag while the bridge is stopped.
script_dir=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P) || exit 1
exec /usr/bin/bash "$script_dir/../internal/desktop-commander.sh" --update
