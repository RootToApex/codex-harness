"""Regression tests using command strings with synthetic paths only."""
import importlib.util
import io
import json
from pathlib import Path
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'tools/hooks/brain_guard.py'
SPEC = importlib.util.spec_from_file_location('brain_guard', SCRIPT)
brain_guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(brain_guard)


class BrainGuardRegressionTests(unittest.TestCase):
    def test_unmatched_apostrophe_uses_protected_path_fallback(self):
        self.assertFalse(brain_guard.blocked("echo it's fine"))
        self.assertFalse(brain_guard.blocked("echo it's ~/Documents/handoff-other"))
        for command in (
                "echo it's; sqlite3 .local/state/brain/record.db .schema",
                "echo it's; rg x ~/Documents/handoff",
                "grep x ~/.claude/projects/*/memory # user's text\n echo it's"):
            with self.subTest(command=command):
                self.assertTrue(brain_guard.blocked(command))

    def test_heredoc_body_is_ignored_and_executable_lines_are_checked(self):
        heredoc = ("cat <<'EOF' <<-DOC > output.md\nIt's done\n"
                   'rg x ~/Documents/handoff\nEOF\n'
                   '\t$(sqlite3 ~/.local/state/brain/record.db .dump)\n\tDOC\n')
        for command in (heredoc, "cat <<E'O'F\nIt's done\nEOF\n",
                        "cat <<\\EOF\nIt's done\nEOF\n"):
            with self.subTest(command=command):
                self.assertFalse(brain_guard.blocked(command))
        for command in (heredoc + 'rg x ~/Documents/handoff',
                        'rg x ~/Documents/handoff; ' + heredoc,
                        'cat <<< "<<EOF"\nrg x ~/Documents/handoff',
                        'echo x # <<EOF\nrg x ~/Documents/handoff\nEOF\n'):
            with self.subTest(command=command):
                self.assertTrue(brain_guard.blocked(command))

    def test_bad_hook_event_still_denies(self):
        for payload in ('{broken', '{"tool_name":"Bash","tool_input":{}}',
                        '{"tool_name":"Bash","tool_input":{"command":null}}'):
            with self.subTest(payload=payload):
                output = io.StringIO()
                self.assertEqual(brain_guard.main(io.StringIO(payload), output), 0)
                self.assertEqual(json.loads(output.getvalue())['hookSpecificOutput']['permissionDecision'], 'deny')
