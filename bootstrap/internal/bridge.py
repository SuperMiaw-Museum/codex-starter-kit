"""Manage the Desktop Commander foreground bridge and its service pane."""
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys

from desktop_commander import launch_command, local_prefix, main as maintenance
from setup_bootstrap import locked_directory
from remote_control import BOOTSTRAP, SERVICE, service_status, show_reminder


SESSION = 'desktop-commander'
EXIT_CHANNEL = 'desktop-commander-exit'
BUSY = {'active', 'activating', 'reloading', 'deactivating', 'refreshing'}


def command_status(command, *, quiet=False):
    output = subprocess.DEVNULL if quiet else None
    try:
        code = subprocess.run(command, stdout=output, stderr=output).returncode
    except OSError as error:
        if not quiet:
            print(error, file=sys.stderr)
        return 127 if isinstance(error, FileNotFoundError) else 126
    return 128 - code if code < 0 else code


def with_toolchain(bash, command):
    # NVM is a shell script. The fixed shell adapter forwards arguments verbatim.
    return [bash, '-e', '-o', 'pipefail', '-c', 'source "$1"; shift; exec "$@"', 'bridge-environment',
            str(BOOTSTRAP / 'internal/.desktop-commander-env.sh'), *command]


def launch(bash, *, foreground):
    try:
        fd = os.open(BOOTSTRAP, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as error:
        print(error, file=sys.stderr)
        return 1
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print('Could not lock this checkout. A Desktop Commander bridge may already be starting or running.',
                  file=sys.stderr)
            return 1
        if foreground:
            status = service_status('')
            if status in BUSY:
                print(f'{SERVICE} is {status}. Stop it before starting a one-shot bridge.',
                      file=sys.stderr)
                return 1
        if command_status(['tmux', 'has-session', '-t', f'={SESSION}'], quiet=True) == 0:
            print('The desktop-commander tmux session already exists. Use or stop it first.',
                  file=sys.stderr)
            return 1
        os.set_inheritable(fd, True)
        mode = '--launch-foreground' if foreground else '--launch-local'
        command = with_toolchain(bash, [sys.executable, '-B', __file__, mode])
        os.execv(bash, command)
    except OSError as error:
        print(error, file=sys.stderr)
        return 127 if isinstance(error, FileNotFoundError) else 126
    finally:
        os.close(fd)


def launch_local(*, reminder=False):
    try:
        if reminder:
            show_reminder()
        prefix = local_prefix()
        prefix.mkdir(parents=True, mode=0o700, exist_ok=True)
        with locked_directory(prefix, nonblocking=True) as fd:
            os.set_inheritable(fd, True)
            command = launch_command(prefix)
            with open(os.devnull, 'rb') as stdin:
                os.dup2(stdin.fileno(), sys.stdin.fileno())
            os.environ['CI'] = 'true'
            os.execv(command[0], command)
    except BlockingIOError:
        print('Desktop Commander installation is in use by another bridge or update.', file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, RuntimeError) as error:
        print(error, file=sys.stderr)
        return 127 if isinstance(error, FileNotFoundError) else 126


def inside_tmux(bash):
    # The pane must signal its waiter even when the child or NVM reports failure.
    process = None
    received = None

    def forward(number, _frame):
        nonlocal received
        if received is None:
            received = number
            if process is not None:
                process.send_signal(number)

    previous = {number: signal.signal(number, forward)
                for number in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)}
    try:
        try:
            with subprocess.Popen(with_toolchain(
                    bash, [sys.executable, '-B', __file__, '--launch-local'])) as process:
                if received is not None:
                    process.send_signal(received)
                code = process.wait()
        except OSError as error:
            print(error, file=sys.stderr)
            code = 127 if isinstance(error, FileNotFoundError) else 126
    finally:
        command_status(['tmux', 'wait-for', '-S', EXIT_CHANNEL])
        for number, handler in previous.items():
            signal.signal(number, handler)
    if received is not None:
        return 128 + received
    return 128 - code if code < 0 else code


def main(bash, args):
    mode = args[0] if args else ''
    if mode == '--update':
        command = [sys.executable, '-B', __file__, '--update-local']
        os.execv(bash, with_toolchain(bash, command))
    if mode == '--service':
        return launch(bash, foreground=False)
    if mode in ('--readiness', '--service-result'):
        return maintenance(mode)
    if mode == '--foreground':
        return launch(bash, foreground=True)
    if mode == '--inside-tmux':
        return inside_tmux(bash)
    code = command_status(['tmux', 'new-session', '-d', '-s', SESSION,
                           str(BOOTSTRAP / 'internal/desktop-commander.sh'), '--inside-tmux'])
    if code:
        return code
    return command_status(['tmux', 'wait-for', EXIT_CHANNEL])


if __name__ == '__main__':
    try:
        if sys.argv[1:] == ['--launch-foreground']:
            sys.exit(launch_local(reminder=True))
        if sys.argv[1:] == ['--launch-local']:
            sys.exit(launch_local())
        if sys.argv[1:] == ['--update-local']:
            sys.exit(maintenance('--update'))
        sys.exit(main(sys.argv[1], sys.argv[2:]))
    except KeyboardInterrupt:
        sys.exit(128 + signal.SIGINT)
