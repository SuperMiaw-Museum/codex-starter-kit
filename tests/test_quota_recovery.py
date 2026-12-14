"""Offline coverage for quota evidence and the interruptible wait."""
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bootstrap/internal'))
import codex_notice
import quota_recovery
import task_registry
import task_registry_cli
import run_codex
from batch_state import RunResult


SESSION = '12345678-1234-1234-1234-123456789abc'
NOW = 1800000000


def limits(now, delay=30):
    return dict(limit_id='codex', rate_limit_reached_type='rate_limit_reached',
                primary=dict(window_minutes=300, used_percent=100, resets_at=now + delay),
                secondary=dict(window_minutes=10080, used_percent=20, resets_at=now + 86400))


class QuotaRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        patcher = patch.object(task_registry, 'ROOT', self.root / 'registry')
        patcher.start()
        self.addCleanup(patcher.stop)

    def rollout_path(self):
        directory = self.root / 'sessions/2026/12/12'
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f'rollout-test-{SESSION}.jsonl'

    def rollout_text(self, rows, session=SESSION):
        return ''.join(json.dumps(row) + '\n' for row in
                       [dict(type='session_meta', payload=dict(id=session)), *rows])


    def test_only_structured_five_hour_refusal(self):
        path = self.root / 'metadata'
        terminal = {'codexErrorInfo': quota_recovery.REFUSAL, 'rate_limits': limits(NOW)}

        def check(error, expected=None, session=SESSION):
            path.write_text(json.dumps({'session': session}) + '\n' +
                            json.dumps({'terminal': error}) + '\n')
            return quota_recovery.recovery(path, expected, self.root,
                                           {'CODEX_HOME': str(self.root)}, NOW - 1, NOW)

        self.assertEqual(check(terminal), (SESSION, NOW + 30))
        self.assertIsNone(check(terminal, expected='12345678-1234-1234-1234-123456789aaa'))
        self.assertIsNone(check(terminal, session='invalid'))
        self.assertIsNone(check(dict(terminal, codexErrorInfo='rateLimitExceeded')))
        self.assertIsNone(check({'message': 'Usage limit reached'}))
        for primary, weekly, reset in [(100, 100, NOW + 30), (80, 100, NOW + 30),
                                       (100, 20, NOW - 1), (100, 20, (NOW + 30) * 1000)]:
            windows = limits(NOW)
            windows['primary'].update(used_percent=primary, resets_at=reset)
            windows['secondary']['used_percent'] = weekly
            self.assertIsNone(check(dict(terminal, rate_limits=windows)))
        for expired_or_outside in (NOW, NOW + 10080 * 60 + 1):
            windows = limits(NOW)
            windows['secondary']['resets_at'] = expired_or_outside
            self.assertIsNone(check(dict(terminal, rate_limits=windows)))
        windows = limits(NOW)
        del windows['rate_limit_reached_type']
        self.assertEqual(check(dict(terminal, rate_limits=windows)), (SESSION, NOW + 30))
        self.assertIsNone(check(dict(rate_limits=windows)))

    def test_rollout_requires_a_fresh_matching_terminal_error_and_snapshot(self):
        path = self.root / 'metadata'
        path.write_text(json.dumps({'session': SESSION}) + '\n' +
                        json.dumps({'terminal': {'message': 'refused'}}) + '\n')
        directory = self.root / 'sessions/2026/01/01'
        directory.mkdir(parents=True)
        rollout = directory / f'rollout-test-{SESSION}.jsonl'

        def event(stamp, payload):
            return dict(type='event_msg', payload=payload,
                        timestamp=datetime.fromtimestamp(stamp, timezone.utc).isoformat())

        error = dict(type='error', codex_error_info='usage_limit_exceeded', message='refused')
        snapshot = dict(type='token_count', rate_limits=limits(NOW))
        header = dict(type='session_meta', payload=dict(id=SESSION))

        def check(observed, failed, refusal):
            rollout.write_text(''.join(json.dumps(row) + '\n' for row in
                                       [header, event(observed, snapshot), event(failed, refusal)]))
            return quota_recovery.recovery(path, None, self.root, {'CODEX_HOME': str(self.root)},
                                           NOW - 10, NOW)

        self.assertEqual(check(NOW - 2, NOW - 1, error), (SESSION, NOW + 30))
        self.assertIsNone(check(NOW - 11, NOW - 1, error))
        self.assertIsNone(check(NOW - 9, NOW - 1, error))
        self.assertIsNone(check(NOW - 2, NOW - 1, dict(error, message='other')))
        self.assertIsNone(check(NOW - 2, NOW - 1, dict(error, type='turn_complete')))

    def test_capture_rejects_truncated_and_inconsistent_streams(self):
        path = self.root / 'metadata'
        thread = json.dumps(dict(type='thread.started', thread_id=SESSION)) + '\n'
        failure = json.dumps(dict(type='turn.failed', error=dict(
            codexErrorInfo='usageLimitExceeded', rate_limits=limits(NOW)))) + '\n'
        other = thread.replace(SESSION, '12345678-1234-1234-1234-123456789aaa')
        success = json.dumps(dict(type='turn.completed')) + '\n'
        turn = json.dumps(dict(type='turn.started')) + '\n'
        conflict = json.dumps(dict(type='error', message='different error')) + '\n'
        for stream, accepted in ((thread + failure, True), (thread + failure.rstrip(), False),
                                 (thread + other + failure, False), (failure, False),
                                 (failure + thread, False),
                                 (thread + failure + '{broken\n', False),
                                 (thread + failure + success, False),
                                 (thread + failure + turn, False),
                                 (thread + failure + failure, False),
                                 (thread + conflict + failure, False)):
            with patch.object(codex_notice.sys, 'stdin', io.TextIOWrapper(io.BytesIO(stream.encode()))):
                with redirect_stdout(io.StringIO()):
                    codex_notice.capture(path)
            self.assertEqual(bool(quota_recovery.recovery(
                path, None, self.root, {}, NOW - 1, NOW)), accepted)

    def test_refusal_diagnostic_omits_captured_message_and_rollout_contents(self):
        metadata = self.root / 'metadata'
        metadata.write_text(json.dumps({'session': SESSION}) + '\n' +
                            json.dumps({'terminal': {'message': 'sensitive text'}}) + '\n')
        self.rollout_path().write_text('sensitive rollout contents\n')
        diagnostics = []
        self.assertIsNone(quota_recovery.recovery(
            metadata, None, self.root, {'CODEX_HOME': str(self.root)}, NOW - 1, NOW,
            diagnose=diagnostics.append))
        self.assertEqual(diagnostics, ['invalid capture metadata or rollout'])

    def test_wait_adapts_and_claims_at_reset_plus_sixty(self):
        token = task_registry.start('project', 'test', pid=os.getpid())
        clock = [NOW]
        times = []
        logs = []
        notices = []

        def sleep(seconds):
            clock[0] += seconds

        def log(message):
            times.append(clock[0] - NOW)
            logs.append(message)

        with ExitStack() as stack:
            for name, function in dict(time=lambda: clock[0], monotonic=lambda: clock[0],
                                       sleep=sleep).items():
                stack.enter_context(patch.object(quota_recovery.time, name, function))
            state = quota_recovery.wait(
                token, NOW + 12005 - 60, lambda: 0,
                lambda message, phase, code: notices.append(message),
                log, lambda: self.assertEqual(clock[0] - NOW, 12005))
        self.assertEqual(state, 'waiting')
        self.assertEqual(times[:4], [3600, 5400, 7200, 8405])
        self.assertEqual(times[-2:], [11405, 11705])
        self.assertEqual(logs[2], f'Codex quota wait | task: {token} | 1h 20m 5s remaining')
        self.assertTrue(logs[-1].endswith('5m remaining'))
        self.assertEqual(len(notices), 1)
        self.assertIn('cancel-quota-wait.sh ' + token, notices[0])
        self.assertIsNone(task_registry.quota_wait(token, cancel=True))

    def test_cancellation_wins_at_launch_gate_and_never_targets_an_active_task(self):
        token = task_registry.start('project', 'test', pid=os.getpid())
        other = task_registry.start('project', 'other', pid=os.getpid())

        def prepare():
            self.assertIsNone(task_registry.quota_wait(other, cancel=True))
            self.assertEqual(task_registry.quota_wait(token, cancel=True), 'waiting')

        with patch.object(quota_recovery.time, 'time', return_value=NOW):
            state = quota_recovery.wait(token, NOW - 60, lambda: 0,
                                        lambda *args: None, self.fail, prepare)
        self.assertEqual(state, 'cancelled')
        self.assertIsNone(task_registry.quota_wait(token, cancel=True))


    def test_cancel_all_cli_only_marks_live_pending_retries(self):
        first = task_registry.start('project', 'first', pid=os.getpid())
        second = task_registry.start('project', 'second', pid=os.getpid())
        individual = task_registry.start('project', 'individual', pid=os.getpid())
        claimed = task_registry.start('project', 'claimed', pid=os.getpid())
        stale = task_registry.start('project', 'stale', pid=os.getpid())
        manual = task_registry.start('project', 'manual')
        for token in (first, second, individual, claimed, stale):
            task_registry.begin_quota_wait(token)
        self.assertEqual(task_registry.quota_wait(claimed, claim=True), 'waiting')
        with task_registry.locked_registry(write=True) as (directory, state):
            state[stale]['identity'][0] = 'expired boot'
            state[manual]['quota_wait'] = 'waiting'
            task_registry.save(directory, state)

        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(task_registry_cli.main(['--cancel-quota-wait', individual]), 0)
            self.assertEqual(task_registry_cli.main(['--cancel-quota-wait', '--all']), 0)
            self.assertEqual(task_registry_cli.main(['--cancel-quota-wait', '--all']), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            f'Quota wait cancellation requested for task {individual}',
            'Pending quota retry cancellations requested: 2',
            'No pending automatic quota retries.',
        ])
        self.assertEqual(task_registry.quota_wait(first, claim=True), 'cancelled')
        self.assertEqual(task_registry.quota_wait(second, claim=True), 'cancelled')
        self.assertEqual(task_registry.quota_wait(individual, claim=True), 'cancelled')
        with task_registry.locked_registry(write=False) as (_, state):
            self.assertNotIn('quota_wait', state[claimed])
            self.assertEqual(state[stale]['quota_wait'], 'waiting')
            self.assertEqual(state[manual]['quota_wait'], 'waiting')

    def test_cancel_all_at_launch_gate_blocks_retry(self):
        token = task_registry.start('project', 'test', pid=os.getpid())

        def prepare():
            self.assertEqual(task_registry.cancel_all_quota_waits(), 1)

        with patch.object(quota_recovery.time, 'time', return_value=NOW):
            state = quota_recovery.wait(token, NOW - 60, lambda: 0,
                                        lambda *args: None, self.fail, prepare)
        self.assertEqual(state, 'cancelled')

    def test_cancel_cli_help_and_empty_registry(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(task_registry_cli.main(['--cancel-quota-wait', '--help']), 0)
            self.assertEqual(task_registry_cli.main(['--cancel-quota-wait', '--all']), 0)
        self.assertIn('Example: cancel-quota-wait.sh --all', output.getvalue())
        self.assertIn('No pending automatic quota retries.', output.getvalue())

    def test_signal_cancels_wait_before_launch_and_clears_its_state(self):
        token = task_registry.start('project', 'test', pid=os.getpid())
        number = 0

        def notify(*args):
            nonlocal number
            number = signal.SIGINT

        with patch.object(quota_recovery.time, 'time', return_value=NOW):
            state = quota_recovery.wait(token, NOW + 30, lambda: number,
                                        notify, self.fail, self.fail)
        self.assertIsNone(state)
        self.assertIsNone(task_registry.quota_wait(token, cancel=True))

    def test_recovery_never_waits_after_success_capture_failure_or_unsafe_cleanup(self):
        for result, quiescent in (
                (RunResult('codex', 0, process_exit=0), True),
                (RunResult('codex', 19, process_exit=19, capture_failed=True), True),
                (RunResult('codex', 19, process_exit=19), False),
                (run_codex.cancelled_result(signal.SIGINT), True)):
            with ExitStack() as stack:
                execute = stack.enter_context(patch.object(run_codex, 'execute', return_value=result))
                stack.enter_context(patch.object(run_codex, 'descendants_quiescent',
                                                 return_value=quiescent))
                stack.enter_context(patch.object(quota_recovery, 'recovery', return_value=(SESSION, NOW)))
                wait = stack.enter_context(patch.object(quota_recovery, 'wait'))
                observed = run_codex.execute_with_quota_recovery(
                    ['codex', 'exec', '--json', '-'], self.root, {}, self.root / 'input',
                    self.root / 'metadata', lambda: 0, token='task')
            self.assertEqual(observed, result)
            execute.assert_called_once()
            wait.assert_not_called()
