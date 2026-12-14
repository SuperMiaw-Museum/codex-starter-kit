"""Conservative, attempt-local quota recovery evidence and wait scheduling."""
from datetime import datetime
import json
import math
import os
from pathlib import Path
import shlex
import time

from batch_state import unique_object
from codex_notice import notice_log_fd, session_candidates, session_id
from duration import format_duration
import task_registry

CONTINUATION = (
    b'Continue the previous task in this session after the quota interruption. '
    b'Inspect current state and previous partial effects before acting. '
    b'Avoid repeating completed work or side effects, and finish the remaining work.\n'
)
REFUSAL = 'usageLimitExceeded'
ROLLOUT_REFUSAL = 'usage_limit_exceeded'


ROLLOUT_BYTES = 256 * 1024
METADATA_BYTES = 64 * 1024


def other_limit(limits):
    return (limits.get('spend_control_reached') is not None
            and limits['spend_control_reached'] is not False
            or limits.get('individual_limit') is not None)


def five_hour_reset(limits, stamp):
    """Validate a snapshot only after correlating a structured terminal refusal."""
    if (not isinstance(limits, dict) or limits.get('limit_id') != 'codex'
            or limits.get('rate_limit_reached_type') not in (None, 'rate_limit_reached')
            or other_limit(limits)):
        return None
    for key, duration in (('primary', 300), ('secondary', 10080)):
        window = limits.get(key)
        if not isinstance(window, dict) or window.get('window_minutes') != duration:
            return None
        used, reset = window.get('used_percent'), window.get('resets_at')
        if (type(used) not in (int, float) or not 0 <= used <= 100
                or (used == 100) != (key == 'primary')
                or type(reset) is not int or not stamp < reset <= stamp + duration * 60):
            return None
    return limits['primary']['resets_at']


