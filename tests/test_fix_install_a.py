import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest import mock

import harness as h
import setup_worker_home
from tools import install_v2


class InstallRegressionTests(unittest.TestCase):
    def setUp(self):
        scratch = h.ROOT / '.harness-tmp'
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.state = self.home / 'state'
        env = mock.patch.dict(os.environ, HOME=str(self.home), HARNESS_STATE_DIR=str(self.state))
        env.start()
        self.addCleanup(env.stop)
        self.settings = self.home / '.claude/settings.json'
        self.settings.parent.mkdir()
        self.worker = self.home / '.codex-worker'
        self.worker.mkdir()
        (self.worker / 'AGENTS.md').write_bytes((h.ROOT / 'worker_home/AGENTS.md').read_bytes())
        (self.worker / 'config.toml').write_bytes((h.ROOT / 'worker_home/config.toml').read_bytes())
        (self.worker / 'auth.json').symlink_to(self.home / '.codex/auth.json')
        self.launch = mock.Mock(return_value=subprocess.CompletedProcess([], 113, '', ''))
        self.launch.side_effect = lambda *args: subprocess.CompletedProcess(
            args, 113 if args[0] == 'print' else 0, '', '')

    def install(self, **kwargs):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(install_v2.install(launchctl=self.launch, **kwargs), 0)
        return output.getvalue()

    def test_reinstall_replaces_old_hooks_and_preserves_other_tools(self):
        other = {'type': 'command', 'command': 'env HARNESS_STATE_DIR=/somewhere python3 /other/tools/hooks/stop.py'}
        original = {'hooks': {'Stop': [{'matcher': '', 'hooks': [other]}], 'SessionStart': []}}
        self.settings.write_text(json.dumps(original))
        self.install()
        data = json.loads(self.settings.read_text())
        manifest_path = self.home / '.claude/backups/harness-v2-install.json'
        manifest = json.loads(manifest_path.read_text())
        for event, groups in data['hooks'].items():
            first = groups[-1]['hooks'][0]
            stale = dict(first)
            parts = shlex.split(stale['command'])
            parts[1:3] = ['HARNESS_STATE_DIR=/old state', '/old path/python3']
            stale['command'] = shlex.join(parts)
            groups[-1]['hooks'].append(stale)
            # Simulate the previous recorded installation at another checkout.
            parts[-1] = str(self.home / 'previous checkout/tools/hooks' / install_v2.EVENTS[event][0])
            moved = dict(stale, command=shlex.join(parts))
            groups[-1]['hooks'].append(dict(moved, statusMessage='추가 필드'))
            manifest['hooks'][event] = moved
        manifest_path.write_text(json.dumps(manifest))
        self.settings.write_text(json.dumps(data))
        with mock.patch.object(install_v2.sys, 'executable', '/next path/python3'), \
             mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.home / 'new state')):
            self.install()
            expected = install_v2.hook_commands(self.home / 'new state')
        repaired = json.loads(self.settings.read_text())['hooks']
        for event in install_v2.EVENTS:
            self.assertEqual([item for group in repaired[event] for item in group['hooks']],
                             ([other] if event == 'Stop' else []) + [expected[event]])
        # A moved command can still be removed after the latest manifest is saved.
        repaired['Stop'][-1]['hooks'].extend([
            dict(manifest['hooks']['Stop'], statusMessage='이전 기록'),
            dict(expected['Stop'], timeout=9, statusMessage='새 기록'),
        ])
        self.settings.write_text(json.dumps({'hooks': repaired}))
        self.install(uninstall=True)
        self.assertEqual(json.loads(self.settings.read_text()), original)

    def test_config_drift_warns_without_writes_to_existing_config(self):
        config = self.worker / 'config.toml'
        config.write_bytes(b'# local change\n')
        self.assertIn('config.toml', self.install(dry_run=True))
        self.assertIn('config.toml', self.install())
        self.assertEqual(config.read_bytes(), b'# local change\n')
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(setup_worker_home.main([str(self.worker), '--update']), 0)
        self.assertEqual(json.loads(output.getvalue())['actions'][0]['action'], 'warning')

    def test_bad_hook_group_reports_error_before_writes(self):
        for group in (False, {'hooks': 'invalid'}):
            with self.subTest(group=group):
                before = json.dumps({'hooks': {'Stop': [group]}})
                self.settings.write_text(before)
                with self.assertRaisesRegex(ValueError, 'Stop'):
                    self.install()
                self.assertEqual(self.settings.read_text(), before)
        self.launch.assert_not_called()

    def test_settings_symlink_survives_install_and_uninstall(self):
        target = self.home / 'dotfiles/settings.json'
        target.parent.mkdir()
        target.write_text('{}')
        self.settings.symlink_to(target)
        self.install()
        self.assertTrue(self.settings.is_symlink())
        self.assertIn('Stop', json.loads(target.read_text())['hooks'])
        self.install(uninstall=True)
        self.assertTrue(self.settings.is_symlink())
        self.assertEqual(json.loads(target.read_text()), {})

    def test_symlinked_worker_home_is_rejected_before_mutation(self):
        real_worker = self.home / 'other-worker'
        self.worker.rename(real_worker)
        self.worker.symlink_to(real_worker, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, '일꾼 홈'):
            self.install()
        self.assertFalse(self.settings.exists())
        self.launch.assert_not_called()


class InstructionExampleTests(unittest.TestCase):
    def test_all_examples_match_current_instruction_schema(self):
        schema = h.read_json(h.ROOT / 'schemas/instruction.schema.json')
        examples = sorted((h.ROOT / 'examples').glob('*.json'))
        self.assertTrue(examples)
        for path in examples:
            with self.subTest(example=path.name):
                h.validate_schema(h.read_json(path), schema, instruction_schema=True)
