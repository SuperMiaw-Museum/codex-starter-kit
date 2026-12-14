"""Dependency scheduling and process supervision for batches."""
from contextlib import ExitStack
from dataclasses import asdict
import heapq
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from batch_state import (
    Attempt, TopologicalSorter, sync_directory, union_resources,
)
import emergency_abort
import project_lock
import run_codex

INTERVAL = 0.05


def snapshot_resources(manifest, check_project):
    resources = {}
    for task in manifest['tasks']:
        repositories = project_lock.repository_selection(task['repositories_ro'], task['repositories_rw'])
        snapshot = project_lock.task_snapshot(task['project'], repositories, write_scopes=task.get('write_scopes'))
        for path in snapshot['roots']:
            check_project(Path(path))
        resources[task['id']] = snapshot
    union_resources(resources)
    return resources


def attempt_for(directory, state, rank):
    task = state['manifest']['tasks'][rank]
    attempt_id = f"{state['batch_id']}-{rank + 1}"
    return Attempt(attempt_id, Path(task['project']), directory / f'{attempt_id}.json', task['id'])


def task_row(directory, state, rank, *, live=False):
    task = state['manifest']['tasks'][rank]
    attempt = attempt_for(directory, state, rank)
    row = {key: task[key] for key in ('id', 'project', 'depends_on')}
    try:
        outcome, result = attempt.status()
        if live and outcome == 'unknown' and result is None:
            running = attempt.worker_is_live()
            # The worker may have published its receipt during the procfs probe.
            outcome, result = attempt.status()
            if running and outcome == 'unknown' and result is None:
                outcome = 'running'
    except (OSError, ValueError):
        outcome, result = 'unknown', None
    if outcome == 'not_started':
        row['status'] = ('unknown' if os.path.lexists(attempt.session_path)
                         or (live and os.path.lexists(attempt.worker_path))
                         else 'pending')
    else:
        row['status'] = outcome
    if outcome == 'finished':
        row['status'] = 'succeeded' if result.kind == 'codex' and result.exit_code == 0 else 'failed'
    if row['status'] != 'pending':
        row['attempt_id'] = attempt.attempt_id
        if result is not None:
            row['result'] = asdict(result)
        try:
            session = attempt.session()
        except (OSError, ValueError):
            session = None
        if session:
            row['session_id'] = session
    return row


def rows_for(directory, state, *, verify_dependencies=False):
    rows = [task_row(directory, state, rank) for rank in range(len(state['manifest']['tasks']))]
    if not verify_dependencies:
        return rows
    succeeded = {row['id'] for row in rows if row['status'] == 'succeeded'}
    for row in rows:
        if row['status'] in ('succeeded', 'failed') and not succeeded.issuperset(row['depends_on']):
            # A conclusive attempt cannot have started before its dependencies succeeded.
            row['status'] = 'unknown'
            row.pop('result', None)
    return rows


def show_status(directory, state):
    rows = [task_row(directory, state, rank, live=True)
            for rank in range(len(state['manifest']['tasks']))]
    statuses = {row['status'] for row in rows}
    aborted = (directory / 'aborted.json').exists()
    if aborted:
        for row in rows:
            if row['status'] == 'pending' or row.get('result', {}).get('kind') == 'cancelled':
                row['status'] = 'cancelled'
    status = next(value for value in ('unknown', 'failed', 'running', 'pending', 'succeeded')
                  if value in statuses)
    if aborted and status not in ('running', 'unknown'):
        status = 'cancelled'
    report = dict(version=2, batch_id=state['batch_id'], status=status, tasks=rows)
    if aborted:
        report['cancellation_requested'] = True
    print(json.dumps(report))
    return 0


