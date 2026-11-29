#!/usr/bin/env bash
# Cancel pending automatic quota retries by full task ID or with --all.
set -euo pipefail
script_dir=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
exec python3 -B "$script_dir/../internal/task_registry_cli.py" --cancel-quota-wait "$@"
