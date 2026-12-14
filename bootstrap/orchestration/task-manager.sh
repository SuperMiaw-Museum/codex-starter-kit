#!/usr/bin/env bash
script_dir=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P) || exit 2
exec python3 -B "$script_dir/../internal/task_manager.py" "$@"
