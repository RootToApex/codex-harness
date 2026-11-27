"""PreToolUse policy using synthetic command strings only."""
import importlib.util
import io
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class BrainHookTests(unittest.TestCase):
    def hook(self):
        spec = importlib.util.spec_from_file_location('brain_hook', ROOT / 'tools/hooks/brain_guard.py')
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        return hook

    def test_blocks_direct_record_and_memory_search(self):
        hook = self.hook()
        for command in (
                'sqlite3 ~/.local/state/brain/record.db "select * from records"',
                '/usr/bin/sqlite3 "file:/Users/owner/.local/state/brain/record.db?mode=ro" .schema',
                'sqlite3 "$HOME/.local/state/brain/record.db" .dump',
                'echo x; env X=1 sqlite3 ${HOME}/.local/state/brain/record.db .tables',
                'rg 결정 ~/Documents/handoff',
                'grep -R 결정 "$HOME/Documents/handoff/"',
                'rg -n x /Users/owner/.claude/projects/foo/memory',
                'grep -r x ~/.claude/projects/*/memory',
                "bash -c 'rg x ~/Documents/handoff'",
                'brain search x; rg x ~/Documents/handoff',
                'brain search "$(sqlite3 ~/.local/state/brain/record.db .dump)"'):
            with self.subTest(command=command):
                self.assertTrue(hook.blocked(command))

    def test_allows_brain_tools_and_unrelated_commands(self):
        hook = self.hook()
        for command in ('brain search "질문"', 'recall engineering', 'rec 결정 --title x',
                        'brain-rec show DEC-1', '/opt/bin/brain search "rg ~/Documents/handoff"',
                        'echo "sqlite3 ~/.local/state/brain/record.db"',
                        'rg x README.md', 'sqlite3 /tmp/fixture.db .schema',
                        'rg x ~/Documents/handoff-other'):
            with self.subTest(command=command):
                self.assertFalse(hook.blocked(command))

    def test_stdin_contract_deny_and_allow(self):
        hook = self.hook()
        for name, command, expected in (('Bash', 'rg x ~/Documents/handoff', 'deny'),
                                        ('Bash', 'brain search 질문', None),
                                        ('Read', 'rg x ~/Documents/handoff', None)):
            out = io.StringIO()
            hook.main(io.StringIO(json.dumps({'tool_name': name, 'tool_input': {'command': command}})), out)
            if expected:
                result = json.loads(out.getvalue())['hookSpecificOutput']
                self.assertEqual(result['permissionDecision'], expected)
                self.assertIn('brain search 또는 recall 을 쓰거나 일꾼에게 맡기라', result['permissionDecisionReason'])
            else:
                self.assertEqual(out.getvalue(), '')
