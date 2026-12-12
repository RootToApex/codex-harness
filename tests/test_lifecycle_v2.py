"""Lifecycle v2 contracts, offline and confined to temporary fixtures."""
import contextlib
import base64
import gzip
import io
import tarfile
import zipfile
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import harness as h

ROOT = Path(__file__).resolve().parents[1]


def report(status='completed'):
    return dict(schema_version=2, status=status, summary='확인한 결과',
                criteria_results=[dict(criterion='C1', met=True, evidence='실행 출력')],
                blocking_questions=[], observations=[], remaining_work=[], blockers=[],
                extension_request=None, findings=[], files_read=[], files_changed=[],
                checks=[], sources=[], uncertainties=[])


class ReportV2Tests(unittest.TestCase):
    def validate(self, value):
        h.validate_schema(value, h.read_json(ROOT / 'schemas/report.schema.json'))
        return h.validate_report_semantics(value, ['기준'])

    def test_four_statuses_and_observations(self):
        for status in ('completed', 'partial', 'blocked', 'failed'):
            value = report(status)
            value['observations'] = [dict(id='O1', text='후속 권고')]
            if status == 'partial':
                value['remaining_work'] = [dict(id='W1', what='남은 일', criteria=['C1'])]
            if status == 'blocked':
                value['blockers'] = [dict(id='B1', what='장애', needs='조치')]
            self.assertEqual(self.validate(value), [])

    def test_contract_violations(self):
        changes = [dict(status='done'), dict(schema_version=1), dict(summary=' '),
                   dict(criteria_results=[]),
                   dict(criteria_results=[dict(criterion='C1', met=False, evidence='미완료')]),
                   dict(blocking_questions=[dict(id='Q1', question='답?', blocks=['C1'], why='필요')]),
                   dict(extension_request=dict(id='E1', what='범위', why='필요')),
                   dict(status='partial'), dict(status='blocked'),
                   dict(observations=[dict(id='C1', text='중복')]),
                   dict(blockers=[dict(id='B1', what='장애', needs=['배열'])])]
        for change in changes:
            with self.subTest(change=change):
                value = dict(report(), **change)
                try:
                    errors = self.validate(value)
                except h.HarnessError:
                    continue
                self.assertTrue(errors)

    def test_missing_fields_and_unknown_keywords(self):
        for key in report():
            value = report()
            del value[key]
            with self.assertRaises(h.HarnessError):
                self.validate(value)
        for schema in ({'const': 2}, {'type': 'array', 'items': {'unknown': True}},
                       {'anyOf': [{}, {'const': 2}]}):
            with self.assertRaises(h.HarnessError):
                h.validate_schema([], schema)

    def test_global_ids_references_and_whitespace(self):
        value = report('partial')
        value['remaining_work'] = [dict(id='W1', what='일', criteria=['C2'])]
        self.assertTrue(self.validate(value))
        value['remaining_work'][0]['criteria'] = ['C1']
        value['observations'] = [dict(id='W1', text='중복')]
        self.assertTrue(self.validate(value))
        value['observations'] = [dict(id='O1', text=' ')]
        self.assertTrue(self.validate(value))

from tests import test_harness as fixtures


