"""Supervise a Codex handoff and optionally display it in an isolated tmux pane."""
from contextlib import contextmanager, ExitStack
import ctypes
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

from batch_state import Attempt, RunResult
from bubblewrap_exec import sealed_input
from codex_notice import terminal_text
import emergency_abort
import project_lock
import quota_recovery
import task_registry


INTERNAL = Path(__file__).resolve().parent
POLL_INTERVAL = 0.03
SIGNAL_GRACE = 0.75
CAPTURE_GRACE = 2
DESCENDANT_GRACE = 3
HANDLED_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
USAGE = ('Usage: run-codex.sh PROJECT_DIR [--resume SESSION_ID] [--repo-ro NAME ...] '
         '[--repo-rw NAME ...] [--write-scope /DIR ...] (TASK_FILE | --task-file TASK_FILE | --task "instructions")')


def task_input(args):
    if not args:
        raise ValueError(USAGE)
    project, *args = args
    resume = None
    scopes = []
    repositories = {'--repo-ro': [], '--repo-rw': []}
    while args and (args[0] in ('--resume', '--write-scope') or args[0] in repositories):
        option = args[0]
        if len(args) < 3:
            raise ValueError(USAGE)
        value = args[1]
        if option == '--write-scope':
            scopes.append(value)
        elif option in repositories:
            repositories[option].append(value)
        else:
            if resume is not None or not re.fullmatch(
                    r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', value):
                raise ValueError('Expected one valid resume session UUID')
            resume = value
        args = args[2:]
    if len(args) == 2 and args[0] == '--task':
        prompt = os.fsencode(args[1])
        body = prompt
    elif ((len(args) == 2 and args[0] == '--task-file')
          or (len(args) == 1 and args[0] not in ('--task', '--task-file', '--resume', '--repo'))):
        try:
            fd = os.open(args[-1], os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as task:
                if not stat.S_ISREG(os.fstat(task.fileno()).st_mode):
                    raise ValueError('Task file must be readable')
                prompt = task.read().replace(b'\0', b'')
        except OSError as error:
            raise ValueError('Task file must be readable') from error
        body = prompt.rstrip(b'\n')
    else:
        raise ValueError(USAGE)
    if not body:
        raise ValueError('Task must not be empty')
    project = project_lock.canonical_project(project or '.')
    return (task_from_prompt(project, resume, body, prompt),
            project_lock.repository_selection(repositories['--repo-ro'], repositories['--repo-rw']),
            project_lock.normalize_scopes(scopes or ['/']))


def task_from_prompt(project, resume, body, prompt):
    full = os.environ.get('CODEX_STARTER_KIT_SHOW_FULL_PROMPT') == '1'
    # Only the full-prompt option needs more than the preview and truncation sentinel.
    label = os.fsdecode(prompt if full else body[:4 * (task_registry.LABEL_LIMIT + 1)])
    return project, resume, body, label, full


@contextmanager
def handled_signals():
    received = []

    def remember(number, _frame):
        if not received:
            received.append(number)

    previous = {number: signal.signal(number, remember) for number in HANDLED_SIGNALS}
    try:
        yield lambda: received[0] if received else 0
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def send_group(pid, number):
    try:
        os.killpg(pid, number)
    except ProcessLookupError:
        return False
    return True


def enable_subreaper():
    # Linux PR_SET_CHILD_SUBREAPER. Orphans, including setsid descendants, are
    # adopted here instead of escaping observation when their parents exit.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)


def descendants_quiescent(cancelled=None):
    deadline = time.monotonic() + DESCENDANT_GRACE
    final_reaps = 256
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        now = time.monotonic()
        if isinstance(cancelled, emergency_abort.Cancellation) and cancelled.requested():
            escalation = cancelled.escalation
            escalation.step(now)
            if escalation.expired(now, DESCENDANT_GRACE):
                return False
            deadline = max(deadline, escalation.started + escalation.interrupt_grace
                           + escalation.terminate_grace + DESCENDANT_GRACE)
        remaining = deadline - now
        if not pid:
            if remaining <= 0:
                return False
            time.sleep(min(POLL_INTERVAL, remaining))
        elif remaining <= 0:
            # Drain children already waitable at the deadline, without allowing
            # an unlimited stream of newly orphaned zombies to extend the wait.
            final_reaps -= 1
            if not final_reaps:
                return False


def child_snapshot():
    """Diagnostics only. Procfs observations never authorize fence removal."""
    parent = os.getpid()
    observed = []
    try:
        children = Path(f'/proc/self/task/{parent}/children').read_text().split()
    except OSError:
        return observed
    for pid in children[:16]:
        try:
            line = Path(f'/proc/{int(pid)}/stat').read_text()
            name, fields = line.rsplit(')', 1)
            state, ppid, _, session, *_ = fields.split()
            if int(ppid) == parent:
                name = name.split('(', 1)[1].encode('unicode_escape').decode('ascii')
                observed.append(f'{pid}:{name} state={state} sid={session}')
        except (OSError, ValueError, IndexError):
            continue
    return observed


def probe(command, project, env, cancelled):
    try:
        with tempfile.TemporaryFile() as output:
            with emergency_abort.launch_gate(cancelled) as admitted:
                if not admitted:
                    return None
                child = subprocess.Popen(command, cwd=project, env=env, stdout=output,
                                         stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         start_new_session=True)
            deadline = time.monotonic() + 3
            escalation = cancelled.escalation if isinstance(cancelled, emergency_abort.Cancellation) else None
            while True:
                now = time.monotonic()
                exited = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
                if escalation and cancelled.requested():
                    live = escalation.step(now)
                    if exited and not live:
                        child.wait()
                        return None
                    if escalation.expired(now, SIGNAL_GRACE):
                        return None
                elif exited:
                    child.wait()
                    break
                elif cancelled() or now >= deadline:
                    send_group(child.pid, signal.SIGKILL)
                    child.wait(timeout=SIGNAL_GRACE)
                    return None
                time.sleep(POLL_INTERVAL)
            if child.returncode == 0:
                output.seek(0)
                return output.read(128 * 1024)
    except OSError:
        return None


def codex_command(executable, project, resume, env, cancelled, *, scoped=False):
    command = [executable, 'exec']
    if resume:
        command.append('resume')
    help_args = [*command, '--help']
    if scoped:
        command.append('--skip-git-repo-check')
    else:
        if probe(['git', 'rev-parse', '--show-toplevel'], project, env, cancelled) is None:
            command.append('--skip-git-repo-check')
    capture = False
    if not cancelled() and env.get('CODEX_STARTER_KIT_NOTIFY_METADATA', '1') == '1':
        help_text = probe(help_args, project, env, cancelled) or b''
        capture = bool(re.search(rb'\s--json(?:\s|$)', help_text))
    if capture:
        command.append('--json')
    if resume:
        command.append(resume)
    return [*command, '-'], capture


def capture_error(reason):
    try:
        print(f'Codex output capture failed: {reason}', file=sys.stderr, flush=True)
    except OSError:
        pass


def cancelled_result(number, process_exit=None, *, capture_failed=False):
    return RunResult('cancelled', 128 + number, process_exit=process_exit, signal=int(number),
                     capture_failed=capture_failed)


def execute(command, project, env, task_file, metadata, cancelled, session_file=None,
            report_capture_error=capture_error, lock_fds=(), *, protected=False, session_record=None):
    """Run the mission, preserving Codex's status independently of JSON capture."""
    if protected and metadata is None:
        raise ValueError('Protected execution requires captured output')
    parser = None
    escalation = cancelled.escalation if isinstance(cancelled, emergency_abort.Cancellation) else None
    with (sealed_input(task_file) if protected else task_file.open('rb')) as stdin:
        try:
            with emergency_abort.launch_gate(cancelled) as admitted:
                if not admitted:
                    child = None
                else:
                    child = subprocess.Popen(command, cwd=project, env={} if protected else env, stdin=stdin,
                                             stdout=subprocess.PIPE if metadata else None,
                                             stderr=subprocess.PIPE if protected else None,
                                             start_new_session=True, pass_fds=() if protected else lock_fds)
            if child is None:
                return cancelled_result(cancelled())
        except OSError as error:
            print(f'Could not launch Codex: {error}', file=sys.stderr, flush=True)
            return RunResult('infrastructure_error',
                             127 if isinstance(error, FileNotFoundError) else 126, stage='launch')
    exit_deadline = None
    cancel_deadline = None
    cancel_complete = False
    drained = False
    stderr_drained = not protected
    capture_failed = False
    try:
        if protected:
            errors = select.poll()
            errors.register(child.stderr, select.POLLIN)
        if metadata:
            reader = select.poll()
            reader.register(child.stdout, select.POLLIN)
            parser_args = [sys.executable, '-B', str(INTERNAL / 'codex_notice.py'), str(metadata)]
            if session_file:
                parser_args.append(str(session_file))
            elif protected or session_record:
                parser_args.extend(['', '1' if protected else ''])
            if session_record:
                parser_args.append(str(session_record))
            try:
                parser = subprocess.Popen(parser_args, cwd=project, env=env, stdin=child.stdout)
            except OSError as error:
                report_capture_error(error)
                capture_failed = True
        while True:
            now = time.monotonic()
            # Keep the session leader unreaped until all group signals are sent.
            # Its PID cannot be reused while it is still our waitable child.
            exited = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
            emergency = escalation is not None and cancelled.requested()
            number = signal.SIGINT if emergency else (cancelled.base() if escalation else cancelled())
            if emergency:
                excluded = (parser.pid,) if parser and parser.returncode is None else ()
                live = escalation.step(now, exclude=excluded)
                cancel_complete = exited and not live
                if not cancel_complete and escalation.expired(now, SIGNAL_GRACE):
                    raise subprocess.TimeoutExpired(command, now - escalation.started)
            elif number and cancel_deadline is None:
                cancel_deadline = now + SIGNAL_GRACE
                cancel_complete = not send_group(child.pid, number)
            if not emergency and cancel_deadline is not None and not cancel_complete:
                if now >= cancel_deadline:
                    send_group(child.pid, signal.SIGKILL)
                    cancel_complete = True
            if not emergency and cancel_complete and not exited and now >= cancel_deadline + SIGNAL_GRACE:
                raise subprocess.TimeoutExpired(command, 2 * SIGNAL_GRACE)
            if exited and exit_deadline is None:
                exit_deadline = now + CAPTURE_GRACE

            parser_code = parser.poll() if parser else None
            if parser_code:
                if not capture_failed:
                    report_capture_error(f'parser exited with status {parser_code}')
                capture_failed = True
            readable = False
            if not stderr_drained and errors.poll(0):
                readable = True
                chunk = os.read(child.stderr.fileno(), 65536)
                stderr_drained = not chunk
                if chunk:
                    try:
                        print(terminal_text(chunk.decode('utf-8', errors='backslashreplace')),
                              file=sys.stderr, end='', flush=True)
                    except OSError:
                        pass
            if (capture_failed or parser_code is not None) and not drained and reader.poll(0):
                # Keep a reader on Codex stdout if the parser stops early.
                readable = True
                drained = not os.read(child.stdout.fileno(), 65536)
                if not drained and not capture_failed:
                    report_capture_error('parser exited before consuming Codex output')
                    capture_failed = True
            capture_done = not metadata or drained
            if exited and ((not emergency and cancel_deadline is None) or cancel_complete):
                if capture_done and stderr_drained:
                    break
                if now >= exit_deadline:
                    if not capture_failed:
                        report_capture_error('output did not close after Codex exited')
                    capture_failed = True
                    break
            if not readable:
                time.sleep(POLL_INTERVAL)
        code = child.wait()
        if number:
            return cancelled_result(number, code, capture_failed=capture_failed)
        return RunResult('codex', 128 - code if code < 0 else code, process_exit=code,
                         capture_failed=capture_failed)
    finally:
        if child.returncode is None:
            send_group(child.pid, signal.SIGKILL)
            try:
                child.wait(timeout=SIGNAL_GRACE)
            except subprocess.TimeoutExpired:
                # The final quiescence check retains the fence.
                pass
        if child.stdout is not None:
            child.stdout.close()
        if child.stderr is not None:
            child.stderr.close()
        if parser is not None:
            if parser.poll() is None:
                parser.kill()
            try:
                parser.wait(timeout=SIGNAL_GRACE)
            except subprocess.TimeoutExpired:
                # In direct mode the final tree check will retain the fence.
                pass


def repository_scope(project, snapshot):
    external = {path: record['mode'] for path, record in snapshot['roots'].items()
                if path != str(project)}
    scopes = project_lock.scopes_for(project, snapshot)
    scoped = ''
    if scopes != ['/']:
        scoped = ('\nPrimary project write scopes: ' + json.dumps(scopes)
                  + '. Read context is the whole primary project. Write only within the '
                    'declared directories. Create missing ancestor directories only as '
                    'needed to reach a declared directory, accepting directories already '
                    'created by another task. Root file edits, other ancestor changes, and '
                    'shared Git metadata require a whole-project reservation. Do not run '
                    'Git commands or discovery, or write through aliases outside the '
                    'declared directories.')
    return ('\n\nRepository access for this mission (canonical paths and modes): '
            + json.dumps(external, sort_keys=True)
            + '\nSelected HOME repository names (name to canonical path): '
            + json.dumps(snapshot['bindings'], sort_keys=True)
            + '\nUse only the primary project and the listed external repositories. '
              'RO permits inspection only. RW permits edits within the task scope. '
              'For nested handoffs, '
              'choose a primary project within the current writable scope and pass each '
              'external dependency by its worker HOME directory name with --repo-ro or --repo-rw '
              '(batch: repositories_ro or repositories_rw). Stay within the current access '
              'scope and report missing repositories. '
              'This scope also applies when continuing earlier work.' + scoped).encode('utf-8')


def verify_snapshot(project, snapshot, message):
    repositories = {name: snapshot['roots'][path]['mode']
                    for name, path in snapshot['bindings'].items()}
    current = project_lock.task_snapshot(
        project, repositories, write_scopes=project_lock.scopes_for(project, snapshot))
    if not project_lock.verify_snapshot(snapshot, current):
        raise ValueError(message)


def execute_with_quota_recovery(command, project, env, task_file, metadata, cancelled,
                                session_file=None, report_capture_error=capture_error, lock_fds=(),
                                *, protected=False, session_record=None, token=None, resume=None,
                                snapshot=None):
    if snapshot is not None:
        try:
            verify_snapshot(project, snapshot, 'Repository resources changed before launch')
        except (OSError, ValueError) as error:
            print(f'Codex handoff: {error}', file=sys.stderr)
            return RunResult('infrastructure_error', 2, stage='launch')
    started = time.time()
    original = execute(command, project, env, task_file, metadata, cancelled,
                       session_file, report_capture_error, lock_fds, protected=protected,
                       session_record=session_record)

    def diagnose(reason):
        try:
            print(f'Codex quota recovery refused: {reason}', file=sys.stderr, flush=True)
        except OSError:
            pass

    if original.kind != 'codex' or cancelled() or original.process_exit == 0:
        return original
    if protected:
        diagnose('protected execution')
        return original
    if not token or not metadata:
        diagnose('missing task registration or JSON capture')
        return original
    if original.capture_failed:
        diagnose('Codex JSON capture did not complete')
        return original
    if original.process_exit is None or original.process_exit < 0:
        diagnose('Codex did not return a positive exit status')
        return original
    evidence = quota_recovery.recovery(metadata, resume, project, env, started, time.time(),
                                       diagnose=diagnose)
    if not evidence:
        return original
    if not descendants_quiescent():
        diagnose('Codex descendants did not quiesce')
        return original
    if cancelled():
        return original
    session, reset = evidence
    continuation = task_file.with_name('continuation')
    retry_metadata = metadata.with_name('resume-metadata')
    flags = command[3:-2] if resume else command[2:-1]
    retry_command = [*command[:2], 'resume', *flags, session, '-']

    def prepare():
        if snapshot is not None:
            message = 'Repository resources changed before quota recovery'
            try:
                verify_snapshot(project, snapshot, message)
            except (OSError, ValueError):
                diagnose(message)
                raise
        with os.fdopen(os.open(continuation, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
            stream.write(quota_recovery.CONTINUATION)
            if snapshot is not None:
                stream.write(repository_scope(project, snapshot) + b'\n')
        retry_metadata.touch(mode=0o600, exist_ok=False)

    def notify(message, phase, code):
        task_registry.deliver(message, phase, code, sys.stdout)

    def log(message):
        try:
            print(message, flush=True)
        except OSError:
            pass

    try:
        state = quota_recovery.wait(token, reset, cancelled, notify, log, prepare)
    except (OSError, ValueError):
        diagnose('could not register the wait or prepare the continuation')
        return original
    if cancelled() or state == 'cancelled':
        return cancelled_result(cancelled() or signal.SIGTERM, original.process_exit)
    if state != 'waiting':
        diagnose('quota wait was not claimed for launch')
        return original
    notify(f'Resuming Codex session {session} after 5-hour quota reset | task: {token}', 'RESUME', 0)
    result = execute(retry_command, project, env, continuation, retry_metadata, cancelled,
                     session_file, report_capture_error, lock_fds)
    if result.kind == 'cancelled':
        return result
    try:
        observed, _ = quota_recovery.capture_evidence(retry_metadata)
    except (OSError, ValueError, RecursionError):
        observed = None
    if result.kind != 'codex' or result.capture_failed or observed != session:
        capture_error('could not confirm continuation of the original session')
        return original
    return result


def abort_graces():
    escalation = emergency_abort.Escalation()
    return escalation.interrupt_grace, escalation.terminate_grace


def pane_worker(directory):
    """Run inside tmux; the outer supervisor owns registry transitions."""
    command, project, capture, token, resume, snapshot = json.loads((directory / 'launch.json').read_text())
    enable_subreaper()
    with handled_signals() as received:
        def cancelled():
            if received():
                return received()
            try:
                return int((directory / 'cancel').read_text())
            except (FileNotFoundError, ValueError):
                return 0

        if token and emergency_abort.conversation():
            cancelled = emergency_abort.Cancellation(cancelled, token=token)

        def report_capture_error(reason):
            try:
                (directory / 'capture-error').write_text(str(reason))
            except OSError:
                pass
            capture_error(reason)

        quiescent = None
        try:
            # tmux closes inherited descriptors. The pane owns its host lease.
            with project_lock.host_execution(project_lock.host_cap()) as host_fds:
                try:
                    code = execute_with_quota_recovery(
                        command, Path(project), os.environ, directory / 'task',
                        directory / 'metadata' if capture else None, cancelled, directory / 'session-id',
                        report_capture_error, lock_fds=host_fds, token=token, resume=resume,
                        snapshot=snapshot).exit_code
                finally:
                    quiescent = descendants_quiescent(cancelled)
        except project_lock.ProjectBusy as error:
            (directory / 'admission-error').write_text(f'BUSY: {error}\n')
            code = project_lock.BUSY_EXIT
        except (OSError, ValueError) as error:
            print(f'Could not launch Codex: {error}', file=sys.stderr, flush=True)
            code = 127
        if quiescent is None:
            quiescent = descendants_quiescent(cancelled)
        if quiescent:
            (directory / 'quiescent').touch()
        else:
            code = project_lock.UNKNOWN_EXIT
        result = directory / 'status.tmp'
        result.write_text(f'{code}\n')
        result.replace(directory / 'status')
    return code


def inspect(tmux, directory, name, project, command, capture, env, cancelled, token, resume, snapshot):
    socket = directory / 'socket'
    tmux = [tmux, '-S', str(socket)]
    stop_server = True
    (directory / 'launch.json').write_text(json.dumps([command, str(project), capture, token, resume, snapshot]))
    try:
        launched = subprocess.run(
            [*tmux, '-f', '/dev/null', 'new-session', '-d', '-s', name, '-x', '120', '-y', '40',
             sys.executable, '-B', str(Path(__file__).resolve()), '--tmux-worker', str(directory)],
            env=env, timeout=4)
        if launched.returncode:
            print('Could not start the tmux inspection session', file=sys.stderr)
            return 1
        print(f'SANDBOX_HANDOFF_TMUX_SESSION={name}', flush=True)
        print(f'Read-only inspection: {attachment(directory, name)}', flush=True)
        deadline = None
        while True:
            number = cancelled()
            if number and deadline is None:
                (directory / 'cancel').write_text(str(number))
                grace = sum(abort_graces()) if isinstance(cancelled, emergency_abort.Cancellation) else 0
                deadline = time.monotonic() + grace + SIGNAL_GRACE + CAPTURE_GRACE + DESCENDANT_GRACE + 1
            if deadline is not None and time.monotonic() >= deadline:
                if isinstance(cancelled, emergency_abort.Cancellation) and cancelled.requested():
                    stop_server = False
                return 128 + number
            if (directory / 'status').exists():
                admission_error = directory / 'admission-error'
                if admission_error.is_file():
                    print(admission_error.read_text(), end='', file=sys.stderr)
                error = directory / 'capture-error'
                if error.is_file():
                    capture_error(error.read_text())
                marker = directory / 'session-id'
                if marker.is_file():
                    print(marker.read_text(), end='', flush=True)
                return 128 + number if number else int((directory / 'status').read_text())
            active = subprocess.run([*tmux, 'has-session', '-t', f'={name}'],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
            # Check again after has-session: a short mission may have just published.
            if active.returncode and not (directory / 'status').exists():
                print('The tmux inspection session ended before reporting a Codex exit code', file=sys.stderr)
                return 128 + number if number else 1
            time.sleep(0.15)
    finally:
        try:
            if stop_server:
                subprocess.run([*tmux, 'kill-server'], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass


def attachment(directory, name):
    return shlex.join(['tmux', '-S', str(directory / 'socket'), 'attach', '-r', '-t', name])


def supervise(project, resume, body, label, full, executable, tmux, cancelled, lock_fds,
              protected_command=None, *, snapshot, session_record=None, batch=None):
    scope_id = emergency_abort.conversation()
    if scope_id:
        abort_graces()
    scope = [scope_id, str(project)] if scope_id else None
    env = dict(os.environ)
    env['PATH'] = str(Path(executable).parent) + os.pathsep + env.get('PATH', os.defpath)
    registered_token = None
    result = RunResult('infrastructure_error', 1, stage='prepare')
    metadata = None
    capture_setup_failed = False
    fences = project_lock.ExecutionFences()
    fenced = False
    tmux_started = False

    def notify(message, phase, code, *, token=None, **details):
        nonlocal registered_token
        if token is not None:
            registered_token = token
        task_registry.deliver(message, phase, code,
                              sys.stderr if phase == 'START' else sys.stdout, **details)

    prefix = 'codex-inspect.' if tmux else 'codex-handoff.'
    with tempfile.TemporaryDirectory(prefix=prefix, dir='/tmp') as workdir:
        directory = Path(workdir)
        name = directory.name.replace('.', '-', 1)
        try:
            task_file = directory / 'task'
            with os.fdopen(os.open(task_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
                stream.write(body)
                if protected_command is None:
                    stream.write(repository_scope(project, snapshot))
                stream.write(b'\n')
            if cancelled():
                result = cancelled_result(cancelled())
                return result
            try:
                task_registry.start(
                    project.name or '/', label, pid=os.getpid(),
                    resume=resume.lower() if resume else None,
                    show_full_prompt=full and not protected_command,
                    inspect_command=attachment(directory, name) if tmux else '', notify=notify,
                    scope=scope, batch_id=batch.name if batch else None)
                if scope:
                    cancelled = emergency_abort.Cancellation(cancelled, token=registered_token, batch=batch)
            except (OSError, ValueError, TypeError, KeyError) as error:
                print(f'Task registry: {error}', file=sys.stderr)
                if scope:
                    return result
            if not cancelled():
                fenced = True
                fences.arm(project_lock.execution_resources(snapshot['roots']))
                command, capture = ((protected_command, True) if protected_command
                                    else codex_command(executable, project, resume, env, cancelled,
                                                       scoped=project_lock.scopes_for(project, snapshot) != ['/']))
                metadata = directory / 'metadata' if capture else None
                if metadata:
                    try:
                        metadata.touch(mode=0o600, exist_ok=False)
                    except OSError as error:
                        if protected_command:
                            raise
                        capture_error(error)
                        command.remove('--json')
                        metadata = None
                        capture = False
                        capture_setup_failed = True
                if not cancelled():
                    if tmux:
                        tmux_started = True
                        code = inspect(tmux, directory, name, project, command, capture, env, cancelled,
                                       registered_token, resume, snapshot)
                        result = RunResult('tmux', code)
                    else:
                        result = execute_with_quota_recovery(
                            command, project, env, task_file, metadata, cancelled, lock_fds=lock_fds,
                            protected=protected_command is not None, session_record=session_record,
                            token=registered_token, resume=resume, snapshot=snapshot)
            if cancelled():
                result = cancelled_result(cancelled(), result.process_exit, capture_failed=result.capture_failed)
        except (OSError, subprocess.TimeoutExpired) as error:
            print(f'Codex handoff: {error}', file=sys.stderr)
            result = (cancelled_result(cancelled()) if cancelled()
                      else RunResult('infrastructure_error', 1, stage='handoff'))
        finally:
            if fenced:
                try:
                    if (descendants_quiescent(None if tmux else cancelled)
                            and (not tmux_started or (directory / 'quiescent').is_file())):
                        fences.clear()
                    else:
                        raise project_lock.ProjectUnknown
                except (OSError, project_lock.ProjectUnknown):
                    print('UNKNOWN: Codex process tree not confirmed clear; project fenced.',
                          file=sys.stderr, flush=True)
                    observed = child_snapshot()
                    if observed:
                        print('Observed children: ' + ', '.join(observed), file=sys.stderr, flush=True)
                    result = RunResult('unknown', project_lock.UNKNOWN_EXIT, process_exit=result.process_exit,
                                       signal=int(result.signal) if result.signal else None, stage='quiescence', capture_failed=result.capture_failed)
                finally:
                    fences.close()
            if registered_token:
                try:
                    end_code = task_registry.end(registered_token, result.exit_code, metadata=metadata, notify=notify,
                                      quota_enabled=env.get('CODEX_STARTER_KIT_LIMIT_REMINDER') == '1',
                                      codex_cwd=project, cancelled=result.kind == 'cancelled',
                                      uncertain=result.kind == 'unknown')
                    if end_code == 130 and result.exit_code != end_code:
                        result = cancelled_result(signal.SIGINT, result.process_exit,
                                                  capture_failed=result.capture_failed)
                except (OSError, ValueError, TypeError, KeyError) as error:
                    print(f'Task registry: {error}', file=sys.stderr)
            print(f'SANDBOX_HANDOFF_EXIT_CODE={result.exit_code}', flush=True)
    return replace(result, capture_failed=True) if capture_setup_failed else result


def run_task(task, reservation_fd, live, cancelled, isolation=None, *, batch_host_fds=None,
             repositories=None, snapshot=None, resource_fds=None, reserved_modes=None, session_record=None,
             write_scopes=None, batch=None):
    if cancelled():
        return cancelled_result(cancelled())
    if batch_host_fds is not None and ((reservation_fd is None and resource_fds is None)
                                       or live or isolation is not None):
        raise ValueError('Cooperative batch requires a direct project reservation')
    if reservation_fd is not None and isolation is None and batch_host_fds is None:
        try:
            project_lock.require_verified_execution_profile()
        except ValueError as error:
            print(error, file=sys.stderr)
            return RunResult('infrastructure_error', 2, stage='admission')
    executable = shutil.which('codex') if isolation is None else '/toolchain/bin/codex'
    if not executable:
        print('Codex not found in PATH', file=sys.stderr)
        return RunResult('infrastructure_error', 127, stage='launch')
    tmux = None
    if live:
        tmux = shutil.which('tmux')
        if not tmux:
            print('CODEX_STARTER_KIT_LIVE_INSPECT=1 requires tmux in PATH', file=sys.stderr)
            return RunResult('infrastructure_error', 127, stage='launch')
    try:
        if snapshot is not None:
            write_scopes = project_lock.scopes_for(task[0], snapshot)
        current = project_lock.task_snapshot(task[0], repositories, write_scopes=write_scopes)
        if snapshot is not None and not project_lock.verify_snapshot(snapshot, current):
            raise ValueError('Repository resources changed since the batch snapshot')
        snapshot = current
        cap = project_lock.host_cap() if batch_host_fds is None else None
        with ExitStack() as held:
            lock_fds = held.enter_context(project_lock.project_execution(
                task[0], reservation_fd, resources=project_lock.execution_resources(snapshot['roots']),
                resource_fds=resource_fds, reserved_modes=reserved_modes))
            if batch_host_fds is not None:
                lock_fds = batch_host_fds
            elif not live:
                lock_fds += held.enter_context(project_lock.host_execution(cap))
            try:
                verify_snapshot(task[0], snapshot, 'Repository resources changed during admission')
                enable_subreaper()
                protected_command = None
                if isolation is not None:
                    if live or reservation_fd is None:
                        raise ValueError('Offline isolation requires a direct reserved run')
                    isolation.validate(task[0])
                    protected_command = isolation.command(task[1])
                return supervise(*task, os.path.abspath(executable), tmux, cancelled,
                                 lock_fds,
                                 protected_command, snapshot=snapshot, session_record=session_record, batch=batch)
            except (OSError, ValueError) as error:
                print(f'Codex handoff: {error}', file=sys.stderr)
                return RunResult('infrastructure_error', 2, stage='handoff')
    except project_lock.AdmissionTimeout as error:
        print(f'BUSY: {error}', file=sys.stderr)
        return RunResult('busy', project_lock.BUSY_EXIT)
    except project_lock.ProjectBusy as error:
        print(f'BUSY: already reserved or running: {error}', file=sys.stderr)
        return RunResult('busy', project_lock.BUSY_EXIT)
    except project_lock.ProjectUnknown as error:
        print(f'UNKNOWN: project fenced after unconfirmed execution: {error or task[0]}', file=sys.stderr)
        return RunResult('unknown', project_lock.UNKNOWN_EXIT, stage='admission')
    except (OSError, ValueError) as error:
        print(f'Project lock: {error}', file=sys.stderr)
        return RunResult('infrastructure_error', 2, stage='admission')


def main(args, *, offline_isolation_factory=None):
    reservation_fd = None
    request = None
    live = os.environ.get('CODEX_STARTER_KIT_LIVE_INSPECT') == '1'
    try:
        if args[:1] == ['--attempt-id']:
            if len(args) < 5 or args[2] != '--receipt':
                raise ValueError('Expected --attempt-id ID --receipt PATH')
            request = args[1], Path(args[3])
            args = args[4:]
        if args[:1] == [project_lock.RESERVATION_OPTION]:
            if (len(args) < 3 or not re.fullmatch(r'[0-9]{1,10}', args[1])
                    or not 3 <= int(args[1]) <= 2**31 - 1):
                raise ValueError('Invalid project reservation descriptor')
            reservation_fd = int(args[1])
            args = args[2:]
        if live and (reservation_fd is not None or request is not None):
            raise ValueError('Project reservations and attempt receipts require direct mode')
        if reservation_fd is not None or request is not None:
            if offline_isolation_factory is None:
                project_lock.require_verified_execution_profile()
        if offline_isolation_factory is not None and (reservation_fd is None or request is None):
            raise ValueError('Offline fixture requires a reservation and a receipt')
        task, repositories, write_scopes = task_input(args)
        if reservation_fd is not None and write_scopes != ['/']:
            raise ValueError('A legacy reservation descriptor requires whole-project scope')
        if offline_isolation_factory is not None and repositories:
            raise ValueError('Offline isolation supports only the primary project')
        attempt = Attempt(request[0], task[0], request[1], task_id=request[0]) if request else None
        isolation = None
        if offline_isolation_factory is not None:
            isolation = offline_isolation_factory(
                task[0], (project_lock.LOCK_ROOT, task_registry.ROOT, attempt.receipt.parent))
    except (OSError, ValueError, RuntimeError) as error:
        print(error, file=sys.stderr)
        return 2

    with handled_signals() as cancelled:
        if attempt:
            try:
                attempt.claim()
            except (OSError, ValueError) as error:
                print(f'Attempt claim: {error}', file=sys.stderr)
                return 2
        result = run_task(task, reservation_fd, live, cancelled, isolation, repositories=repositories,
                          write_scopes=write_scopes)
        if attempt:
            try:
                attempt.finish(result)
            except (OSError, ValueError) as error:
                print(f'Attempt receipt: {error}', file=sys.stderr)
                return 2
        return result.exit_code


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--tmux-worker':
        sys.exit(pane_worker(Path(sys.argv[2])))
    sys.exit(main(sys.argv[1:]))
