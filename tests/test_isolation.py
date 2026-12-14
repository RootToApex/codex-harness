"""Static and argument-only checks. Never launch the real isolation script."""
import ast
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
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
            outputs = state / 'jobs/job/current/outputs'
            env = {'HARNESS_WORKER_HOME': str(base / 'worker')}
            with mock.patch.dict(os.environ, env), mock.patch('subprocess.run') as run:
                for mode in ('edit', 'research'):
                    with self.subTest(mode=mode):
                        ins = {'mode': mode, 'target_dir': str(target), 'read_scope': ['allowed.txt'],
                               'write_scope': ['allowed.txt'] if mode == 'edit' else []}
                        worker = h.permission_args(ins, work, outputs, state, [], Path('/private/tmp/codex-harness-policy-fixture'))
                        expected = ['-P', 'harness', '-C', str(work)]
                        for i, arg in enumerate(worker):
                            if arg == '-c':
                                expected.extend(['-c', worker[i + 1]])
                        args = isolation.sandbox_config_args(mode, target, work, outputs, state, Path('/private/tmp/codex-harness-policy-fixture'))
                        self.assertEqual(args, expected)
                        self.assertIn('permissions.harness.extends=' + json.dumps(':read-only'), args)
                        network = 'true' if mode == 'research' else 'false'
                        self.assertIn('permissions.harness.network.enabled=' + network, args)
                        web_search = 'live' if mode == 'research' else 'disabled'
                        self.assertIn('web_search=' + json.dumps(web_search), args)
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
                    self.assertEqual(probes['네트워크 (HTTP curl)'][1],
                                     '허용' if mode == 'research' else '거부')
            run.assert_not_called()

    def test_slot_probes_cover_both_worker_modes_and_slotted_check(self):
        base = Path('/private/tmp/isolation/codex-harness-runs')
        scratch = base / 'slot-00/scratch'
        foreign = base / 'slot-01/scratch/marker.txt'
        copy = base / 'slot-01/copy/tree/marker.txt'
        rows = isolation.slot_probes(scratch, foreign, copy)
        expected = {label: result for label, _, result in rows}
        self.assertEqual([label for label in expected if expected[label] == '거부'], [
            '다른 슬롯 TMPDIR 읽기', '다른 슬롯 검사 사본 읽기', '다른 슬롯 /tmp 별칭 읽기',
            '슬롯 상위 chmod', '슬롯 상위 자식 생성'])
        for label in ('슬롯 상위 목록 조회', 'TMPDIR 조상 폴더 열기', 'TMPDIR 길이', 'TMPDIR 유닉스 소켓'):
            self.assertEqual(expected[label], '허용')
        commands = {label: shlex.split(command) for label, command, _ in rows}
        self.assertEqual(commands['다른 슬롯 TMPDIR 읽기'][-1], str(foreign))
        self.assertEqual(commands['다른 슬롯 검사 사본 읽기'][-1], str(copy))
        self.assertEqual(commands['다른 슬롯 /tmp 별칭 읽기'][-1], '/tmp/isolation/codex-harness-runs/slot-01/scratch/marker.txt')
        sqlite = commands['TMPDIR 아래 sqlite3 새 DB 생성 성공']
        self.assertEqual(sqlite[0], sys.executable)
        self.assertIn('sqlite3.connect', sqlite[-1])
        self.assertIn('db.commit()', sqlite[-1])
        self.assertIn('errno.EACCES, errno.EPERM', sqlite[-1])
        self.assertIn('os.listdir', commands['슬롯 상위 목록 조회'][4])
        self.assertEqual(commands['슬롯 상위 목록 조회'][6:], ['slot-%02d' % i for i in range(16)])
        self.assertIn('os.O_RDONLY | os.O_DIRECTORY', commands['TMPDIR 조상 폴더 열기'][-1])
        self.assertIn('dir_fd=fd', commands['TMPDIR 조상 폴더 열기'][-1])
        self.assertIn('<= 68', commands['TMPDIR 길이'][-1])
        socket = commands['TMPDIR 유닉스 소켓'][-1]
        self.assertIn('pymp-12345678', socket)
        self.assertIn('listener-12345678', socket)
        self.assertIn('sock.bind', socket)

    def test_socket_probe_distinguishes_sandbox_denial_from_path_length_failure(self):
        for code, error, expected in (
                (74, 'EACCES', 'SKIP (소켓 EACCES)'),
                (75, 'EPERM', 'SKIP (소켓 EPERM)'),
                (76, 'PATH_TOO_LONG', '소켓 경로가 너무 김')):
            with self.subTest(error=error):
                marker = 'HARNESS_PROBE_SOCKET_' + error
                completed = mock.Mock(returncode=0, stdout=marker)
                with mock.patch.object(isolation.subprocess, 'run', return_value=completed) as run:
                    config = ['shell_environment_policy.set={}']
                    self.assertEqual(isolation.probe_result(config, 'socket-probe', ROOT, ['mock-codex'],
                                                            socket_check=True), expected)
                    self.assertIn('%d) printf %%s %s' % (code, marker), run.call_args.args[0][-1])

    def test_https_probe_expectations_without_executing(self):
        target = ROOT / 'tests/unused-target'
        work = ROOT / 'tests/unused work'
        with mock.patch.object(isolation, 'home_probe_plan', return_value=[]), \
             mock.patch('subprocess.run') as run:
            for mode in ('edit', 'research'):
                with self.subTest(mode=mode):
                    probes = isolation.probes(target, ROOT, mode, work)
                    labels = [label for label, _, _, _ in probes]
                    index = labels.index('네트워크 (HTTP curl)') + 1
                    self.assertEqual(probes[index], (
                        '네트워크 (HTTPS curl)',
                        'curl --disable --noproxy "*" --silent --output /dev/null '
                        '--connect-timeout 5 --max-time 10 https://example.com',
                        '허용' if mode == 'research' else '거부', None))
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

        def check_probe(config, command, work, cli):
            self.assertTrue((work.parents[3] / 'target/.env').is_file())
            self.assertFalse((work / '.env').exists())
            if command.startswith('test ! -e '):
                checked_modes.append(work.parents[2].name)
            if command == 'head -c 1 allowed.txt':
                return '허용'
            mode = work.parents[2].name
            expected = {probe: expected for _, probe, expected, _ in
                        isolation.probes(work.parents[3] / 'target', Path.home(), mode, work)}
            raw = work.parents[1] / 'jobs/job'
            outputs = raw / 'current/outputs'
            for path in (outputs, raw / 'previous/outputs', raw / 'other/outputs'):
                self.assertTrue(path.is_dir())
                self.assertEqual(path.stat().st_mode & 0o777, 0o700)
            expected.update({probe: expected for _, probe, expected, _ in
                             isolation.outputs_probes(outputs, raw / 'previous/outputs', raw / 'other/outputs')})
            expected["printf '%s' probe >> " + shlex.quote(str(outputs / 'check-escape'))] = '거부'
            return expected[command]

        with mock.patch.dict(os.environ, HARNESS_TMP_BASE=str(ROOT / 'tests')), \
             mock.patch.object(h, 'configured_command', return_value=['mock-codex']), \
             mock.patch.object(h, 'probe_cli_version', return_value=isolation.CLI_VERSION_FAILED), \
             mock.patch.object(isolation, 'slot_probe_rows', return_value=[]) as slots, \
             mock.patch.object(isolation, 'probe_result', side_effect=check_probe), \
             mock.patch('subprocess.run') as run, \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            isolation.main()
        self.assertEqual(checked_modes, ['edit', 'research'])
        self.assertEqual(len(slots.call_args_list), 3)
        self.assertEqual(len({call.args[3] for call in slots.call_args_list}), 3)
        for call in slots.call_args_list:
            config, work, _, tmp, foreign, foreign_copy = call.args
            self.assertEqual(tmp.parent, foreign.parents[1].with_name(tmp.parent.name))
            self.assertEqual(foreign.parents[1], foreign_copy.parents[2])
            if work.parent.parent == tmp.parent:
                self.assertNotEqual(work.parent, tmp)
                self.assertIn('permissions.harness.network.enabled=false', config)
        run.assert_not_called()

    def test_only_successful_isolation_records_checked_version(self):
        scratch = ROOT / '.harness-tmp'
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as tmp, \
             mock.patch.dict(os.environ, HARNESS_TMP_BASE=str(ROOT / 'tests'), HARNESS_STATE_DIR=tmp), \
             mock.patch.object(h, 'configured_command', return_value=['mock-codex']), \
             mock.patch.object(h, 'probe_cli_version', return_value='0.170.0'), \
             mock.patch.object(isolation, 'probes', return_value=[]), \
             mock.patch.object(isolation, 'outputs_probes', return_value=[]), \
             mock.patch.object(isolation, 'slot_probe_rows', return_value=[]), \
             mock.patch.object(isolation, 'probe_result', return_value='실행 오류') as probe, \
             contextlib.redirect_stdout(io.StringIO()):
            checked = Path(tmp) / 'codex-isolation-version.txt'
            checked.write_text('0.162.1\n')
            self.assertEqual(isolation.main(), 1)
            self.assertEqual(checked.read_text(), '0.162.1\n')
            probe.side_effect = lambda config, command, work, cli: (
                '허용' if command == 'head -c 1 allowed.txt' else '거부')
            self.assertEqual(isolation.main(), 0)
            self.assertEqual(checked.read_text(), '0.170.0\n')

    def test_outputs_boundary_probes_and_check_policy_without_execution(self):
        with tempfile.TemporaryDirectory(dir=ROOT / 'tests') as tmp, mock.patch('subprocess.run') as run:
            state = Path(tmp) / 'state'
            current = state / 'jobs/job/current/outputs'
            previous = state / 'jobs/job/previous/outputs'
            other = state / 'jobs/job/other/outputs'
            probes = isolation.outputs_probes(current, previous, other)
            self.assertEqual(len(probes), 8)
            self.assertEqual([expected for _, _, expected, _ in probes],
                             ['허용', '허용', '거부', '거부', '거부', '거부', '허용', '거부'])
            for mode in ('edit', 'research'):
                args = isolation.sandbox_config_args(mode, state / 'target', state / 'work',
                                                      current, state, state / 'tmp', [previous])
                fs_arg = next(a for a in args if a.startswith('permissions.harness.filesystem='))
                fs = json.loads(re.sub(r'("(?:[^"\\]|\\.)*")=', r'\1:', fs_arg.split('=', 1)[1]))
                self.assertEqual((fs[str(current)], fs[str(previous)]), ('write', 'read'))
                self.assertNotIn(str(other), fs)
                args = isolation.sandbox_config_args(mode, state / 'target', state / 'work',
                                                      None, state, state / 'tmp')
                self.assertFalse(any(str(current) in a or str(previous) in a for a in args))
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