def rollout_reset(home, session, message, started, finished, turn=None):
    # Exec may omit structured error info. Require the exact message in the
    # matching session's terminal error before using its quota snapshot.
    paths = list(session_candidates(home, session, require_complete=True))
    if len(paths) != 1:
        return None
    with open(paths[0], 'rb', opener=notice_log_fd) as stream:
        first = stream.readline(65536)
        if not first.endswith(b'\n'):
            return None
        header = json.loads(first, object_pairs_hook=unique_object)
        if header['type'] != 'session_meta' or header['payload']['id'] != session:
            return None
        size = os.fstat(stream.fileno()).st_size
        clipped = size - stream.tell() > ROLLOUT_BYTES
        if clipped:
            stream.seek(size - ROLLOUT_BYTES - 1)
            if stream.read(1) != b'\n':
                stream.readline(ROLLOUT_BYTES)
        tail = stream.read(ROLLOUT_BYTES + 1)
        if not tail.endswith(b'\n') or len(tail) > ROLLOUT_BYTES:
            return None

    snapshot = None
    reset = None
    terminal = None
    turn_started = False
    previous = None
    for line in tail.splitlines():
        record = json.loads(line, object_pairs_hook=unique_object)
        stamp = datetime.fromisoformat(record['timestamp'].replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            return None
        stamp = stamp.timestamp()
        if (previous is not None and stamp < previous or stamp > finished
                or previous is None and clipped and stamp >= started):
            return None
        previous = stamp
        if stamp < started:
            continue
        kind = record['type']
        payload = record['payload']
        if kind == 'session_meta' or not isinstance(payload, dict):
            return None
        for key in ('session_id', 'thread_id'):
            if payload.get(key) is not None and payload[key] != session:
                return None
        for key in ('turn_id', 'root_turn_id'):
            if payload.get(key) is not None:
                identity = payload[key]
                if not isinstance(identity, str) or not identity or turn not in (None, identity):
                    return None
                turn = identity
        if terminal:
            item = payload.get('item')
            if (terminal == 'task_complete' and kind == 'event_msg'
                    and payload.get('type') == 'item_completed' and isinstance(item, dict)
                    and item.get('type') in ('CommandExecution', 'command_execution')):
                continue
            return None
        if kind != 'event_msg':
            continue
        event = payload['type']
        if event == 'task_started':
            if turn_started or snapshot is not None:
                return None
            turn_started = True
        elif event in ('error', 'task_complete'):
            error = payload if event == 'error' else payload.get('error')
            if (not isinstance(error, dict) or error.get('codex_error_info') != ROLLOUT_REFUSAL
                    or 'codexErrorInfo' in error or error.get('message') != message
                    or other_limit(error)
                    or snapshot is None or not 0 <= stamp - snapshot[0] <= 5):
                return None
            reset = five_hour_reset(snapshot[1], snapshot[0])
            if ('rate_limits' in error
                    and five_hour_reset(error['rate_limits'], stamp) != reset):
                return None
            terminal = event
        elif event == 'turn_aborted':
            return None
        elif event == 'token_count':
            limits = payload.get('rate_limits')
            if limits is None and snapshot is None:
                continue
            if not isinstance(limits, dict) or other_limit(limits):
                return None
            if limits.get('limit_id') == 'codex':
                if limits.get('rate_limit_reached_type') not in (None, 'rate_limit_reached'):
                    return None
                snapshot = stamp, limits
            elif (limits.get('limit_id') != 'premium' or 'primary' not in limits
                  or 'secondary' not in limits or limits['primary'] is not None
                  or limits['secondary'] is not None
                  or limits.get('rate_limit_reached_type') is not None):
                return None
    return reset


def capture_evidence(metadata):
    session = None
    terminal = {}
    with open(metadata, 'rb', opener=notice_log_fd) as stream:
        remaining = METADATA_BYTES
        while line := stream.readline(remaining + 1):
            remaining -= len(line)
            if remaining < 0 or not line.endswith(b'\n') or terminal:
                return None, {}
            row = json.loads(line, object_pairs_hook=unique_object)
            if not isinstance(row, dict) or 'session_invalid' in row:
                return None, {}
            if 'session' in row:
                if session or not (session := session_id(row['session'])):
                    return None, {}
            if 'terminal' in row:
                terminal = row['terminal']
                if not session or not isinstance(terminal, dict) or not terminal:
                    return None, {}
    return session, terminal


def recovery(metadata, expected, cwd, env, started, finished, *, diagnose=lambda reason: None):
    reason = 'invalid capture metadata or rollout'
    try:
        session, error = capture_evidence(metadata)
        if not session or expected and session != expected.lower():
            reason = 'missing, invalid or mismatched captured session'
        elif not error:
            reason = 'no consistent terminal failure in JSON capture'
        elif 'codexErrorInfo' in error and 'codex_error_info' in error:
            reason = 'ambiguous captured error classification'
        else:
            if 'codexErrorInfo' in error:
                info, refusal = error['codexErrorInfo'], REFUSAL
            else:
                info, refusal = error.get('codex_error_info'), ROLLOUT_REFUSAL
            reset = None
            if info == refusal and 'rate_limits' in error:
                reset = five_hour_reset(error['rate_limits'], finished)
                reason = 'invalid embedded five-hour quota snapshot'
            elif (info in (None, refusal) and 'rate_limits' not in error
                  and isinstance(error.get('message'), str) and error['message']):
                home = cwd / Path(env.get('CODEX_HOME') or Path.home() / '.codex').expanduser()
                reset = rollout_reset(home, session, error['message'], started, finished,
                                      error.get('turn_id'))
                reason = 'no matching terminal rollout with valid five-hour quota evidence'
            else:
                reason = 'captured terminal error does not support a usage-limit refusal'
            if reset is not None:
                return session, reset
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            OverflowError, RuntimeError):
        pass
    diagnose(reason)
    return None


def log_interval(remaining):
    for threshold, interval in ((7200, 3600), (3600, 1800), (1800, 600)):
        if remaining > threshold:
            return interval
    return 300


def wait(token, reset, cancelled, notify, log, prepare):
    deadline = reset + 60
    command = shlex.join([str(Path(__file__).resolve().parent.parent / 'orchestration'
                              / 'cancel-quota-wait.sh'), token])
    task_registry.begin_quota_wait(token)
    try:
        notify(f'Waiting for Codex 5-hour quota | task: {token} | resume at '
               f'{datetime.fromtimestamp(deadline).astimezone().isoformat(timespec="seconds")}'
               f' | cancel: {command}', 'WAIT', 0)
        last_log = time.monotonic()
        while not cancelled():
            phase = task_registry.quota_wait(token)
            if phase != 'waiting':
                return phase
            remaining = deadline - time.time()
            if remaining <= 0:
                try:
                    prepare()
                except (OSError, ValueError):
                    if task_registry.quota_wait(token) == 'cancelled':
                        return 'cancelled'
                    raise
                if cancelled():
                    return None
                # The registry lock linearizes cancellation and launch.
                return task_registry.quota_wait(token, claim=True)
            now = time.monotonic()
            if now - last_log >= log_interval(remaining):
                countdown = format_duration(math.ceil(remaining))
                log(f'Codex quota wait | task: {token} | {countdown} remaining')
                last_log = now
            time.sleep(min(1, remaining))
    finally:
        task_registry.quota_wait(token, claim=True)
    return None
