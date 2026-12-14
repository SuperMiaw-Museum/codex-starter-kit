"""Install immutable Desktop Commander releases and support service diagnostics."""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

from setup_bootstrap import atomic_write, locked_directory


PACKAGE = '@wonderwhy-er/desktop-commander'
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


def installed_command(release, version):
    package = release / 'node_modules' / PACKAGE
    metadata = json.loads((package / 'package.json').read_text())
    if metadata.get('name') != PACKAGE or metadata.get('version') != version:
        raise ValueError('Installed Desktop Commander package does not match the requested release')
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
    if not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*', name):
        raise ValueError('Invalid Desktop Commander executable name')
    executable = release / 'node_modules/.bin' / name
    if package.resolve() not in executable.resolve().parents or not os.access(executable, os.X_OK):
        raise ValueError('Desktop Commander executable is missing or invalid')
    return [str(executable), 'remote']


def current_command():
    state = state_directory()
    try:
        version = (state / 'current').read_text().strip()
    except FileNotFoundError:
        raise ValueError('Run bootstrap/orchestration/update-desktop-commander.sh before launching')
    if not STABLE.fullmatch(version):
        raise ValueError('Invalid installed Desktop Commander release pointer')
    return installed_command(state / 'releases' / version, version)


def bounded(command, timeout, *, capture=False, env=None, cwd=None):
    with subprocess.Popen(command, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE if capture else None,
                          start_new_session=True, env=env, cwd=cwd) as process:
        try:
            output, _ = process.communicate(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, command)
        return output


def update():
    state = state_directory()
    releases = state / 'releases'
    releases.mkdir(parents=True, mode=0o700, exist_ok=True)
    env = dict(os.environ, CI='true')
    npm = ['npm', '--yes', '--no-audit', '--no-fund', '--prefer-online']
    # Package work is serialized independently of service launch and diagnostics.
    with locked_directory(releases) as release_directory:
        version = json.loads(bounded([*npm, 'view', f'{PACKAGE}@latest', 'version', '--json'],
                                     60, capture=True, env=env, cwd=state))
        if not isinstance(version, str) or not STABLE.fullmatch(version):
            raise ValueError('npm latest tag did not resolve to a stable version')
        release = releases / version
        if not release.exists():
            staging = Path(tempfile.mkdtemp(prefix='.staging-', dir=releases))
            try:
                bounded([*npm, 'install', '--global=false', '--prefix', str(staging),
                         '--no-save', '--package-lock=false', f'{PACKAGE}@{version}'],
                        300, env=env, cwd=staging)
                installed_command(staging, version)
                staging.rename(release)
                os.fsync(release_directory)
            finally:
                if staging.exists():
                    shutil.rmtree(staging)
        installed_command(release, version)
        current = state / 'current'
        with locked_directory(state) as directory:
            if not current.exists() or current.read_text().strip() != version:
                atomic_write(current, f'{version}\n'.encode(), directory)
            (state / 'maintenance-failure').unlink(missing_ok=True)
        print(f'Desktop Commander {version} is available for the next launch.')


def readiness():
    probe = os.environ.get('CODEX_STARTER_KIT_DESKTOP_COMMANDER_PROBE')
    if not probe:
        return
    if not Path(probe).is_absolute():
        raise ValueError('Desktop Commander readiness probe must be an absolute executable path')
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        try:
            bounded([probe], min(5, max(0.01, deadline - time.monotonic())))
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            time.sleep(1)
    raise ValueError('Desktop Commander readiness probe did not succeed within 45 seconds')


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
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
        print(f'Desktop Commander: {error}', file=sys.stderr)
        if mode == '--update':
            try:
                record_failure('maintenance', str(error))
            except OSError as state_error:
                print(f'Could not persist Desktop Commander maintenance failure: {state_error}',
                      file=sys.stderr)
        return 1
    return 0