class LifecycleCommandTests(unittest.TestCase):
    setUp = fixtures.HarnessTests.setUp
    tearDown = fixtures.HarnessTests.tearDown
    cli = fixtures.HarnessTests.cli
    start = fixtures.HarnessTests.start
    wait = fixtures.HarnessTests.wait
    db_job = fixtures.HarnessTests.db_job
    db_run = fixtures.HarnessTests.db_run
    review = fixtures.HarnessTests.review
    await_worker = fixtures.HarnessTests.await_worker
    harness_check = fixtures.HarnessTests.harness_check

    def store(self):
        env = mock.patch.dict(os.environ, self.env, clear=True)
        env.start()
        self.addCleanup(env.stop)
        store = h.Store()
        self.addCleanup(store.db.close)
        return store

    def test_completed_observations_and_contract_repair_prompt(self):
        self.assertEqual(self.wait(self.start('observation'))['state'], 'review_ready')
        self.doc['title'] += ' invalid'
        job = self.start('unmet')
        value = self.wait(job)
        self.assertEqual((value['state'], value['reason']), ('awaiting_continue', 'report_contract'))
        self.assertTrue(value['report_errors'])
        answer = self.base / 'answer.txt'
        answer.write_text('보고 수정')
        self.env['FAKE_CODEX_SCENARIO'] = 'normal'
        self.cli('resume', job, '--input', str(answer))
        self.assertEqual(self.wait(job)['state'], 'review_ready')
        prompt = json.loads(self.trace.read_text().splitlines()[-1])['prompt']
        self.assertIn('보고만 다시 작성', prompt)
        self.assertIn('C1:', prompt)

    def test_checks_copy_preserves_checkpoint_and_resume(self):
        self.harness_check("from pathlib import Path; Path('doc.txt').write_text('check mutation'); raise SystemExit(1)")
        job = self.start()
        value = self.wait(job)
        self.assertEqual((value['state'], value['reason']), ('awaiting_continue', 'checks_failed'))
        data = self.db_job(job)
        self.assertEqual(Path(data['work_dir'], 'doc.txt').read_text(), 'changed\n')
        self.assertEqual(h.digest(h.canonical(h.snapshot(Path(data['work_dir'])))), data['checkpoint_hash'])
        answer = self.base / 'answer.txt'
        answer.write_text('다시 확인')
        self.cli('resume', job, '--input', str(answer))
        self.assertEqual(self.wait(job)['state'], 'awaiting_continue')

    def test_blocked_and_execution_errors_precede_checks(self):
        self.harness_check('raise SystemExit(1)')
        for scenario, state, reason in [('question', 'awaiting_input', 'blocking_questions'),
                                        ('blocked', 'awaiting_continue', 'blockers'),
                                        ('scope', 'failed', 'scope_violation'),
                                        ('503', 'awaiting_continue', 'transient_error')]:
            self.doc['title'] = scenario
            value = self.wait(self.start(scenario))
            self.assertEqual((value['state'], value['reason']), (state, reason))

    def test_close_accepted_and_failure_acknowledged(self):
        job = self.start('no_changes')
        self.wait(job)
        missing = self.cli('close', job, '--outcome', 'accepted', '--request-id', 'missing-note', expect=2)
        self.assertTrue(missing['rejected'])
        self.assertEqual(self.cli('status', '--request-id', 'missing-note')['status'], 'finished')
        value = self.cli('close', job, '--outcome', 'accepted', '--note', '채택')
        self.assertEqual((value['state'], value['outcome'], value['needs_disposition']), ('closed', 'accepted', False))
        self.doc['title'] += ' failed'
        job = self.start('failed_report')
        self.assertTrue(self.wait(job)['needs_disposition'])
        value = self.cli('close', job, '--outcome', 'failure_acknowledged', '--note', '실패 확인')
        self.assertEqual(value['outcome'], 'failure_acknowledged')

    def test_supervisor_labels_disappear_after_success_failure_and_resume(self):
        for scenario,state in (('normal','review_ready'),('error_completed','failed'),('question','awaiting_input')):
            with self.subTest(scenario=scenario):
                self.doc['title']='launchd cleanup '+scenario
                job=self.start(scenario)
                self.assertEqual(self.wait(job)['state'],state)
                self.assertEqual(list((self.state/'test-launchd').glob('harness.'+job+'.*')),[])
                if scenario=='question':
                    first=self.db_job(job)['latest_run_id']
                    answer=self.base/'launchd-resume.txt';answer.write_text('계속')
                    self.cli('resume',job,'--input',str(answer))
                    self.assertEqual(self.wait(job)['state'],'review_ready')
                    self.assertNotEqual(self.db_job(job)['latest_run_id'],first)
                    self.assertEqual(list((self.state/'test-launchd').glob('harness.'+job+'.*')),[])

    def test_queued_cancel_removes_supervisor_registration(self):
        self.env.update(HARNESS_MAX_WORKERS='1',HARNESS_IDLE_TIMEOUT='30',HARNESS_TOTAL_TIMEOUT='30')
        active=self.start('idle'); self.await_worker(active)
        self.doc['title']+=' queued'
        job=self.start()
        deadline=time.monotonic()+5
        while not self.db_job(job).get('supervisor'):
            self.assertLess(time.monotonic(),deadline)
            time.sleep(.01)
        self.assertEqual(self.db_job(job)['state'],'queued')
        self.assertEqual(self.cli('cancel',job,'--reason','대기 취소')['state'],'cancelled')
        self.assertEqual(list((self.state/'test-launchd').glob('harness.'+job+'.*')),[])
        self.assertEqual(self.db_job(active)['state'],'running')
        self.assertTrue(list((self.state/'test-launchd').glob('harness.'+active+'.*')))

    def test_modified_accept_rejected_superseded_requires_parent(self):
        job = self.start()
        self.wait(job)
        self.cli('close', job, '--outcome', 'accepted', '--note', '채택', expect=2)
        self.cli('close', job, '--outcome', 'superseded', '--successor', 'f'*32, expect=2)
        self.doc['title'] += ' successor'
        self.doc['parent_job_id'] = job
        successor = self.start('no_changes')
        self.wait(successor)
        value = self.cli('close', job, '--outcome', 'superseded', '--successor', successor)
        self.assertEqual(value['outcome'], 'superseded')

    def test_revision_epoch_rejection_replay_and_fingerprint(self):
        job = self.start('no_changes')
        self.wait(job)
        value = self.cli('result', job)
        args = ['close', job, '--outcome','accepted','--note','채택','--request-id','reject-once',
                '--expect-revision', str(value['revision']-1)]
        rejected = self.cli(*args, expect=4)
        self.assertTrue(rejected['rejected'])
        self.assertEqual(self.cli(*args, expect=4), rejected)
        self.cli(*(args[:-1] + [str(value['revision'])]), expect=2)
        self.cli('close',job,'--outcome','accepted','--note','채택','--expect-epoch','2', expect=4)
        args = ['close',job,'--outcome','accepted','--note','채택','--request-id','close-once',
                '--expect-revision',str(value['revision']),
                '--expect-epoch',str(value['responsible']['epoch'])]
        result = self.cli(*args)
        self.assertEqual(self.cli(*args), result)
        self.assertEqual(self.cli('status','--request-id','close-once')['result'], result)
        self.assertEqual(self.cli('status','--request-id','unknown')['status'], 'unknown')

    def test_handoff_rejection_take_and_apply_interrupted_dispositions(self):
        job = self.start()
        self.wait(job)
        before = self.store().get(job)['responsible']
        rejected = self.cli('handoff',job,'--to','owner','--note','사용자 판단', expect=2)
        self.assertIn('close --outcome rejected --note', rejected['reason'])
        self.assertIn('cancel', rejected['reason'])
        self.assertEqual(self.store().get(job)['responsible'], before)
        owner = dict(kind='owner', id=None, epoch=before['epoch']+1, reason='handoff')
        self.store().patch(job, responsible=owner)
        self.cli('close',job,'--outcome','rejected','--note','거절', expect=2)
        taken = self.cli('take',job)
        self.assertEqual(taken['responsible']['epoch'], owner['epoch'] + 1)
        store = self.store()
        store.patch(job,state='apply_interrupted')
        self.cli('cancel',job,'--reason','중단', expect=2)
        self.cli('close',job,'--outcome','rejected','--note','거절', expect=2)

    def test_apply_op_exclusion_running_replay_and_owner_completion(self):
        job = self.start()
        self.wait(job)
        fingerprint = self.review(job)
        store = self.store()
        revision = store.get(job)['revision']
        observed = []
        def during(event, journal=None, file=None, step=None):
            if event != 'before_rename' or step['role'] != 'primary':
                return
            row = store.db.execute('SELECT status,op_id,attempt_id FROM requests WHERE request_id=?', ('apply-once',)).fetchone()
            self.assertEqual(row[0], 'running')
            self.assertEqual(store.db.execute('SELECT stage FROM apply_attempts WHERE attempt_id=?',(row[2],)).fetchone()[0], 'journaled')
            for command, options in [('close',dict(outcome='rejected',note='거절')),('cancel',dict(reason='중단')),
                                     ('handoff',dict(to='owner',note='넘김')),('take',{})]:
                result, code = h.dispose_job(store,command,job,options,request_id='concurrent-'+command,
                                            expect_revision=revision)
                self.assertEqual(code,4)
                self.assertEqual(result['reason'],'진행 중 명령 있음')
            result, code = h.apply_job(store,job,fingerprint,None,request_id='apply-once',expect_revision=revision)
            self.assertEqual(result['request_status'],'running')
            self.assertEqual(code,0)
            result, code = h.apply_job(store,job,fingerprint,None,request_id='apply-other',expect_revision=revision)
            self.assertEqual(code,4)
            store.patch(job,responsible=dict(kind='owner',id=None,epoch=2))
            observed.append(True)
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=during):
            value, code = h.apply_job(store,job,fingerprint,None,request_id='apply-once',expect_revision=revision)
        self.assertTrue(observed)
        self.assertEqual((code,value['state'],value['responsible']['kind']),(0,'applied','owner'))
        self.assertEqual(store.db.execute('SELECT COUNT(*) FROM ops').fetchone()[0],0)
        self.assertEqual(h.request_status(store,'apply-once')['result'],value)

    def test_start_resume_admission_finished_before_spawn(self):
        store = self.store()
        path = self.base/'instruction.json'
        h.save_json(path,self.doc)
        def die(s,j):
            value = h.request_status(s,'start-die')
            self.assertEqual(value['status'],'finished')
            self.assertEqual(value['result']['state'],'queued')
            self.assertEqual(s.db.execute('SELECT COUNT(*) FROM ops').fetchone()[0],0)
            raise SystemExit('caller died')
        with mock.patch.object(h,'spawn_supervisor',side_effect=die), self.assertRaises(SystemExit):
            h.start(store,path,request_id='start-die')
        saved = h.request_status(store,'start-die')['result']
        with mock.patch.object(h,'spawn_supervisor') as spawn:
            value, code = h.start(store,path,request_id='start-die')
            self.assertEqual(value,saved)
            spawn.assert_not_called()
        # Use a separate instruction for a real resumable execution.
        self.doc['title'] += ' resumable'
        job = self.start('question')
        self.wait(job)
        answer = self.base/'answer.txt'; answer.write_text('계속')
        def resume_die(s,j):
            value = h.request_status(s,'resume-die')
            self.assertEqual(value['status'],'finished')
            self.assertEqual(value['result']['state'],'queued')
            resource = s.db.execute("SELECT owner_run,state FROM resources WHERE job_id=? AND kind='workspace'",(job,)).fetchone()
            self.assertEqual(resource,(j['latest_run_id'],'retained_for_resume'))
            raise SystemExit('caller died')
        revision = store.get(job)['revision']
        with mock.patch.object(h,'spawn_supervisor',side_effect=resume_die), self.assertRaises(SystemExit):
            h.resume_job(store,job,answer,request_id='resume-die',expect_revision=revision)
        saved = h.request_status(store,'resume-die')['result']
        with mock.patch.object(h,'spawn_supervisor') as spawn:
            self.assertEqual(h.resume_job(store,job,answer,request_id='resume-die',expect_revision=revision)[0],saved)
            spawn.assert_not_called()

    def test_reconcile_starts_committed_start_and_resume_after_caller_death(self):
        self.env['FAKE_CODEX_SCENARIO']='question'
        store=self.store(); path=self.base/'instruction-crash.json';h.save_json(path,self.doc)
        with mock.patch.object(h,'spawn_supervisor',side_effect=SystemExit),self.assertRaises(SystemExit):
            h.start(store,path,request_id='admit-start')
        accepted=h.request_status(store,'admit-start')['result']; job=accepted['job_id'];self.jobs.append(job)
        data=store.get(job)
        self.assertFalse(Path(data['raw_dir']).exists())
        self.assertIn(store.run(data['latest_run_id'])['artifact_dir'],data['raw_paths'])
        self.assertEqual(h.request_status(store,'admit-start')['status'],'finished')
        import time
        with mock.patch.dict(os.environ,{'HARNESS_STATE_DIR':str(store.root)},clear=True):
            h.reconcile_queued(store,job,time.monotonic()+4)
        self.assertEqual(self.wait(job)['state'],'awaiting_input')
        answer=self.base/'resume-crash.txt';answer.write_text('계속')
        with mock.patch.object(h,'spawn_supervisor',side_effect=SystemExit),self.assertRaises(SystemExit):
            h.resume_job(store,job,answer,request_id='admit-resume')
        retained=store.get(job)['work_dir']
        self.assertTrue(Path(retained).exists())
        self.assertEqual(h.request_status(store,'admit-resume')['status'],'finished')
        h.reconcile_queued(store,job,time.monotonic()+4)
        self.assertEqual(self.wait(job)['state'],'review_ready')
        self.assertEqual(h.request_status(store,'admit-start')['result'],accepted)

    def test_stale_run_final_write_and_cancel_at_publication(self):
        job = self.start('question'); self.wait(job)
        store = self.store()
        original = store.get(job)
        self.assertFalse(h.finish(store,job,'failed','old',original['latest_run_id']))
        self.assertEqual(store.get(job)['revision'],original['revision'])
        store.patch(job,state='running')
        before = store.get(job)
        self.assertFalse(h.finish(store,job,'failed','stale','old-run'))
        self.assertEqual(store.get(job)['revision'],before['revision'])
        import contextlib
        transaction=store.transaction
        fired=[]
        @contextlib.contextmanager
        def cancel_first():
            with transaction():
                if not fired:
                    fired.append(True)
                    store.patch(job,cancel_requested='중단',cancel_reason='중단')
                yield
        with mock.patch.object(store,'transaction',side_effect=cancel_first):
            self.assertTrue(h.finish(store,job,'awaiting_input','blocking_questions',before['latest_run_id']))
        from tests.phase3_fixture import collect
        collect(store)
        self.assertEqual(store.get(job)['state'],'cancelled')
        self.assertFalse(Path(before['work_dir']).exists())

    def test_orphaned_queued_resume_returns_to_continue_and_retains_workspace(self):
        job = self.start('question'); self.wait(job)
        store = self.store()
        answer = self.base/'answer.txt'; answer.write_text('계속')
        with mock.patch.object(h, 'spawn_supervisor'):
            value, code = h.resume_job(store, job, answer)
        self.assertEqual((code, value['state']), (0, 'queued'))
        with mock.patch.object(h,'spawn_supervisor',side_effect=OSError('launchd failure')):
            h.reconcile(store)
        self.assertEqual(store.get(job)['state'], 'awaiting_continue')
        self.assertEqual(store.get(job)['reason'], 'supervisor_lost')
        self.assertTrue(Path(store.get(job)['work_dir']).exists())

    def test_partial_apply_requires_disposition_and_legacy_flags_do_not_affect_new_jobs(self):
        job = self.start('partial'); self.wait(job)
        fingerprint = self.review(job)
        store = self.store()
        result, code = h.apply_job(store, job, fingerprint, None, request_id='missing-partial')
        self.assertEqual(code, 4)
        self.assertIn('--partial', result['reason'])
        result, code = h.apply_job(store, job, fingerprint, None, request_id='partial-applied',
                                  partial=True, remaining='dropped', note='사용자가 남은 일을 제외',
                                  keep_current=True, ack_files=['irrelevant'])
        self.assertEqual((code, result['state']), (0, 'applied'))

    def test_cancel_running_request_finishes_and_does_not_start_checks(self):
        self.harness_check('print("must not run")')
        job = self.start('idle'); self.await_worker(job)
        store = self.store()
        result, code = h.cancel_job(store, job, '중단', request_id='cancel-running')
        self.assertEqual(code, 0)
        self.assertEqual(h.request_status(store, 'cancel-running')['status'], 'finished')
        self.assertEqual(store.db.execute('SELECT COUNT(*) FROM ops').fetchone()[0], 0)
        self.assertEqual(self.wait(job)['state'], 'cancelled')
        self.assertEqual(list((self.state/'test-launchd').glob('harness.'+job+'.*')),[])
        self.assertFalse(any(json.loads(line)['args'][0] == 'sandbox' for line in self.trace.read_text().splitlines()))

    def test_db_request_rollback_is_atomic(self):
        job = self.start('no_changes'); self.wait(job)
        store = self.store(); before = store.get(job)
        generation = store.db.execute('SELECT generation FROM meta').fetchone()[0]
        def die():
            store.patch(job, state='closed', outcome='accepted')
            raise SystemExit('before request commit')
        with self.assertRaises(SystemExit):
            h.accept_request(store, 'close', job, {}, die, request_id='crash', expect_revision=before['revision'])
        self.assertEqual(store.get(job), before)
        self.assertEqual(h.request_status(store, 'crash')['status'], 'unknown')
        self.assertEqual(store.db.execute('SELECT COUNT(*) FROM ops').fetchone()[0], 0)
        self.assertEqual(store.db.execute('SELECT generation FROM meta').fetchone()[0], generation)

    def test_interrupted_apply_keeps_request_op_attempt_for_later_recovery(self):
        job = self.start(); self.wait(job)
        fingerprint = self.review(job); store = self.store()
        revision = store.get(job)['revision']
        with mock.patch.object(h.apply_v2, 'checkpoint', side_effect=SystemExit('process died')), self.assertRaises(SystemExit):
            h.apply_job(store, job, fingerprint, None, request_id='apply-died', expect_revision=revision)
        request = h.request_status(store, 'apply-died')
        self.assertEqual(request['status'], 'running')
        self.assertEqual(store.db.execute('SELECT stage FROM apply_attempts WHERE attempt_id=?',
                                         (request['attempt_id'],)).fetchone()[0], 'accepted')
        replay, code = h.apply_job(store, job, fingerprint, None, request_id='apply-died', expect_revision=revision)
        self.assertEqual((code, replay['request_status']), (0, 'running'))
        self.assertEqual((self.target/'doc.txt').read_text(), 'original\n')
        self.assertEqual(store.db.execute('SELECT COUNT(*) FROM ops').fetchone()[0], 1)

    def test_concurrent_revision_commands_have_one_winner(self):
        import concurrent.futures
        import threading
        job = self.start('no_changes'); value = self.wait(job)
        self.store()  # Install the fixture's state directory for both callers.
        barrier = threading.Barrier(2)
        def close(index):
            store = h.Store()
            try:
                barrier.wait(timeout=5)
                return h.dispose_job(store, 'close', job, dict(outcome='accepted', note='채택'),
                                     request_id='race-' + str(index), expect_revision=value['revision'])[1]
            finally:
                store.db.close()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            codes = list(pool.map(close, range(2)))
        self.assertEqual(sorted(codes), [0, 4])

    def test_execution_errors_and_scope_precede_completed_partial_reports(self):
        for scenario, reason in [('error_completed', 'permission_denied'), ('scope_partial', 'scope_violation')]:
            self.doc['title'] = scenario
            result = self.wait(self.start(scenario))
            self.assertEqual(result['state'], 'failed')
            self.assertEqual(result['reason'], reason)

    def test_resumability_requires_checkpoint_thread_and_workspace(self):
        for missing in ('checkpoint_hash', 'thread_id', 'work_dir'):
            self.doc['title'] = missing
            job = self.start('question'); self.wait(job)
            store = self.store()
            store.patch(job, state='running', **{missing: None})
            self.assertTrue(h.finish(store, job, 'awaiting_continue', 'partial'))
            self.assertEqual(store.get(job)['state'], 'failed')

    def test_partial_apply_db_failure_retains_resumable_workspace(self):
        job = self.start('partial'); self.wait(job)
        fingerprint = self.review(job); store = self.store()
        before = store.get(job)
        original = store.patch
        def fail_applied(job_id, **fields):
            if fields.get('state') == 'applied':
                raise OSError('completion failed')
            return original(job_id, **fields)
        with mock.patch.object(store, 'patch', side_effect=fail_applied), self.assertRaises(OSError):
            h.apply_job(store, job, fingerprint, None, request_id='db-failure',
                        partial=True, remaining='dropped', note='명시 처분')
        self.assertEqual(store.get(job)['state'], 'awaiting_continue')
        self.assertEqual(h.request_status(store, 'db-failure')['status'], 'running')
        self.assertTrue(Path(before['work_dir']).is_dir())
        self.assertEqual(h.digest(h.canonical(h.snapshot(Path(before['work_dir'])))), before['checkpoint_hash'])
        self.assertEqual((self.target/'doc.txt').read_text(), 'changed\n')
        with mock.patch.object(h.lc, 'alive', return_value=False):
            h.apply_v2.reconcile_job(store, job)
        self.assertEqual(store.get(job)['state'], 'applied')
        self.assertEqual(h.request_status(store, 'db-failure')['status'], 'finished')

    def test_worker_home_version_and_update(self):
        import setup_worker_home as setup
        worker = Path(self.env['HARNESS_WORKER_HOME'])
        (worker/'AGENTS.md').write_text('old')
        path = self.base/'instruction.json'; h.save_json(path,self.doc)
        result = self.cli('start','--instruction',str(path),expect=2)
        self.assertIn('일꾼 홈 갱신 필요',result['reason'])
        auth = worker/'auth.json'; auth.write_text('preserve')
        config = worker/'config.toml'; config.write_text('preserve')
        actions = setup.plan(worker,self.base/'auth-source',update=True)
        self.assertEqual(next(a for a in actions if a['path'].endswith('AGENTS.md'))['action'],'update')
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            setup.main([str(worker),'--update'])
        self.assertEqual(auth.read_text(),'preserve')
        self.assertEqual(config.read_text(),'preserve')
        self.assertEqual((worker/'AGENTS.md').read_text(),(ROOT/'worker_home/AGENTS.md').read_text())


