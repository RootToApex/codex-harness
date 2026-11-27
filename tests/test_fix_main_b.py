"""Offline regressions for the second batch of harness fixes."""
import ast
import contextlib
import errno
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import harness as h
import process_guard


class MainFixTests(unittest.TestCase):
    def test_sources_parse_in_python39(self):
        for path in ('harness.py', 'process_guard.py', 'tests/isolation/run_isolation.py'):
            with self.subTest(path=path):
                ast.parse((h.ROOT / path).read_text(), filename=path, feature_version=(3, 9))

    def test_instruction_permission_error_is_an_argument_error(self):
        failure = PermissionError(errno.EACCES, 'fixture denied')
        with mock.patch.object(h, 'read_json', side_effect=failure), self.assertRaises(h.HarnessError) as error:
            h.instruction('instruction.json')
        self.assertEqual(error.exception.code, 2)
        self.assertFalse(h.lc.storage_error(error.exception))

    def test_input_permission_error_is_an_argument_error(self):
        store = SimpleNamespace(db=mock.Mock(), root=Path('/fixture'))
        store.db.execute.return_value.fetchone.return_value = (2,)
        with mock.patch.object(Path, 'read_bytes', side_effect=PermissionError(errno.EACCES, 'fixture denied')):
            with self.assertRaises(h.HarnessError) as error:
                h.Store.add_run(store, {'job_id': 'job'}, 'answer.txt')
        self.assertEqual(error.exception.code, 2)
        self.assertFalse(h.lc.storage_error(error.exception))

    def test_watchdog_records_timeout_separately_from_child_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_path = Path(tmp) / 'guard.json'
            h.save_json(spec_path, dict(command=['fake'], cwd=tmp, env={}, process_id='child',
                                        timeout=1, coalition={}, supervisor=1))
            for observed, reaped, interrupted in ((124, 124, False), (None, -15, False), (None, -15, True)):
                with self.subTest(exit_code=observed, interrupted=interrupted):
                    handlers = {}
                    child = mock.Mock(pid=2, returncode=reaped)
                    def launch(*args, **kwargs):
                        if interrupted:
                            handlers[process_guard.signal.SIGTERM]()
                        return child
                    child.poll.return_value = observed
                    child.wait.side_effect = lambda **kwargs: setattr(child.poll, 'return_value', reaped)
                    with mock.patch.object(h, 'Store'), mock.patch.object(h, 'proc_identity'), \
                         mock.patch.object(h, 'activate_resource'), mock.patch.object(h.coalition, 'guard_reap'), \
                         mock.patch.object(process_guard.signal, 'signal', side_effect=handlers.__setitem__), \
                         mock.patch.object(process_guard.subprocess, 'Popen', side_effect=launch), \
                         mock.patch.object(process_guard.time, 'monotonic', side_effect=[0, 2]):
                        status = process_guard.main(['job', 'run', 'watcher', str(spec_path)])
                    receipt = spec_path.with_suffix('.result.json')
                    watcher = SimpleNamespace(returncode=status, _harness_guard_result=receipt)
                    self.assertEqual(h.guarded_result(watcher), (reaped, observed is None and not interrupted))

    def test_worker_exit_124_and_explicit_deadline_have_different_reasons(self):
        parsed = dict(errors=[], invalid_jsonl=False, completed=True)
        self.assertEqual(h.execution_reason(parsed, 124, None, [], None, ''), 'execution_error')
        self.assertEqual(h.execution_reason(parsed, -15, 'total_timeout', [], None, ''), 'total_timeout')

    def test_policy_digest_uses_saved_environment(self):
        store = SimpleNamespace(root=Path('/fixture/state'))
        job = dict(job_id='job', target_dir='/fixture/target', instruction={'reasoning_effort': 'low'})
        with mock.patch.object(h, 'config_paths', return_value=[]), \
             mock.patch.dict(os.environ, {'PATH': '/start/bin', 'TERM': 'start', 'LANG': 'C',
                                          'HARNESS_CODEX_CMD': '["fixture"]'}):
            job.update(codex_command=h.configured_command(), worker_home=str(h.worker_home()))
            job['supervisor_environment'] = h.supervisor_environment(job)
            before = h.policy_fingerprint(store, job)
            os.environ.update(PATH='/resume/bin', TERM='resume', LANG='ko_KR.UTF-8')
            self.assertEqual(h.policy_fingerprint(store, job), before)
            job['supervisor_environment']['PATH'] = '/changed/bin'
            self.assertNotEqual(h.policy_fingerprint(store, job), before)

    def test_harness_check_cwd_must_be_available_in_the_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp).resolve()
            (target / 'outside').mkdir()
            (target / 'inside').mkdir()
            (target / 'inside/file').touch()
            (target / 'not-a-dir').touch()
            doc = h.read_json(h.ROOT / 'examples/instruction-edit.json')
            doc.update(target_dir=str(target), read_scope=['inside'], write_scope=['new/deep/file', 'not-a-dir/file'])
            check = doc['checks'][0]
            path = target / 'instruction.json'
            for cwd, allowed in (('.', True), ('inside', True), ('new/deep', True),
                                 ('outside', False), ('inside/file', False), ('inside/missing', False),
                                 ('not-a-dir', False)):
                with self.subTest(cwd=cwd):
                    check['cwd'] = cwd
                    h.save_json(path, doc)
                    if allowed:
                        h.instruction(path)
                    else:
                        with self.assertRaises(h.HarnessError) as error:
                            h.instruction(path)
                        self.assertEqual(error.exception.code, 4)

    def test_unresumable_finish_preserves_stop_reason(self):
        run = dict(run_id='run', usage={}, artifact_dir='/fixture/run')
        job = dict(job_id='job', state='running', latest_run_id='run')
        store = mock.Mock()
        store.get.return_value = job
        store.run.return_value = run
        store.patch_run.side_effect = lambda run_id, **fields: run.update(fields)
        store.transaction.side_effect = contextlib.nullcontext
        store.db.execute.return_value.rowcount = 1
        with mock.patch.object(h, 'save_json') as saved:
            self.assertTrue(h.finish(store, 'job', 'awaiting_continue', 'total_timeout'))
        self.assertEqual(job['state'], 'failed')
        self.assertEqual(job['reason'], 'total_timeout')
        self.assertEqual(saved.call_args.args[1]['stop_reason'], job['reason'])

    def test_resume_without_checkpoint_releases_retained_workspace_for_cleanup(self):
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE resources (job_id TEXT, kind TEXT, state TEXT)')
            db.execute("INSERT INTO resources VALUES ('job', 'workspace', 'retained_for_resume')")
            db.execute("INSERT INTO resources VALUES ('job', 'worktree', 'released')")
            job = dict(job_id='job', state='awaiting_continue')
            store = SimpleNamespace(root=Path('/fixture'), db=db, get=lambda _: job, put=mock.Mock())
            def accept(store, command, job_id, options, action, **kwargs):
                value = action()
                return value, value['code'], None
            with mock.patch.object(h, 'file_lock', return_value=contextlib.nullcontext()), \
                 mock.patch.object(h, 'check_worker_home'), mock.patch.object(h, 'summary', return_value={}), \
                 mock.patch.object(h, 'accept_request', side_effect=accept):
                result, code = h.resume_job(store, 'job', 'unused')
            self.assertEqual((code, result['rejected'], job['state']), (2, True, 'failed'))
            self.assertEqual(db.execute('SELECT state FROM resources ORDER BY kind').fetchall(),
                             [('live',), ('released',)])

    def test_running_request_replay_is_pending(self):
        store = mock.Mock(remote_context={'fingerprint': 'same', 'session_id': 'fixture'})
        store.transaction.side_effect = contextlib.nullcontext
        store.db.execute.return_value.fetchone.return_value = ('same', 'apply')
        action = mock.Mock()
        with mock.patch.object(h.lc, 'process_identity'), mock.patch.object(h, 'summary', return_value={}), \
             mock.patch.object(h, 'request_status', return_value={'status': 'running', 'job_id': 'job'}):
            result, code, token = h._accept_request(store, 'apply', 'job', {}, action, request_id='request')
        self.assertEqual((code, result['request_status'], token), (0, 'running', None))
        self.assertEqual(result['reason'], '진행 중')
        action.assert_not_called()

    def test_obligations_without_session_reports_argument_error(self):
        output = io.StringIO()
        with mock.patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': ''}), contextlib.redirect_stdout(output):
            self.assertEqual(h.main(['obligations']), 2)
        self.assertIn('세션 ID', json.loads(output.getvalue())['reason'])

    def test_malformed_worker_timeout_is_an_argument_error(self):
        with mock.patch.dict(os.environ, HARNESS_IDLE_TIMEOUT='bad'), self.assertRaises(h.HarnessError) as error:
            h.timeout_value('edit', 'IDLE')
        self.assertEqual(error.exception.code, 2)

    def test_command_help_succeeds_without_opening_state(self):
        for argv, expected in ((['--help'], 'recover-apply'), (['start', '--help'], '--instruction'),
                               (['take', '--help'], '--expect-revision')):
            with self.subTest(argv=argv), contextlib.redirect_stdout(io.StringIO()) as output, \
                 mock.patch.object(h, 'Store') as store, self.assertRaises(SystemExit) as exit:
                h.main(argv)
            self.assertEqual(exit.exception.code, 0)
            self.assertIn(expected, output.getvalue())
            store.assert_not_called()

    def test_readme_documents_exit_codes_and_recovery_examples(self):
        readme = (h.ROOT / 'README.md').read_text()
        commands = readme.split('```text', 1)[1].split('```', 1)[0]
        for command in ('take JOB_ID', 'recover-apply JOB_ID'):
            self.assertIn('python3 harness.py ' + command, commands)
        self.assertIn('범위·비밀 경로 거부', readme)
        self.assertIn('저장소 오류는 코드 5', readme)
