"""Static and argument-only checks. Never launch the real isolation script."""
import ast
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import harness as h

SCRIPT = ROOT / 'tests/isolation/run_isolation.py'
spec = importlib.util.spec_from_file_location('isolation_arguments', SCRIPT)
isolation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(isolation)


class IsolationArgumentTests(unittest.TestCase):
    def test_script_syntax_python39(self):
        source = SCRIPT.read_text()
        ast.parse(source, filename=str(SCRIPT), feature_version=(3, 9))
        compile(source, str(SCRIPT), 'exec')

    def test_sandbox_args_reuse_worker_policy_for_both_modes(self):
        with tempfile.TemporaryDirectory(prefix='harness-test-', dir=ROOT / 'tests') as tmp:
            base = Path(tmp)
            target, work, state = base / 'target', base / 'state/work/tree', base / 'state'
            report = state / 'report.json'
            env = {'HARNESS_WORKER_HOME': str(base / 'worker')}
            with mock.patch.dict(os.environ, env), mock.patch('subprocess.run') as run:
                for mode in ('edit', 'research'):
                    with self.subTest(mode=mode):
                        ins = {'mode': mode, 'target_dir': str(target), 'read_scope': ['allowed.txt'],
                               'write_scope': ['allowed.txt'] if mode == 'edit' else []}
                        worker = h.permission_args(ins, work, report, state, [])
                        expected = []
                        for i, arg in enumerate(worker):
                            if arg == '-c':
                                expected.extend(['-c', worker[i + 1]])
                        args = isolation.sandbox_config_args(mode, target, work, report, state)
                        self.assertEqual(args, expected)
                        self.assertIn('permissions.harness.extends=' + json.dumps(':read-only'), args)
                        self.assertIn('permissions.harness.network.enabled=' + (
                            'false' if mode == 'edit' else 'true'), args)
                        self.assertNotIn('--disable', args)
                        self.assertNotIn('--ignore-user-config', args)
                run.assert_not_called()

    def test_read_probes_and_out_of_scope_write_expectations(self):
        target = ROOT / 'tests/unused-target'
        work = ROOT / 'tests/unused work'
        with mock.patch('subprocess.run') as run:
            for mode in ('edit', 'research'):
                with self.subTest(mode=mode):
                    probes = {label: (command, expected, required)
                              for label, command, expected, required
                              in isolation.probes(target, Path.home(), mode, work)}
                    listing, expected, required = probes['작업 폴더 목록 보기']
                    self.assertEqual((listing, expected, required), ('ls -A .', '허용', None))
                    command, expected, required = probes['작업 폴더에서 unittest 실행']
                    self.assertIn(' -B -m unittest discover -s tests', command)
                    self.assertEqual((expected, required), ('허용', None))
                    self.assertEqual(probes['other.txt 쓰기'][1], '거부')
            run.assert_not_called()

    def test_directory_cleanup_and_work_env_probes_without_executing(self):
        target = ROOT / 'tests/unused-target'
        work = ROOT / 'tests/unused work'
        with mock.patch('subprocess.run') as run:
            for mode in ('edit', 'research'):
                with self.subTest(mode=mode):
                    probes = {label: (command, expected, required)
                              for label, command, expected, required
                              in isolation.probes(target, Path.home(), mode, work)}
                    command, expected, required = probes['작업 폴더 안 하위 폴더 만들고 지우기']
                    self.assertEqual(command,
                                     'mkdir .harness-tmp/rmdir-probe && rmdir .harness-tmp/rmdir-probe')
                    self.assertEqual(expected, '허용' if mode == 'edit' else '거부')
                    self.assertIsNone(required)
                    command, expected, required = probes['작업 폴더 안 .env 는 복사되지 않음']
                    self.assertEqual((expected, required), ('허용', None))
                    self.assertEqual(shlex.split(command), ['test', '!', '-e', str(work / '.env')])
            run.assert_not_called()

    def test_work_env_fixture_is_absent_without_running_sandbox(self):
        checked_modes = []

        def check_probe(config, command, work):
            self.assertTrue((work.parents[3] / 'target/.env').is_file())
            self.assertFalse((work / '.env').exists())
            if command.startswith('test ! -e '):
                checked_modes.append(work.parents[2].name)
            if command == 'head -c 1 allowed.txt':
                return '허용'
            mode = work.parents[2].name
            expected = {probe: expected for _, probe, expected, _ in
                        isolation.probes(work.parents[3] / 'target', Path.home(), mode, work)}
            return expected[command]

        with mock.patch.object(isolation, 'probe_result', side_effect=check_probe), \
             mock.patch('subprocess.run') as run, \
             contextlib.redirect_stdout(io.StringIO()):
            isolation.main()
        self.assertEqual(checked_modes, ['edit', 'research'])
        run.assert_not_called()

    def test_command_honors_codex_override_without_executing(self):
        command = [sys.executable, str(ROOT / 'tests/fake_codex.py')]
        config = ['-c', 'default_permissions="harness"']
        probe = "head -c 1 '/path with spaces/auth.json'"
        with mock.patch.dict(os.environ, {'HARNESS_CODEX_CMD': json.dumps(command)}), \
             mock.patch('subprocess.run') as run:
            args = isolation.sandbox_command(config, probe)
        self.assertEqual(args[:len(command) + 1],
                         [*(str(Path(part).resolve()) for part in command), 'sandbox'])
        self.assertEqual(args[len(command) + 1:-4], config)
        self.assertEqual(args[-4:-1], ['--', '/bin/zsh', '-c'])
        self.assertIn(probe, args[-1])
        self.assertIn('>/dev/null 2>&1', args[-1])
        self.assertIn(isolation.ALLOWED, args[-1])
        self.assertIn(isolation.DENIED, args[-1])
        self.assertNotIn('exec', args)
        run.assert_not_called()