class StoreV2Tests(unittest.TestCase):
    def test_revision_generation_and_legacy_schema_upgrade(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'tests') as tmp:
            with mock.patch.dict(os.environ,HARNESS_STATE_DIR=tmp):
                db=sqlite3.connect(str(Path(tmp)/'harness.sqlite3'))
                db.execute('CREATE TABLE jobs(job_id TEXT PRIMARY KEY,state TEXT,created REAL,updated REAL,instruction_hash TEXT,data TEXT)')
                job=dict(job_id='legacy',state='awaiting_resume',created=1,instruction_hash='old')
                db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?)',('legacy','awaiting_resume',1,1,'old',json.dumps(job)))
                db.commit(); db.close()
                store=h.Store()
                try:
                    self.assertEqual(store.get('legacy')['state'],'awaiting_resume')
                    gen=store.db.execute('SELECT generation FROM meta').fetchone()[0]
                    with store.transaction():
                        store.patch('legacy',reason='one')
                        store.patch('legacy',reason='two')
                    self.assertEqual(store.get('legacy')['revision'],2)
                    self.assertEqual(store.db.execute('SELECT generation FROM meta').fetchone()[0],gen+1)
                    with self.assertRaises(RuntimeError),store.transaction():
                        store.patch('legacy',reason='rollback')
                        raise RuntimeError()
                    self.assertEqual(store.get('legacy')['revision'],2)
                    self.assertEqual(store.get('legacy')['reason'],'two')
                finally:
                    store.db.close()


