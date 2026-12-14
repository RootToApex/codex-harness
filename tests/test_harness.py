import ast
import configparser
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
import uuid
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import harness as h


class WorkerDeadlineTests(unittest.TestCase):
    def test_spawn_registration_does_not_spend_worker_idle_budget(self):
        clock = mock.Mock(return_value=0)
        def register(_):
            clock.return_value = 10
        cancelled = mock.Mock(side_effect=[False, True])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
                h, 'time', SimpleNamespace(monotonic=clock, sleep=lambda _: None)):
            _, stop = h.run_guarded([sys.executable, '-c', 'import signal; signal.pause()'],
                                     input='', cwd=tmp, env=os.environ, timeout=20, idle_timeout=1,
                                     raw=Path(tmp), on_spawn=register, cancelled=cancelled)
        self.assertEqual(stop, 'cancelled')


class ProcIdentityTests(unittest.TestCase):
    def test_darwin_permission_denied_is_not_our_process(self):
        identity = dict(pid=12345, pgid=12345, birth=[1, 2])
        with contextlib.closing(sqlite3.connect(':memory:')) as db:
            db.executescript('CREATE TABLE jobs(state TEXT, data TEXT); CREATE TABLE runs(data TEXT);')
            db.execute('INSERT INTO jobs VALUES (?, ?)',
                       ('review_ready', json.dumps(dict(supervisor=identity))))
            db.execute('INSERT INTO runs VALUES (?)', (json.dumps(dict(process=identity)),))
            with mock.patch.object(h.sys, 'platform', 'darwin'), \
                    mock.patch.object(h.ctypes, 'CDLL') as library, \
                    mock.patch.object(h.os, 'kill', side_effect=PermissionError):
                library.return_value.proc_pidinfo.return_value = 0
                results = {}
                for name, call, expected in (
                        ('proc_identity', lambda: h.proc_identity(identity['pid']), None),
                        ('same_process', lambda: h.same_process(identity), False),
                        ('migration.busy', lambda: h.migration.busy(db), [])):
                    with self.subTest(name=name):
                        results[name] = call()
                        self.assertEqual(results[name], expected)
                print('PID_EPERM_REGRESSION ' + json.dumps(results, sort_keys=True))


class ReadmeCliTests(unittest.TestCase):
    def test_readme_top_block_commands_parse(self):
        block = (ROOT / 'README.md').read_text().split('```text', 1)[1].split('```', 1)[0]
        replacements = dict(JOB_ID='a' * 32, SHA256='b' * 64, REV='2', EPOCH='3')
        for command in ('START', 'RESUME', 'REVIEW', 'APPLY', 'CANCEL', 'CLOSE', 'HANDOFF', 'TAKE', 'RECOVER'):
            replacements[command + '_ID'] = command.lower() + '-request'
        commands = [shlex.split(line)[2:] for line in block.splitlines()
                    if line.startswith('python3 harness.py ')]
        self.assertTrue(commands)
        for tokens in commands:
            with self.subTest(command=tokens):
                args = h.parse_args([replacements.get(token, token) for token in tokens])
                self.assertEqual(args.command, tokens[0])
        print('README_CLI_PARSE commands=%d' % len(commands))


