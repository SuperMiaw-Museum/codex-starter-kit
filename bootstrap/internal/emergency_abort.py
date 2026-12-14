"""Cooperative cancellation and launch serialization for the task manager."""
from contextlib import contextmanager, nullcontext
import errno
import math
import os
from pathlib import Path
import re
import signal

import task_registry

SCOPE_ENV = 'CODEX_STARTER_KIT_CONVERSATION'
ID = r'[0-9a-f]{32}'


def conversation():
    scope = os.environ.get(SCOPE_ENV)
    if scope is not None and not re.fullmatch(ID, scope):
        raise ValueError(f'{SCOPE_ENV} must be a 32-character lowercase hexadecimal ID')
    return scope


def grace(name, default):
    seconds = float(os.environ.get(f'CODEX_STARTER_KIT_ABORT_{name}_SECONDS', default))
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError('Abort grace periods must be finite and nonnegative')
    return seconds


class Cancellation:
    def __init__(self, base, *, token=None, batch=None):
        self.base = base.base if isinstance(base, Cancellation) else base
        self.token = token
        self.batch = batch
        self.confirmed = False
        self.escalation = Escalation()

    def requested(self, state=None):
        if self.confirmed or self.token is None and self.batch is None:
            return self.confirmed
        if state is None:
            with task_registry.locked_registry(write=False) as (_, current):
                return self.requested(current)
        if self.batch is not None and (self.batch / 'aborted.json').exists():
            location = self.batch
        elif self.token is not None and state.get(self.token, {}).get('abort'):
            location = task_registry.ROOT
        else:
            return False
        # The writer might have died after publishing the name but before fsync.
        fd = os.open(location, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        self.confirmed = True
        return True

    def __call__(self):
        return signal.SIGINT if self.requested() else self.base()

    @contextmanager
    def admission(self):
        lock = (task_registry.locked_registry(write=True)
                if self.token or self.batch else nullcontext((None, {})))
        with lock as (_, state):
            yield not (self.requested(state) or self.base())


def launch_gate(cancelled):
    if isinstance(cancelled, Cancellation):
        return cancelled.admission()
    return nullcontext(not cancelled())


def process_stat(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return int(fields[1]), fields[19], fields[0]
    except (FileNotFoundError, ProcessLookupError):
        return None


def signal_tree(number, *, exclude=(), sent):
    """Signal verified descendants of this dedicated single-threaded subreaper.

    An escaped orphan is adopted by this supervisor. Open the pidfd before
    rechecking the procfs identity and parent, then signal only via the fd.
    Repeat from the supervisor on each pass to pick up concurrent forks.
    """
    parent = os.getpid()
    pending = [(parent, ())]
    visited = {parent, *exclude}
    live = False
    while pending:
        owner, ancestry = pending.pop()
        try:
            threads = list(Path(f'/proc/{owner}/task').iterdir())
        except (FileNotFoundError, ProcessLookupError):
            continue
        children = set()
        for thread in threads:
            try:
                children.update((thread / 'children').read_text().split())
            except (FileNotFoundError, ProcessLookupError):
                continue
        for pid in sorted(map(int, children)):
            if pid in visited:
                continue
            before = process_stat(pid)
            if before is None or before[0] != owner:
                continue
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                continue
            try:
                current = process_stat(pid)
                if current is None or current[:2] != before[:2]:
                    continue
                if any((observed := process_stat(ancestor)) is None or observed[:2] != stamp
                       for ancestor, stamp in ancestry):
                    continue
                visited.add(pid)
                pending.append((pid, (*ancestry, (pid, current[:2]))))
                if current[2] in ('Z', 'X'):
                    continue
                live = True
                identity = pid, current[1]
                if identity not in sent:
                    try:
                        signal.pidfd_send_signal(fd, number)
                    except OSError as error:
                        if error.errno != errno.ESRCH:
                            raise
                    sent.add(identity)
            finally:
                os.close(fd)
    return live


class Escalation:
    def __init__(self):
        if not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'):
            raise ValueError('Emergency cancellation requires Python pidfd support')
        self.interrupt_grace = grace('INT', 10)
        self.terminate_grace = grace('TERM', 5)
        self.started = None
        self.phase = None
        self.sent = set()

    def step(self, now, *, exclude=()):
        if self.started is None:
            self.started = now
        elapsed = now - self.started
        phase = self.phase
        if phase is None:
            phase = signal.SIGINT
        elif phase == signal.SIGINT and elapsed >= self.interrupt_grace:
            phase = signal.SIGTERM
        elif phase == signal.SIGTERM and elapsed >= self.interrupt_grace + self.terminate_grace:
            phase = signal.SIGKILL
        if phase != self.phase:
            self.phase = phase
            self.sent.clear()
        return signal_tree(phase, exclude=exclude, sent=self.sent)

    def expired(self, now, settle):
        return now - self.started >= self.interrupt_grace + self.terminate_grace + settle
