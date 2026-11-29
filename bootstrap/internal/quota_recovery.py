"""Conservative, attempt-local quota recovery evidence and wait scheduling."""
from datetime import datetime
import json
import math
import os
from pathlib import Path
import shlex
import time

from batch_state import unique_object
from codex_notice import notice_log_fd, quota_duration, session_candidates, session_id
import task_registry

CONTINUATION = (
    b'Continue the previous task in this session after the quota interruption. '
    b'Inspect current state and previous partial effects before acting. '
    b'Avoid repeating completed work or side effects, and finish the remaining work.\n'
)
REFUSAL = 'usageLimitExceeded'
ROLLOUT_REFUSAL = 'usage_limit_exceeded'


def five_hour_reset(limits, stamp):
    if (not isinstance(limits, dict) or limits.get('limit_id') != 'codex'
            or limits.get('rate_limit_reached_type') != 'rate_limit_reached'
            or (limits.get('spend_control_reached') is not None
                and limits['spend_control_reached'] is not False)
            or limits.get('individual_limit') is not None):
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


def rollout_reset(home, session, message, started, finished):
    # Some exec versions drop structured error info. Accept only an exact
    # correlation with a terminal structured error in this session's rollout.
    paths = list(session_candidates(home, session))
    if len(paths) != 1:
        return None
    with open(paths[0], 'rb', opener=notice_log_fd) as stream:
        header = json.loads(stream.readline(65536), object_pairs_hook=unique_object)
        if header['type'] != 'session_meta' or header['payload']['id'] != session:
            return None
        size = os.fstat(stream.fileno()).st_size
        offset = max(stream.tell(), size - 256 * 1024)
        if offset != stream.tell():
            stream.seek(offset - 1)
            if stream.read(1) != b'\n':
                stream.readline(256 * 1024)
        tail = stream.read(256 * 1024 + 1)
        if not tail.endswith(b'\n') or len(tail) > 256 * 1024:
            return None
    pair = []
    for line in tail.splitlines():
        record = json.loads(line, object_pairs_hook=unique_object)
        if record['type'] != 'event_msg':
            continue
        stamp = datetime.fromisoformat(record['timestamp'].replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            return None
        if started <= stamp.timestamp() <= finished:
            pair = (pair + [(stamp.timestamp(), record['payload'])])[-2:]
        elif stamp.timestamp() > finished:
            return None
    if len(pair) != 2:
        return None
    (observed, count), (failed, error) = pair
    if (count.get('type') != 'token_count' or error.get('type') != 'error'
            or error.get('codex_error_info') != ROLLOUT_REFUSAL or error.get('message') != message
            or not 0 <= failed - observed <= 5):
        return None
    return five_hour_reset(count.get('rate_limits'), observed)


def capture_evidence(metadata):
    session = None
    row = {}
    with open(metadata, 'rb', opener=notice_log_fd) as stream:
        for line in stream:
            if not line.endswith(b'\n'):
                return None, {}
            row = json.loads(line, object_pairs_hook=unique_object)
            if not isinstance(row, dict) or 'session_invalid' in row:
                return None, {}
            if 'session' in row:
                if session or not (session := session_id(row['session'])):
                    return None, {}
    return session, row.get('terminal', {})


def recovery(metadata, expected, cwd, env, started, finished):
    try:
        session, error = capture_evidence(metadata)
        if not session or expected and session != expected.lower():
            return None
        if 'codexErrorInfo' in error and 'codex_error_info' in error:
            return None
        if 'codexErrorInfo' in error:
            info, refusal = error['codexErrorInfo'], REFUSAL
        else:
            info, refusal = error.get('codex_error_info'), ROLLOUT_REFUSAL
        if info == refusal and 'rate_limits' in error:
            reset = five_hour_reset(error['rate_limits'], finished)
        elif info in (None, refusal) and 'rate_limits' not in error and error.get('message'):
            home = cwd / Path(env.get('CODEX_HOME') or Path.home() / '.codex').expanduser()
            reset = rollout_reset(home, session, error['message'], started, finished)
        else:
            return None
        if reset is not None:
            return session, reset
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            OverflowError, RuntimeError):
        pass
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
                log(f'Codex quota wait | task: {token} | {quota_duration(math.ceil(remaining))} remaining')
                last_log = now
            time.sleep(min(1, remaining))
    finally:
        task_registry.quota_wait(token, claim=True)
    return None
