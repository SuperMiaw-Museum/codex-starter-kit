"""Maintain the local Desktop Commander installation and support service diagnostics."""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone

from setup_bootstrap import atomic_write, locked_directory


PACKAGE = '@wonderwhy-er/desktop-commander'
NPM_TIMEOUT = 300
READINESS_TIMEOUT = 45
STABLE = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+(?:\+[A-Za-z0-9.-]+)?')


def state_directory():
    return Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / (
        'codex-starter-kit/desktop-commander')


def record_failure(component, message):
    state = state_directory()
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    entry = f'{datetime.now(timezone.utc).isoformat()} {message}\n'
    with locked_directory(state) as directory:
        atomic_write(state / f'{component}-failure', entry.encode(), directory)


def show_failures(stream):
    for component in ('maintenance', 'service'):
        try:
            entry = (state_directory() / f'{component}-failure').read_text().strip()
        except OSError:
            continue
        print(f'Desktop Commander last {component} failure: {entry}', file=stream)


def installed_command(prefix, expected_version=None):
    package = prefix / 'node_modules' / PACKAGE
    metadata = json.loads((package / 'package.json').read_text())
    version = metadata.get('version') if isinstance(metadata, dict) else None
    if (not isinstance(version, str) or not STABLE.fullmatch(version)
            or metadata.get('name') != PACKAGE
            or (expected_version is not None and version != expected_version)):
        raise ValueError('Installed Desktop Commander package does not match a stable release')
    bins = metadata.get('bin')
    basename = PACKAGE.rsplit('/', 1)[-1]
    if isinstance(bins, str):
        name = basename
    elif isinstance(bins, dict) and bins:
        # Match npm exec's selection for a package specified without a binary name.
        name = next(iter(bins)) if len(set(bins.values())) == 1 else basename
        if name not in bins:
            raise ValueError('Could not select the Desktop Commander executable')
    else:
        raise ValueError('Desktop Commander package has no executable')
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*', name):
        raise ValueError('Invalid Desktop Commander executable name')
    executable = prefix / 'node_modules/.bin' / name
    target = bins if isinstance(bins, str) else bins[name]
    if not isinstance(target, str):
        raise ValueError('Invalid Desktop Commander executable target')
    target = package / target
    resolved = executable.resolve()
    if (package.resolve() not in resolved.parents or resolved != target.resolve()
            or not executable.is_file() or not os.access(executable, os.X_OK)):
        raise ValueError('Desktop Commander executable is missing or invalid')
    return [str(executable), 'remote']


def local_prefix():
    return state_directory() / 'local'


def legacy_installation():
    state = state_directory()
    version = (state / 'current').read_text().strip()
    if not STABLE.fullmatch(version):
        raise ValueError('Invalid legacy Desktop Commander release pointer')
    return state / 'releases' / version, version


def launch_command(prefix):
    if (prefix / 'node_modules').exists():
        return installed_command(prefix)
    # Older units and one-shot launches may still use the legacy installation
    # until startup maintenance has run.
    try:
        return installed_command(*legacy_installation())
    except FileNotFoundError as error:
        raise ValueError('No Desktop Commander installation. Start the managed service or run '
                         'bootstrap/orchestration/update-desktop-commander.sh before launching.') from error


def bounded(command, timeout, *, env=None, cwd=None):
    def terminate(number, _frame):
        raise SystemExit(128 + number)

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        with subprocess.Popen(command, stdin=subprocess.DEVNULL,
                              start_new_session=True, env=env, cwd=cwd) as process:
            try:
                process.wait(timeout=timeout)
            except (subprocess.TimeoutExpired, KeyboardInterrupt, SystemExit):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, command)
    finally:
        signal.signal(signal.SIGTERM, previous)


def migrate(prefix):
    if (prefix / 'node_modules').exists():
        return
    try:
        release, version = legacy_installation()
        installed_command(release, version)
    except FileNotFoundError:
        return
    # Copy the dependency tree without modifying the paths of running bridges.
    shutil.copytree(release / 'node_modules', prefix / 'node_modules', symlinks=True)


def maintenance_failure(error):
    print(f'Desktop Commander update failed: {error}', file=sys.stderr)
    try:
        record_failure('maintenance', str(error))
    except OSError as state_error:
        print(f'Could not persist Desktop Commander maintenance failure: {state_error}',
              file=sys.stderr)


def update():
    prefix = local_prefix()
    prefix.mkdir(parents=True, mode=0o700, exist_ok=True)
    env = dict(os.environ, CI='true')
    npm = ['npm', '--yes', '--no-audit', '--no-fund', '--prefer-online', 'install',
           '--global=false', '--prefix', str(prefix), '--no-save', '--package-lock=false',
           f'{PACKAGE}@latest']
    with locked_directory(prefix, nonblocking=True):
        try:
            migrate(prefix)
        except (OSError, ValueError, TypeError, RuntimeError) as error:
            print(f'Desktop Commander migration warning: {error}', file=sys.stderr)
        try:
            bounded(npm, NPM_TIMEOUT, env=env, cwd=prefix)
            installed_command(prefix)
        except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
            maintenance_failure(error)
            try:
                installed_command(prefix)
            except (OSError, ValueError, TypeError, RuntimeError) as fallback_error:
                raise ValueError(f'No valid local Desktop Commander installation: {fallback_error}') from error
            print('Using the validated local Desktop Commander installation.', file=sys.stderr)
            return
        (state_directory() / 'maintenance-failure').unlink(missing_ok=True)
        print('Desktop Commander local installation is ready.')


def readiness():
    probe = os.environ.get('CODEX_STARTER_KIT_DESKTOP_COMMANDER_PROBE')
    if not probe:
        return
    if not Path(probe).is_absolute():
        raise ValueError('Desktop Commander readiness probe must be an absolute executable path')
    deadline = time.monotonic() + READINESS_TIMEOUT
    while time.monotonic() < deadline:
        try:
            bounded([probe], min(5, max(0.01, deadline - time.monotonic())))
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            time.sleep(1)
    raise ValueError(f'Desktop Commander readiness probe did not succeed within {READINESS_TIMEOUT} seconds')


def main(mode):
    try:
        if mode == '--update':
            update()
        elif mode == '--readiness':
            readiness()
        elif mode == '--service-result':
            result = os.environ.get('SERVICE_RESULT')
            if result and result != 'success':
                code = os.environ.get('EXIT_CODE', 'unknown')
                status = os.environ.get('EXIT_STATUS', 'unknown')
                record_failure('service', f'{result} ({code} {status}). See the user service journal.')
        else:
            return 2
    except BlockingIOError:
        print('Desktop Commander installation is in use by another bridge or update.', file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
        print(f'Desktop Commander: {error}', file=sys.stderr)
        return 1
    return 0
