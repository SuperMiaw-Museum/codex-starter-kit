"""Offline batch CLI tests with a copied bootstrap and private test state."""
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import unittest


BOOTSTRAP = Path(__file__).resolve().parents[1] / 'bootstrap'
FAKE_CODEX = """#!/usr/bin/env python3
from pathlib import Path
import json, os, sys, time
if '--help' in sys.argv:
    print(' --json ')
    raise SystemExit(0)
body, separator, scope = sys.stdin.read().partition('Repository access for this mission (canonical paths and modes): ')
assert separator
Path('scope').write_text(scope.splitlines()[0])
prompt = body.strip()
if any(target.endswith(('.lock', '.active')) for fd in Path('/proc/self/fd').iterdir()
       if (target := os.path.realpath(fd))) and os.environ.get('CODEX_STARTER_KIT_LIVE_INSPECT') != '0':
    raise SystemExit(97)
if '--json' in sys.argv:
    print(json.dumps({'type': 'thread.started',
                      'thread_id': '12345678-1234-1234-1234-123456789abc'}), flush=True)
with open('order', 'a') as output:
    output.write(prompt + chr(10))
if prompt.startswith('wait'):
    Path(prompt + '.supervisor').write_text(str(os.getppid()))
    deadline = time.monotonic() + 7
    while not Path(prompt + '.release').exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    Path(prompt + '.done').touch()
raise SystemExit(19 if prompt == 'fail' else 0)
"""


class BatchCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='kit-batch-tests-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        self.project = self.home / 'project'
        self.project.mkdir()
        (self.root / 'project').symlink_to(self.project)
        (self.root / 'alias').symlink_to(self.project)
        bundle = self.root / 'bundle'
        self.internal = bundle / 'internal'
        self.orchestration = bundle / 'orchestration'
        shutil.copytree(BOOTSTRAP, bundle, ignore=shutil.ignore_patterns('__pycache__'))
        for filename, new in (
            ('project_lock.py', self.root / 'locks'),
            ('task_registry.py', self.root / 'registry'),
        ):
            new.mkdir(mode=0o700)
            path = self.internal / filename
            source = path.read_text()
            old = "Path('/tmp') / f'codex-starter-kit-"
            self.assertIn(old, source)
            path.write_text(source.replace(old, f"Path({str(new)!r}) / f'codex-starter-kit-"))
        registry = self.internal / 'task_registry.py'
        source = registry.read_text()
        self.assertIn("entries = os.listdir('/dev/pts')", source)
        registry.write_text(source.replace("entries = os.listdir('/dev/pts')", 'entries = []'))
        executable = self.root / 'codex'
        executable.write_text(FAKE_CODEX)
        executable.chmod(0o755)
        git_stub = self.root / 'git'
        git_stub.write_text('#!/bin/sh\nexit 1\n')
        git_stub.chmod(0o755)
        self.env = {'HOME': str(self.home), 'PATH': f'{self.root}:/usr/bin:/bin',
                    'CODEX_STARTER_KIT_NOTIFY_METADATA': '1',
                    'CODEX_STARTER_KIT_BATCH_HOST_MAX_PARALLEL': '2',
                    'CODEX_STARTER_KIT_LIVE_INSPECT': '1'}
        self.store = self.home / '.codex-starter-kit-batches'
        self.other = self.home / 'other'
        self.third = self.home / 'third'
        for project in (self.other, self.third):
            project.mkdir()
            (self.root / project.name).symlink_to(project)

    def batch(self, *args, background=False):
        command = [str(self.orchestration / 'batch.sh'), *map(str, args)]
        options = dict(cwd=self.root, env=self.env, text=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if background:
            child = subprocess.Popen(command, **options)
            self.addCleanup(self.clean_child, child)
            return child
        return subprocess.run(command, **options, timeout=10)

    def clean_child(self, child):
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=8)

    def batch_id(self, stdout):
        match = re.search(r'^BATCH_ID=([a-f0-9]{32})$', stdout, re.MULTILINE)
        self.assertIsNotNone(match, stdout)
        return match[1]

    def wait_for(self, path, content=None):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if path.exists() and (content is None or content in path.read_text()):
                return
            time.sleep(0.02)
        self.fail(f'Not observed: {path}')

    def quota_fixture(self, retry_exit):
        internal = self.internal / 'quota_recovery.py'
        source = internal.read_text()
        gate = self.project / 'reset'
        internal.write_text(source.replace(
            'remaining = deadline - time.time()',
            f'remaining = 0 if Path({str(gate)!r}).exists() else 1'))
        codex = self.root / 'codex'
        codex.write_text(FAKE_CODEX.replace("if prompt.startswith('wait'):", f"""
if prompt == 'quota' or prompt.startswith('Continue the previous task'):
    if prompt != 'quota':
        assert sys.argv[1:3] == ['exec', 'resume']
        assert sys.argv[-2] == '12345678-1234-1234-1234-123456789abc'
        assert 'partial effects' in prompt
        assert Path('scope').read_text() == Path('initial-scope').read_text()
        if not {retry_exit}:
            raise SystemExit(0)
    if prompt == 'quota':
        Path('initial-scope').write_text(Path('scope').read_text())
    now = int(time.time())
    print(json.dumps(dict(type='turn.failed', error=dict(
        codexErrorInfo='usageLimitExceeded', rate_limits=dict(
            limit_id='codex', rate_limit_reached_type='rate_limit_reached',
            primary=dict(window_minutes=300, used_percent=100, resets_at=now + 30),
            secondary=dict(window_minutes=10080, used_percent=20, resets_at=now + 86400))))), flush=True)
    raise SystemExit(19 if prompt == 'quota' else {retry_exit})
if prompt.startswith('wait'):
""".rstrip()))
        return gate

    def test_quota_wait_keeps_batch_slot_and_locks_until_same_session_resumes(self):
        gate = self.quota_fixture(0)
        self.env['CODEX_STARTER_KIT_BATCH_HOST_MAX_PARALLEL'] = '1'
        child = self.start(('first', 'alias', dict(prompt='quota', repositories_rw=['third'])),
                           ('next', 'alias', 'dependent', ['first']))
        self.batch_id(child.stdout.readline())
        waiting = child.stdout.readline()
        while waiting and 'Waiting for Codex' not in waiting:
            waiting = child.stdout.readline()
        self.assertIn('cancel-quota-wait.sh', waiting)
        self.assertEqual(self.manual('alias').returncode, 75)
        blocked = self.manual('other', '--repo-ro', 'third')
        self.assertEqual(blocked.returncode, 75)
        self.assertIn(str(self.third), blocked.stderr)
        slot, = (self.root / 'locks').glob('*/v2-slot-0')
        with slot.open('rb') as stream:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        competitor = self.batch('run', self.manifest(('other', 'other', 'independent')), background=True)
        self.batch_id(competitor.stdout.readline())
        self.assertFalse((self.other / 'order').exists())
        self.assertEqual((self.project / 'order').read_text(), 'quota\n')
        gate.touch()
        stdout, stderr = child.communicate(timeout=8)
        self.assertEqual(child.returncode, 0, (stdout, stderr))
        self.assertEqual(stdout.count('Resuming Codex'), 1)
        self.assertEqual(stdout.count('END Codex'), 2)
        self.assertTrue((self.project / 'order').read_text().endswith('dependent\n'))
        competitor.communicate(timeout=8)
        self.assertEqual(competitor.returncode, 0)

    def test_direct_quota_wait_can_cancel_and_second_failure_is_terminal(self):
        gate = self.quota_fixture(23)
        command = [str(self.orchestration / 'run-codex.sh'), str(self.project), '--task', 'quota']
        for cancel in (True, False):
            child = subprocess.Popen(command, env=dict(self.env, CODEX_STARTER_KIT_LIVE_INSPECT='0'),
                                     text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.addCleanup(self.clean_child, child)
            waiting = child.stdout.readline()
            while waiting and 'Waiting for Codex' not in waiting:
                waiting = child.stdout.readline()
            match = re.search(r'task: ([0-9a-f]{32})', waiting)
            self.assertIsNotNone(match, waiting)
            if cancel:
                cancelled = subprocess.run([self.orchestration / 'cancel-quota-wait.sh', match[1]],
                                           env=self.env, capture_output=True, timeout=5)
                self.assertEqual(cancelled.returncode, 0, cancelled.stderr)
            else:
                gate.touch()
            stdout, stderr = child.communicate(timeout=8)
            self.assertEqual(child.returncode, 143 if cancel else 23, (stdout, stderr))
            self.assertEqual(stdout.count('Resuming Codex'), int(not cancel))
            self.assertNotIn('Waiting for Codex', stdout)
            self.assertEqual(stderr.count('START Codex'), 1)

    def test_quota_retry_rejects_a_selected_home_symlink_retarget(self):
        gate = self.quota_fixture(0)
        link = self.link('selected', self.third)
        child = self.start(('first', 'project', dict(prompt='quota', repositories_rw=['selected'])))
        self.batch_id(child.stdout.readline())
        waiting = child.stdout.readline()
        while waiting and 'Waiting for Codex' not in waiting:
            waiting = child.stdout.readline()
        self.assertIn('Waiting for Codex', waiting)
        link.unlink()
        link.symlink_to(self.other)
        gate.touch()
        stdout, stderr = child.communicate(timeout=8)
        self.assertEqual(child.returncode, 19, (stdout, stderr))
        self.assertIn('Repository resources changed before quota recovery', stderr)
        self.assertEqual((self.project / 'order').read_text(), 'quota\n')

    @unittest.skipUnless(shutil.which('tmux'), 'tmux unavailable')
    def test_quota_wait_is_visible_and_resumes_in_the_live_pane(self):
        gate = self.quota_fixture(0)
        self.link('extra', self.third)
        command = [str(self.orchestration / 'run-codex.sh'), str(self.project),
                   '--repo-ro', 'extra', '--task', 'quota']
        child = subprocess.Popen(command, env=self.env, text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.clean_child, child)
        self.assertIn('SANDBOX_HANDOFF_TMUX_SESSION=', child.stdout.readline())
        attachment = child.stdout.readline().split(': ', 1)[1]
        tmux, socket_flag, socket, *_ = shlex.split(attachment)
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                pane = subprocess.run([tmux, socket_flag, socket, 'capture-pane', '-p'],
                                      text=True, capture_output=True, timeout=2)
                if 'Waiting for Codex' in pane.stdout:
                    break
                time.sleep(0.02)
            self.assertIn('Waiting for Codex', pane.stdout)
        finally:
            gate.touch()
        stdout, stderr = child.communicate(timeout=8)
        self.assertEqual(child.returncode, 0, (stdout, stderr))
        self.assertEqual((self.project / 'order').read_text().count('Continue the previous task'), 1)

    def test_snapshot_and_reservation_between_tasks(self):
        module = self.internal / 'batch_scheduler.py'
        source = module.read_text()
        boundary = "                graph.done(row['id'])\n"
        self.assertIn(boundary, source)
        module.write_text(source.replace(boundary, boundary + """                if rank == 0:
                    (directory / 'between').touch()
                    while not cancelled():
                        time.sleep(0.02)
""", 1))
        prompt = self.root / 'prompt.txt'
        prompt.write_text('second')
        alpha = self.link('alpha', self.other)
        beta = self.link('beta', self.third)
        manifest = self.manifest(
            ('first', 'alias', 'first'),
            ('second', 'alias', {'prompt_file': 'prompt.txt', 'repositories_rw': ['beta', 'alpha']}, ['first']))
        child = self.batch('run', manifest, background=True)
        batch_id = self.batch_id(child.stdout.readline())
        self.wait_for(self.store / batch_id / 'between')
        self.assertEqual(self.manual('alias').returncode, 75)
        self.assertEqual(self.manual('other').returncode, 75)
        self.assertEqual(json.loads((self.project / 'scope').read_text()), {})
        self.assertEqual(self.batch('run', manifest).returncode, 75)
        child.send_signal(signal.SIGTERM)
        stdout, stderr = child.communicate(timeout=10)
        self.assertEqual(child.returncode, 143, (stdout, stderr))
        self.assertEqual(stderr.count('START Codex'), 1)
        self.assertEqual(stdout.count('END Codex'), 1)
        prompt.write_text('changed')
        manifest.unlink()
        state_path = self.store / batch_id / 'state.json'
        original = state_path.read_bytes()
        state = json.loads(original)
        self.assertEqual([task['repositories_rw'] for task in state['manifest']['tasks']],
                         [[], ['alpha', 'beta']])
        self.assertEqual(state['resources']['second']['bindings'],
                         {'alpha': str(self.other), 'beta': str(self.third)})
        # Swapping HOME symlinks preserves the root/mode union but changes the bindings.
        alpha.unlink()
        beta.unlink()
        alpha.symlink_to(self.third)
        beta.symlink_to(self.other)
        self.assertEqual(self.batch('resume', batch_id).returncode, 2)
        alpha.unlink()
        beta.unlink()
        alpha.symlink_to(self.other)
        beta.symlink_to(self.third)
        self.third.rename(self.root / 'former-third')
        self.third.mkdir()
        self.assertEqual(self.batch('resume', batch_id).returncode, 2)
        self.third.rmdir()
        (self.root / 'former-third').rename(self.third)
        self.link('unrelated-alias', self.third)
        self.link('unrelated-change', self.root / 'missing')
        resumed = self.batch('resume', batch_id)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(resumed.stderr.count('START Codex'), 1)
        self.assertEqual(resumed.stdout.count('END Codex'), 1)
        self.assertEqual(self.batch('resume', batch_id).returncode, 0)
        self.assertEqual((self.project / 'order').read_text(), 'first\nsecond\n')
        self.assertEqual(json.loads((self.project / 'scope').read_text()),
                         {str(self.other): 'rw', str(self.third): 'rw'})
        self.assertEqual(state_path.read_bytes(), original)
        self.assertEqual(self.manual('alias').returncode, 0)

    def test_kill_after_codex_exit_but_before_receipt_does_not_replay(self):
        module = self.internal / 'batch_scheduler.py'
        source = module.read_text()
        boundary = '    attempt.finish(result)\n'
        self.assertIn(boundary, source)
        module.write_text(source.replace(boundary, """    (directory / 'worker-pid').write_text(str(os.getpid()))
    (directory / 'worker-pid').rename(directory / 'before-receipt')
    time.sleep(7)
""" + boundary, 1))
        child = self.start(('first', 'alias', 'first'), ('next', 'alias', 'never', ['first']))
        batch_id = self.batch_id(child.stdout.readline())
        marker = self.store / batch_id / 'before-receipt'
        self.wait_for(marker)
        os.kill(int(marker.read_text()), signal.SIGKILL)
        child.communicate(timeout=8)
        self.assertEqual(child.returncode, 76)
        self.assertEqual(self.batch('resume', batch_id).returncode, 76)
        self.assertEqual((self.project / 'order').read_text(), 'first\n')
        self.assertEqual(self.manual('alias').returncode, 0)

    def test_fifo_prompt_fails_before_launch(self):
        os.mkfifo(self.root / 'fifo')
        manifest = self.manifest(('a', 'alias', {'prompt_file': 'fifo'}))
        self.assertEqual(self.batch('run', manifest).returncode, 2)
        self.assertFalse(self.store.exists())
        self.assertFalse((self.project / 'order').exists())

    def manifest(self, *tasks, parallel=2, name='manifest'):
        path = self.root / (name + '.json')
        path.write_text(json.dumps(dict(version=4, max_parallel=parallel, tasks=[
            dict(id=task_id, project=project, **({'depends_on': deps} if deps else {}),
                 **(prompt if isinstance(prompt, dict) else {'prompt': prompt}))
            for task_id, project, prompt, *deps_list in tasks
            for deps in [deps_list[0] if deps_list else []]
        ])))
        return path

    def start(self, *tasks, **options):
        proc = self.batch('run', self.manifest(*tasks, **options), background=True)
        self.addCleanup(self.release_waits)
        return proc

    def release_waits(self):
        for directory in (self.project, self.other, self.third):
            for marker in directory.glob('wait*.supervisor'):
                marker.with_suffix('.release').touch()

    def manual(self, project, *options):
        return subprocess.run([str(self.orchestration / 'run-codex.sh'), str(project), *options,
                               '--task', 'manual'], cwd=self.root,
                              env=dict(self.env, CODEX_STARTER_KIT_LIVE_INSPECT='0'),
                              capture_output=True, text=True, timeout=10)

    def report(self, batch_id):
        report = self.batch('status', batch_id)
        self.assertEqual(report.returncode, 0, report.stderr)
        return json.loads(report.stdout)

    def link(self, name, target):
        link = self.home / name
        link.symlink_to(target)
        return link

    def test_old_batch_formats_are_rejected_without_mutation(self):
        project = str(self.project)
        task = dict(id='a', project=project, prompt='never', depends_on=[])
        identity = [[info.st_dev, info.st_ino]
                    for info in (path.stat() for path in (self.project, *self.project.parents))]
        roots = {project: dict(mode='rw', identity=identity)}
        cases = (
            (dict(version=1, project=project, tasks=[dict(id='a', prompt='never')]), {}),
            (dict(version=2, max_parallel=1, tasks=[task]), {project: roots}),
            (dict(version=3, max_parallel=1, tasks=[dict(task, repositories=[])]),
             {'a': dict(roots=roots, bindings={})}),
        )
        for index, (manifest, resources) in enumerate(cases):
            with self.subTest(manifest=manifest):
                path = self.root / 'old.json'
                path.write_text(json.dumps(manifest))
                batch_ids = list(self.store.iterdir()) if self.store.exists() else []
                result = self.batch('run', path)
                self.assertEqual(result.returncode, 2)
                version = manifest['version']
                self.assertIn(f'Unsupported batch manifest version {version}; only version 4',
                              result.stderr)
                self.assertEqual(list(self.store.iterdir()) if self.store.exists() else [], batch_ids)

                batch_id = f'{index:032x}'
                directory = self.store / batch_id
                self.store.mkdir(mode=0o700, exist_ok=True)
                directory.mkdir(mode=0o700)
                state = dict(batch_id=batch_id, manifest=manifest, resources=resources)
                files = {'state.json': json.dumps(state).encode(),
                         f'{batch_id}-1.json.started': b'{"attempt": "preserve this record"}\n'}
                for name, data in files.items():
                    record = directory / name
                    record.write_bytes(data)
                    record.chmod(0o600)
                for command in ('status', 'resume'):
                    result = self.batch(command, batch_id)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(f'Unsupported batch state version {version}; only version 4',
                                  result.stderr)
                    self.assertEqual({record.name: record.read_bytes()
                                      for record in directory.iterdir()}, files)
        self.assertFalse((self.project / 'order').exists())

    def test_rejects_ambiguous_repository_declarations(self):
        self.link('extra', self.other)
        self.link('same-root', self.other)
        self.link('primary', self.project)
        self.link('broken', self.root / 'missing')
        self.link('escape', self.root)
        self.link('home-root', self.home)
        (self.home / 'regular').touch()
        (self.project / 'nested').mkdir()
        self.link('nested', self.project / 'nested')
        old_registry = self.home / '.codex-starter-kit-repos'
        old_registry.mkdir()
        (old_registry / 'legacy').symlink_to(self.third)
        result = self.manual('project', '--repo-rw', 'legacy')
        self.assertEqual(result.returncode, 2)
        self.assertIn('Missing repository under HOME: legacy', result.stderr)
        for options in (
            ('--repo', 'extra'),
            ('--repo-ro', '../other'),
            ('--repo-ro', str(self.other)),
            ('--repo-ro', 'project/nested'),
            ('--repo-ro', 'nested'),
            ('--repo-ro', 'escape'),
            ('--repo-ro', 'home-root'),
            ('--repo-ro', 'extra', '--repo-ro', 'extra'),
            ('--repo-ro', 'extra', '--repo-rw', 'extra'),
            ('--repo-ro', 'extra', '--repo-rw', 'same-root'),
            ('--repo-rw', 'extra', '--repo-rw', 'same-root'),
            ('--repo-ro', 'primary'),
            ('--repo-rw', 'primary'),
            ('--repo-rw', 'missing'),
            ('--repo-rw', 'broken'),
            ('--repo-ro', 'regular'),
        ):
            with self.subTest(options=options):
                self.assertEqual(self.manual('project', *options).returncode, 2)
        self.assertFalse((self.project / 'order').exists())

    def test_direct_and_resumed_missions_select_explicit_modes(self):
        self.link('extra', self.other)
        for mode in ('ro', 'rw'):
            result = self.manual('project', f'--repo-{mode}', 'extra')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads((self.project / 'scope').read_text()), {str(self.other): mode})
        result = subprocess.run(
            [self.orchestration / 'run-codex.sh', self.project, '--resume',
             '12345678-1234-1234-1234-123456789abc', '--repo-ro', 'extra',
             '--repo-rw', 'third', '--task', '--repo-ro'],
            cwd=self.root, env=dict(self.env, CODEX_STARTER_KIT_LIVE_INSPECT='0'),
            capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.project / 'order').read_text().endswith('--repo-ro\n'))
        self.assertEqual(json.loads((self.project / 'scope').read_text()),
                         {str(self.other): 'ro', str(self.third): 'rw'})

    def test_invalid_graphs_and_limits_are_rejected_before_publication(self):
        graphs = [
            [('a', 'project', 'x', ['a'])],
            [('a', 'project', 'x', ['b']), ('b', 'other', 'x', ['a'])],
            [('a', 'project', 'x', ['missing'])],
            [('a', 'project', 'x', ['b', 'b']), ('b', 'other', 'x')],
            [('a', 'project', 'x'), ('a', 'other', 'x')],
        ]
        for graph in graphs:
            with self.subTest(graph=graph):
                self.assertEqual(self.batch('run', self.manifest(*graph)).returncode, 2)
        for cap in (0, True, 1.5):
            self.assertEqual(self.batch('run', self.manifest(('a', 'project', 'x'),
                                                            parallel=cap)).returncode, 2)
        self.assertFalse(self.store.exists())

    def test_graph_priority_alias_and_skip_blocked_ready_task(self):
        child = self.start(('dependent', 'alias', 'dependent', ['first', 'independent']),
                           ('first', 'project', 'wait-first'), ('blocked', 'alias', 'blocked'),
                           ('independent', 'other', 'wait-other'))
        self.wait_for(self.project / 'wait-first.supervisor')
        self.wait_for(self.other / 'wait-other.supervisor')
        self.assertEqual((self.project / 'order').read_text(), 'wait-first\n')
        self.assertEqual(self.manual('alias').returncode, 75)
        (self.other / 'wait-other.release').touch()
        batch_id, = os.listdir(self.store)
        self.wait_for(self.store / batch_id / f'{batch_id}-4.json')
        (self.project / 'wait-first.release').touch()
        stdout, stderr = child.communicate(timeout=10)
        self.assertEqual(child.returncode, 0, stderr)
        self.assertEqual((self.project / 'order').read_text(), 'wait-first\ndependent\nblocked\n')
        self.assertEqual(stderr.count('START Codex'), 4)
        self.assertEqual(stdout.count('END Codex'), 4)
        batch_id = self.batch_id(stdout)
        self.assertEqual(self.batch('resume', batch_id).returncode, 0)
        rows = self.report(batch_id)['tasks']
        self.assertEqual([row['status'] for row in rows], ['succeeded'] * 4)
        self.assertTrue(all(row['session_id'] == '12345678-1234-1234-1234-123456789abc'
                            for row in rows))

    def test_global_host_cap_and_continuous_reservation(self):
        self.env['CODEX_STARTER_KIT_BATCH_HOST_MAX_PARALLEL'] = '1'
        first = self.start(('a', 'project', 'wait-first'))
        self.wait_for(self.project / 'wait-first.supervisor')
        self.env['CODEX_STARTER_KIT_BATCH_HOST_MAX_PARALLEL'] = '2'
        incompatible = self.batch('run', self.manifest(('x', 'third', 'never')))
        self.assertEqual(incompatible.returncode, 75, incompatible.stderr)
        self.env['CODEX_STARTER_KIT_BATCH_HOST_MAX_PARALLEL'] = '1'
        second = self.start(('b', 'other', 'wait-second'), ('c', 'third', 'wait-third'))
        deadline = time.monotonic() + 5
        while len(list(self.store.iterdir())) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(list(self.store.iterdir())), 2)
        self.assertEqual(self.manual('third').returncode, 75)
        self.assertFalse((self.other / 'order').exists())
        (self.project / 'wait-first.release').touch()
        first.communicate(timeout=10)
        self.wait_for(self.other / 'wait-second.supervisor')
        self.assertFalse((self.third / 'order').exists())
        self.release_waits()
        self.wait_for(self.third / 'wait-third.supervisor')
        self.release_waits()
        stdout, stderr = second.communicate(timeout=10)
        self.assertEqual(second.returncode, 0, (stdout, stderr))

    def test_shared_external_and_writer_contention(self):
        repository = self.home / 'z-external'
        repository.mkdir()
        self.link('first', repository)
        self.link('alias', repository)
        self.link('unrelated-broken', self.root / 'missing')
        reader = dict(prompt='wait-reader', repositories_ro=['first'])
        child = self.start(('a', 'project', reader))
        self.wait_for(self.project / 'wait-reader.supervisor')
        self.assertEqual(json.loads((self.project / 'scope').read_text()), {str(repository): 'ro'})
        self.assertEqual(self.manual('other', '--repo-ro', 'alias').returncode, 0)
        self.assertEqual(self.manual('third').returncode, 0)
        self.assertEqual(json.loads((self.third / 'scope').read_text()), {})
        self.assertEqual(self.manual(repository).returncode, 75)
        blocked = self.manual('third', '--repo-rw', 'first')
        self.assertEqual(blocked.returncode, 75, blocked.stderr)
        self.assertIn(str(repository), blocked.stderr)
        contender = self.manifest(('c', 'third', dict(prompt='never', repositories_rw=['first'])))
        blocked = self.batch('run', contender)
        self.assertEqual(blocked.returncode, 75, blocked.stderr)
        self.assertIn(str(repository), blocked.stderr)
        self.assertEqual(len(list(self.store.iterdir())), 1)
        self.assertEqual(self.manual('third').returncode, 0)
        self.release_waits()
        child.communicate(timeout=10)
        self.assertEqual(child.returncode, 0)

        writer = self.start(('a', 'project', dict(prompt='wait-writer', repositories_rw=['first'])),
                            ('b', 'other', 'independent'),
                            ('c', 'project', dict(prompt='inspect', repositories_ro=['first']), ['a']))
        self.wait_for(self.project / 'wait-writer.supervisor')
        self.wait_for(self.other / 'order', 'independent')
        self.assertEqual(json.loads((self.project / 'scope').read_text()), {str(repository): 'rw'})
        blocked = self.manual('third', '--repo-rw', 'first')
        self.assertEqual(blocked.returncode, 75, blocked.stderr)
        self.assertIn(str(repository), blocked.stderr)
        blocked = self.manual('third', '--repo-ro', 'alias')
        self.assertEqual(blocked.returncode, 75, blocked.stderr)
        self.assertIn(str(repository), blocked.stderr)
        self.release_waits()
        stdout, stderr = writer.communicate(timeout=10)
        self.assertEqual(writer.returncode, 0, (stdout, stderr))
        self.assertEqual(json.loads((self.project / 'scope').read_text()), {str(repository): 'ro'})

    def test_nested_worktree_and_resource_drift(self):
        nested = self.project / 'nested'
        nested.mkdir()
        rejected = self.batch('run', self.manifest(('a', 'project', 'x'),
                                                   ('b', 'project/nested', 'y')))
        self.assertEqual(rejected.returncode, 2, rejected.stderr)
        (self.other / '.git').write_text('gitdir: /unavailable/worktree\n')
        rejected = self.batch('run', self.manifest(('a', 'other', 'x')))
        self.assertEqual(rejected.returncode, 2, rejected.stderr)
        (self.other / '.git').unlink()
        link = self.link('selected', self.third)
        child = self.start(('a', 'project', 'wait-first'),
                           ('b', 'other', dict(prompt='never', repositories_ro=['selected']), ['a']))
        self.wait_for(self.project / 'wait-first.supervisor')
        blocked = self.manual(nested)
        self.assertEqual(blocked.returncode, 75)
        self.assertIn(str(self.project), blocked.stderr)
        link.unlink()
        link.symlink_to(self.root / 'missing')
        self.release_waits()
        stdout, stderr = child.communicate(timeout=10)
        self.assertEqual(child.returncode, 2, stderr)
        rows = self.report(self.batch_id(stdout))['tasks']
        self.assertEqual([row['status'] for row in rows], ['succeeded', 'failed'])
        self.assertFalse((self.other / 'order').exists())

    def test_failure_drains_without_admitting_dependants(self):
        child = self.start(('a', 'project', 'wait-first'), ('b', 'other', 'fail'),
                           ('c', 'third', 'never', ['a']))
        self.wait_for(self.project / 'wait-first.supervisor')
        self.wait_for(self.other / 'order', 'fail')
        self.assertIsNone(child.poll())
        self.release_waits()
        stdout, stderr = child.communicate(timeout=10)
        self.assertEqual(child.returncode, 19, stderr)
        batch_id = self.batch_id(stdout)
        self.assertEqual(self.batch('resume', batch_id).returncode, 19)
        self.assertEqual([row['status'] for row in self.report(batch_id)['tasks']],
                         ['succeeded', 'failed', 'pending'])
        self.assertFalse((self.third / 'order').exists())

    def test_explicit_signal_reaches_all_supervisors(self):
        child = self.start(('a', 'project', 'wait-first'), ('b', 'other', 'wait-second'),
                           ('c', 'third', 'never', ['a']))
        self.wait_for(self.project / 'wait-first.supervisor')
        self.wait_for(self.other / 'wait-second.supervisor')
        batch_id, = os.listdir(self.store)
        self.assertEqual(self.batch('resume', batch_id).returncode, 75)
        child.send_signal(signal.SIGTERM)
        stdout, stderr = child.communicate(timeout=10)
        self.assertEqual(child.returncode, 143, (stdout, stderr))
        rows = self.report(batch_id)['tasks']
        self.assertEqual([row['status'] for row in rows], ['failed', 'failed', 'pending'])
        self.assertEqual([row['result']['signal'] for row in rows[:2]], [15, 15])
        self.assertEqual(self.batch('resume', batch_id).returncode, 143)
        self.assertEqual(self.manual('project').returncode, 0)

    def test_parent_crash_keeps_worker_slot_and_reservation_then_resumes(self):
        child = self.start(('a', 'project', 'wait-first'), ('b', 'other', 'later', ['a']))
        self.wait_for(self.project / 'wait-first.supervisor')
        batch_id, = os.listdir(self.store)
        child.kill()
        child.wait(timeout=5)
        self.assertEqual(self.batch('resume', batch_id).returncode, 75)
        self.assertEqual(self.manual('other').returncode, 75)
        self.env['CODEX_STARTER_KIT_BATCH_HOST_MAX_PARALLEL'] = '1'
        challenger = self.batch('run', self.manifest(('c', 'third', 'never')))
        self.assertEqual(challenger.returncode, 75, challenger.stderr)
        self.assertFalse((self.third / 'order').exists())
        self.release_waits()
        child.communicate(timeout=10)
        self.assertEqual([row['status'] for row in self.report(batch_id)['tasks']],
                         ['succeeded', 'pending'])
        result = self.batch('resume', batch_id)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.project / 'order').read_text(), 'wait-first\n')
        self.assertEqual((self.other / 'order').read_text(), 'later\n')

    def test_worker_crash_fences_reader_and_retains_session(self):
        external = self.home / 'external'
        external.mkdir()
        link = self.link('selected', external)
        child = self.start(('a', 'project', dict(prompt='wait-first', repositories_ro=['selected'])),
                           ('b', 'other', 'never', ['a']))
        marker = self.project / 'wait-first.supervisor'
        self.wait_for(marker)
        batch_id, = os.listdir(self.store)
        self.wait_for(self.store / batch_id / f'{batch_id}-1.json.session')
        os.kill(int(marker.read_text()), signal.SIGKILL)
        self.release_waits()
        stdout, stderr = child.communicate(timeout=10)
        self.assertEqual(child.returncode, 76, (stdout, stderr))
        self.assertEqual(self.batch('resume', batch_id).returncode, 76)
        row = self.report(batch_id)['tasks'][0]
        self.assertEqual(row['status'], 'unknown')
        self.assertIn('session_id', row)
        self.assertEqual(self.manual('third').returncode, 0)
        self.assertEqual(self.manual('third', '--repo-ro', 'selected').returncode, 76)
        link.unlink()
        self.assertEqual(self.manual(external).returncode, 76)
        self.assertFalse((self.other / 'order').exists())

    def test_incomplete_receipt_is_unknown(self):
        result = self.batch('run', self.manifest(('a', 'project', 'first')))
        self.assertEqual(result.returncode, 0, result.stderr)
        batch_id = self.batch_id(result.stdout)
        receipt = self.store / batch_id / f'{batch_id}-1.json'
        record = json.loads(receipt.read_text())
        for invalid in (dict(record, version=1),
                        dict(record, task_id='foreign'),
                        dict(record, result={'kind': 'codex', 'exit_code': 0}),
                        dict(record, result={'kind': 'codex', 'exit_code': 0, 'process_exit': 0})):
            receipt.write_text(json.dumps(invalid))
            self.assertEqual(self.report(batch_id)['status'], 'unknown')
            self.assertEqual(self.batch('resume', batch_id).returncode, 76)
        self.assertEqual((self.project / 'order').read_text(), 'first\n')
        (receipt.parent / 'state.json').write_text('{')
        for command in ('status', 'resume'):
            self.assertEqual(self.batch(command, batch_id).returncode, 2)

    def test_manifest_limit_applies_below_host_limit(self):
        child = self.start(('a', 'project', 'wait-first'), ('b', 'other', 'wait-second'),
                           parallel=1)
        self.wait_for(self.project / 'wait-first.supervisor')
        self.assertFalse((self.other / 'order').exists())
        self.release_waits()
        self.wait_for(self.other / 'wait-second.supervisor')
        self.release_waits()
        stdout, stderr = child.communicate(timeout=10)
        self.assertEqual(child.returncode, 0, (stdout, stderr))

    def test_parent_crash_between_intention_and_supervisor(self):
        module = self.internal / 'batch_scheduler.py'
        original = module.read_text()
        boundary = '                        attempt.claim()\n'
        self.assertIn(boundary, original)
        module.write_text(original.replace(
            boundary, boundary + """                        (directory / 'before-spawn').touch()
                        time.sleep(120)
""", 1))
        child = self.start(('a', 'project', 'never'))
        batch_id = self.batch_id(child.stdout.readline())
        self.wait_for(self.store / batch_id / 'before-spawn')
        child.kill()
        child.communicate(timeout=5)
        report = self.report(batch_id)
        self.assertEqual(report['tasks'][0]['status'], 'unknown')
        self.assertNotIn('result', report['tasks'][0])
        self.assertEqual(self.batch('resume', batch_id).returncode, 76)
        self.assertFalse((self.project / 'order').exists())
        self.assertEqual(self.manual('project').returncode, 0)
