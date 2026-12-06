"""Offline tests for the manifest and its durable state primitive."""
import importlib.util
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch


INTERNAL = Path(__file__).resolve().parents[1] / 'bootstrap/internal'


class BatchStateTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('batch_state', INTERNAL / 'batch_state.py')
        self.module = importlib.util.module_from_spec(spec)
        with patch.object(sys, 'path', [str(INTERNAL), *sys.path]):
            spec.loader.exec_module(self.module)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_manifest_resolves_alias_and_keeps_task_order(self):
        project = self.root / 'repo'
        project.mkdir()
        (self.root / 'alias').symlink_to(project, target_is_directory=True)
        tasks = [{'id': 'b', 'project': 'alias', 'prompt': 'First'},
                 {'id': 'a', 'project': 'alias', 'prompt': 'Second', 'depends_on': ['b']}]
        raw = json.dumps(dict(version=4, tasks=tasks))
        self.assertEqual(self.module.parse_manifest(raw, base=self.root),
                         dict(version=4, max_parallel=1, tasks=[
                             dict(tasks[0], project=str(project), depends_on=[], repositories_ro=[], repositories_rw=[]),
                             dict(tasks[1], project=str(project), repositories_ro=[], repositories_rw=[]),
                         ]))

    def test_manifest_refuses_unsupported_or_ambiguous_input(self):
        task = dict(id='a', project='.', prompt='x')
        for raw in (
            '{"version":4,"version":4,"tasks":[]}',
            json.dumps(dict(version=True, tasks=[task])),
            json.dumps(dict(version=4, tasks=[])),
            json.dumps(dict(version=4, tasks=[task, task])),
            json.dumps(dict(version=4, tasks=[dict(task, mode='read')])),
            json.dumps(dict(version=4, tasks=[dict(task, repositories=['extra'])])),
            json.dumps(dict(version=4, tasks=[dict(task, repositories_ro='extra')])),
            json.dumps(dict(version=4, tasks=[dict(task, repositories_rw=['extra', 'extra'])])),
            json.dumps(dict(version=4, tasks=[dict(task, repositories_ro=['extra'],
                                                  repositories_rw=['extra'])])),
            json.dumps(dict(version=4, tasks=[dict(task, id='../a')])),
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.module.parse_manifest(raw, base=self.root)

    def test_snapshot_requires_per_task_selection_and_bound_resources(self):
        project = str(self.root / 'primary')
        external = str(self.root / 'external')
        task = dict(id='a', project=project, prompt='work', depends_on=[], repositories_ro=['extra'], repositories_rw=[])
        primary = dict(mode='rw', identity=[[1, 2]])
        extra = dict(mode='ro', identity=[[1, 3]])
        snapshot = dict(roots={project: primary, external: extra}, bindings={'extra': external})
        manifest = dict(version=4, max_parallel=1, tasks=[task])
        state = dict(batch_id=self.root.name, manifest=manifest, resources={'a': snapshot})
        self.assertEqual(self.module.validate_state(self.root, state), state)
        for group in (dict(snapshot, bindings={}), dict(snapshot, bindings={'extra': project}),
                      dict(snapshot, roots={project: primary}),
                      dict(snapshot, roots={project: primary, external: dict(extra, mode='rw')}),
                      dict(snapshot, roots={project: extra, external: primary})):
            with self.subTest(group=group), self.assertRaises(ValueError):
                self.module.validate_state(self.root, dict(state, resources={'a': group}))
        missing_selection = dict(id='a', project=project, prompt='work', depends_on=[])
        with self.assertRaisesRegex(ValueError, 'Invalid batch snapshot'):
            self.module.validate_state(self.root, dict(state, manifest=dict(
                manifest, tasks=[missing_selection])))
        with self.assertRaisesRegex(ValueError, 'Invalid resource snapshot'):
            self.module.validate_state(self.root, dict(state, resources={project: snapshot['roots']}))

    def test_missing_paths_use_anchor_identity_and_directory_components(self):
        locks = self.module.project_lock
        anchor = [[7, 42], [7, 2]]
        missing = [locks.MISSING_DIRECTORY, *anchor]
        child = [locks.MISSING_DIRECTORY, *missing]
        distinct = Path('/mount-two/treehouse')
        parent = Path('/mount-one/tree')
        descendant = Path('/mount-two/tree/child')
        self.assertTrue(locks.overlaps(parent, missing, descendant, child))
        self.assertTrue(locks.overlaps(descendant, child, parent, missing))
        self.assertFalse(locks.overlaps(parent, missing, distinct, missing))
        self.assertTrue(locks.overlaps(parent, missing, Path('/mount-two/TREE'), missing))

    def test_scoped_manifest_refuses_incompatible_saved_resources(self):
        locks = self.module.project_lock
        project = self.root / 'primary'
        project.mkdir()
        task = dict(id='a', project=str(project), prompt='work', write_scopes=['/tree'])
        manifest = self.module.normalize_manifest(dict(version=4, tasks=[task]), self.root)
        snapshot = locks.task_snapshot(project, write_scopes=['/tree'])
        state = dict(batch_id=self.root.name, manifest=manifest, resources={'a': snapshot})
        self.assertEqual(self.module.validate_state(self.root, state), state)
        for scopes in ({}, {'/other': snapshot['roots'][str(project)]['scopes']['/tree']},
                       {'/tree': [[1, 2]]}):
            incompatible = json.loads(json.dumps(state))
            incompatible['resources']['a']['roots'][str(project)]['scopes'] = scopes
            with self.subTest(scopes=scopes), self.assertRaises(ValueError):
                self.module.validate_state(self.root, incompatible)

    def test_state_publication_is_atomic_and_immutable(self):
        state = self.root / 'state.json'
        with patch.object(self.module.os, 'link', side_effect=OSError('simulated failure')):
            with self.assertRaises(OSError):
                self.module.write_state(state, {'stage': 'pending'})
        self.assertEqual(list(self.root.iterdir()), [])
        self.module.write_state(state, {'stage': 'pending'})
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o600)
        with self.assertRaises(FileExistsError):
            self.module.write_state(state, {'stage': 'running'})
        self.assertEqual(json.loads(state.read_bytes()), {'stage': 'pending'})
        self.assertEqual(list(self.root.iterdir()), [state])

    def test_state_refuses_shared_directory(self):
        self.root.chmod(0o755)
        state = self.root / 'state.json'
        with self.assertRaisesRegex(ValueError, 'Unsafe batch state directory'):
            self.module.write_state(state, {})
        self.assertFalse(state.exists())

    def test_attempt_needs_durable_receipt_before_it_is_finished(self):
        project = self.root / 'repo'
        project.mkdir()
        attempt = self.module.Attempt('example', project, self.root / 'receipt.json', 'task')
        self.assertEqual(attempt.status(), ('not_started', None))
        attempt.claim()
        self.assertEqual(attempt.status(), ('unknown', None))
        with self.assertRaises(FileExistsError):
            attempt.claim()
        result = self.module.RunResult('codex', 75, process_exit=75)
        with patch.object(self.module.os, 'link', side_effect=OSError('simulated publication failure')):
            with self.assertRaises(OSError):
                attempt.finish(result)
        self.assertEqual(attempt.status(), ('unknown', None))
        attempt.finish(result)
        self.assertEqual(attempt.status(), ('finished', result))
        with self.assertRaises(FileExistsError):
            attempt.finish(self.module.RunResult('busy', 75))
        self.assertEqual(attempt.status(), ('finished', result))

    def test_attempt_rejects_bad_receipt_identity_or_result(self):
        project = self.root / 'repo'
        project.mkdir()
        attempt = self.module.Attempt('example', project, self.root / 'receipt.json', 'task')
        attempt.claim()
        self.module.write_state(attempt.receipt, dict(attempt.identity, attempt_id='different',
                                                     result={'kind': 'codex', 'exit_code': 0}))
        with self.assertRaisesRegex(ValueError, 'identity'):
            attempt.status()
        attempt.receipt.unlink()
        self.module.write_state(attempt.receipt, dict(attempt.identity, result=self.module.asdict(
            self.module.RunResult('codex', 0, process_exit=7))))
        with self.assertRaisesRegex(ValueError, 'Invalid receipt result'):
            attempt.status()

    def test_attempt_with_uncertain_quiescence_stays_unknown(self):
        project = self.root / 'repo'
        project.mkdir()
        attempt = self.module.Attempt('uncertain', project, self.root / 'receipt.json', 'task')
        attempt.claim()
        result = self.module.RunResult('unknown', 76, process_exit=0, stage='quiescence')
        attempt.finish(result)
        self.assertEqual(attempt.status(), ('unknown', result))


if __name__ == '__main__':
    unittest.main()
