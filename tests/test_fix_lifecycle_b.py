"""Regression cases with state and temporary files confined to .harness-tmp."""
import ast
import contextlib
import io
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import harness as h
import lifecycle as lc
import retention
from tools import status_line


ROOT = Path(__file__).resolve().parents[1]


class FixLifecycleTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / '.harness-tmp'
        scratch.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        env = mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.base / 'state'), HARNESS_TMP_BASE=str(self.base),
                              CLAUDE_CODE_SESSION_ID='fixture-session')
        env.start()
        self.addCleanup(env.stop)
        self.store = h.Store()
        self.addCleanup(self.store.db.close)
        self.sid = 'fixture-session'
        self.identity = dict(host='before-rename', boot='fixture-boot', pid=42, start=7)
        self.who = dict(self.identity, session_id=self.sid, instance='fixture-instance', cwd=str(self.base))
        with self.store.transaction():
            lc.register(self.store.db, self.who, 7, hook=True)
        for patch in (
            mock.patch.object(lc, 'caller', return_value=self.who),
            mock.patch.object(lc, 'process_identity', return_value=self.identity),
            mock.patch.object(lc, 'boot_id', return_value='fixture-boot'),
            mock.patch.object(lc, 'process_start', return_value=7),
            mock.patch.object(lc, 'project', side_effect=os.path.realpath),
            mock.patch.object(socket, 'gethostname', return_value='before-rename'),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def job(self, name='job', state='review_ready', **fields):
        job = dict(job_id=name, latest_run_id='run-' + name, state=state, created=1,
                   instruction_hash=name, instruction={'title': '시험 작업'}, created_by=self.sid,
                   target_dir=str(self.base), responsible=dict(kind='session', id=self.sid, epoch=1))
        job.update(fields)
        self.store.put(job)
        self.store.put_run(dict(run_id=job['latest_run_id'], job_id=name, sequence=1,
                                artifact_dir=str(self.base), usage={}))
        return job

    def hook(self, event):
        payload = json.dumps({'session_id': self.sid, 'cwd': str(self.base)})
        with mock.patch.object(sys, 'stdin', io.StringIO(payload)), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(lc.hook_main(event), 0)
        return json.loads(out.getvalue())

    def test_stop_wait_matches_the_job_in_the_same_session(self):
        first = self.job('first', 'running')
        second = self.job('second', 'queued')
        with self.store.transaction():
            self.store.db.execute('INSERT INTO waiters VALUES(?,?,?,?,?,?)',
                ('waiting', first['job_id'], first['latest_run_id'], self.sid,
                 self.who['instance'], json.dumps(self.identity)))
        result = lc.stop(self.store.root, self.sid)
        self.assertEqual(result['decision'], 'block')
        self.assertIn(second['job_id'], result['reason'])
        self.assertNotIn(first['job_id'], result['reason'])

    def test_legacy_handoff_note_appears_in_status_and_obligations(self):
        self.job()
        self.store.patch('job', responsible=dict(kind='owner', id=None, epoch=2,
                                               reason='handoff', note='사용자 검토 필요'))
        self.assertEqual(h.summary(self.store, self.store.get('job'))['responsible']['note'], '사용자 검토 필요')
        value, _ = lc.load_obligations(self.store.root, self.sid)
        self.assertIn('사용자 검토 필요', lc.describe(value['obligations']))

    def test_live_session_keeps_responsibility_after_host_rename(self):
        self.job()
        with mock.patch.object(socket, 'gethostname', return_value='after-rename'):
            self.assertEqual(lc.reconcile(self.store)['changed'], [])
            self.assertTrue(lc.alive(self.identity))
            self.assertFalse(lc.alive(self.identity, probe=lambda _: 8))
            self.assertFalse(lc.alive(dict(self.identity, boot='old-boot')))
        self.assertEqual(self.store.get('job')['responsible']['id'], self.sid)
        renamed = dict(self.who, host='after-rename', instance='different-key')
        with self.store.transaction():
            registered = lc.register(self.store.db, renamed, 8, hook=True)
        self.assertEqual(registered['instance'], self.who['instance'])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM instances').fetchone(), (1,))

    def test_repeated_apply_recovery_error_releases_its_op_without_target_write(self):
        original = self.base / 'original'
        original.write_text('외부 편집')
        self.job()
        journal = self.base / 'journal.json'
        journal.write_text('{broken journal')
        process = json.dumps(dict(self.identity, start=1))
        with self.store.transaction():
            self.store.db.execute('INSERT INTO ops VALUES(?,?,?,?,?,?)',
                                  ('op', 'job', 'apply', None, process, 1))
            self.store.db.execute('INSERT INTO requests VALUES(?,?,?,?,?,?,?,?,?)',
                                  ('request', 'apply', 'fingerprint', 'running', None, 'job', 'op', 'attempt', None))
            self.store.db.execute('INSERT INTO apply_attempts VALUES(?,?,?,?,?,?,?,?,?,?)',
                                  ('attempt', 'job', 'request', 'op', 'attempt', '{}', '{}',
                                   'forward', str(journal), 'journaled'))
        for _ in range(3):
            h.reconcile_stage(self.store, 6, time.monotonic() + 4)
        job = self.store.get('job')
        self.assertEqual(job['state'], 'apply_interrupted')
        self.assertEqual(h.request_status(self.store, 'request')['status'], 'finished')
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM ops').fetchone())
        self.assertEqual(journal.read_text(), '{broken journal')
        self.assertEqual(original.read_text(), '외부 편집')
        obligations, _ = lc.load_obligations(self.store.root, self.sid)
        self.assertIn('자동 복구 실패', lc.describe(obligations['obligations']))
        self.assertEqual(status_line.collect(self.sid)['counts']['apply_interrupted'], 1)
        result, code = h.dispose_job(self.store, 'handoff', 'job', {'note': '기록 조사 필요'})
        self.assertEqual((code, result['responsible']['kind']), (2, 'session'))

    def test_prompt_docs_describe_fingerprint_suppression(self):
        self.job()
        self.assertIn('hookSpecificOutput', self.hook('UserPromptSubmit'))
        self.assertEqual(self.hook('UserPromptSubmit'), {})
        self.assertIn('hookSpecificOutput', self.hook('SessionStart'))
        self.assertIn('처분할 일이 바뀌었거나 경고가 있을 때만', (ROOT / 'docs/policy/responsibility.md').read_text())

    def test_stop_records_code_defect_but_preserves_pass(self):
        with mock.patch.object(lc, 'stop', side_effect=AttributeError('fixture bug')):
            result = self.hook('Stop')
        self.assertNotIn('decision', result)
        self.assertIn('fixture bug', result['systemMessage'])
        path = self.store.root / 'stop-hook-errors' / (self.sid + '.json')
        self.assertEqual(json.loads(path.read_text())['type'], 'AttributeError')
        with mock.patch.object(lc, 'stop', side_effect=OSError('fixture DB failure')):
            self.assertNotIn('decision', self.hook('Stop'))
        self.assertEqual(json.loads(path.read_text())['type'], 'AttributeError')

    def test_stage_seven_discards_only_obsolete_snapshot_failures(self):
        with self.store.transaction():
            self.store.db.executemany('INSERT INTO reconcile_failures VALUES(?,?,3,?)',
                [(7, self.sid, 'old session'), (7, 'snapshots', 'current'), (6, 'job', 'current')])
        with mock.patch.object(lc, 'write_snapshots', side_effect=OSError('still failing')):
            h.reconcile_stage(self.store, 7, time.monotonic() + 4)
        self.assertEqual(self.store.db.execute('SELECT stage,item FROM reconcile_failures ORDER BY stage').fetchall(),
                         [(6, 'job'), (7, 'snapshots')])

    def test_no_redundant_alarm_competes_with_per_stage_timers(self):
        with mock.patch.object(h, 'reconcile_stage'), mock.patch.object(signal, 'alarm') as alarm:
            self.assertEqual(h.reconcile(self.store)['visited'], list(range(1, 9)))
        alarm.assert_not_called()

    def test_snapshot_excludes_cross_volume_apply_evidence(self):
        held = self.base / 'subproject' / '.harness-held' / 'attempt'
        held.mkdir(parents=True)
        (held / 'original').write_text('영구 보존본')
        (self.base / 'keep').write_text('정상 대상')
        with mock.patch.object(h, 'read_entry', return_value={'kind': 'file'}) as read:
            self.assertEqual(set(h.snapshot(self.base, ['subproject', 'keep'])), {'keep'})
        self.assertEqual([call.args[1] for call in read.call_args_list], ['keep'])

    def test_changed_modules_parse_with_python39_grammar(self):
        for name in ('harness.py', 'lifecycle.py', 'reconcile.py', 'apply_v2.py', 'retention.py',
                     'tests/test_fix_lifecycle_b.py', 'tests/test_reconcile.py'):
            with self.subTest(name=name):
                ast.parse((ROOT / name).read_text(), filename=name, feature_version=(3, 9))

    def test_forward_source_interruption_leaves_no_temp_in_target_tree(self):
        target = self.base / 'target'
        target.mkdir()
        held = self.base / 'held'
        journal = dict(direction='forward', target_dir=str(target), created_parents=[],
                       journal_path=str(self.base / 'journal.json'))
        file = dict(path='a', held=str(held / 'a'), phase='prepare', checked=False,
                    before=None, after={'sha256': 'digest'})

        def interrupt(path, value):
            Path(path).write_text('private staging bytes')
            raise h.ReconcileBudget('interrupted')

        with mock.patch.object(h.apply_v2, 'write_source', side_effect=interrupt), self.assertRaises(h.ReconcileBudget):
            h.apply_v2.run_file(self.store, journal, file, {'before': None, 'after': {}})
        self.assertEqual(list(target.iterdir()), [])
        self.assertEqual(Path(file['source']).parent, held)

    def test_stage_six_alarm_during_staging_retries_same_apply_attempt(self):
        from tests import launchctl_fixture
        from tests.test_apply_v2 import entry

        temp = tempfile.TemporaryDirectory(prefix='apply-alarm-')
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        target = base / 'target'
        target.mkdir()
        original = target / 'a'
        original.write_text('before')
        original.chmod(0o644)
        env = mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(base / 'state'), HARNESS_TMP_BASE=str(base))
        env.start()
        self.addCleanup(env.stop)
        self.store = h.Store()
        self.addCleanup(self.store.db.close)
        bundle = dict(job_id='job', violations=[], entries=[
            dict(path='a', before=entry('before'), after=entry('after'))])
        bundle_path = base / 'bundle.json'
        h.save_json(bundle_path, bundle)
        fingerprint = h.digest(h.canonical(bundle))
        self.job(target_dir=str(target), target_identity=h.directory_identity(target),
                 instruction={'checks': [], 'write_scope': ['.']}, bundle_path=str(bundle_path),
                 change_hash=fingerprint, reviewed_hash=fingerprint,
                 preservation={'ok': True}, scope_check={'ok': True})

        def stop_after_journal(event, *_):
            if event == 'journaled':
                raise SystemExit

        request = 'interrupted-apply'
        with mock.patch.object(h.apply_v2, 'checkpoint', side_effect=stop_after_journal), self.assertRaises(SystemExit):
            h.apply_job(self.store, 'job', fingerprint, None, request_id=request)
        attempt = h.request_status(self.store, request)['attempt_id']
        write_source = h.apply_v2.write_source

        def interrupt(path, value):
            write_source(path, value)
            signal.raise_signal(signal.SIGALRM)

        with mock.patch.object(lc, 'alive', return_value=False):
            with mock.patch.object(h.apply_v2, 'write_source', side_effect=interrupt):
                h.reconcile(self.store)
            failure = self.store.db.execute(
                'SELECT error FROM reconcile_failures WHERE stage=6 AND item=?', ('job',)).fetchone()
            self.assertEqual(failure, ('정리기 시간 상한',))
            self.assertEqual(h.request_status(self.store, request)['status'], 'recovering')
            self.assertEqual(original.read_text(), 'before')
            self.assertEqual(list(target.glob('.harness-apply-*')), [])
            h.reconcile(self.store)

        result = h.request_status(self.store, request)
        self.assertEqual(result['status'], 'finished')
        self.assertEqual(result['result']['apply_result']['attempt'], attempt)
        self.assertEqual(self.store.get('job')['state'], 'applied')
        self.assertEqual(original.read_text(), 'after')

    def test_dispatch_lock_contention_does_not_mark_queue_failures(self):
        self.job('first', 'queued')
        self.job('second', 'queued')
        with h.file_lock(self.store.root / 'dispatch.lock'):
            self.assertEqual(h.reconcile_stage(self.store, 2, time.monotonic() + 4), [])
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM reconcile_failures WHERE stage=2').fetchone())

    def test_baseline_unlink_at_budget_edge_keeps_byte_count(self):
        baseline = self.store.root / 'jobs' / 'job' / 'baseline.json'
        baseline.parent.mkdir(parents=True)
        baseline.write_bytes(b'payload')
        self.job(state='closed', baseline_path=str(baseline), work_dir=str(self.base / 'missing'))
        unlink = os.unlink
        expired = False

        def unlink_then_expire(name, **kwargs):
            nonlocal expired
            unlink(name, **kwargs)
            expired = True

        with mock.patch.object(retention.os, 'unlink', side_effect=unlink_then_expire), \
             mock.patch.object(retention.time, 'monotonic', side_effect=lambda: 5 if expired else 0):
            self.assertEqual(retention.prune_baseline(self.store, 'job', 4)['bytes'], 7)
        self.assertEqual(self.store.get('job')['baseline_pruned']['bytes'], 7)

    def test_remote_ssh_can_use_its_stage_budget_up_to_twenty_seconds(self):
        h.save_json(self.store.root / 'config.json', {'remote_hosts': {'my-remote': {'ssh': ['ssh', 'my-remote'], 'harness': ['python3', 'harness.py']}}})
        with h.reconcile_budget(time.monotonic() + 12), \
             mock.patch.object(h.remote.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '{}', '')) as run:
            h.remote.transport(self.store, 'my-remote', {'command': 'status'})
        self.assertGreater(run.call_args.kwargs['timeout'], 4)
        self.assertLessEqual(run.call_args.kwargs['timeout'], 12)

    def test_apply_and_legacy_disposition_read_large_inputs_before_write_lock(self):
        self.job(change_hash='fingerprint', reviewed_hash='fingerprint', legacy_bundle=True)
        transactions = []

        def observe(*_args):
            transactions.append(self.store.db.in_transaction)

        with mock.patch.object(h, 'checked_bundle', return_value={'entries': []}), \
             mock.patch.object(h.apply_v2, 'preflight', side_effect=observe), \
             mock.patch.object(h, 'execute_apply'):
            h.apply_job(self.store, 'job', 'fingerprint', None)
        with self.store.transaction():
            self.store.db.execute('DELETE FROM ops')
        with mock.patch.object(h.migration, 'acknowledge', side_effect=observe):
            _, code = h.dispose_job(self.store, 'close', 'job', dict(outcome='rejected', note='검토 완료'))
        self.assertEqual(code, 0)
        self.assertEqual(transactions, [False, False])

    def test_legacy_handoff_preserves_project_based_obligation_categories(self):
        project = self.base / 'another-project'
        project.mkdir()
        matching = dict(self.who, session_id='matching', instance='matching-instance',
                        pid=43, cwd=str(project))
        with self.store.transaction():
            lc.register(self.store.db, matching, 7, hook=True)
        job = self.job('a' * 32, target_dir=str(project), created_by='creator')
        note = '사용자 검토 필요'
        self.store.patch(job['job_id'], previous_sessions=[self.sid],
                         responsible=dict(kind='owner', id=None, epoch=2, reason='handoff', note=note))
        lc.write_snapshots(self.store.root)
        for sid, category in (('matching', '주인 없음'), ('creator', '다른 세션으로 넘어감'),
                              (self.sid, '다른 세션으로 넘어감')):
            with self.subTest(session=sid):
                value, _ = lc.load_obligations(self.store.root, sid)
                snapshot = json.loads(lc.snapshot_path(self.store.root, sid).read_text())
                items = value['obligations']
                self.assertEqual(items, snapshot['obligations'])
                self.assertEqual([(item['job_id'], item['category'], item['handoff_note']) for item in items],
                                 [(job['job_id'], category, note)])
                self.assertIn(note, lc.describe(items))
