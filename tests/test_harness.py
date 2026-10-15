import ast
import configparser
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import harness as h


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='harness-test-', dir=ROOT / 'tests')
        self.base = Path(self.tmp.name)
        self.target = self.base / 'target'
        self.target.mkdir()
        (self.target / 'doc.txt').write_text('original\n')
        self.state = self.base / 'state'
        self.trace = self.base / 'trace.jsonl'
        self.env = dict(os.environ, HARNESS_STATE_DIR=str(self.state),
                        HARNESS_WORKER_HOME=str(self.base / 'worker'),
                        HARNESS_CODEX_CMD=json.dumps([sys.executable, str(ROOT / 'tests/fake_codex.py')]),
                        HARNESS_IDLE_TIMEOUT='2', HARNESS_TOTAL_TIMEOUT='5',
                        FAKE_CODEX_TRACE=str(self.trace), FAKE_CODEX_SCENARIO='normal', GIT_CEILING_DIRECTORIES=str(self.base),
                        PYTHONDONTWRITEBYTECODE='1')
        for key in ('HARNESS_MAX_WORKERS',):
            self.env.pop(key, None)
        self.jobs = []
        self.doc = json.loads((ROOT / 'examples/instruction-edit.json').read_text())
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
                                h.kill_recorded(ident)
                        except Exception:
                            pass
                store.db.close()
        self.tmp.cleanup()

    def cli(self, *args, expect=0, env=None):
        p = subprocess.run([sys.executable, str(ROOT / 'harness.py'), *args],
                           env=env or self.env, capture_output=True, text=True, timeout=25)
        lines = p.stdout.splitlines()
        self.assertEqual(len(lines), 1, (args, p.stdout, p.stderr))
        value = json.loads(lines[0])
        for key in ('job_id', 'state', 'reason', 'result_path'):
            self.assertIn(key, value)
        if expect is not None:
            self.assertEqual(p.returncode, expect, (args, value, p.stderr))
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
        self.assertEqual(tables, {'jobs', 'runs'})

    def test_question_then_resume_exact_thread(self):
        job = self.start('question')
        first = self.wait(job)
        self.assertEqual(first['state'], 'awaiting_resume', first)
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
        self.assertIn('cwd=' + json.dumps(records[-1]['cwd']), args)
        self.assertEqual(records[-1]['prompt'], '예, 진행합니다')
        self.assertFalse((self.state / 'work' / job).exists())

    def test_partial_review_apply_cleanup_and_resume_rejected(self):
        job = self.start('partial')
        result = self.wait(job)
        self.assertEqual((result['state'], result['reason']), ('awaiting_resume', 'partial'))
        self.assertEqual(result['questions'], [])
        self.assertTrue(result['scope_check']['ok'])
        bundle = Path(result['artifact_paths']['bundle'])
        saved = bundle.read_bytes()
        self.assertTrue((self.state / 'work' / job / 'tree').is_dir())
        self.cli('result', job, '--reviewed', 'wrong', expect=4)
        self.cli('apply', job, '--reviewed-hash', result['change_hash'], expect=4)
        fingerprint = self.review(job)
        self.assertEqual(self.db_job(job)['state'], 'awaiting_resume')
        applied = self.cli('apply', job, '--reviewed-hash', fingerprint)
        self.assertEqual(applied['state'], 'applied')
        self.assertEqual(applied['cleanup'], {'ok': True, 'retained': False})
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

    def test_resume_reason_matches_report(self):
        for scenario, reason in (('partial', 'partial'), ('partial_blocked', 'partial'),
                                 ('partial_extension', 'partial'), ('partial_question', 'questions'),
                                 ('blocked', 'blockers'), ('extension', 'extension_request')):
            with self.subTest(scenario=scenario):
                job = self.start(scenario)
                result = self.wait(job)
                self.assertEqual((result['state'], result['reason']), ('awaiting_resume', reason))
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
        self.assertEqual(result['state'], 'awaiting_resume')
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
        job = self.start('idle')
        result = self.wait(job)
        self.assertEqual(result['state'], 'awaiting_resume', result)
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
        self.assertEqual(result['state'], 'cancelled')
        self.assertFalse((self.state / 'work' / job).exists())
        self.assertIsNone(h.proc_identity(run['process']['pid']))
        self.assertIsNone(h.proc_identity(child))
        self.assertTrue(Path(result['artifact_paths']['bundle']).is_file())

    def test_usage_limit(self):
        result = self.wait(self.start('limit'))
        self.assertEqual((result['state'], result['reason']), ('awaiting_resume', 'usage_limit'))

    def test_503_structured_code_overrides_quota_text(self):
        result = self.wait(self.start('503'))
        self.assertEqual((result['state'], result['reason']), ('awaiting_resume', 'transient_error'))
        self.assertEqual(h.classify_errors([], 'HTTP 503: quota gateway unavailable'), 'transient_error')
        self.assertFalse(h.is_usage_limit('1,429,000 tokens'))

    def test_bad_report(self):
        result = self.wait(self.start('bad_report'))
        self.assertEqual(result['reason'], 'report_format_error', result)
        self.assertEqual(result['state'], 'failed')
        self.assertFalse((self.state / 'work' / result['job_id']).exists())
        self.assertEqual((Path(result['artifact_paths']['run']) / 'report.json').read_text(), '{broken')

    def test_completion_requires_all_three_evidence(self):
        for scenario in ('no_report', 'no_completed', 'bad_jsonl'):
            with self.subTest(scenario=scenario):
                result = self.wait(self.start(scenario))
                self.assertEqual(result['state'], 'failed', result)
                self.assertIn(result['reason'], ('missing_completion_evidence', 'jsonl_format_error'))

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
        self.cli('apply', job, '--reviewed-hash', fingerprint, expect=4)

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
                self.assertEqual(first['state'], 'awaiting_resume', first)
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
        # A live worker is never mistaken for a reclaimable folder.
        self.doc['title'] = 'second'
        second = self.start()
        self.wait(second)
        self.assertTrue((self.state / 'work' / job).exists())
        h.kill_recorded(run['process'])
        for _ in range(100):
            if not h.group_alive(run['process']):
                break
            time.sleep(0.02)
        self.doc['title'] = 'third'
        third = self.start()
        self.wait(third)
        self.assertFalse((self.state / 'work' / job).exists())
        result = self.cli('result', job)
        self.assertEqual(result['reason'], 'orphan_recovered')
        self.assertTrue(Path(result['artifact_paths']['bundle']).is_file())

    def test_queue_capacity_awaiting_resume_holds_slot(self):
        self.env['HARNESS_MAX_WORKERS'] = '1'
        first = self.start('question')
        self.wait(first)
        self.doc['title'] = 'second'
        second = self.start()
        result = self.cli('wait', second, '--timeout', '0.2', expect=3)
        self.assertEqual(result['state'], 'queued')
        self.assertFalse((self.state / 'work' / second).exists())
        self.cli('cancel', first, '--reason', 'release slot')
        self.assertEqual(self.wait(second)['state'], 'review_ready')

    def test_duplicate_start_is_single_job_and_run(self):
        self.env['FAKE_CODEX_SCENARIO'] = 'idle'
        path = self.base / 'same.json'
        path.write_text(json.dumps(self.doc))
        procs = [subprocess.Popen([sys.executable, str(ROOT / 'harness.py'), 'start', '--instruction', str(path)],
                                 env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
        values = [json.loads(p.communicate(timeout=15)[0]) for p in procs]
        ids = {v['job_id'] for v in values}
        self.jobs.extend(ids)
        self.assertEqual(len(ids), 1, values)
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
                    args = h.permission_args(self.doc, target, self.base / 'report.json',
                                             self.state, names)
                self.assertEqual([arg for arg in args if arg.startswith('mcp_servers.')], expected)
                for path in ignored:
                    self.assertNotIn(path, paths)

    def test_ignored_worker_config_settings_are_passed_as_arguments(self):
        # The worker template uses only scalar JSON-compatible TOML values.
        config = configparser.ConfigParser()
        config.read_string('[worker]\n' + (ROOT / 'worker_home/config.toml').read_text())
        with mock.patch.dict(os.environ, self.env, clear=True):
            args = h.permission_args(self.doc, self.base / 'tree',
                                     self.base / 'report.json', self.state, [])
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
        self.doc['empty_reasons']['write_scope'] = '보고 파일만 허용'
        self.env.update(OPENAI_API_KEY='never-pass', AWS_SECRET_ACCESS_KEY='never-pass', SSH_AUTH_SOCK='never-pass', GIT_CONFIG_VALUE_8='never-pass')
        job = self.start()
        result = self.wait(job)
        self.assertEqual(result['state'], 'review_ready', result)
        self.assertEqual(self.db_job(job)['actual_changes'], [])
        record = json.loads(self.trace.read_text().splitlines()[0])
        args = record['args']
        self.assertIn('permissions.harness.extends=":read-only"', args)
        self.assertIn('permissions.harness.network.enabled=true', args)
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
        report = self.state / 'report.json'
        for mode in ('edit', 'research'):
            with mock.patch.dict(os.environ, self.env, clear=True):
                ins = dict(self.doc, mode=mode, write_scope=['doc.txt'] if mode == 'edit' else [])
                args = h.permission_args(ins, work, report, self.state, [])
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
            self.assertEqual(fs[str(report)], 'write')
            self.assertEqual(fs[str(ROOT / 'schemas/report.schema.json')], 'read')
            self.assertEqual(fs[str(self.target)], 'deny')
            self.assertEqual(fs[str(self.state)], 'deny')
            self.assertEqual(fs[str(Path.home() / '.ssh')], 'deny')
            self.assertEqual(fs[str(Path(self.env['HARNESS_WORKER_HOME']) / 'auth.json')], 'deny')
            self.assertEqual(fs[str(work / '.git')], 'deny')
            expected_writes = {str(report)}
            if mode == 'edit':
                expected_writes.update((str(work / 'doc.txt'), str(work / '.harness-tmp')))
                self.assertEqual(fs[str(work / '.harness-tmp')], 'write')
                self.assertEqual(settings['shell_environment_policy.set']['TMPDIR'], str(work / '.harness-tmp'))
            self.assertEqual({path for path, access in fs.items() if access == 'write'}, expected_writes)
            self.assertEqual(settings['permissions.harness.extends'], ':read-only')
            self.assertEqual(settings['permissions.harness.network.enabled'], mode == 'research')

    def test_filesystem_has_no_globs(self):
        for work in (self.base / 'tree', self.base / 'another tree'):
            for mode in ('edit', 'research'):
                with self.subTest(work=work, mode=mode), \
                     mock.patch.dict(os.environ, self.env, clear=True):
                    ins = dict(self.doc, mode=mode, write_scope=['doc.txt'] if mode == 'edit' else [])
                    args = h.permission_args(ins, work, self.state / 'report.json', self.state, [])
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

    def test_copy_excludes_secrets_and_rejects_secret_in_directory_scope(self):
        for name in ('.env', 'server.key', 'config/server.pem'):
            path = self.target / name
            path.parent.mkdir(exist_ok=True)
            path.write_text('FAKE_SECRET_COPY_SENTINEL')
        job_id = self.start('question')
        self.assertEqual(self.wait(job_id)['state'], 'awaiting_resume')
        work = Path(self.db_job(job_id)['work_dir'])
        self.assertTrue((work / 'doc.txt').is_file())
        for name in ('.env', 'server.key', 'config/server.pem'):
            self.assertFalse((work / name).exists())
        job = {'instruction': dict(self.doc, read_scope=['config']),
               'target_identity': h.directory_identity(self.target)}
        store = mock.Mock()
        with self.assertRaisesRegex(h.HarnessError, '범위에 비밀/링크/특별 파일'):
            h.prepare(store, job)
        store.patch.assert_not_called()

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
        self.assertEqual(value['usage']['values'], {'input_tokens': 42})
        self.assertEqual(value['usage']['completeness'], 'partial')
        self.assertFalse(value['usage']['aggregate'])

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

    def test_apply_rolls_back_only_our_changes(self):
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
                with self.assertRaises(h.HarnessError):
                    h.apply_job(store, job, fingerprint, None)
            store.db.close()
        self.assertEqual((self.target / 'doc.txt').read_text(), 'original\n')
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
                with self.assertRaises(h.HarnessError):
                    h.apply_job(store, job, fingerprint, None)
            self.assertEqual(store.get(job)['apply_result']['rollback_failed'], ['doc.txt'])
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
        self.cli('apply', job, '--reviewed-hash', fingerprint, expect=4)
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
        with mock.patch.dict(os.environ, self.env, clear=True):
            store = h.Store()
            data = store.get(job)
            Path(data['bundle_path']).write_text('{}')
            with self.assertRaises(h.HarnessError):
                h.cleanup(store, data)
            store.db.close()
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
        first = self.start('question')
        self.wait(first)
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
        self.assertEqual(self.cli('result', second)['reason'], 'orphan_recovered')

    def test_queued_cancel_is_transactional(self):
        self.env['HARNESS_MAX_WORKERS'] = '1'
        first = self.start('question')
        self.wait(first)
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
        self.assertEqual(first['state'], 'awaiting_resume')
        answer = self.base / 'answer.txt'
        answer.write_text('계속 조사')
        self.cli('resume', job, '--input', str(answer))
        second = self.wait(job)
        self.assertEqual(second['state'], 'review_ready', second)
        records = [json.loads(line) for line in self.trace.read_text().splitlines()]
        for record in records:
            self.assertIn('permissions.harness.extends=":read-only"', record['args'])
            self.assertIn('permissions.harness.network.enabled=true', record['args'])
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
        self.assertFalse((self.state / 'work' / job).exists())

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