def refusal(rows):
    for outcome in ('unknown', 'failed'):
        for row in rows:
            if row['status'] == outcome:
                if outcome == 'unknown':
                    print(f'UNKNOWN: attempt {row["attempt_id"]} has no conclusive receipt', file=sys.stderr)
                    return project_lock.UNKNOWN_EXIT
                code = row['result']['exit_code']
                print(f'Batch stopped at {row["id"]}: {row["result"]["kind"]} ({code})', file=sys.stderr)
                return code
    return 0


def conflict(resources, other):
    for requested, info in resources.items():
        for reserved, held in other.items():
            if (info['mode'] == 'rw' or held['mode'] == 'rw') and project_lock.overlaps(
                    Path(requested), info['identity'], Path(reserved), held['identity']):
                return project_lock.describe_conflict(Path(requested), info['mode'],
                                                      Path(reserved), held['mode'])
    return None


def schedule(directory, state, batch_fd, resource_fds, union, cap, policy_fd, lock_dir, cancelled):
    stopped = (emergency_abort.Cancellation(cancelled, batch=directory)
               if (directory / 'conversation.json').exists()
               else cancelled)
    if stopped():
        return 128 + stopped()
    tasks = state['manifest']['tasks']
    ranks = {task['id']: rank for rank, task in enumerate(tasks)}
    graph = TopologicalSorter({task['id']: task['depends_on'] for task in tasks})
    graph.prepare()
    rows = rows_for(directory, state, verify_dependencies=True)
    failure = refusal(rows)
    if failure:
        return failure
    ready, active = [], {}
    reported_waits = set()
    requested = state['manifest']['max_parallel']
    limit = min(cap, requested, len(tasks))
    if requested > cap:
        print(f'WARNING: manifest max_parallel={requested} exceeds {project_lock.HOST_CAP}={cap}. '
              f'Effective batch limit={limit}. See {project_lock.HOST_CAP_DOC}', file=sys.stderr)

    def collect_ready():
        while names := graph.get_ready():
            for name in names:
                rank = ranks[name]
                if rows[rank]['status'] == 'succeeded':
                    graph.done(name)
                else:
                    heapq.heappush(ready, rank)

    def observe():
        nonlocal failure
        completed = False
        for rank, (child, lease, _, _) in list(active.items()):
            if child.poll() is None:
                continue
            completed = True
            del active[rank]
            lease.close()
            try:
                # A killed worker may have linked a receipt before syncing the directory.
                sync_directory(directory)
                row = task_row(directory, state, rank)
            except OSError as error:
                print(f'UNKNOWN: could not sync receipt for {tasks[rank]["id"]}: {error}',
                      file=sys.stderr)
                if not failure:
                    failure = project_lock.UNKNOWN_EXIT
                continue
            rows[rank] = row
            if row['status'] == 'succeeded':
                graph.done(row['id'])
            else:
                if row['status'] == 'pending':
                    row.update(status='unknown', attempt_id=attempt_for(directory, state, rank).attempt_id)
                code = refusal([row])
                if not failure:
                    failure = code
        return completed

    signal_sent = False

    def forward_signal():
        nonlocal signal_sent
        if cancelled() and not signal_sent:
            for child, _, _, _ in active.values():
                child.send_signal(cancelled())
            signal_sent = True

    try:
        while True:
            observe()
            forward_signal()
            if not failure and not stopped():
                collect_ready()
                blocked = []
                while ready and len(active) < limit and not failure and not stopped():
                    rank = heapq.heappop(ready)
                    task = tasks[rank]
                    resources = project_lock.execution_resources(state['resources'][task['id']]['roots'])
                    blockers = [(owner, conflict(resources, entry[2])) for owner, entry in active.items()]
                    blockers = [(owner, detail) for owner, detail in blockers if detail]
                    if blockers:
                        for owner, detail in blockers:
                            if (rank, owner) not in reported_waits:
                                print(f'WAITING: batch {directory.name} task {task["id"]} on '
                                      f'task {tasks[owner]["id"]}: {detail}', file=sys.stderr)
                                reported_waits.add((rank, owner))
                        blocked.append(rank)
                        continue
                    attempt = attempt_for(directory, state, rank)
                    lease = ExitStack()
                    busy = {entry[3] for entry in active.values()}
                    acquired = project_lock.try_host_slot(lock_dir, cap, lease, skip=busy)
                    if acquired is None:
                        heapq.heappush(ready, rank)
                        break
                    index, slot_fd = acquired
                    started = False
                    try:
                        # A completed child must be observed before another admission.
                        if observe():
                            heapq.heappush(ready, rank)
                            break
                        with emergency_abort.launch_gate(stopped) as admitted:
                            if not admitted:
                                break
                            attempt.claim()
                            args = [sys.executable, '-B', str(Path(__file__).with_name('batch.py')),
                                    '--v2-worker', str(directory), str(rank), str(cap), str(index),
                                    str(batch_fd), str(policy_fd), str(slot_fd),
                                    *(str(resource_fds[name]) for name in sorted(union))]
                            child = subprocess.Popen(args, stdin=subprocess.DEVNULL, start_new_session=True,
                                                     pass_fds=(batch_fd, policy_fd, slot_fd,
                                                               *resource_fds.values()))
                        active[rank] = child, lease, resources, index
                        started = True
                    except (OSError, ValueError) as error:
                        print(f'UNKNOWN: could not launch attempt {attempt.attempt_id}: {error}',
                              file=sys.stderr)
                        failure = project_lock.UNKNOWN_EXIT
                    finally:
                        if not started:
                            lease.close()
                for rank in blocked:
                    heapq.heappush(ready, rank)
            if not active and (failure or stopped() or not graph.is_active()):
                return failure or (128 + stopped() if stopped() else 0)
            if active or ready:
                time.sleep(INTERVAL)
            else:
                raise RuntimeError('No schedulable tasks in validated graph')
    finally:
        # An infrastructure exception still leaves admitted workers responsible
        # for their descendants. Keep their reservations while draining.
        while active:
            forward_signal()
            for rank, (child, lease, _, _) in list(active.items()):
                if child.poll() is not None:
                    lease.close()
                    del active[rank]
            if active:
                time.sleep(INTERVAL)