class HarnessTests(unittest.TestCase):
    def setUp(self):
        from tests import phase3_fixture
        self.addCleanup(phase3_fixture.install(h))
        identity_patch = mock.patch.object(h.lc, 'boot_id', return_value='offline-test-boot')
        identity_patch.start()
        self.addCleanup(identity_patch.stop)
        self.tmp = tempfile.TemporaryDirectory(prefix='harness-test-', dir=os.environ.get('TMPDIR', tempfile.gettempdir()))
        self.base = Path(self.tmp.name).resolve()
        self.target = self.base / 'target'
        self.target.mkdir()
        (self.target / 'doc.txt').write_text('original\n')
        self.state = self.base / 'state'
        self.trace = self.base / 'trace.jsonl'
        self.env = dict(os.environ, CLAUDE_PID=str(os.getpid()), CLAUDE_CODE_SESSION_ID='fixture-session', HARNESS_STATE_DIR=str(self.state),
                        HARNESS_WORKER_HOME=str(self.base / 'worker'),
                        HARNESS_CODEX_CMD=json.dumps([sys.executable, str(ROOT / 'tests/fake_codex.py')]),
                        HARNESS_TMP_BASE=str(self.base), HARNESS_IDLE_TIMEOUT='2', HARNESS_TOTAL_TIMEOUT='5',
                        HARNESS_CONTENT_RULES=str(self.base / 'content-rules.json'),
                        FAKE_CODEX_TRACE=str(self.trace), FAKE_CODEX_SCENARIO='normal', GIT_CEILING_DIRECTORIES=str(self.base),
                        PYTHONDONTWRITEBYTECODE='1')
        for key in ('HARNESS_MAX_WORKERS',):
            self.env.pop(key, None)
        worker = Path(self.env['HARNESS_WORKER_HOME'])
        worker.mkdir()
        (worker / 'AGENTS.md').write_text((ROOT / 'worker_home/AGENTS.md').read_text())
        self.jobs = []
        self.apply_requests = {}
        self.doc = json.loads((ROOT / 'examples/instruction-edit.json').read_text())
        self.doc['model_reason'] = '가짜 CLI로 실행·재개와 검사 기록을 검증하는 오프라인 회귀 시험이다.'
        self.doc.update(target_dir=str(self.target), read_scope=['doc.txt'], write_scope=['doc.txt'], checks=[])
        self.doc['empty_reasons']['checks'] = '가짜 CLI 상태 시험; 별도 검사 없음'

    def tearDown(self):
        for job in self.jobs:
            try:
                self.cli('cancel', job, '--reason', 'test teardown', expect=None)
            except Exception:
                pass
        # Reap our exact recorded processes only; tests never call a real model.
        if self.state.exists():
            with mock.patch.dict(os.environ, self.env, clear=True):
                store = h.Store()
                for job in store.jobs():
                    for ident in (store.run(job['latest_run_id']).get('process'), job.get('supervisor')):
                        try:
                            if h.same_process(ident):
                                os.killpg(ident['pgid'], signal.SIGKILL)
                        except Exception:
                            pass
                store.db.close()
        self.tmp.cleanup()

    def cli(self, *args, expect=0, env=None):
        args = list(args)
        if len(args) > 1 and args[0] == 'apply' and '--request-id' not in args and args[1] in self.apply_requests:
            if self.db_job(args[1])['state'] == 'applied':
                args = list(self.apply_requests[args[1]])
        mutating = args[0] in ('start','resume','cancel','apply','recover-apply','close','handoff','take') or (args[0] == 'result' and '--reviewed' in args)
        if mutating and '--request-id' not in args:
            args += ['--request-id', uuid.uuid4().hex]
        if mutating and args[0] != 'start' and len(args) > 1 and '--expect-revision' not in args:
            try:
                with sqlite3.connect(self.state / 'harness.sqlite3') as db:
                    row = db.execute('SELECT revision,responsible_epoch FROM jobs WHERE job_id=?', (args[1],)).fetchone()
                revision, epoch = row if row else (1,1)
            except sqlite3.Error:
                revision, epoch = 1,1
            args += ['--expect-revision', str(revision)]
            if '--expect-epoch' not in args:
                args += ['--expect-epoch', str(epoch)]
        if len(args) > 1 and args[0] == 'apply' and '--partial' not in args:
            try:
                if self.db_job(args[1])['state'] == 'awaiting_continue':
                    args += ['--partial', '--remaining', 'dropped', '--note', '기존 부분 적용 회귀의 명시 처분']
            except (sqlite3.Error, TypeError):
                pass
        p = subprocess.run([sys.executable, str(ROOT / 'tests/run_session_fixture.py'), 'harness', *args],
                           env=env or self.env, capture_output=True, text=True, timeout=25)
        lines = p.stdout.splitlines()
        self.assertEqual(len(lines), 1, (args, p.stdout, p.stderr))
        value = json.loads(lines[0])
        for key in ('job_id', 'state', 'reason', 'result_path'):
            self.assertIn(key, value)
        if expect is not None:
            self.assertEqual(p.returncode, expect, (args, value, p.stderr))
        if args[0] in ('wait','close','cancel','apply') and p.returncode == 0:
            from tests import phase3_fixture
            with mock.patch.dict(os.environ, env or self.env, clear=True):
                collector = h.Store()
                try:
                    phase3_fixture.collect(collector)
                    if args[0] == 'wait' and value.get('job_id'):
                        value = h.summary(collector, collector.get(value['job_id']))
                finally:
                    collector.db.close()
        if args[0] == 'apply' and p.returncode == 0 and value['state'] == 'applied':
            self.apply_requests[args[1]] = list(args)
        return value

    def start(self, scenario='normal', doc=None):
        self.env['FAKE_CODEX_SCENARIO'] = scenario
        path = self.base / ('instruction-' + str(len(self.jobs)) + '.json')
        path.write_text(json.dumps(doc or self.doc))
        value = self.cli('start', '--instruction', str(path))
        self.jobs.append(value['job_id'])
        return value['job_id']

    def wait(self, job):
        return self.cli('wait', job, '--timeout', '12')

    def db_job(self, job):
        with contextlib.closing(sqlite3.connect(self.state / 'harness.sqlite3')) as db:
            return json.loads(db.execute('select data from jobs where job_id=?', (job,)).fetchone()[0])

    def db_run(self, job):
        with contextlib.closing(sqlite3.connect(self.state / 'harness.sqlite3')) as db:
            return json.loads(db.execute('select data from runs where job_id=? order by sequence desc', (job,)).fetchone()[0])

    def await_worker(self, job):
        end = time.monotonic() + 8
        while time.monotonic() < end:
            run = self.db_run(job)
            if run.get('process') and self.trace.exists():
                return run
            time.sleep(0.03)
        self.fail('worker did not start: ' + str(self.db_job(job)))

    def review(self, job):
        value = self.cli('result', job)
        self.cli('result', job, '--reviewed', value['change_hash'])
        return value['change_hash']

    def harness_check(self, code="from pathlib import Path; print(Path('doc.txt').read_text())", **kw):
        check = dict(id='local', actor='harness', command=[sys.executable, '-c', code],
                     cwd='.', expected='exit 0', required=True)
        check.update(kw)
        self.doc['checks'] = [check]
        return check

    def test_start_and_execution_record_codex_version_without_blocking(self):
        fake = self.base / 'versioned_codex.py'
        fake.write_text(
            'import runpy, sys\n'
            'if sys.argv[1:] == ["--version"]:\n'
            '    print("codex-cli 0.170.0")\n'
            'else:\n'
            '    runpy.run_path(%r, run_name="__main__")\n' % str(ROOT / 'tests/fake_codex.py'))
        self.env['HARNESS_CODEX_CMD'] = json.dumps([sys.executable, str(fake)])
        self.state.mkdir(exist_ok=True)
        (self.state / 'codex-isolation-version.txt').write_text('0.162.1\n')
        path = self.base / 'version-instruction.json'
        h.save_json(path, self.doc)
        started = self.cli('start', '--instruction', str(path))
        job = started['job_id']
        self.jobs.append(job)
        self.assertEqual(started['cli_version'], '0.170.0')
        self.assertIn('점검 0.162.1', started['cli_version_warning'])
        done = self.wait(job)
        self.assertEqual(done['state'], 'review_ready')
        self.assertEqual(self.db_run(job)['cli_version'], '0.170.0')
        facts = h.read_json(Path(done['artifact_paths']['run']) / 'execution.json')
        self.assertEqual(facts['cli_version'], '0.170.0')

    def test_version_probe_timeout_and_invalid_output_are_nonfatal(self):
        command = [sys.executable, str(ROOT / 'tests/fake_codex.py')]
        with mock.patch.object(h.subprocess, 'run', side_effect=subprocess.TimeoutExpired(command, 1)) as run:
            self.assertEqual(h.probe_cli_version(command), '확인 실패')
            self.assertEqual(run.call_args.args[0], command + ['--version'])
            self.assertLessEqual(run.call_args.kwargs['timeout'], 1)
        with mock.patch.object(h.subprocess, 'run', return_value=subprocess.CompletedProcess(
                command, 0, 'unexpected text\n', '')):
            self.assertEqual(h.probe_cli_version(command), '확인 실패')

    def test_legacy_job_without_cli_command_starts_and_resumes(self):
        self.env['FAKE_CODEX_SCENARIO'] = 'question'
        path = self.base / 'legacy-instruction.json'
        h.save_json(path, self.doc)
        with mock.patch.dict(os.environ, self.env, clear=True):
            store = h.Store()
            with contextlib.closing(store.db):
                with mock.patch.object(h, 'spawn_supervisor'), \
                     mock.patch.object(h, 'probe_cli_version', side_effect=RuntimeError('version query failed')):
                    started, code = h.start(store, path)
                self.assertEqual((code, started['state'], started['cli_version']),
                                 (0, 'queued', '확인 실패'))
                job_id = started['job_id']
                self.jobs.append(job_id)
                job = store.get(job_id)
                del job['codex_command']
                run = store.run(job['latest_run_id'])
                del run['cli_version']
                store.put(job)
                store.put_run(run)
                dedup, code = h.start(store, path)
                self.assertEqual((code, dedup['deduplicated'], dedup['cli_version']),
                                 (0, True, '확인 실패'))
                h.spawn_supervisor(store, job)
        first = self.wait(job_id)
        self.assertEqual((first['state'], first['reason']), ('awaiting_input', 'blocking_questions'))
        self.assertEqual(self.db_run(job_id)['cli_version'], '확인 실패')

        answer = self.base / 'legacy-answer.txt'
        answer.write_text('계속 진행')
        self.assertEqual(self.cli('resume', job_id, '--input', str(answer))['state'], 'queued')
        done = self.wait(job_id)
        self.assertEqual((done['state'], done['reason']), ('review_ready', 'completed'))
        run = self.db_run(job_id)
        self.assertEqual(run['cli_version'], '확인 실패')
        self.assertEqual(h.read_json(Path(run['artifact_dir']) / 'execution.json')['cli_version'], '확인 실패')

    def test_invalid_cli_command_skips_version_subprocess(self):
        fallback = [sys.executable, str(ROOT / 'tests/fake_codex.py')]
        with mock.patch.object(h.subprocess, 'run') as run, \
             mock.patch.object(h, 'configured_command', return_value=fallback):
            for command in (None, 'codex', [], ['codex', 1], [''], ['codex\0']):
                with self.subTest(command=command):
                    job = {'codex_command': command}
                    self.assertEqual(h.probe_cli_version(command), '확인 실패')
                    self.assertEqual(h.observe_cli_version(job), '확인 실패')
                    self.assertEqual(h.job_codex_command(job), fallback)
            run.assert_not_called()

    def test_cli_version_record_and_cache_failures_are_nonfatal(self):
        store = mock.Mock(root=self.state)
        store.patch_run.side_effect = RuntimeError('version record write failed')
        with mock.patch.object(h, 'probe_cli_version', return_value='0.170.0'), \
             mock.patch.object(h, 'atomic_bytes', side_effect=RuntimeError('version cache write failed')):
            version = h.record_run_cli_version(store, {'codex_command': ['fake-codex']},
                                               'run-id', env={}, cwd=self.base)
        self.assertEqual(version, '확인 실패')
        self.assertEqual(store.patch_run.call_args_list, [
            mock.call('run-id', cli_version='0.170.0'),
            mock.call('run-id', cli_version='확인 실패'),
        ])

    def test_harness_check_pass_apply_and_cleanup(self):
        check = self.harness_check()
        job = self.start()
        result = self.wait(job)
        self.assertEqual((result['state'], result['reason']), ('review_ready', 'completed'))
        record = result['verification'][0]
        self.assertEqual(record['actor'], 'harness')
        self.assertEqual(record['command'], check['command'])
        self.assertEqual(record['change_hash'], result['change_hash'])
        self.assertTrue(record['passed'])
        self.assertEqual(record['exit_code'], 0)
        self.assertLessEqual(record['started'], record['ended'])
        self.assertEqual(Path(record['stdout_path']).read_text(), 'changed\n\n')
        self.assertIn(self.state / 'jobs' / job, Path(record['stdout_path']).parents)
        self.assertTrue(Path(record['stderr_path']).exists())
        self.assertFalse(Path(record['cwd']).exists())
        self.assertFalse((self.state / 'work' / job).exists())
        sandbox_traces = [entry for entry in
                          (json.loads(line) for line in self.trace.read_text().splitlines())
                          if entry['args'][0] == 'sandbox']
        # A Python check is followed by a separate interpreter diagnostic.
        # Find the declared check, without assuming it is the final call.
        check_traces = [entry for entry in sandbox_traces
                        if entry['args'][-len(check['command']):] == check['command']]
        self.assertEqual(len(check_traces), 1, sandbox_traces)
        trace = check_traces[0]
        diagnostic_command = record['interpreter_diagnostic']['command']
        diagnostic_traces = [entry for entry in sandbox_traces
                             if entry['args'][-len(diagnostic_command):] == diagnostic_command]
        self.assertEqual(len(diagnostic_traces), 1, sandbox_traces)
        self.assertEqual(len(sandbox_traces), 2)
        self.assertEqual(trace['args'][0], 'sandbox')
        self.assertEqual(trace['cwd'], record['cwd'])
        self.assertEqual(trace['args'][-len(check['command']):], check['command'])
        self.assertEqual(trace['args'][trace['args'].index('--') + 1], sys.executable)
        self.assertIn('permissions.harness.network.enabled=false', trace['args'])
        self.assertIn('default_permissions="harness"', trace['args'])
        self.assertEqual(record['environment']['mode'], 'edit')
        permissions = json.loads((Path(result['artifact_paths']['run']) / 'permissions.json').read_text())['args']
        configs = [v for i, a in enumerate(permissions) if a == '-c' for v in (a, permissions[i+1])]
        self.assertNotEqual(trace['args'][1:trace['args'].index('--')], configs)
        self.assertFalse(Path(record['temporary_dir']).exists())
        self.cli('apply', job, '--reviewed-hash', self.review(job))
        self.assertEqual((self.target / 'doc.txt').read_text(), 'changed\n')

    def test_harness_check_failure_and_startup_error(self):
        self.harness_check("import sys; print('bad'); sys.exit(3)")
        for scenario in ('normal', 'sandbox_error', 'partial'):
            with self.subTest(scenario=scenario):
                self.doc['title'] = scenario
                job = self.start(scenario)
                result = self.wait(job)
                self.assertEqual((result['state'], result['reason']), ('awaiting_continue', 'partial' if scenario == 'partial' else 'checks_failed'))
                record = result['verification'][0]
                self.assertFalse(record['passed'])
                self.assertEqual(record['exit_code'], 125 if scenario == 'sandbox_error' else 3)
                if scenario == 'sandbox_error':
                    self.assertTrue(record['error'])
                self.assertTrue(Path(result['artifact_paths']['bundle']).exists())
                self.assertTrue(Path(record['stderr_path']).exists())
                self.assertTrue((self.state / 'work' / job).exists())
                self.cli('apply', job, '--reviewed-hash', self.review(job), expect=4)

    def test_check_exit_124_is_a_completed_failure(self):
        self.harness_check('raise SystemExit(124)')
        record = self.wait(self.start())['verification'][0]
        self.assertEqual(record['exit_code'], 124)
        self.assertFalse(record['passed'])
        self.assertNotIn('error', record)

    def test_harness_check_timeout_reaps_group(self):
        from tests.phase3_fixture import CHECK_READY
        self.env['HARNESS_CHECK_TIMEOUT'] = '0.3'
        self.harness_check("import signal,subprocess,sys; "
                           "p=subprocess.Popen([sys.executable,'-c','import signal; signal.pause()']); "
                           "print(p.pid,flush=True); " + CHECK_READY + "; signal.pause()")
        job = self.start('check_timeout_after_ready')
        result = self.wait(job)
        record = result['verification'][0]
        self.assertEqual(result['reason'], 'checks_failed')
        self.assertFalse(record['passed'])
        self.assertEqual(record['error'], 'timeout')
        self.assertIsNone(h.proc_identity(int(Path(record['stdout_path']).read_text())))
        self.cli('apply', job, '--reviewed-hash', self.review(job), expect=4)

    def test_harness_check_research_rejected(self):
        self.harness_check()
        self.doc.update(mode='research', write_scope=[])
        self.doc['empty_reasons']['write_scope'] = 'research'
        path = self.base / 'research.json'
        path.write_text(json.dumps(self.doc))
        self.cli('start', '--instruction', str(path), expect=2)
        self.assertFalse(self.trace.exists())

    def test_harness_check_script_requires_interpreter(self):
        self.harness_check(command=['check.sh'])
        path = self.base / 'script-check.json'
        path.write_text(json.dumps(self.doc))
        result = self.cli('start', '--instruction', str(path), expect=2)
        self.assertIn('해석기', result['reason'])
        self.assertFalse(self.trace.exists())

    def test_harness_check_partial_apply(self):
        self.harness_check()
        job = self.start('partial')
        result = self.wait(job)
        self.assertEqual(result['state'], 'awaiting_continue')
        self.assertEqual(result['verification'][0]['change_hash'], result['change_hash'])
        self.cli('apply', job, '--reviewed-hash', self.review(job))
        self.assertFalse((self.state / 'work' / job).exists())

    def test_harness_check_missing_failed_or_wrong_hash_rejected(self):
        self.harness_check()
        for corruption in ('missing', 'hash', 'failed'):
            job = self.start()
            self.wait(job)
            fingerprint = self.review(job)
            data = self.db_job(job)
            if corruption == 'missing':
                data['verification'] = []
            elif corruption == 'hash':
                data['verification'][0]['change_hash'] = 'wrong'
            else:
                data['verification'][0]['passed'] = False
            with contextlib.closing(sqlite3.connect(self.state / 'harness.sqlite3')) as db:
                db.execute('update jobs set data=? where job_id=?', (json.dumps(data), job))
                db.commit()
            self.cli('apply', job, '--reviewed-hash', fingerprint, expect=4)

    def test_harness_checks_order_cwd_and_escape(self):
        (self.target / 'sub').mkdir()
        (self.target / 'sub/input.txt').write_text('input')
        self.doc['read_scope'].append('sub')
        self.harness_check("from pathlib import Path; print(Path('input.txt').read_text())", cwd='sub')
        self.doc['checks'].append(dict(self.doc['checks'][0], id='second'))
        job = self.start()
        result = self.wait(job)
        self.assertEqual([r['id'] for r in result['verification']], ['local', 'second'])
        self.assertTrue(all(r['passed'] for r in result['verification']))
        self.assertEqual(Path(result['verification'][0]['stdout_path']).read_text(), 'input\n')
        self.doc['checks'][0]['cwd'] = '../escape'
        path = self.base / 'escape.json'
        path.write_text(json.dumps(self.doc))
        self.cli('start', '--instruction', str(path), expect=4)

    def test_new_start_does_not_store_work_baseline(self):
        job=self.start()
        self.assertEqual(self.wait(job)['state'],'review_ready')
        data=self.db_job(job)
        self.assertNotIn('work_baseline',list(data))
        self.assertTrue(Path(data['baseline_path']).is_file())

    def test_normal_completion_and_immediate_cleanup(self):
        job = self.start()
        value = self.wait(job)
        self.assertEqual(value['state'], 'review_ready', value)
        self.assertEqual(value['reason'], 'completed')
        self.assertTrue(value['cleanup']['ok'])
        self.assertFalse((self.state / 'work' / job).exists())
        self.assertEqual((self.target / 'doc.txt').read_text(), 'original\n')
        self.assertEqual(self.db_job(job)['actual_changes'], ['doc.txt'])
        self.assertEqual(value['usage']['values'], {'input_tokens': 10, 'cached_input_tokens': 3, 'output_tokens': 2})
        self.assertNotIn('cache_write_input_tokens', value['usage']['values'])
        facts = json.loads((Path(value['artifact_paths']['run']) / 'execution.json').read_text())
        self.assertEqual(facts['exit_code'], 0)
        self.assertIn('turn.completed', facts['events'])
        self.assertEqual(facts['actual_changes'], ['doc.txt'])
        self.assertTrue((Path(value['artifact_paths']['run']) / 'manifest.json').is_file())
        with contextlib.closing(sqlite3.connect(self.state / 'harness.sqlite3')) as db:
            tables = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
            self.assertEqual(tables, {'jobs', 'runs', 'requests', 'ops', 'apply_attempts', 'meta', 'resources', 'instances', 'instance_meta', 'waiters', 'reconcile_cursor', 'reconcile_failures', 'remote_jobs', 'remote_requests', 'remote_fences'})

    def test_question_then_resume_exact_thread(self):
        job = self.start('question')
        first = self.wait(job)
        self.assertEqual(first['state'], 'awaiting_input', first)
        self.assertTrue((self.state / 'work' / job / 'tree').is_dir())
        answer = self.base / 'answer.txt'
        answer.write_text('예, 진행합니다')
        self.cli('resume', job, '--input', str(answer))
        second = self.wait(job)
        self.assertEqual(second['state'], 'review_ready', second)
        self.assertEqual(first['thread_id'], second['thread_id'])
        self.assertNotEqual(first['run_id'], second['run_id'])
        records = [json.loads(x) for x in self.trace.read_text().splitlines()]
        args = records[-1]['args']
        self.assertEqual(args[args.index('resume') + 1], first['thread_id'])
        self.assertNotIn('-C', args)
        self.assertFalse(any(arg.startswith('cwd=') for arg in args))
        self.assertTrue(records[-1]['prompt'].endswith('예, 진행합니다'))
        self.assertIn('보고 v2', records[-1]['prompt'])
        self.assertFalse((self.state / 'work' / job).exists())

    def test_resume_and_cleanup_legacy_folder_records_with_an_old_device(self):
        job = self.start('question')
        first = self.wait(job)
        self.assertEqual(first['state'], 'awaiting_input', first)
        target_info = self.target.stat()
        owner = self.state / 'work' / job
        owner_info = owner.stat()
        identity = dict(path=str(owner), device=owner_info.st_dev + 1, inode=owner_info.st_ino)
        with mock.patch.dict(os.environ, self.env, clear=True):
            with contextlib.closing(h.Store().db) as db:
                db.execute("UPDATE jobs SET data=json_set(data,'$.target_identity',json(?)) WHERE job_id=?",
                           (json.dumps([target_info.st_dev + 1, target_info.st_ino]), job))
                db.execute("UPDATE resources SET identity=? WHERE job_id=? AND kind='workspace'",
                           (json.dumps(identity), job))
        answer = self.base / 'answer.txt'
        answer.write_text('예, 진행합니다')
        self.cli('resume', job, '--input', str(answer))
        second = self.wait(job)
        self.assertEqual(second['state'], 'review_ready', second)
        self.assertEqual(first['thread_id'], second['thread_id'])
        self.assertFalse(owner.exists())

    def test_partial_review_apply_cleanup_and_resume_rejected(self):
        job = self.start('partial')
        result = self.wait(job)
        self.assertEqual((result['state'], result['reason']), ('awaiting_continue', 'partial'))
        self.assertEqual(result['blocking_questions'], [])
        self.assertTrue(result['scope_check']['ok'])
        bundle = Path(result['artifact_paths']['bundle'])
        saved = bundle.read_bytes()
        self.assertTrue((self.state / 'work' / job / 'tree').is_dir())
        self.cli('result', job, '--reviewed', 'wrong', expect=4)
        self.cli('apply', job, '--reviewed-hash', result['change_hash'], expect=4)
        fingerprint = self.review(job)
        self.assertEqual(self.db_job(job)['state'], 'awaiting_continue')
        applied = self.cli('apply', job, '--reviewed-hash', fingerprint)
        self.assertEqual(applied['state'], 'applied')
        self.assertEqual(self.db_job(job)['cleanup'], {'ok': True, 'retained': False})
        self.assertEqual((self.target / 'doc.txt').read_text(), 'changed\n')
        self.assertFalse((self.state / 'work' / job).exists())
        self.assertEqual(bundle.read_bytes(), saved)
        self.cli('apply', job, '--reviewed-hash', fingerprint)
        answer = self.base / 'answer.txt'
        answer.write_text('continue')
        rejected = self.cli('resume', job, '--input', str(answer), expect=2)
        self.assertIn('이어서 할 수 없는 상태', rejected['reason'])
        self.assertEqual(self.db_job(job)['state'], 'applied')
        self.assertEqual(len(self.trace.read_text().splitlines()), 1)

    def test_superseded_close_identifies_successor_and_requires_parent(self):
        job = self.start()
        self.assertEqual(self.wait(job)['state'], 'review_ready')
        missing_id = 'f' * 32
        missing = self.cli('close', job, '--outcome', 'superseded', '--successor', missing_id, expect=2)
        self.assertEqual((missing['job_id'], missing['state']), (job, 'review_ready'))
        self.assertIn('후속 작업', missing['reason'])
        self.assertIn(missing_id, missing['reason'])

        unlinked = self.start(doc=dict(self.doc, title='연결되지 않은 작업'))
        self.wait(unlinked)
        rejected = self.cli('close', job, '--outcome', 'superseded', '--successor', unlinked, expect=2)
        self.assertIn('새 작업 지시서', rejected['reason'])
        self.assertIn('parent_job_id', rejected['reason'])
        linked = self.start(doc=dict(self.doc, title='연결된 후속 작업', parent_job_id=job))
        self.wait(linked)
        closed = self.cli('close', job, '--outcome', 'superseded', '--successor', linked)
        self.assertEqual(closed['state'], 'closed')
        self.assertEqual(self.db_job(job)['outcome'], 'superseded')

    def test_resume_rejection_suggests_commands_for_review_ready(self):
        job = self.start()
        self.assertEqual(self.wait(job)['state'], 'review_ready')
        answer = self.base / 'answer.txt'
        answer.write_text('이어서 조사합니다', encoding='utf-8')
        rejected = self.cli('resume', job, '--input', str(answer), expect=2)
        self.assertIn('review_ready', rejected['reason'])
        for hint in ('apply JOB --reviewed-hash', 'parent_job_id', 'start --instruction',
                     'close JOB --outcome superseded --successor'):
            self.assertIn(hint, rejected['next'])

    def test_resume_input_requires_answer_file_path(self):
        job = self.start('question')
        self.assertEqual(self.wait(job)['state'], 'awaiting_input')
        for answer in ('이어서 조사해 주세요', str(self.base), 'x' * 1024):
            with self.subTest(answer=answer):
                rejected = self.cli('resume', job, '--input', answer, expect=2)
                self.assertIn('답변 파일 경로', rejected['reason'])
                self.assertNotIn('Errno', rejected['reason'])
                self.assertEqual(self.db_job(job)['state'], 'awaiting_input')

    def test_partial_research_applies_empty_bundle_and_ends(self):
        self.doc.update(mode='research', write_scope=[])
        self.doc['empty_reasons']['write_scope'] = '조사 보고만 작성한다'
        job = self.start('partial')
        result = self.wait(job)
        self.assertEqual((result['state'], result['reason']), ('awaiting_continue', 'partial'))
        bundle = json.loads(Path(result['artifact_paths']['bundle']).read_text())
        self.assertEqual(bundle['entries'], [])
        fingerprint = self.review(job)
        applied = self.cli('apply', job, '--reviewed-hash', fingerprint,
                           '--partial', '--remaining', 'dropped', '--note', '조사 결과 부분 채택')
        self.assertEqual(applied['state'], 'applied')
        self.assertEqual(self.db_job(job)['state'], 'applied')
        self.assertEqual((self.target / 'doc.txt').read_text(), 'original\n')

    def test_close_rejection_suggests_outcomes_and_partial_apply(self):
        job = self.start('partial')
        self.assertEqual(self.wait(job)['state'], 'awaiting_continue')
        rejected = self.cli('close', job, '--outcome', 'accepted', '--note', '부분 채택', expect=2)
        self.assertIn('awaiting_continue', rejected['reason'])
        for hint in ('--outcome rejected', '--outcome superseded', 'result JOB --reviewed',
                     'apply JOB --reviewed-hash', '--partial --remaining', '--note'):
            self.assertIn(hint, rejected['next'])
        self.assertEqual(self.db_job(job)['state'], 'awaiting_continue')

    def test_resume_reason_matches_report(self):
        for scenario, reason in (('partial', 'partial'), ('partial_blocked', 'partial'),
                                 ('partial_extension', 'partial'), ('partial_question', 'partial'),
                                 ('blocked', 'blockers'), ('extension', 'partial')):
            with self.subTest(scenario=scenario):
                self.doc['title'] = scenario
                job = self.start(scenario)
                result = self.wait(job)
                self.assertEqual((result['state'], result['reason']), ('awaiting_continue', reason))
                self.cli('cancel', job, '--reason', 'release slot')

    def test_awaiting_resume_review_rejects_unsafe_bundle(self):
        for corrupt in ('missing', 'tampered', 'scope', 'unpreserved'):
            with self.subTest(corrupt=corrupt):
                job = self.start('partial')
                result = self.wait(job)
                bundle = Path(result['artifact_paths']['bundle'])
                saved = bundle.read_bytes()
                if corrupt == 'missing':
                    bundle.unlink()
                elif corrupt == 'tampered':
                    data = json.loads(saved)
                    data['entries'][0]['after']['mode'] = 0o777
                    bundle.write_text(json.dumps(data))
                else:
                    with contextlib.closing(sqlite3.connect(self.state / 'harness.sqlite3')) as db:
                        data = self.db_job(job)
                        if corrupt == 'scope':
                            data['scope_check']['ok'] = False
                        else:
                            data['preservation']['ok'] = False
                        db.execute('update jobs set data=? where job_id=?', (json.dumps(data), job))
                        db.commit()
                self.cli('result', job, '--reviewed', result['change_hash'], expect=4)
                self.assertIsNone(self.db_job(job).get('reviewed_hash'))
                self.assertEqual((self.target / 'doc.txt').read_text(), 'original\n')
                bundle.write_bytes(saved)
                self.cli('cancel', job, '--reason', 'release slot')

    def test_partial_apply_still_requires_external_verification(self):
        check = {'id': 'required', 'command': ['python3', '-c', 'print(1)'], 'cwd': '.',
                 'expected': '0', 'required': True, 'actor': 'hub'}
        self.doc['checks'] = [check]
        job = self.start('partial')
        self.wait(job)
        fingerprint = self.review(job)
        result = self.cli('apply', job, '--reviewed-hash', fingerprint, expect=4)
        self.assertIn('필수 검증 미충족', result['reason'])
        self.assertEqual(result['state'], 'awaiting_continue')
        self.assertTrue((self.state / 'work' / job / 'tree').is_dir())
        self.assertEqual((self.target / 'doc.txt').read_text(), 'original\n')
        evidence = self.base / 'evidence.json'
        evidence.write_text(json.dumps({'job_id': job, 'change_hash': fingerprint, 'checks': [
            {'id': check['id'], 'actor': 'hub', 'source': 'offline fixture',
             'environment': 'test', 'command': check['command'], 'exit_code': 0, 'passed': True}]}))
        applied = self.cli('apply', job, '--reviewed-hash', fingerprint, '--verification', str(evidence))
        self.assertEqual(applied['state'], 'applied')

    def test_idle_timeout_partial_preserved(self):
        self.env['HARNESS_IDLE_TIMEOUT'] = '0.25'
        job = self.start('idle_ready')
        result = self.wait(job)
        self.assertEqual(result['state'], 'awaiting_continue', result)
        self.assertEqual(result['reason'], 'idle_timeout')
        self.assertTrue(Path(result['artifact_paths']['bundle']).is_file())
        self.assertIsNone(h.proc_identity(self.db_run(job)['process']['pid']))

    def test_total_timeout_distinct(self):
        self.env['HARNESS_TOTAL_TIMEOUT'] = '0.35'
        result = self.wait(self.start('total'))
        self.assertEqual(result['reason'], 'total_timeout', result)

    def test_cancel_process_group_and_cleanup(self):
        job = self.start('child')
        run = self.await_worker(job)
        child_file = self.state / 'work' / job / 'tree/.harness-tmp/child.pid'
        for _ in range(100):
            if child_file.exists():
                break
            time.sleep(0.02)
        child = int(child_file.read_text())
        result = self.cli('cancel', job, '--reason', '운영자 중지')
        self.assertIn(result['state'], ('running', 'cancelled'))
        result = self.wait(job)
        self.assertEqual(result['state'], 'cancelled')
        self.assertFalse((self.state / 'work' / job).exists())
        self.assertIsNone(h.proc_identity(run['process']['pid']))
        self.assertIsNone(h.proc_identity(child))
        self.assertTrue(Path(result['artifact_paths']['bundle']).is_file())

    def test_usage_limit(self):
        result = self.wait(self.start('limit'))
        self.assertEqual((result['state'], result['reason']), ('awaiting_continue', 'usage_limit'))

    def test_503_structured_code_overrides_quota_text(self):
        result = self.wait(self.start('503'))
        self.assertEqual((result['state'], result['reason']), ('awaiting_continue', 'transient_error'))
        self.assertEqual(h.classify_errors([], 'HTTP 503: quota gateway unavailable'), 'transient_error')
        self.assertFalse(h.is_usage_limit('1,429,000 tokens'))

    def test_bad_report(self):
        result = self.wait(self.start('bad_report'))
        self.assertEqual((result['state'], result['reason']), ('awaiting_continue', 'report_contract'), result)
        self.assertEqual(result['state'], 'awaiting_continue')
        self.assertTrue((self.state / 'work' / result['job_id']).exists())
        self.assertEqual((Path(result['artifact_paths']['run']) / 'report.json').read_text(), '{broken')

    def test_completion_requires_all_three_evidence(self):
        for scenario in ('no_report', 'no_completed', 'bad_jsonl'):
            with self.subTest(scenario=scenario):
                self.doc['title'] = scenario
                result = self.wait(self.start(scenario))
                self.assertEqual(result['state'], 'awaiting_continue' if scenario == 'no_report' else 'failed', result)
                self.assertIn(result['reason'], ('missing_completion_evidence', 'jsonl_format_error', 'report_contract'))

    def test_scope_violation_not_silently_filtered(self):
        job = self.start('scope')
        result = self.wait(job)
        self.assertEqual(result['reason'], 'scope_violation')
        self.assertIn('outside.txt', self.db_job(job)['actual_changes'])
        self.cli('apply', job, '--reviewed-hash', result['change_hash'], expect=4)
        self.assertFalse((self.target / 'outside.txt').exists())
        self.assertFalse((self.state / 'work' / job).exists())

    def test_non_git_apply_and_repeat(self):
        job = self.start()
        self.wait(job)
        fingerprint = self.review(job)
        result = self.cli('apply', job, '--reviewed-hash', fingerprint)
        self.assertEqual(result['state'], 'applied')
        self.assertEqual((self.target / 'doc.txt').read_text(), 'changed\n')
        self.cli('apply', job, '--reviewed-hash', fingerprint)
        (self.target / 'doc.txt').write_text('later')
        self.cli('apply', job, '--reviewed-hash', fingerprint, '--request-id', uuid.uuid4().hex, expect=4)

    def test_git_dirty_and_untracked_apply_index_untouched(self):
        def git(*args):
            p = subprocess.run(['git', '-C', str(self.target), *args], capture_output=True, text=True, env=h.model_cli_env())
            self.assertEqual(p.returncode, 0, p.stderr)
            return p.stdout
        git('init', '-q')
        git('add', 'doc.txt')
        # Fixture history only: the implementation never commits user work.
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'fixture')
        (self.target / 'doc.txt').write_text('staged\n')
        git('add', 'doc.txt')
        (self.target / 'doc.txt').write_text('dirty\n')
        (self.target / 'untracked.txt').write_text('keep\n')
        self.doc['read_scope'].append('untracked.txt')
        index = (self.target / '.git/index').read_bytes()
        job = self.start()
        result = self.wait(job)
        self.assertEqual(result['state'], 'review_ready', result)
        bundle = json.loads(Path(result['artifact_paths']['bundle']).read_text())
        import base64
        self.assertEqual(base64.b64decode(bundle['entries'][0]['before']['content']), b'dirty\n')
        fingerprint = self.review(job)
        self.cli('apply', job, '--reviewed-hash', fingerprint)
        self.assertEqual((self.target / '.git/index').read_bytes(), index)
        self.assertEqual((self.target / 'untracked.txt').read_text(), 'keep\n')
        self.assertEqual(len([x for x in git('worktree', 'list', '--porcelain').splitlines() if x.startswith('worktree ')]), 1)

    def test_binary_new_delete_and_modes(self):
        (self.target / 'data.bin').write_bytes(b'old\x00')
        (self.target / 'remove.txt').write_text('remove')
        self.doc['read_scope'] = self.doc['write_scope'] = ['doc.txt', 'data.bin', 'remove.txt', 'new.txt']
        job = self.start('binary')
        self.wait(job)
        self.cli('apply', job, '--reviewed-hash', self.review(job))
        self.assertEqual((self.target / 'data.bin').read_bytes(), bytes(range(256)))
        self.assertEqual((self.target / 'new.txt').read_bytes(), b'\x00\xff\x01')
        self.assertFalse((self.target / 'remove.txt').exists())
        self.assertEqual((self.target / 'doc.txt').stat().st_mode & 0o777, 0o755)

    def nested_file_target(self, use_git):
        target = self.base / ('git-nested' if use_git else 'plain-nested')
        if use_git:
            # Reuse fixture history without creating commits or checking out repo files.
            result = subprocess.run(['git', 'clone', '--shared', '--no-checkout', '--',
                                     str(ROOT), str(target)], env=self.env,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            target.mkdir()
        (target / 'doc.txt').write_text('original\n')
        doc = dict(self.doc, target_dir=str(target),
                   write_scope=['doc.txt', 'new-area//deep/./report.txt', 'empty/deep/unused.txt'])
        return target, doc

    def apply_nested_file(self, job, target):
        result = self.cli('result', job)
        self.assertEqual(result['state'], 'review_ready', result)
        self.assertTrue(result['scope_check']['ok'], result)
        bundle = json.loads(Path(result['artifact_paths']['bundle']).read_text())
        entries = {entry['path']: entry for entry in bundle['entries']}
        self.assertEqual(set(entries), {'doc.txt', 'new-area/deep/report.txt'})
        self.assertIsNone(entries['new-area/deep/report.txt']['before'])
        self.assertEqual(entries['new-area/deep/report.txt']['after']['kind'], 'file')
        self.assertFalse((target / 'new-area').exists())
        self.assertFalse((target / 'empty').exists())
        fingerprint = self.review(job)
        self.cli('apply', job, '--reviewed-hash', fingerprint)
        self.assertEqual((target / 'new-area/deep/report.txt').read_text(), 'new file\n')
        self.assertFalse((target / 'empty').exists())
        self.cli('apply', job, '--reviewed-hash', fingerprint)

    def test_missing_file_parents_start_and_apply_git_and_non_git(self):
        for use_git in (False, True):
            with self.subTest(git=use_git):
                target, doc = self.nested_file_target(use_git)
                job = self.start('nested', doc)
                result = self.wait(job)
                self.assertEqual(result['state'], 'review_ready', result)
                record = json.loads(self.trace.read_text().splitlines()[-1])
                # File permission remains exact; no parent write grant is added.
                work = Path(record['cwd'])
                fs_arg = next(x for x in record['args'] if x.startswith('permissions.harness.filesystem='))
                self.assertIn(h.toml(str(work / 'new-area/deep/report.txt')) + '="write"', fs_arg)
                for parent in ('new-area', 'new-area/deep'):
                    self.assertNotIn(h.toml(str(work / parent)) + '=', fs_arg)
                self.apply_nested_file(job, target)

    def test_missing_file_parents_resume_legacy_job_and_apply_git_and_non_git(self):
        for use_git in (False, True):
            with self.subTest(git=use_git):
                target, doc = self.nested_file_target(use_git)
                job = self.start('nested_question', doc)
                first = self.wait(job)
                self.assertEqual(first['state'], 'awaiting_input', first)
                work = Path(self.db_job(job)['work_dir'])
                # Reproduce an old awaiting_resume workspace with no prepared parents.
                import shutil
                for name in ('new-area', 'empty'):
                    if (work / name).exists():
                        shutil.rmtree(work / name)
                checkpoint = self.db_job(job)['checkpoint_hash']
                self.assertEqual(h.digest(h.canonical(h.snapshot(work))), checkpoint)
                answer = self.base / 'answer.txt'
                answer.write_text('계속 진행')
                self.cli('resume', job, '--input', str(answer))
                second = self.wait(job)
                self.assertEqual(second['thread_id'], first['thread_id'])
                self.apply_nested_file(job, target)

    def test_empty_prepared_parents_not_applied(self):
        self.doc['write_scope'] = ['empty/deep/unused.txt']
        job = self.start('no_changes')
        result = self.wait(job)
        self.assertEqual(result['state'], 'review_ready', result)
        bundle = json.loads(Path(result['artifact_paths']['bundle']).read_text())
        self.assertEqual(bundle['entries'], [])
        self.cli('apply', job, '--reviewed-hash', self.review(job))
        self.assertFalse((self.target / 'empty').exists())

    def test_write_parents_reject_escape_links_and_file_parent(self):
        work = self.base / 'private-tree'
        work.mkdir()
        outside = self.base / 'outside-tree'
        outside.mkdir()
        (work / 'link').symlink_to(outside, target_is_directory=True)
        (work / 'broken').symlink_to(outside / 'missing', target_is_directory=True)
        (work / 'file').write_text('keep')
        for rel in ('../outside-tree/new/file.txt', str(outside / 'new/file.txt'),
                    'link/new/file.txt', 'broken/new/file.txt', 'file/new/file.txt'):
            with self.subTest(path=rel), self.assertRaises(h.HarnessError) as error:
                h.prepare_write_parents(work, {'write_scope': [rel]})
            self.assertEqual(error.exception.code, 4)
        linked_root = self.base / 'linked-tree'
        linked_root.symlink_to(work, target_is_directory=True)
        with self.assertRaises(h.HarnessError):
            h.prepare_write_parents(linked_root, {'write_scope': ['new/file.txt']})
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((work / 'new').exists())
        self.assertEqual((work / 'file').read_text(), 'keep')

    def test_write_parents_normalized_idempotent_and_empty_directories_ignored(self):
        work = self.base / 'private-tree'
        work.mkdir()
        ins = {'write_scope': ['new//deep/./file.txt', 'other/unused.txt', '.']}
        for _ in range(2):
            h.prepare_write_parents(work, ins)
        self.assertTrue((work / 'new/deep').is_dir())
        self.assertTrue((work / 'other').is_dir())
        self.assertFalse((work / 'new/deep/file.txt').exists())
        self.assertEqual(h.snapshot(work), {})

    def test_write_parents_reject_parent_link_swap_during_creation(self):
        work = self.base / 'private-tree'
        work.mkdir()
        outside = self.base / 'outside-tree'
        outside.mkdir()
        mkdir = os.mkdir
        def swap_parent(path, *args, **kwargs):
            if path == 'new':
                (work / 'new').symlink_to(outside, target_is_directory=True)
            return mkdir(path, *args, **kwargs)
        with mock.patch.object(h.os, 'mkdir', side_effect=swap_parent):
            with self.assertRaises(h.HarnessError):
                h.prepare_write_parents(work, {'write_scope': ['new/deep/file.txt']})
        self.assertEqual(list(outside.iterdir()), [])

    def test_original_conflict_preflight_no_partial_apply(self):
        job = self.start()
        self.wait(job)
        fingerprint = self.review(job)
        (self.target / 'doc.txt').write_text('external change\n')
        result = self.cli('apply', job, '--reviewed-hash', fingerprint, expect=4)
        self.assertIn('충돌', result['reason'])
        self.assertEqual((self.target / 'doc.txt').read_text(), 'external change\n')

    def test_review_hash_and_bundle_tampering(self):
        job = self.start()
        result = self.wait(job)
        self.cli('apply', job, '--reviewed-hash', result['change_hash'], expect=4)
        self.cli('result', job, '--reviewed', 'bad', expect=4)
        fingerprint = self.review(job)
        bundle = Path(result['artifact_paths']['bundle'])
        value = json.loads(bundle.read_text())
        value['entries'][0]['after']['mode'] = 0o777
        bundle.write_text(json.dumps(value))
        self.cli('apply', job, '--reviewed-hash', fingerprint, expect=4)
        self.assertEqual((self.target / 'doc.txt').read_text(), 'original\n')

    def test_wait_timeout_does_not_cancel(self):
        job = self.start('idle')
        self.await_worker(job)
        result = self.cli('wait', job, '--timeout', '0.15', expect=3)
        self.assertEqual(result['state'], 'running')
        self.assertIn('아직 실행 중', result['reason'])
        self.assertTrue(h.same_process(self.db_run(job)['process']))

    def test_wait_missing_supervisor_and_orphan_recovery(self):
        job = self.start('idle')
        run = self.await_worker(job)
        os.kill(self.db_job(job)['supervisor']['pid'], signal.SIGKILL)
        self.cli('wait', job, '--timeout', '2', expect=1)
        # Starting another job only wakes the collector; it cannot recover this run.
        self.doc['title'] = 'second'
        second = self.start()
        self.assertEqual(self.db_job(job)['state'],'running')
        from tests.phase3_fixture import collect
        with mock.patch.dict(os.environ,self.env,clear=True):
            store=h.Store()
            try: collect(store)
            finally: store.db.close()
        self.assertIsNone(h.proc_identity(run['process']['pid']))
        result = self.cli('result', job)
        self.assertEqual((result['state'],result['reason']),('awaiting_continue','supervisor_lost'))
        self.assertTrue(Path(result['artifact_paths']['bundle']).is_file())
        self.assertTrue((self.state/'work'/job).exists())
        self.cli('close',job,'--outcome','rejected','--note','회수 뒤 처분')
        self.assertFalse((self.state/'work'/job).exists())
        self.wait(second)

    def test_queue_capacity_awaiting_input_releases_slot(self):
        self.env['HARNESS_MAX_WORKERS'] = '1'
        first = self.start('question')
        self.assertEqual(self.wait(first)['state'], 'awaiting_input')
        self.doc['title'] = 'second'
        second = self.start()
        self.assertEqual(self.wait(second)['state'], 'review_ready')
        self.assertTrue((self.state / 'work' / first).exists())

    def test_duplicate_start_is_single_job_and_run(self):
        self.env['FAKE_CODEX_SCENARIO'] = 'idle'
        path = self.base / 'same.json'
        path.write_text(json.dumps(self.doc))
        procs = [subprocess.Popen([sys.executable, str(ROOT / 'tests/run_session_fixture.py'), 'harness', 'start', '--instruction', str(path), '--request-id', uuid.uuid4().hex],
                                 env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
        values = [json.loads(p.communicate(timeout=15)[0]) for p in procs]
        ids = {v['job_id'] for v in values}
        self.jobs.extend(ids)
        self.assertEqual(len(ids), 1, values)
        self.assertEqual(sum(v.get('deduplicated', False) for v in values), 2)
        job = next(iter(ids))
        self.await_worker(job)
        with contextlib.closing(sqlite3.connect(self.state / 'harness.sqlite3')) as db:
            self.assertEqual(db.execute('select count(*) from runs').fetchone()[0], 1)
        self.assertEqual(len(self.trace.read_text().splitlines()), 1)

    def test_required_external_verification_hash_bound(self):
        check = {'id': 'required', 'command': ['python3', '-c', 'print(1)'], 'cwd': '.',
                 'expected': '0', 'required': True, 'actor': 'hub'}
        self.doc['checks'] = [check]
        job = self.start()
        self.wait(job)
        fingerprint = self.review(job)
        self.cli('apply', job, '--reviewed-hash', fingerprint, expect=4)
        evidence = self.base / 'evidence.json'
        value = {'job_id': job, 'change_hash': 'wrong', 'checks': [{'id': 'required', 'actor': 'hub',
                 'source': 'test log', 'environment': 'offline fixture', 'command': check['command'],
                 'exit_code': 0, 'passed': True}]}
        evidence.write_text(json.dumps(value))
        self.cli('apply', job, '--reviewed-hash', fingerprint, '--verification', str(evidence), expect=4)
        value['change_hash'] = fingerprint
        evidence.write_text(json.dumps(value))
        self.cli('apply', job, '--reviewed-hash', fingerprint, '--verification', str(evidence))

    def test_mcp_overrides_only_project_configs(self):
        home = self.base / 'home'
        target = home / 'projects/target'
        worker = Path(self.env['HARNESS_WORKER_HOME'])
        ignored = {home / '.codex/config.toml': 'personal',
                   worker / 'config.toml': 'worker'}
        for path, name in ignored.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('[mcp_servers.' + name + ']\ncommand="do-not-run"\n')
        for project_servers in (False, True):
            with self.subTest(project_servers=project_servers):
                configs = dict(ignored)
                expected = []
                if project_servers:
                    configs.update({target / '.codex/config.toml': 'project',
                                    target.parent / '.codex/config.toml': 'parent-server'})
                    expected = ['mcp_servers."parent-server".enabled=false',
                                'mcp_servers."project".enabled=false']
                    for path, name in configs.items():
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text('[mcp_servers.' + name + ']\ncommand="do-not-run"\n')
                with mock.patch.dict(os.environ, self.env, clear=True), \
                     mock.patch.object(Path, 'home', return_value=home), \
                     mock.patch.object(Path, 'is_file', autospec=True,
                                       side_effect=lambda path: path in configs):
                    paths = h.config_paths(target)
                    names = h._configured_mcp_names(paths)
                    args = h.permission_args(self.doc, target, self.base / 'outputs',
                                             self.state, names, Path('/private/tmp/codex-harness-policy-fixture'))
                self.assertEqual([arg for arg in args if arg.startswith('mcp_servers.')], expected)
                for path in ignored:
                    self.assertNotIn(path, paths)

    def test_ignored_worker_config_settings_are_passed_as_arguments(self):
        # The worker template uses only scalar JSON-compatible TOML values.
        config = configparser.ConfigParser()
        config.read_string('[worker]\n' + (ROOT / 'worker_home/config.toml').read_text())
        with mock.patch.dict(os.environ, self.env, clear=True):
            args = h.permission_args(self.doc, self.base / 'tree',
                                     self.base / 'outputs', self.state, [], Path('/private/tmp/codex-harness-policy-fixture'))
        self.assertIn('--ignore-user-config', args)
        overrides = dict(args[i + 1].split('=', 1) for i, arg in enumerate(args) if arg == '-c')
        disabled = {args[i + 1] for i, arg in enumerate(args) if arg == '--disable'}
        for key, value in config['worker'].items():
            self.assertEqual(json.loads(overrides[key]), json.loads(value), key)
        for feature, value in config['features'].items():
            self.assertIs(json.loads(value), False, feature)
            self.assertIn(feature, disabled)

    def test_additional_tool_features_disabled_in_new_and_resumed_workers(self):
        # Names verified with codex-cli 0.162.1 features list; no model invocation.
        expected = {'multi_agent', 'multi_agent_v2', 'multi_agent_v2_dynamic_tools',
                    'agent_message_board', 'goals', 'image_generation',
                    'default_mode_request_user_input', 'send_message_to_user_async'}
        listing = (ROOT / 'docs/cli-0.162.1-tool-controls.txt').read_text()
        for feature in expected:
            self.assertRegex(listing, r'(?m)^' + re.escape(feature) + r'\s+(stable|under development)\s+(true|false)$')
        job = self.start('question')
        self.wait(job)
        answer = self.base / 'answer.txt'
        answer.write_text('continue')
        self.cli('resume', job, '--input', str(answer))
        self.wait(job)
        records = [json.loads(line) for line in self.trace.read_text().splitlines()]
        self.assertEqual(len(records), 2)
        for record in records:
            args = record['args']
            disabled = {args[i + 1] for i, arg in enumerate(args) if arg == '--disable'}
            self.assertTrue(expected <= disabled, expected - disabled)

    def test_research_permissions_environment_and_mcp(self):
        config = self.target / '.codex/config.toml'
        config.parent.mkdir()
        config.write_text('[mcp_servers.test_server]\ncommand="do-not-run"\n')
        self.doc.update(mode='research', write_scope=[])
        self.doc['empty_reasons']['write_scope'] = '조사는 대상 파일을 쓰지 않는다. 보고는 마지막 답, 상세는 실행별 산출물 폴더'
        self.env.update(OPENAI_API_KEY='never-pass', AWS_SECRET_ACCESS_KEY='never-pass', SSH_AUTH_SOCK='never-pass', GIT_CONFIG_VALUE_8='never-pass')
        job = self.start()
        result = self.wait(job)
        self.assertEqual(result['state'], 'review_ready', result)
        self.assertEqual(self.db_job(job)['actual_changes'], [])
        record = json.loads(self.trace.read_text().splitlines()[0])
        args = record['args']
        self.assertIn('permissions.harness.extends=":read-only"', args)
        self.assertIn('permissions.harness.network.enabled=true', args)
        self.assertIn('web_search="live"', args)
        self.assertIn('mcp_servers."test_server".enabled=false', args)
        for feature in h.DISABLED_FEATURES:
            self.assertIn(feature, args)
        self.assertNotIn('--ignore-rules', args)
        self.assertNotIn('--sandbox', args)
        self.assertNotIn('OPENAI_API_KEY', record['env'])
        self.assertNotIn('AWS_SECRET_ACCESS_KEY', record['env'])
        self.assertNotIn('SSH_AUTH_SOCK', record['env'])
        self.assertNotIn('GIT_CONFIG_VALUE_8', record['env'])
        self.assertEqual(record['env']['GIT_CONFIG_VALUE_0'], '/dev/null')

    def test_filesystem_defaults_scopes_and_edit_tmpdir(self):
        work = self.base / 'tree'
        outputs = self.state / 'jobs/job/run/outputs'
        report = self.state / 'jobs/job/run/report.json'
        for mode in ('edit', 'research'):
            with mock.patch.dict(os.environ, self.env, clear=True):
                ins = dict(self.doc, mode=mode, write_scope=['doc.txt'] if mode == 'edit' else [])
                args = h.permission_args(ins, work, outputs, self.state, [], Path('/private/tmp/codex-harness-policy-fixture'))
            settings = {}
            for i, arg in enumerate(args):
                if arg == '-c':
                    key, value = args[i + 1].split('=', 1)
                    # Generated inline TOML uses JSON strings; retain Python 3.9 support.
                    settings[key] = json.loads(re.sub(r'("(?:[^"\\]|\\.)*")=', r'\1:', value))
            fs = settings['permissions.harness.filesystem']
            self.assertNotIn('/', fs)
            self.assertEqual(fs['/Users'], 'deny')
            self.assertEqual(fs['/Volumes'], 'deny')
            for system in ('/usr', '/bin', '/sbin', '/System', '/etc', '/private/etc', '/dev/null'):
                self.assertNotIn(system, fs)
            self.assertEqual(fs[str(work)], 'read')
            self.assertEqual(fs[str(work / 'doc.txt')], 'write' if mode == 'edit' else 'read')
            # The CLI writes report.json from the final message; the worker must not.
            self.assertNotIn(str(report), fs)
            self.assertEqual(fs[str(outputs)], 'write')
            self.assertEqual(fs[str(ROOT / 'schemas/report.schema.json')], 'read')
            self.assertEqual(fs[str(self.target)], 'deny')
            self.assertEqual(fs[str(self.state)], 'deny')
            self.assertEqual(fs[str(Path.home() / '.ssh')], 'deny')
            self.assertEqual(fs[str(Path(self.env['HARNESS_WORKER_HOME']) / 'auth.json')], 'deny')
            self.assertEqual(fs[str(work / '.git')], 'deny')
            expected_writes = {str(outputs), '/private/tmp/codex-harness-policy-fixture'}
            if mode == 'edit':
                expected_writes.update((str(work / 'doc.txt'), str(work / '.harness-tmp')))
                self.assertEqual(fs[str(work / '.harness-tmp')], 'write')
                self.assertEqual(settings['shell_environment_policy.set']['TMPDIR'], '/private/tmp/codex-harness-policy-fixture')
            self.assertEqual({path for path, access in fs.items() if access == 'write'}, expected_writes)
            self.assertEqual(settings['permissions.harness.extends'], ':read-only')
            self.assertEqual(settings['permissions.harness.network.enabled'], mode == 'research')
            self.assertEqual(settings['web_search'], 'live' if mode == 'research' else 'disabled')

    def test_detail_outputs_survive_final_report(self):
        # Codex -o overwrites report.json with the final message, so details live in outputs.
        self.doc.update(mode='research', write_scope=[])
        self.doc['empty_reasons']['write_scope'] = '조사는 대상 파일을 쓰지 않는다. 보고는 마지막 답, 상세는 실행별 산출물 폴더'
        job = self.start('detail_output')
        result = self.wait(job)
        self.assertEqual(result['state'], 'review_ready', result)
        raw = Path(result['artifact_paths']['run'])
        outputs = raw / 'outputs'
        self.assertEqual(result['artifact_paths']['outputs'], str(outputs))
        self.assertEqual(json.loads((outputs / 'detail.json').read_text())['findings'], ['상세'] * 100)
        report = json.loads((Path(result['artifact_paths']['run']) / 'report.json').read_text())
        self.assertEqual(report['summary'], '가짜 일꾼 보고')
        self.assertEqual(report['findings'], [str(outputs / 'detail.json')])
        facts = h.read_json(raw / 'execution.json')
        detail = (outputs / 'detail.json').read_bytes()
        self.assertEqual(facts['artifact_paths']['outputs'], str(outputs))
        self.assertEqual(facts['outputs']['files'], [dict(path='detail.json', size=len(detail), sha256=h.digest(detail))])
        self.assertEqual((facts['outputs']['file_count'], facts['outputs']['bytes']), (1, len(detail)))
        self.assertEqual(h.read_json(raw / 'manifest.json')['outputs/detail.json'], h.digest(detail))
        record = json.loads(self.trace.read_text().splitlines()[0])
        self.assertIn(json.dumps(str(outputs), ensure_ascii=False), record['prompt'])
        fs_arg = next(arg for arg in record['args'] if arg.startswith('permissions.harness.filesystem='))
        fs = json.loads(re.sub(r'("(?:[^"\\]|\\.)*")=', r'\1:', fs_arg.split('=', 1)[1]))
        self.assertEqual(fs[str(outputs)], 'write')
        self.assertNotIn(str(Path(result['artifact_paths']['run']) / 'report.json'), fs)

    def test_resume_outputs_are_fresh_and_previous_outputs_read_only(self):
        job = self.start('question')
        first = self.wait(job)
        previous = Path(first['artifact_paths']['outputs'])
        (previous / 'keep.txt').write_text('previous')
        answer = self.base / 'answer.txt'
        answer.write_text('continue')
        self.env['FAKE_CODEX_SCENARIO'] = 'detail_output'
        self.cli('resume', job, '--input', str(answer))
        result = self.wait(job)
        current = Path(result['artifact_paths']['outputs'])
        self.assertNotEqual(previous, current)
        self.assertEqual(current, Path(result['artifact_paths']['run']) / 'outputs')
        self.assertEqual((previous / 'keep.txt').read_text(), 'previous')
        record = json.loads(self.trace.read_text().splitlines()[-1])
        fs_arg = next(arg for arg in record['args'] if arg.startswith('permissions.harness.filesystem='))
        fs = json.loads(re.sub(r'("(?:[^"\\]|\\.)*")=', r'\1:', fs_arg.split('=', 1)[1]))
        self.assertEqual((fs[str(previous)], fs[str(current)]), ('read', 'write'))
        self.assertIn(str(previous), record['prompt'])
        self.assertIn('읽기 전용', record['prompt'])

    def test_outputs_manifest_survives_harness_checks(self):
        self.harness_check()
        job = self.start('detail_output')
        result = self.wait(job)
        self.assertEqual(result['state'], 'review_ready', result)
        raw = Path(result['artifact_paths']['run'])
        self.assertIn('outputs/detail.json', h.read_json(raw / 'manifest.json'))
        self.assertTrue(result['cleanup']['ok'], result)
        for record in (json.loads(line) for line in self.trace.read_text().splitlines()):
            if record['args'][0] == 'sandbox':
                fs_arg = next(arg for arg in record['args'] if arg.startswith('permissions.harness.filesystem='))
                fs = json.loads(re.sub(r'("(?:[^"\\]|\\.)*")=', r'\1:', fs_arg.split('=', 1)[1]))
                self.assertNotIn(str(raw / 'outputs'), fs)

    def test_outputs_violations_are_visible_as_report_errors(self):
        for scenario, marker in (('outputs_bytes', '104857600'), ('outputs_files', '1000'),
                                 ('outputs_link', 'link'), ('outputs_special', 'fifo')):
            with self.subTest(scenario=scenario):
                # Distinct instructions prevent live-job deduplication between scenarios.
                job = self.start(scenario, dict(self.doc, title=self.doc['title'] + ' ' + scenario))
                result = self.wait(job)
                self.assertEqual((result['state'], result['reason']), ('awaiting_continue', 'report_contract'), result)
                self.assertIn(marker, '\n'.join(result['report_errors']))
                raw = Path(result['artifact_paths']['run'])
                facts = h.read_json(raw / 'execution.json')
                self.assertEqual(facts['outputs']['violations'], result['report_errors'])
                self.assertTrue(any((raw / 'outputs').iterdir()))

    def test_filesystem_has_no_globs(self):
        for work in (self.base / 'tree', self.base / 'another tree'):
            for mode in ('edit', 'research'):
                with self.subTest(work=work, mode=mode), \
                     mock.patch.dict(os.environ, self.env, clear=True):
                    ins = dict(self.doc, mode=mode, write_scope=['doc.txt'] if mode == 'edit' else [])
                    args = h.permission_args(ins, work, self.state / 'jobs/job/run/outputs', self.state, [], Path('/private/tmp/codex-harness-policy-fixture'))
                    fs_arg = next(arg for arg in args if arg.startswith('permissions.harness.filesystem='))
                    fs = json.loads(re.sub(r'("(?:[^"\\]|\\.)*")=', r'\1:', fs_arg.split('=', 1)[1]))
                    globs = {path: access for path, access in fs.items() if '*' in path}
                    self.assertEqual(globs, {})

    def test_secret_names_rejected_in_both_scopes(self):
        names = ('.env', '.env.local', 'nested/server.pem', 'nested/server.key',
                 'nested/id_ed25519', '.aws/credentials')
        path = self.base / 'secret-scope.json'
        for field in ('read_scope', 'write_scope'):
            for name in names:
                with self.subTest(field=field, name=name):
                    doc = dict(self.doc, **{field: [name]})
                    path.write_text(json.dumps(doc))
                    with self.assertRaisesRegex(h.HarnessError, '비밀/메타데이터 범위 거부'):
                        h.instruction(path)

    def test_copy_excludes_secrets_in_directory_scope(self):
        for name in ('.env', 'server.key', 'config/server.pem'):
            path = self.target / name
            path.parent.mkdir(exist_ok=True)
            path.write_text('FAKE_SECRET_COPY_SENTINEL')
        job_id = self.start('question')
        self.assertEqual(self.wait(job_id)['state'], 'awaiting_input')
        work = Path(self.db_job(job_id)['work_dir'])
        self.assertTrue((work / 'doc.txt').is_file())
        for name in ('.env', 'server.key', 'config/server.pem'):
            self.assertFalse((work / name).exists())
        job_id = self.start('question', doc=dict(self.doc, read_scope=['config']))
        result = self.wait(job_id)
        self.assertEqual(result['state'], 'awaiting_input')
        self.assertEqual(result['excluded_secrets'], ['config/server.pem'])
        self.assertFalse((Path(self.db_job(job_id)['work_dir']) / 'config/server.pem').exists())

    def test_worker_created_secrets_excluded_from_bundle_and_apply(self):
        names = ('.env', '.env.local', 'nested/server.key', 'nested/server.pem',
                 'nested/id_ed25519', 'nested/.aws')
        doc = dict(self.doc, write_scope=['.'])
        job_id = self.start('secrets', doc=doc)
        result = self.wait(job_id)
        self.assertEqual(result['reason'], 'scope_violation')
        bundle_path = Path(result['artifact_paths']['bundle'])
        bundle = h.read_json(bundle_path)
        self.assertEqual(set(bundle['violations']), set(names))
        self.assertEqual([entry['path'] for entry in bundle['entries']], ['doc.txt'])
        self.assertEqual(self.db_job(job_id)['actual_changes'], ['doc.txt'])
        self.assertNotIn('FAKE_SECRET_WORKER_SENTINEL', bundle_path.read_text())
        patch = bundle_path.with_name('changes.patch').read_text()
        for name in names:
            self.assertNotIn(name, patch)
        self.cli('apply', job_id, '--reviewed-hash', result['change_hash'], expect=4)
        for name in names:
            self.assertFalse((self.target / name).exists())
        self.assertEqual((self.target / 'doc.txt').read_text(), 'original\n')

    def test_apply_rejects_secret_even_with_valid_hash_and_scope(self):
        job_id = self.start(doc=dict(self.doc, write_scope=['.']))
        result = self.wait(job_id)
        self.assertEqual(result['state'], 'review_ready')
        path = Path(result['artifact_paths']['bundle'])
        original = h.read_json(path)
        for name in ('.env', 'nested/server.key', 'nested/server.pem', 'nested/.aws/credentials'):
            with self.subTest(name=name):
                bundle = dict(original, entries=[dict(original['entries'][0], path=name, before=None)])
                h.save_json(path, bundle)
                fingerprint = h.digest(h.canonical(bundle))
                with mock.patch.dict(os.environ, self.env, clear=True):
                    store = h.Store()
                    try:
                        store.patch(job_id, change_hash=fingerprint, reviewed_hash=fingerprint)
                    finally:
                        store.db.close()
                rejected = self.cli('apply', job_id, '--reviewed-hash', fingerprint, expect=4)
                self.assertIn('변경 묶음 범위 위반', rejected['reason'])
                self.assertFalse((self.target / name).exists())
        self.assertEqual((self.target / 'doc.txt').read_text(), 'original\n')

    def test_schema_invalid_scope_secret_and_symlink(self):
        for scope in ('../escape', '/tmp/escape', '.env.example'):
            self.doc['write_scope'] = [scope]
            path = self.base / 'bad.json'
            path.write_text(json.dumps(self.doc))
            self.cli('start', '--instruction', str(path), expect=4)
        self.doc['write_scope'] = ['doc.txt']
        (self.target / 'link').symlink_to(self.base)
        self.doc['read_scope'] = ['link']
        path.write_text(json.dumps(self.doc))
        self.cli('start', '--instruction', str(path), expect=4)
        del self.doc['goal']
        path.write_text(json.dumps(self.doc))
        self.cli('start', '--instruction', str(path), expect=2)

    def test_worker_symlink_is_scope_failure(self):
        self.doc['write_scope'].append('escape')
        value = self.wait(self.start('symlink'))
        self.assertEqual(value['reason'], 'scope_violation')
        self.assertFalse((self.target / 'escape').exists())

    def test_killed_usage_is_partial_cumulative_not_aggregated(self):
        self.env['HARNESS_IDLE_TIMEOUT'] = '0.25'
        value = self.wait(self.start('killed_usage'))
        self.assertEqual(value['reason'], 'idle_timeout')
        self.assertEqual(value['usage']['values'], {'input_tokens': 42})
        self.assertEqual(value['usage']['completeness'], 'partial')
        self.assertFalse(value['usage']['aggregate'])

    def test_worker_exit_code_and_signal_are_execution_errors(self):
        for scenario, code in (('exit_124', 124), ('signal_term', -signal.SIGTERM)):
            with self.subTest(scenario=scenario):
                job = self.start(scenario)
                value = self.wait(job)
                self.assertEqual((value['state'], value['reason']), ('failed', 'execution_error'))
                self.assertEqual(self.db_run(job)['exit_code'], code)

    def test_worker_eperm_is_a_permission_failure(self):
        job = self.start('write_eperm:doc.txt')
        value = self.wait(job)
        self.assertEqual((value['state'], value['reason']), ('failed', 'permission_denied'))
        self.assertEqual(self.db_run(job)['exit_code'], 1)
        self.assertEqual(self.db_job(job)['actual_changes'], [])
        stderr = Path(self.db_run(job)['artifact_dir']) / 'stderr.txt'
        self.assertIn("[Errno 1] Operation not permitted: 'doc.txt'", stderr.read_text())

    def test_pipe_drain_no_deadlock(self):
        value = self.wait(self.start('pipes'))
        self.assertEqual(value['state'], 'review_ready', value)

    def test_nonresumable_error_cleans_workspace(self):
        value = self.wait(self.start('no_thread'))
        self.assertEqual(value['state'], 'failed', value)
        self.assertFalse((self.state / 'work' / value['job_id']).exists())

    def test_argument_errors_and_failed_job_queries(self):
        self.cli('wait', 'bad-id', expect=2)
        self.cli('wait', '0' * 32, '--timeout', '0', expect=2)
        self.cli('result', '0' * 32, expect=2)
        self.cli('apply', expect=2)
        value = self.wait(self.start('bad_report'))
        self.cli('status', value['job_id'])
        self.cli('result', value['job_id'])
        self.cli('status')

    def test_absolute_secret_target_is_rejected(self):
        for rel in ('.aws', '.config/gh', 'Library/Keychains'):
            target = self.base / rel
            target.mkdir(parents=True)
            (target / 'config').write_text('FAKE_NOT_A_SECRET')
            doc = dict(self.doc, target_dir=str(target), read_scope=['config'], write_scope=[])
            doc['empty_reasons']['write_scope'] = 'read only'
            path = self.base / 'secret.json'
            path.write_text(json.dumps(doc))
            self.cli('start', '--instruction', str(path), expect=4)

    def test_apply_completion_failure_preserves_changes_for_collector(self):
        (self.target / 'new.txt').write_text('keep')
        self.doc['write_scope'] = ['doc.txt', 'new.txt']
        job = self.start()
        self.wait(job)
        fingerprint = self.review(job)
        with mock.patch.dict(os.environ, self.env, clear=True):
            store = h.Store()
            real_patch = store.patch
            def fail_db(job_id, **values):
                if values.get('state') == 'applied':
                    raise OSError('injected DB write failure')
                return real_patch(job_id, **values)
            with mock.patch.object(store, 'patch', side_effect=fail_db):
                with self.assertRaises(OSError):
                    h.apply_job(store, job, fingerprint, None)
            with mock.patch.object(h.lc, 'alive', return_value=False):
                h.apply_v2.reconcile_job(store, job)
            self.assertEqual(store.get(job)['state'], 'applied')
            store.db.close()
        self.assertEqual((self.target / 'doc.txt').read_text(), 'changed\n')
        self.assertEqual((self.target / 'new.txt').read_text(), 'keep')

    def test_apply_does_not_rollback_external_change(self):
        job = self.start()
        self.wait(job)
        fingerprint = self.review(job)
        with mock.patch.dict(os.environ, self.env, clear=True):
            store = h.Store()
            real_patch = store.patch
            def fail_db(job_id, **values):
                if values.get('state') == 'applied':
                    (self.target / 'doc.txt').write_text('external')
                    raise OSError('injected concurrent write')
                return real_patch(job_id, **values)
            with mock.patch.object(store, 'patch', side_effect=fail_db):
                with self.assertRaises(OSError):
                    h.apply_job(store, job, fingerprint, None)
            with mock.patch.object(h.lc, 'alive', return_value=False):
                h.apply_v2.reconcile_job(store, job)
            self.assertEqual(store.get(job)['state'], 'apply_interrupted')
            self.assertEqual(store.get(job)['apply_result']['conflicts'], ['doc.txt'])
            store.db.close()
        self.assertEqual((self.target / 'doc.txt').read_text(), 'external')

    def test_apply_symlink_parent_rejected(self):
        job = self.start()
        self.wait(job)
        fingerprint = self.review(job)
        (self.target / 'doc.txt').unlink()
        outside = self.base / 'outside.txt'
        outside.write_text('do not touch')
        (self.target / 'doc.txt').symlink_to(outside)
        self.cli('apply', job, '--reviewed-hash', fingerprint, expect=2)
        self.assertEqual(outside.read_text(), 'do not touch')

    def test_resume_rejects_changed_contract(self):
        job = self.start('question')
        self.wait(job)
        path = Path(self.db_job(job)['instruction_path'])
        data = json.loads(path.read_text())
        data['write_scope'] = ['.']
        path.write_text(json.dumps(data))
        answer = self.base / 'answer.txt'
        answer.write_text('go')
        self.cli('resume', job, '--input', str(answer), expect=4)

    def test_resume_rejects_changed_config(self):
        job = self.start('question')
        self.wait(job)
        path = self.target / '.codex/config.toml'
        path.parent.mkdir()
        path.write_text('[mcp_servers.new_server]\ncommand="do-not-run"\n')
        answer = self.base / 'answer.txt'
        answer.write_text('go')
        self.cli('resume', job, '--input', str(answer), expect=4)

    def test_preservation_failure_retains_workspace(self):
        job = self.start('question')
        self.wait(job)
        Path(self.db_job(job)['bundle_path']).write_text('{}')
        self.cli('close', job, '--outcome', 'rejected', '--note', '시험 작업 처분')
        status = self.cli('result', job)
        self.assertIn('보존 지문 불일치', status['cleanup']['reason'])
        self.assertTrue((self.state / 'work' / job).is_dir())

    def test_scope_cannot_include_control_store(self):
        self.doc.update(target_dir=str(self.base), read_scope=['state/harness.sqlite3'], write_scope=['state/harness.sqlite3'])
        path = self.base / 'control.json'
        path.write_text(json.dumps(self.doc))
        self.cli('start', '--instruction', str(path), expect=4)
        self.doc['read_scope'] = self.doc['write_scope'] = ['.']
        path.write_text(json.dumps(self.doc))
        self.cli('start', '--instruction', str(path), expect=4)

    def test_dead_queued_supervisor_does_not_block_fifo(self):
        self.env['HARNESS_MAX_WORKERS'] = '1'
        self.env['HARNESS_IDLE_TIMEOUT'] = '15'
        first = self.start('idle')
        self.await_worker(first)
        self.doc['title'] = 'dead queued'
        second = self.start()
        self.cli('wait', second, '--timeout', '0.15', expect=3)
        self.assertFalse((self.state / 'work' / second).exists())
        os.kill(self.db_job(second)['supervisor']['pid'], signal.SIGKILL)
        self.cli('wait', second, '--timeout', '1', expect=1)
        self.cli('cancel', first, '--reason', 'free slot')
        self.doc['title'] = 'next queued'
        third = self.start()
        self.assertEqual(self.wait(third)['state'], 'review_ready')
        self.assertEqual(self.wait(second)['state'], 'review_ready')

    def test_queued_cancel_is_transactional(self):
        self.env['HARNESS_MAX_WORKERS'] = '1'
        self.env['HARNESS_IDLE_TIMEOUT'] = '15'
        first = self.start('idle')
        self.await_worker(first)
        self.doc['title'] = 'cancel queued'
        queued = self.start()
        with mock.patch.dict(os.environ, self.env, clear=True):
            store = h.Store()
            original_get = store.get
            def observed_get(job_id):
                if job_id == queued:
                    self.assertTrue(store.db.in_transaction, 'queue state must be read inside transaction')
                return original_get(job_id)
            with mock.patch.object(store, 'get', side_effect=observed_get):
                result, code = h.cancel_job(store, queued, 'cancel')
            self.assertEqual((code, result['state']), (0, 'cancelled'))
            store.db.close()
        self.assertFalse((self.state / 'work' / queued).exists())

    def test_research_resume_preserves_mode(self):
        self.doc.update(mode='research', write_scope=[])
        self.doc['empty_reasons']['write_scope'] = 'report only'
        job = self.start('question')
        first = self.wait(job)
        self.assertEqual(first['state'], 'awaiting_input')
        answer = self.base / 'answer.txt'
        answer.write_text('계속 조사')
        self.cli('resume', job, '--input', str(answer))
        second = self.wait(job)
        self.assertEqual(second['state'], 'review_ready', second)
        records = [json.loads(line) for line in self.trace.read_text().splitlines()]
        for record in records:
            self.assertIn('permissions.harness.extends=":read-only"', record['args'])
            self.assertIn('permissions.harness.network.enabled=true', record['args'])
            self.assertIn('web_search="live"', record['args'])
        self.assertEqual((self.target / 'doc.txt').read_text(), 'original\n')

    def test_resume_missing_workspace_is_explicit_failure(self):
        import shutil
        job = self.start('question')
        value = self.wait(job)
        bundle = Path(value['artifact_paths']['bundle']).read_bytes()
        shutil.rmtree(self.state / 'work' / job / 'tree')
        answer = self.base / 'answer.txt'
        answer.write_text('go')
        result = self.cli('resume', job, '--input', str(answer), expect=2)
        self.assertEqual(result['state'], 'failed')
        self.assertEqual(Path(value['artifact_paths']['bundle']).read_bytes(), bundle)
        self.assertFalse((self.state / 'work' / job / 'tree').exists())

    def test_setup_script_static_only_not_executed(self):
        # Real execution (including --dry-run) is opt-in.
        source = (ROOT / 'setup_worker_home.py').read_text()
        ast.parse(source)
        self.assertIn('os.O_EXCL', source)
        self.assertIn('os.symlink', source)
        self.assertNotIn('shutil.copy', source)
        self.assertIn('--dry-run', source)
        self.assertIn('questions', (ROOT / 'worker_home/AGENTS.md').read_text())


if __name__ == '__main__':
    unittest.main()
