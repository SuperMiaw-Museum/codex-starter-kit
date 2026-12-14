"""Dependency-based execution for cooperating direct runners on one Linux host."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import sys
import uuid

from batch_state import (
    MAX_STATE, parse_manifest, read_json, read_text, sync_directory, union_resources,
    validate_state, write_state,
)
import batch_scheduler
import emergency_abort
import project_lock
import run_codex
import task_registry


STATE_ROOT = Path.home() / '.codex-starter-kit-batches'
ID_PATTERN = r'[a-f0-9]{32}'


def private_directory(path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError('Unsafe batch state directory')


def batch_directory(batch_id):
    if not re.fullmatch(ID_PATTERN, batch_id):
        raise ValueError('Invalid batch ID')
    private_directory(STATE_ROOT)
    directory = STATE_ROOT / batch_id
    private_directory(directory)
    return directory


def check_project(project):
    root = STATE_ROOT.parent.resolve(strict=True) / STATE_ROOT.name
    if project == root or project in root.parents or root in project.parents:
        raise ValueError('Project overlaps the batch state directory')


def create_batch(manifest, resources):
    batch_id = uuid.uuid4().hex
    try:
        STATE_ROOT.mkdir(mode=0o700)
    except FileExistsError:
        pass
    private_directory(STATE_ROOT)
    sync_directory(STATE_ROOT.parent)
    directory = STATE_ROOT / batch_id
    directory.mkdir(mode=0o700)
    state = dict(batch_id=batch_id, manifest=manifest, resources=resources)
    write_state(directory / 'state.json', state)
    scope = emergency_abort.conversation()
    if scope:
        write_state(directory / 'conversation.json', scope)
    sync_directory(STATE_ROOT)
    return directory, state


def batch_conversation(directory):
    try:
        scope = read_json(read_text(directory / 'conversation.json', limit=128, private=True))
    except FileNotFoundError:
        return None
    if not isinstance(scope, str) or not re.fullmatch(ID_PATTERN, scope):
        raise ValueError('Invalid batch conversation')
    return scope


def load_batch(directory):
    raw = read_text(directory / 'state.json', limit=MAX_STATE, private=True)
    return validate_state(directory, read_json(raw))


@contextmanager
def batch_supervisor(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with project_lock.exclusive(fd, 'supervisor', resource=f'batch supervisor {directory.name}') as batch_fd:
            yield batch_fd
    finally:
        os.close(fd)


def covered_resources(snapshots, union):
    for snapshot in snapshots.values():
        for path, info in project_lock.execution_resources(snapshot['roots']).items():
            if union.get(path) != info:
                yield path, info


def execute_batch(directory, manifest, cancelled):
    scope = emergency_abort.conversation()
    if scope:
        run_codex.abort_graces()
        # A scoped scheduler must have its admission lock before a batch is visible.
        with task_registry.locked_registry(write=True):
            pass
    cap = project_lock.host_cap()
    if directory is None:
        resources = batch_scheduler.snapshot_resources(manifest, check_project)
        initial = dict(batch_id='0' * 32, manifest=manifest, resources=resources)
        if len((json.dumps(initial) + '\n').encode('utf-8')) > MAX_STATE:
            raise ValueError('Batch snapshot exceeds size limit')
        union = union_resources(resources)
        with project_lock.lock_directory() as lock_dir, project_lock.host_policy(lock_dir, cap) as policy:
            with project_lock.reserve_resources(
                    union, covered=covered_resources(resources, union)) as reservations:
                if cancelled():
                    return 128 + cancelled()
                directory, state = create_batch(manifest, resources)
                with batch_supervisor(directory) as batch_fd:
                    print(f'BATCH_ID={directory.name}', flush=True)
                    return batch_scheduler.schedule(
                        directory, state, batch_fd, reservations, union, cap, policy, lock_dir, cancelled)
    scope = batch_conversation(directory)
    if scope != emergency_abort.conversation():
        raise ValueError('Batch belongs to a different conversation')
    if (directory / 'aborted.json').exists():
        return 130
    with batch_supervisor(directory) as batch_fd:
        sync_directory(directory)
        state = load_batch(directory)
        rows = batch_scheduler.rows_for(directory, state, verify_dependencies=True)
        failure = batch_scheduler.refusal(rows)
        if failure:
            return failure
        if all(row['status'] == 'succeeded' for row in rows):
            return 128 + cancelled() if cancelled() else 0
        manifest = state['manifest']
        resources = batch_scheduler.snapshot_resources(manifest, check_project)
        if not all(project_lock.verify_snapshot(state['resources'][name], snapshot)
                   for name, snapshot in resources.items()):
            raise ValueError('Repository resources changed since the batch snapshot')
        union = union_resources(state['resources'])
        with project_lock.lock_directory() as lock_dir, project_lock.host_policy(lock_dir, cap) as policy:
            with project_lock.reserve_resources(
                    union, covered=covered_resources(state['resources'], union)) as reservations:
                return batch_scheduler.schedule(
                    directory, state, batch_fd, reservations, union, cap, policy, lock_dir, cancelled)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run a cooperative Codex batch')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('run').add_argument('manifest', type=Path)
    for command in ('status', 'resume'):
        commands.add_parser(command).add_argument('id')
    args = parser.parse_args(argv)
    target = str(args.manifest if args.command == 'run' else args.id)
    try:
        if args.command == 'run':
            raw = read_text(args.manifest, limit=MAX_STATE)
            manifest = parse_manifest(raw, args.manifest.absolute().parent)
            with run_codex.handled_signals() as cancelled:
                return execute_batch(None, manifest, cancelled)
        directory = batch_directory(args.id)
        if args.command == 'status':
            return batch_scheduler.show_status(directory, load_batch(directory))
        load_batch(directory)
        with run_codex.handled_signals() as cancelled:
            return execute_batch(directory, None, cancelled)
    except project_lock.AdmissionTimeout as error:
        print(f'BUSY: {error}', file=sys.stderr)
        return project_lock.BUSY_EXIT
    except project_lock.ProjectBusy as error:
        print(f'BUSY: already reserved or running: {error}', file=sys.stderr)
        return project_lock.BUSY_EXIT
    except project_lock.ProjectUnknown as error:
        print(f'UNKNOWN: resource fenced after unconfirmed execution: {error or target}', file=sys.stderr)
        return project_lock.UNKNOWN_EXIT
    except (OSError, ValueError, RuntimeError) as error:
        print(f'Batch: {error}', file=sys.stderr)
        return 2


def worker_main(argv):
    try:
        directory = batch_directory(Path(argv[0]).name)
        if str(directory) != argv[0]:
            raise ValueError('Invalid worker batch directory')
        rank, cap, index, batch_fd, policy_fd, slot_fd, *fds = map(int, argv[1:])
        with run_codex.handled_signals() as cancelled:
            state = load_batch(directory)
            if not 0 <= rank < len(state['manifest']['tasks']):
                raise ValueError('Invalid worker task rank')
            return batch_scheduler.worker(directory, state, rank, cap, index, batch_fd, policy_fd,
                                          slot_fd, fds, cancelled)
    except (OSError, ValueError, RuntimeError, IndexError, KeyError) as error:
        print(f'Batch worker: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    if sys.argv[1:2] == ['--v2-worker']:
        sys.exit(worker_main(sys.argv[2:]))
    sys.exit(main())
