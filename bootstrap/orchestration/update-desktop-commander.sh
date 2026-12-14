#!/usr/bin/env bash
# Install the current stable release for future launches.
script_dir=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P) || exit 1
exec /usr/bin/bash "$script_dir/../internal/desktop-commander.sh" --update