class WaitPublicationTests(unittest.TestCase):
    def setUp(self):
        self.store = mock.Mock(root=ROOT)
        self.queued = dict(job_id='job', latest_run_id='run', state='queued', supervisor=None)
        self.identity = dict(pid=123, pgid=123, birth=1)
        self.launchctl = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '"PID" = 123;', ''))
        self.sleep = mock.Mock()
        for obj, name, replacement in (
                (h, 'file_lock', lambda *args, **kwargs: contextlib.nullcontext(True)),
                (h, 'summary', lambda store, job: dict(state=job['state'])),
                (h, 'proc_identity', mock.Mock(return_value=self.identity)),
                (h.coalition, 'launchctl', self.launchctl),
                (h.time, 'sleep', self.sleep)):
            patch = mock.patch.object(obj, name, replacement)
            patch.start()
            self.addCleanup(patch.stop)

    def test_wait_continues_until_registered_supervisor_finishes(self):
        self.store.get.side_effect = [self.queued, dict(self.queued, supervisor=self.identity, state='running'),
                                      dict(self.queued, state='review_ready')]
        self.assertEqual(h._wait_job(self.store, 'job', timeout=12), ({'state': 'review_ready'}, 0))
        self.launchctl.assert_called_once_with('list', 'harness.job.run', timeout=0.25)
        self.assertEqual(self.sleep.call_count, 2)

    def test_wait_allows_five_seconds_for_publication_within_caller_timeout(self):
        for timeout, elapsed, expected in (
                (8, 5, ({'state': 'review_ready'}, 0)),
                (2.05, 2.05, ({'state': 'queued', 'reason': '아직 실행 중: 대기 시간 초과'}, 3))):
            with self.subTest(timeout=timeout):
                now = 0

                def sleep(seconds):
                    nonlocal now
                    now = round(now + seconds, 6)

                self.sleep.side_effect = sleep
                self.store.get.side_effect = lambda job_id: (
                    self.queued if now < 5 else dict(self.queued, state='review_ready', supervisor=self.identity))
                with mock.patch.object(h.time, 'monotonic', side_effect=lambda: now):
                    self.assertEqual(h._wait_job(self.store, 'job', timeout=timeout), expected)
                self.assertEqual(now, elapsed)

    def test_wait_reports_supervisor_loss_when_dispatch_settled_and_no_pid(self):
        self.store.get.return_value = self.queued
        self.launchctl.return_value = subprocess.CompletedProcess([], 113, '', '')
        result, code = h._wait_job(self.store, 'job', timeout=12)
        self.assertEqual((code, result['state']), (1, 'queued'))
        self.assertEqual(result['reason'], '감독 프로세스 소실 또는 기록 불일치')
        self.sleep.assert_not_called()

    def test_wait_returns_unmigrated_awaiting_resume(self):
        self.store.get.return_value = dict(self.queued, state='awaiting_resume')
        self.assertEqual(h._wait_job(self.store, 'job'), ({'state': 'awaiting_resume'}, 0))
        self.launchctl.assert_not_called()

    def test_wait_bounds_publication_when_supervisor_never_records_identity(self):
        self.store.get.return_value = self.queued
        with mock.patch.object(h.time, 'monotonic', side_effect=[0, 0, 119.9, 120]):
            result, code = h._wait_job(self.store, 'job')
        self.assertEqual((code, result['reason']), (3, '감독 등록 대기 시간 초과'))
        self.assertEqual(self.sleep.call_count, 2)


