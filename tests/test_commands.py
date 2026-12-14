import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / 'bootstrap/skills/COMMANDS.md'
COMMANDS = {'help', 'status', 'commit', 'remaining', 'go', 'abort'}


class CommandsDocumentationTests(unittest.TestCase):
    def test_only_canonical_commands_skill_is_referenced(self):
        old_name = '_'.join(('PROMPT', 'SHORTCUTS'))
        self.assertTrue(SKILL.is_file())

        roots = ('bootstrap', 'docs', 'specs', 'templates', 'tests', 'maintenance', '.github')
        files = [ROOT / 'AGENTS.md', ROOT / 'README.md', ROOT / 'release.sh']
        for directory in roots:
            files.extend(path for path in (ROOT / directory).rglob('*')
                         if path.is_file() and path.suffix in {'.md', '.py', '.sh', '.yml', '.yaml'})
        for path in files:
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertNotEqual(path.stem.casefold(), old_name.casefold())
                self.assertNotIn(old_name.casefold(), path.read_text().casefold())

        for path, reference in (
            ('AGENTS.md', 'bootstrap/skills/COMMANDS.md'),
            ('bootstrap/SYSTEM_PROMPT.md', 'skills/COMMANDS.md'),
            ('bootstrap/skills/NO_GIT.md', 'COMMANDS.md'),
            ('docs/advanced-usage.md', '../bootstrap/skills/COMMANDS.md'),
            ('specs/commands.md', '../bootstrap/skills/COMMANDS.md'),
        ):
            with self.subTest(path=path):
                self.assertIn(reference, (ROOT / path).read_text())
                self.assertEqual(((ROOT / path).parent / reference).resolve(), SKILL)

    def test_usage_lists_each_command_and_keeps_combined_example(self):
        skill = SKILL.read_text()
        guide = (ROOT / 'docs/advanced-usage.md').read_text()
        self.assertEqual(set(re.findall(r'^## !(\w+)', skill, re.MULTILINE)), COMMANDS)
        self.assertEqual(set(re.findall(r'^\| `!(\w+)', skill, re.MULTILINE)), COMMANDS)
        self.assertEqual(set(re.findall(r'`!(\w+)', guide)), COMMANDS)
        self.assertIn('`!status complete !commit !remaining`', guide)


    def test_commit_uses_conversational_checkpoint(self):
        section = SKILL.read_text().split('## !commit\n', 1)[1].split('## !remaining', 1)[0]
        for rule in (
            'current conversation and project',
            'conversational checkpoint',
            'must not define the scope',
            'other conversations or concurrent agents',
            'Under NO_GIT, use non-Git',
            'without advancing the checkpoint',
            'stages, commits, or pushes',
        ):
            with self.subTest(rule=rule):
                self.assertIn(rule, section)

    def test_commit_refreshes_unaccounted_delegated_executions(self):
        section = SKILL.read_text().split('## !commit\n', 1)[1].split('## !remaining', 1)[0]
        self.assertIn('refresh the status of known', section)
        self.assertIn('Retain unresolved executions across checkpoints', section)
        self.assertIn('successful exit status alone is not proof of changes', section)
        self.assertLess(section.index('refresh the status'), section.index('return the previous subject'))
