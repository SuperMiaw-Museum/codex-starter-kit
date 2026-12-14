"""Scoped list, abort and status operations for the conversation's Task Manager."""
import argparse
import json
import sys

import batch
import batch_scheduler
from batch_state import write_state
import emergency_abort
import project_lock
import task_registry


def task_status(task):
    if 'finished' in task:
        code = task['exit_code']
        if task.get('uncertain'):
            return dict(status='unknown', exit_code=code)
        return dict(status='cancelled' if task.get('cancelled') else 'finished', exit_code=code)
    if task_registry.stale(task):
        return dict(status='unknown')
    if task.get('abort'):
        return dict(status='cancellation_requested')
    return dict(status=task.get('quota_wait', 'running'))


def task_action(action, scope, target):
    with task_registry.locked_registry(write=action == 'abort' or action == 'list') as (directory, state):
        if action == 'list':
            return [dict(id=token, label=task['label'], **task_status(task))
                    for token, task in state.items()
                    if task.get('scope') == scope and 'finished' not in task
                    and not task.get('batch_id')]
        task = state.get(target)
        if not task or task.get('scope') != scope or task_registry.stale(task) and 'finished' in task:
            raise ValueError('No matching task in this conversation and project')
        if action == 'abort' and task.get('batch_id'):
            raise ValueError(f'Use the batch target {task["batch_id"]}')
        if (action == 'abort' and 'finished' not in task and not task.get('abort')
                and not task_registry.stale(task)):
            task['abort'] = True
            task_registry.mark_quota_wait_cancelled(task)
            task_registry.save(directory, state)
        return dict(id=target, **task_status(task))


def batch_action(action, scope, target):
    directory = batch.batch_directory(target)
    state = batch.load_batch(directory)
    projects = {task['project'] for task in state['manifest']['tasks']}
    if batch.batch_conversation(directory) != scope[0] or projects != {scope[1]}:
        raise ValueError('No matching batch entirely in this conversation and project')
    with task_registry.locked_registry(write=True):
        rows = [batch_scheduler.task_row(directory, state, rank, live=True)
                for rank in range(len(state['manifest']['tasks']))]
        marker = directory / 'aborted.json'
        if action == 'abort' and not marker.exists() and any(
                row['status'] in ('running', 'pending', 'unknown') for row in rows):
            write_state(marker, {'requested': True})
    return batch_scheduler.show_status(directory, state)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project')
    parser.add_argument('action', choices=('list', 'status', 'abort'))
    parser.add_argument('kind', nargs='?', choices=('task', 'batch'))
    parser.add_argument('id', nargs='?')
    args = parser.parse_args()
    try:
        scope = [emergency_abort.conversation(), str(project_lock.canonical_project(args.project))]
        if not scope[0]:
            raise ValueError(f'Set {emergency_abort.SCOPE_ENV} to the conversation ID used at launch')
        if args.action == 'list' and args.kind is None and args.id is None:
            print(json.dumps(task_action('list', scope, None)))
        elif args.action != 'list' and args.kind and args.id:
            if args.kind == 'batch':
                return batch_action(args.action, scope, args.id)
            print(json.dumps(task_action(args.action, scope, args.id)))
        else:
            raise ValueError('Expected list or status/abort followed by task/batch and a full ID')
    except (OSError, ValueError) as error:
        print(f'Task Manager: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