class ContentGateTests(unittest.TestCase):
    setUp = fixtures.HarnessTests.setUp
    tearDown = fixtures.HarnessTests.tearDown
    cli = fixtures.HarnessTests.cli
    start = fixtures.HarnessTests.start
    wait = fixtures.HarnessTests.wait
    db_job = fixtures.HarnessTests.db_job
    db_run = fixtures.HarnessTests.db_run
    review = fixtures.HarnessTests.review
    store = LifecycleCommandTests.store

    def prepare_bundle(self, text, name='doc.txt', before='original\n', scenario='normal'):
        import base64
        self.env['HARNESS_CONTENT_RULES'] = str(self.base / 'content-rules.json')
        (self.target / name).write_text(before)
        self.doc.update(read_scope=['.'], write_scope=['.'])
        job_id = self.start(scenario)
        self.wait(job_id)
        store = self.store()
        job = store.get(job_id)
        old = h.read_entry(self.target, name)
        new = dict(old, content=base64.b64encode(text.encode()).decode(), sha256=h.digest(text.encode()))
        bundle = h.read_json(job['bundle_path'])
        (self.target / 'safe.txt').write_text('safe before\n')
        safe = h.read_entry(self.target, 'safe.txt')
        changed = dict(safe, content=base64.b64encode(b'safe after\n').decode(),
                       sha256=h.digest(b'safe after\n'))
        bundle['entries'] = [dict(path='safe.txt', before=safe, after=changed),
                             dict(path=name, before=old, after=new)]
        bundle['violations'] = []
        h.save_json(job['bundle_path'], bundle)
        fingerprint = h.digest(h.canonical(bundle))
        store.patch(job_id, change_hash=fingerprint, reviewed_hash=fingerprint,
                    scope_check=dict(ok=True, violations=[]))
        return store, store.get(job_id), bundle

    def test_each_category_rejects_before_any_target_write(self):
        cases = [('record_id', 'DEC-' + '123'),
                 ('personal_path', '/Users/' + 'fixture-user/document'),
                 ('device', 'MacBook'), ('private_term', 'fixture-confidential-word'),
                 ('ai_tool', 'OpenAI')]
        for category, text in cases:
            with self.subTest(category=category):
                store, job, bundle = self.prepare_bundle(text + '\n')
                h.save_json(self.base / 'content-rules.json', dict(private_terms=[cases[3][1]]))
                before = {p.name: p.read_bytes() for p in self.target.iterdir() if p.is_file()}
                value, code = h.apply_job(store, job['job_id'], job['change_hash'], None,
                                         request_id='reject-' + category)
                self.assertEqual(code, 4)
                self.assertIn('doc.txt:1:' + category, value['reason'])
                self.assertEqual(before, {p.name: p.read_bytes() for p in self.target.iterdir() if p.is_file()})
                self.assertEqual(value['content_check']['violations'][0]['category'], category)
                if category == 'private_term':
                    self.assertNotIn(text, json.dumps(value))
                    for table in ('jobs', 'requests'):
                        rows = store.db.execute('SELECT * FROM ' + table).fetchall()
                        self.assertNotIn(text, str([tuple(row) for row in rows]))

    def test_archive_apply_rejection_and_unchecked_journal(self):
        word = 'fixture-private-word'
        for suffix, kind in [('zip', 'zip'), ('tar.gz', 'w:gz')]:
            with self.subTest(suffix=suffix):
                name = 'data.' + suffix
                store, job, bundle = self.prepare_bundle('placeholder', name)
                data = ArchiveContentTests.archive(self, word + '.txt',
                                                   ('DEC-' + '123\n' + word).encode(), kind)
                bundle['entries'][1]['after'].update(content=base64.b64encode(data).decode(), sha256=h.digest(data))
                h.save_json(job['bundle_path'], bundle)
                fingerprint = h.digest(h.canonical(bundle))
                store.patch(job['job_id'], change_hash=fingerprint, reviewed_hash=fingerprint)
                h.save_json(self.base / 'content-rules.json', dict(private_terms=[word]))
                value, code = h.apply_job(store, job['job_id'], fingerprint, None, request_id='archive-' + suffix)
                self.assertEqual(code, 4)
                self.assertIn(name + '![redacted].txt:1:record_id', value['reason'])
                self.assertIn(name + '![redacted].txt:2:private_term', value['reason'])
                self.assertNotIn(word, json.dumps(value))
                self.assertEqual((self.target / 'safe.txt').read_text(), 'safe before\n')
        store, job, _ = self.prepare_bundle('binary\0', 'data.bin')
        value, code = h.apply_job(store, job['job_id'], job['change_hash'], None, request_id='unchecked')
        self.assertEqual(code, 0)
        expected = [dict(path='data.bin', reason='binary')]
        self.assertEqual(value['content_check']['unchecked'], expected)
        journal = h.read_json(value['apply_result']['journal_path'])
        self.assertEqual(journal['content_check']['unchecked'], expected)

    def test_baseline_lines_and_code_model_names_are_allowed(self):
        for name, before, after in [('doc.txt', 'OpenAI\n', 'new\nOpenAI\nOpenAI\n'),
                                    ('model.py', 'original\n', 'MODEL = "OpenAI"\n')]:
            with self.subTest(name=name):
                store, job, _ = self.prepare_bundle(after, name, before)
                preview = h.summary(store, job)['content_check']
                self.assertTrue(preview['ok'])
                value, code = h.apply_job(store, job['job_id'], job['change_hash'], None,
                                         request_id='allowed-' + name)
                self.assertEqual(code, 0)
                self.assertEqual((self.target / name).read_text(), after)

    def test_result_preview_missing_config_and_bad_config(self):
        store, job, _ = self.prepare_bundle('clean\nMac mini\n')
        value = h.summary(store, job)['content_check']
        self.assertEqual(value['violations'], [dict(path='doc.txt', line=2, category='device')])
        self.assertIsNone(value['config_hash'])
        rules = self.base / 'content-rules.json'
        for raw in ('{', '[]', '{"private_terms":"bad"}', '{"unknown":[]}'):
            rules.write_text(raw)
            value, code = h.apply_job(store, job['job_id'], job['change_hash'], None,
                                     request_id='invalid-' + str(len(raw)))
            self.assertEqual(code, 4)
            self.assertFalse(value['content_check']['ok'])
            self.assertEqual((self.target / 'doc.txt').read_text(), 'original\n')

    def test_local_and_instruction_exemptions_are_recorded(self):
        for source in ('local', 'instruction'):
            with self.subTest(source=source):
                store, job, _ = self.prepare_bundle('MacBook\n')
                exception = dict(category='device', reason='제품 설명에 필요')
                if source == 'local':
                    h.save_json(self.base / 'content-rules.json',
                                dict(exempt={str(self.target): [exception]}))
                else:
                    (self.base / 'content-rules.json').unlink(missing_ok=True)
                    job['instruction']['content_exempt'] = [exception]
                    store.put(job)
                expected = [dict(exception, source=source)]
                self.assertEqual(h.summary(store, job)['content_check']['exemptions'], expected)
                value, code = h.apply_job(store, job['job_id'], job['change_hash'], None,
                                         request_id='exempt-' + source)
                self.assertEqual(code, 0)
                journal = h.read_json(value['apply_result']['journal_path'])
                self.assertEqual(journal['content_check']['exemptions'], expected)
                self.assertEqual(value['apply_result']['content_check']['exemptions'], expected)

    def test_invalid_exemptions_fail_schema_and_apply(self):
        schema = h.read_json(ROOT / 'schemas/instruction.schema.json')
        h.validate_schema(dict(self.doc, content_exempt=[]), schema, instruction_schema=True)
        for exception in (dict(category='device', reason=' '),
                          dict(category='private_term', reason='forbidden')):
            with self.subTest(exception=exception):
                doc = dict(self.doc, content_exempt=[exception])
                with self.assertRaises(h.HarnessError):
                    h.validate_schema(doc, schema, instruction_schema=True)
        store, job, _ = self.prepare_bundle('safe\n')
        h.save_json(self.base / 'content-rules.json',
                    dict(exempt={str(self.target): [dict(category='device', reason=' ')]}))
        _, code = h.apply_job(store, job['job_id'], job['change_hash'], None,
                              request_id='empty-local-reason')
        self.assertEqual(code, 4)

    def test_partial_uses_the_gate(self):
        store, job, _ = self.prepare_bundle('MacBook\n', scenario='partial')
        value, code = h.apply_job(store, job['job_id'], job['change_hash'], None,
                                 partial=True, remaining='dropped', note='부분 채택',
                                 request_id='partial-content')
        self.assertEqual(code, 4)
        self.assertIn('doc.txt:1:device', value['reason'])
        self.assertEqual((self.target / 'doc.txt').read_text(), 'original\n')

    def test_local_private_exemption_and_redacted_reason(self):
        word = 'fixture-private-vocabulary'
        store, job, _ = self.prepare_bundle(word + '\n')
        h.save_json(self.base / 'content-rules.json', dict(private_terms=[word],
                    exempt={str(self.target): [dict(category='private_term', reason=word + ' 사용 허용')]}))
        value, code = h.apply_job(store, job['job_id'], job['change_hash'], None,
                                 request_id='local-private-exemption')
        self.assertEqual(code, 0)
        self.assertNotIn(word, json.dumps(value))
        self.assertNotIn(word, Path(value['apply_result']['journal_path']).read_text())
        self.assertEqual(value['content_check']['exemptions'][0]['category'], 'private_term')

    def test_remote_receiver_rejects_the_same_bundle(self):
        import remote
        store, job, _ = self.prepare_bundle('MacBook\n')
        store.patch(job['job_id'], remote_managed=True, fence=1)
        job = store.get(job['job_id'])
        payload = dict(command='apply', owner_session='fixture-session', owner_epoch=1, files={},
                       arguments=dict(job_id=job['job_id'], request_id='remote-content',
                                      expect_revision=job['revision'], reviewed_hash=job['change_hash']))
        value, _ = remote.receive(store, payload)
        self.assertEqual(value['result']['code'], 4)
        self.assertIn('doc.txt:1:device', value['result']['reason'])
        self.assertEqual((self.target / 'safe.txt').read_text(), 'safe before\n')

    def test_recovery_rechecks_rules_and_rollback_remains_available(self):
        store, job, bundle = self.prepare_bundle('MacBook\n')
        rules = self.base / 'content-rules.json'
        h.save_json(rules, dict(exempt={str(self.target): [dict(category='device', reason='제품 설명')]}))
        def stop(event, *args):
            if event == 'journaled':
                raise SystemExit('fixture interruption')
        with mock.patch.object(h.apply_v2, 'checkpoint', side_effect=stop), self.assertRaises(SystemExit):
            h.apply_job(store, job['job_id'], job['change_hash'], None, request_id='interrupted-content')
        rules.unlink()
        journal = h.apply_v2.latest(store, job['job_id'])
        journal.pop('content_check')
        fields, code = h.apply_v2.run(store, job, journal, bundle)
        self.assertEqual(code, 4)
        self.assertIn('doc.txt:1:device', fields['reason'])
        self.assertEqual((self.target / 'safe.txt').read_text(), 'safe before\n')
        journal['direction'] = 'rollback'
        fields, code = h.apply_v2.run(store, job, journal, bundle)
        self.assertEqual(code, 0)
        self.assertEqual(fields['state'], 'review_ready')

    def test_document_extensions_boundaries_devices_and_binary(self):
        import base64
        import content_gate
        self.env['HARNESS_CONTENT_RULES'] = str(self.base / 'content-rules.json')
        with mock.patch.dict(os.environ, self.env):
            h.save_json(self.base / 'content-rules.json', dict(devices=['fixture-device']))
            def check(name, data):
                entry = dict(kind='file', content=base64.b64encode(data).decode())
                return content_gate.inspect(dict(target_dir=str(self.target)),
                    dict(entries=[dict(path=name, before=None, after=entry)]))
            for suffix in ('.md', '.rst', '.txt', '.adoc', '.MD'):
                self.assertEqual(check('doc' + suffix, b'cLaUdE')['violations'][0]['category'], 'ai_tool')
            self.assertTrue(check('doc.txt', b'OpenAIClient opusfile /Users/Shared/item')['ok'])
            for text in ('Codex가 썼다', 'Claude로 검토', '(gpt-6 판정)'):
                self.assertEqual(check('doc.md', text.encode())['violations'][0]['category'], 'ai_tool')
            self.assertEqual(check('code.py', '결정DEC-1 참고'.encode())['violations'][0]['category'],
                             'record_id')
            self.assertEqual(check('code.py', b'FIXTURE-DEVICE')['violations'][0]['category'], 'device')
            self.assertTrue(check('data.bin', b'OpenAI\0')['ok'])
            self.assertTrue(check('data.bin', b'OpenAI\xff')['ok'])