def worker(directory, state, rank, cap, index, batch_fd, policy_fd, slot_fd, fds, cancelled):
    union = union_resources(state['resources'])
    if len(fds) != len(union) or not 0 <= index < cap:
        raise ValueError('Invalid batch worker reservation')
    with project_lock.lock_directory() as lock_dir:
        project_lock.check_reservation(policy_fd, lock_dir, f'v2-cap-{cap}', writable=False)
        project_lock.check_reservation(slot_fd, lock_dir, f'v2-slot-{index}')
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        project_lock.check_reservation(batch_fd, fd, 'supervisor')
    finally:
        os.close(fd)
    task = state['manifest']['tasks'][rank]
    attempt = attempt_for(directory, state, rank)
    if attempt.status()[0] != 'unknown' or os.path.lexists(attempt.receipt):
        raise ValueError('Worker requires an unfinished claimed attempt')
    try:
        attempt.publish_worker()
    except (OSError, ValueError) as error:
        print(f'Batch worker identity unavailable: {error}', file=sys.stderr)
    prompt = task['prompt'].encode('utf-8')
    inputs = run_codex.task_from_prompt(attempt.project, None, prompt, prompt)
    stopped = (emergency_abort.Cancellation(cancelled, batch=directory)
               if (directory / 'conversation.json').exists()
               else cancelled)
    result = run_codex.run_task(
        inputs, None, False, stopped, batch_host_fds=(policy_fd, slot_fd),
        repositories=project_lock.repository_selection(task['repositories_ro'], task['repositories_rw']),
        snapshot=state['resources'][task['id']],
        resource_fds=dict(zip(sorted(union), fds)),
        reserved_modes=union, session_record=attempt.claim_path, batch=directory)
    attempt.finish(result)
    return result.exit_code