class ArchiveContentTests(unittest.TestCase):
    def setUp(self):
        self.rules = mock.patch.dict(os.environ, HARNESS_CONTENT_RULES=str(ROOT / 'tests' / 'absent-content-rules.json'))
        self.rules.start()
        self.addCleanup(self.rules.stop)

    def archive(self, name, data, kind='zip'):
        output = io.BytesIO()
        if kind == 'zip':
            with zipfile.ZipFile(output, 'w') as archive:
                archive.writestr(name, data)
        else:
            with tarfile.open(fileobj=output, mode=kind) as archive:
                member = tarfile.TarInfo(name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        return output.getvalue()

    def check(self, name, data, instruction=None, config=None):
        import content_gate
        entry = dict(kind='file', content=base64.b64encode(data).decode())
        with mock.patch.object(content_gate.Path, 'read_bytes', return_value=json.dumps(config or {}).encode()):
            job = dict(job_id='fixture', target_dir='/fixture', instruction=instruction or {})
            bundle = dict(entries=[dict(path=name, before=None, after=entry)])
            result = content_gate.inspect(job, bundle)
            if result['violations']:
                with self.assertRaises(h.HarnessError) as raised:
                    h.check_content(job, bundle)
                self.assertEqual(str(raised.exception), content_gate.rejection(result))
            else:
                self.assertEqual(h.check_content(job, bundle), result)
            return result

    def test_archive_formats_and_nested_text(self):
        for suffix, kind in [('zip', 'zip'), ('tar', 'w'), ('tar.gz', 'w:gz'),
                             ('tgz', 'w:gz'), ('tar.bz2', 'w:bz2'), ('tar.xz', 'w:xz')]:
            with self.subTest(suffix=suffix):
                result = self.check('data.' + suffix, self.archive('doc.txt', b'DEC-' + b'123\n', kind))
                self.assertEqual(result['violations'], [dict(path='data.' + suffix + '!doc.txt', line=1, category='record_id')])
        data = self.archive('inner.tar.gz', self.archive('doc.txt', b'DEC-' + b'123', 'w:gz'))
        self.assertFalse(self.check('outer.zip', data)['ok'])
        self.assertFalse(self.check('third.zip', self.archive('outer.zip', data))['ok'])
        result = self.check('fourth.zip', self.archive('third.zip', self.archive('outer.zip', data)))
        self.assertEqual(result['unchecked'][0]['reason'], 'archive_limit')
        self.assertFalse(self.check('doc.txt.gz', gzip.compress(b'DEC-' + b'123'))['ok'])

    def test_unchecked_and_limits(self):
        import content_gate
        for name, data, reason in [('data.bin', b'a\0', 'binary'), ('data.dat', b'\xff', 'not_utf8'),
                                   ('bad.zip', b'broken', 'archive_error'), ('bad.tar.gz', b'broken', 'archive_error')]:
            with self.subTest(name=name):
                result = self.check(name, data)
                self.assertTrue(result['ok'])
                self.assertEqual(result['unchecked'], [dict(path=name, reason=reason)])
        for constant, limit in [('MAX_ARCHIVE_BYTES', 2), ('MAX_ARCHIVE_MEMBERS', 0)]:
            with mock.patch.object(content_gate, constant, limit, create=True):
                result = self.check('data.zip', self.archive('doc.txt', b'long text'))
                self.assertTrue(result['ok'])
                self.assertEqual(result['unchecked'][0]['reason'], 'archive_limit')

    def test_paths_redaction_and_exemptions(self):
        word = 'fixture-private-word'
        config = dict(private_terms=[word])
        result = self.check('DEC-' + '123-' + word + '.txt', b'clean', config=config)
        self.assertEqual({v['category'] for v in result['violations']}, {'record_id', 'private_term'})
        self.assertTrue(all(v['line'] == 0 for v in result['violations']))
        self.assertNotIn(word, json.dumps(result))
        data = self.archive(word + '.txt', (word + '\nDEC-' + '123').encode())
        result = self.check('data.zip', data, config=config)
        self.assertFalse(result['ok'])
        self.assertNotIn(word, json.dumps(result))
        config['exempt'] = {'/fixture': [dict(category='private_term', reason='fixture')]}
        instruction = dict(content_exempt=[dict(category='record_id', reason='fixture')])
        self.assertTrue(self.check('DEC-' + '123-' + word + '.zip', data, instruction, config)['ok'])
        self.assertTrue(self.check('OpenAI.py', b'clean')['ok'])
        self.assertFalse(self.check('OpenAI.md', b'clean')['ok'])

    def test_link_encrypted_and_binary_members(self):
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode='w') as archive:
            member = tarfile.TarInfo('link')
            member.type = tarfile.SYMTYPE
            member.linkname = '../../outside'
            archive.addfile(member)
        self.assertEqual(self.check('data.tar', output.getvalue())['unchecked'],
                         [dict(path='data.tar!link', reason='archive_error')])
        output = io.BytesIO()
        with zipfile.ZipFile(output, 'w') as archive:
            member = zipfile.ZipInfo('link')
            member.external_attr = 0o120777 << 16
            archive.writestr(member, '../../outside')
        self.assertEqual(self.check('data.zip', output.getvalue())['unchecked'],
                         [dict(path='data.zip!link', reason='archive_error')])
        data = bytearray(self.archive('doc.txt', b'clean'))
        central = data.index(b'PK\x01\x02')
        data[6] |= 1
        data[central + 8] |= 1
        self.assertEqual(self.check('data.zip', bytes(data))['unchecked'],
                         [dict(path='data.zip!doc.txt', reason='archive_error')])
        self.assertEqual(self.check('data.zip', self.archive('image.bin', b'\0'))['unchecked'],
                         [dict(path='data.zip!image.bin', reason='binary')])


if __name__ == '__main__':
    unittest.main()
