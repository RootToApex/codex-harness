"""Queue order, evidence, waiting and request admission without a real worker or launchd."""
import base64
import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

import apply_v2
import harness as h
from tests.test_apply_v2 import entry
from tests.test_lifecycle_v2 import report

SESSION = 'admission-tests'
# Leaves a complete result and exits before the parent can identify it.
FINISHED_GUARD = """
import json, sys
from pathlib import Path
spec_path = Path(sys.argv[4])
spec = json.loads(spec_path.read_text())
Path(spec['cwd'], 'doc.txt').write_text('changed')
(spec_path.parent / 'report.json').write_text(spec['env']['REPORT'])
print(json.dumps({'type': 'thread.started', 'thread_id': 'thread'}))
print(json.dumps({'type': 'turn.completed', 'usage': {}}))
spec_path.with_suffix('.result.json').write_text(json.dumps({'exit_code': 0, 'timed_out': False}))
"""


class AdmissionFixture(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.base = Path(stack.enter_context(tempfile.TemporaryDirectory(
            prefix='admission-', dir=os.environ.get('TMPDIR', tempfile.gettempdir())))).resolve()
        stack.enter_context(mock.patch.dict(
            os.environ, HARNESS_STATE_DIR=str(self.base / 'state'), HARNESS_TMP_BASE=str(self.base),
            HARNESS_WORKER_HOME=str(self.base / 'worker'), HARNESS_CODEX_CMD=json.dumps(['/usr/bin/true']),
            HARNESS_CONTENT_RULES=str(self.base / 'content-rules.json'),
            CLAUDE_CODE_SESSION_ID=SESSION, CLAUDE_PID=str(os.getpid())))
        os.environ.pop('HARNESS_MAX_WORKERS', None)
        stack.enter_context(mock.patch.object(h.lc, 'boot_id', return_value='admission-test-boot'))
        self.store = h.Store()
        self.addCleanup(self.store.db.close)
        self.target = self.base / 'target'
        self.target.mkdir()

    def job(self, name, state, **fields):
        raw = self.store.root / 'jobs' / name / 'raw'
        raw.mkdir(parents=True)
        job = dict(job_id=name, latest_run_id=name + '-run', created=1, instruction_hash=name, state=state,
                   reason='fixture', max_workers=None, target_dir=str(self.target),
                   instruction=dict(write_scope=['.'], checks=[]),
                   responsible=dict(kind='session', id=SESSION, epoch=1), **fields)
        self.store.put(job)
        self.store.put_run(dict(job_id=name, run_id=job['latest_run_id'], sequence=1,
                                artifact_dir=str(raw), usage={}))
        return job

    def bundle(self, job, text='after\n', *, entries=None):
        (self.target / 'doc.txt').write_text('before\n')
        if entries is None:
            entries = [dict(path='doc.txt', before=h.read_entry(self.target, 'doc.txt'), after=entry(text))]
        bundle = dict(job_id=job['job_id'], entries=entries, violations=[])
        fingerprint = h.digest(h.canonical(bundle))
        path = self.base / (job['job_id'] + '-' + fingerprint[:8] + '.json')
        h.save_json(path, bundle)
        return self.store.patch(job['job_id'], bundle_path=str(path), change_hash=fingerprint,
                                actual_changes=[e['path'] for e in entries],
                                target_identity=h.directory_identity(self.target),
                                preservation=dict(ok=True), scope_check=dict(ok=True, violations=[]))


class QueueOrderTests(AdmissionFixture):
    def setUp(self):
        super().setUp()
        self.alive = h.proc_identity(os.getpid())
        self.dead = dict(self.alive, birth=[0, 0])

    def supervise(self, job):
        """One supervisor poll; returns whether the job left the queue."""
        def waiting(_):
            self.store.patch(job['job_id'], state='cancelled')
        with mock.patch.object(h.time, 'sleep', side_effect=waiting), \
             mock.patch.object(h.coalition, 'identity', return_value=dict(
                 host='fixture', boot='admission-test-boot', coalition=42, label='fixture')), \
             mock.patch.object(h, 'execute') as execute:
            h.supervise(self.store, job['job_id'])
        return execute.called

    def test_freed_slot_goes_to_the_earliest_live_waiter(self):
        first = self.job('first', 'queued', enqueue_seq=1, supervisor=self.alive)
        later = self.job('later', 'queued', enqueue_seq=2)
        with mock.patch.object(h, 'RUN_SLOT_COUNT', 1):
            self.assertFalse(self.supervise(later))
            self.assertTrue(self.supervise(first))

    def test_waiters_start_together_when_slots_cover_them(self):
        first = self.job('first', 'queued', enqueue_seq=1, supervisor=self.alive)
        later = self.job('later', 'queued', enqueue_seq=2)
        with mock.patch.object(h, 'RUN_SLOT_COUNT', 2):
            self.assertTrue(self.supervise(later))
            self.assertTrue(self.supervise(first))

    def test_waiters_that_cannot_leave_do_not_hold_the_last_slot(self):
        self.job('occupant', 'running')
        cases = {'no supervisor': [dict(supervisor=None)],
                 'dead supervisor': [dict(supervisor=self.dead)],
                 'worker limit reached': [dict(supervisor=self.alive, max_workers=1)],
                 'worker limit behind a dead head': [dict(supervisor=self.dead),
                                                     dict(supervisor=self.alive, max_workers=9)]}
        sequence = 0
        for name, earlier in cases.items():
            with self.subTest(name), mock.patch.object(h, 'RUN_SLOT_COUNT', 1):
                ahead = []
                for fields in earlier:
                    sequence += 1
                    ahead.append(self.job('ahead-%d' % sequence, 'queued', enqueue_seq=sequence))
                    self.store.patch(ahead[-1]['job_id'], **fields)
                sequence += 1
                later = self.job('later-%d' % sequence, 'queued', enqueue_seq=sequence)
                self.assertTrue(self.supervise(later))
                for job in ahead + [later]:
                    self.store.patch(job['job_id'], state='cancelled')
                with self.store.transaction():
                    self.store.db.execute("UPDATE resources SET state='released' WHERE kind='tmp_slot'")
                (h.run_tmp_parent() / 'slot-00' / h.RUN_SLOT_LEASE).unlink()

    def test_startable_limited_waiter_keeps_its_place(self):
        self.job('limited', 'queued', enqueue_seq=1, supervisor=self.alive)
        self.store.patch('limited', max_workers=1)
        later = self.job('later', 'queued', enqueue_seq=2)
        with mock.patch.object(h, 'RUN_SLOT_COUNT', 1):
            self.assertFalse(self.supervise(later))

    def test_full_pool_poll_does_not_read_the_queue(self):
        waiting = self.job('waiting', 'queued', enqueue_seq=1)
        statements = []
        with mock.patch.object(h, 'RUN_SLOT_COUNT', 1):
            h.claim_run_slot(self.store, self.job('occupant', 'running'))
            self.store.db.set_trace_callback(statements.append)
            self.assertFalse(self.supervise(waiting))
        self.assertFalse([sql for sql in statements if "state='queued'" in sql and sql.startswith('SELECT')])


class ExternalEvidenceTests(AdmissionFixture):
    def test_apply_rejects_evidence_that_carries_an_error(self):
        check = dict(id='hub-check', actor='hub', command=['make', 'test'], cwd='.', required=True, expected='0')
        job = self.job('evidence', 'review_ready')
        self.store.patch('evidence', instruction=dict(job['instruction'], checks=[check]))
        job = self.bundle(job)
        self.store.patch('evidence', reviewed_hash=job['change_hash'])
        path = self.base / 'evidence.json'
        record = dict(id='hub-check', actor='ci', source='log', environment='fixture', command=check['command'],
                      passed=True, exit_code=0)
        def apply(name, **fields):
            h.save_json(path, dict(job_id='evidence', change_hash=job['change_hash'], checks=[dict(record, **fields)]))
            return h.apply_job(self.store, 'evidence', job['change_hash'], str(path), request_id=name)
        value, code = apply('contradictory', error='시간 초과')
        self.assertEqual((code, value['state']), (4, 'review_ready'))
        self.assertIn('필수 검증 미충족', value['reason'])
        self.assertEqual((self.target / 'doc.txt').read_text(), 'before\n')
        value, code = apply('clean', error=None)
        self.assertEqual((code, value['state']), (0, 'applied'))


class WaitTests(AdmissionFixture):
    def test_completion_saved_after_the_read_is_returned(self):
        self.job('finishing', 'running', supervisor=dict(pid=1, pgid=1, birth=[0, 0]))
        def finished(_):
            self.store.patch('finishing', state='review_ready', reason='completed')
            return False
        with mock.patch.object(h, 'same_process', side_effect=finished):
            value, code = h._wait_job(self.store, 'finishing', timeout=5)
        self.assertEqual((value['state'], value['reason'], code), ('review_ready', 'completed', 0))
        self.assertNotIn('reason_code', value)

    def test_replacement_supervisor_is_judged_again(self):
        self.job('replaced', 'running', supervisor=dict(pid=1, pgid=1, birth=[0, 0]))
        seen = []
        def observe(identity):
            seen.append(identity)
            if len(seen) == 1:
                self.store.patch('replaced', supervisor=h.proc_identity(os.getpid()))
                return False
            return True
        with mock.patch.object(h, 'same_process', side_effect=observe):
            value, code = h._wait_job(self.store, 'replaced', timeout=0)
        self.assertEqual((value['reason'], code), ('아직 실행 중: 대기 시간 초과', 3))

    def test_unchanged_job_without_supervisor_is_still_lost(self):
        self.job('lost', 'running', supervisor=dict(h.proc_identity(os.getpid()), birth=[0, 0]))
        value, code = h._wait_job(self.store, 'lost', timeout=5)
        self.assertEqual((value['reason_code'], code), ('supervisor_lost', 1))


class ContentPreviewTests(AdmissionFixture):
    def setUp(self):
        super().setUp()
        self.reads = []
        inspect, checked_bundle = h.content_gate.inspect, h.checked_bundle
        def observe(name, original):
            def call(*args):
                self.reads.append((name, self.store.db.in_transaction))
                return original(*args)
            return call
        for owner, name, original in ((h.content_gate, 'inspect', inspect), (h, 'checked_bundle', checked_bundle)):
            patch = mock.patch.object(owner, name, side_effect=observe(name, original))
            patch.start()
            self.addCleanup(patch.stop)

    def ready(self, name, state='review_ready', text='after\n', **fields):
        entries = fields.pop('entries', None)
        job = self.bundle(self.job(name, state, **fields), text, entries=entries)
        self.preview = h.summary(self.store, job)['content_check']
        self.reads.clear()
        return job

    def check(self, request_id, value):
        self.assertTrue(self.reads)
        self.assertEqual([name for name, locked in self.reads if locked], [])
        self.assertEqual(value['content_check'], self.preview)
        saved = self.store.db.execute('SELECT result FROM requests WHERE request_id=?', (request_id,)).fetchone()[0]
        self.assertEqual(json.loads(saved), json.loads(json.dumps(value)))

    def test_dispositions_and_rejections_inspect_outside_the_write_transaction(self):
        cases = (('result', dict(reviewed=None), 'review_ready', 0),
                 ('result', dict(reviewed='wrong'), 'review_ready', 4),
                 ('close', dict(outcome='rejected', note='사유'), 'closed', 0),
                 ('close', dict(outcome='accepted', note='사유'), 'review_ready', 2),
                 ('close', dict(outcome='rejected', note=''), 'review_ready', 2),
                 ('cancel', dict(reason='사유'), 'cancelled', 0),
                 ('take', {}, 'review_ready', 2),
                 ('handoff', {}, 'review_ready', 2))
        for index, (command, options, state, expected) in enumerate(cases):
            with self.subTest(command=command, options=options):
                job = self.ready('job-%d' % index, text='Mac mini\n')
                if 'reviewed' in options:
                    options = dict(reviewed=options['reviewed'] or job['change_hash'])
                value, code = h.dispose_job(self.store, command, job['job_id'], options, request_id='r-%d' % index)
                self.assertEqual((code, value['state']), (expected, state), value['reason'])
                self.assertEqual(self.preview['violations'][0]['category'], 'device')
                self.check('r-%d' % index, value)

    def test_empty_result_is_accepted_outside_the_write_transaction(self):
        self.ready('empty', entries=[])
        value, code = h.dispose_job(self.store, 'close', 'empty', dict(outcome='accepted', note='채택'),
                                    request_id='accept')
        self.assertEqual((code, value['state']), (0, 'closed'))
        self.check('accept', value)

    def test_owner_job_is_taken_outside_the_write_transaction(self):
        job = self.ready('owned')
        self.store.patch('owned', responsible=dict(kind='owner', id=None, epoch=1))
        value, code = h.dispose_job(self.store, 'take', job['job_id'], {}, request_id='take')
        self.assertEqual((code, value['responsible']['id']), (0, SESSION))
        self.check('take', value)

    def test_apply_and_its_rejections_inspect_outside_the_write_transaction(self):
        job = self.ready('applied')
        value, code = h.apply_job(self.store, 'applied', job['change_hash'], None, request_id='unreviewed')
        self.assertEqual(code, 4)
        self.check('unreviewed', value)
        self.store.patch('applied', reviewed_hash=job['change_hash'])
        self.reads.clear()
        value, code = h.apply_job(self.store, 'applied', job['change_hash'], None, request_id='apply')
        self.assertEqual((code, value['state']), (0, 'applied'))
        self.check('apply', value)
        job = self.ready('refused', text='Mac mini\n', reviewed_hash='pending')
        self.store.patch('refused', reviewed_hash=job['change_hash'])
        value, code = h.apply_job(self.store, 'refused', job['change_hash'], None, request_id='refused')
        self.assertEqual((code, value['state']), (4, 'review_ready'))
        self.check('refused', value)

    def test_recovery_and_pending_replay_inspect_outside_the_write_transaction(self):
        job = self.ready('interrupted')
        self.store.patch('interrupted', reviewed_hash=job['change_hash'])
        with mock.patch.object(h, 'execute_apply', side_effect=KeyboardInterrupt), \
             self.assertRaises(KeyboardInterrupt):
            h.apply_job(self.store, 'interrupted', job['change_hash'], None, request_id='pending')
        self.reads.clear()
        value, code = h.apply_job(self.store, 'interrupted', job['change_hash'], None, request_id='pending')
        self.assertEqual((code, value['request_status']), (0, 'running'))
        self.assertEqual(value['content_check'], self.preview)
        self.assertEqual([name for name, locked in self.reads if locked], [])
        with self.store.transaction():
            self.store.db.execute('DELETE FROM ops')
        value, code = h.recover_apply(self.store, 'interrupted', 'forward', request_id='recover')
        self.assertEqual(code, 4)
        self.check('recover', value)

    def test_giving_up_on_a_broken_recovery_inspects_outside_the_write_transaction(self):
        job = self.ready('broken')
        self.store.patch('broken', reviewed_hash=job['change_hash'])
        with mock.patch.object(h, 'execute_apply', side_effect=KeyboardInterrupt), \
             self.assertRaises(KeyboardInterrupt):
            h.apply_job(self.store, 'broken', job['change_hash'], None, request_id='broken')
        journal = self.base / 'journal.json'
        journal.write_text('{broken')
        with self.store.transaction():
            self.store.db.execute("UPDATE apply_attempts SET stage='journaled',journal_path=?", (str(journal),))
            self.store.db.execute("UPDATE ops SET process='{}'")
        with mock.patch.object(h.lc, 'alive', return_value=False):
            for _ in range(2):
                with self.assertRaises(ValueError):
                    apply_v2.reconcile_job(self.store, 'broken')
            self.reads.clear()
            apply_v2.reconcile_job(self.store, 'broken')
        value = h.request_status(self.store, 'broken')['result']
        self.assertEqual((value['state'], value['code']), ('apply_interrupted', 4))
        self.check('broken', value)

    def test_preview_follows_a_bundle_replaced_before_admission(self):
        self.ready('replaced')
        inspect = h.content_gate.inspect.side_effect
        def replace(job, bundle):
            h.content_gate.inspect.side_effect = inspect
            value = inspect(job, bundle)
            self.bundle(job, 'Mac mini\n')
            return value
        h.content_gate.inspect.side_effect = replace
        value, code = h.cancel_job(self.store, 'replaced', '사유', request_id='cancel')
        self.assertEqual((code, value['state']), (0, 'cancelled'))
        self.preview = h.content_gate.inspect(self.store.get('replaced'), h.checked_bundle(self.store.get('replaced')))
        self.assertFalse(self.preview['ok'])
        self.check('cancel', value)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM requests").fetchone()[0], 1)


class InputReadTests(AdmissionFixture):
    def setUp(self):
        super().setUp()
        for name in ('check_worker_home', 'spawn_supervisor', 'publish_cli_version'):
            patch = mock.patch.object(h, name)
            patch.start()
            self.addCleanup(patch.stop)
        for name in ('read', 'write'):
            (self.target / name).write_text(name)
        self.doc = h.read_json(h.ROOT / 'examples/instruction-edit.json')
        self.doc.update(target_dir=str(self.target), read_scope=['read'], write_scope=['write'], checks=[],
                        title='처음 제목')
        self.doc['empty_reasons']['checks'] = '접수 시험'
        self.path = self.base / 'instruction.json'
        h.save_json(self.path, self.doc)

    def fingerprint(self, request_id):
        return self.store.db.execute('SELECT fingerprint FROM requests WHERE request_id=?', (request_id,)).fetchone()[0]

    def run_input(self, value):
        return base64.b64decode(self.store.run(value['run_id'])['pending_input'])

    def test_contract_input_and_fingerprint_share_one_instruction_read(self):
        original = self.path.read_bytes()
        expected = h.request_fingerprint('start', None, dict(
            instruction=str(self.path), session_id=SESSION, expect_revision=None, expect_epoch=1))
        validate = h.instruction
        def replaced(source):
            value = validate(source)
            h.save_json(self.path, dict(self.doc, title='바뀐 제목'))
            return value
        with mock.patch.object(h, 'instruction', side_effect=replaced):
            value, code = h.start(self.store, self.path, request_id='start')
        self.assertEqual(code, 0)
        self.assertEqual(self.store.get(value['job_id'])['instruction']['title'], '처음 제목')
        self.assertEqual(self.run_input(value), original)
        self.assertEqual(self.fingerprint('start'), expected)

    def test_instruction_replaced_before_validation_is_not_used(self):
        check = h.check_worker_home
        check.side_effect = lambda: h.save_json(self.path, dict(self.doc, title='바뀐 제목'))
        original = self.path.read_bytes()
        value, code = h.start(self.store, self.path, request_id='start')
        self.assertEqual(code, 0)
        self.assertEqual(self.store.get(value['job_id'])['instruction']['title'], '처음 제목')
        self.assertEqual(self.run_input(value), original)

    def test_unreadable_instruction_is_still_a_recorded_rejection(self):
        missing = self.base / 'missing.json'
        value, code = h.start(self.store, missing, request_id='missing')
        self.assertEqual((code, value['rejected']), (2, True))
        self.assertIn('지시서 읽기 실패', value['reason'])

    def test_duplicate_start_previews_its_bundle_outside_the_write_transaction(self):
        value, _ = h.start(self.store, self.path, request_id='first')
        self.bundle(self.store.get(value['job_id']), entries=[])
        locked = []
        inspect = h.content_gate.inspect
        def observe(*args):
            locked.append(self.store.db.in_transaction)
            return inspect(*args)
        with mock.patch.object(h.content_gate, 'inspect', side_effect=observe):
            again, code = h.start(self.store, self.path, request_id='second')
        self.assertEqual((code, again['deduplicated'], again['job_id']), (0, True, value['job_id']))
        self.assertTrue(again['content_check']['ok'])
        self.assertEqual(locked, [False])

    def resumable_job(self):
        value, _ = h.start(self.store, self.path, request_id='start')
        job_id = value['job_id']
        work = self.base / 'work'
        work.mkdir()
        job = self.store.get(job_id)
        h.save_json(job['instruction_path'], job['instruction'])
        self.store.patch(job_id, state='awaiting_input', thread_id='thread', work_dir=str(work),
                         checkpoint_hash=h.digest(h.canonical(h.snapshot(work))))
        return job_id

    def test_resume_previews_its_bundle_outside_the_write_transaction(self):
        job_id = self.resumable_job()
        self.bundle(self.store.get(job_id), entries=[])
        answer = self.base / 'answer.txt'
        answer.write_text('답')
        locked = []
        inspect, snapshot = h.content_gate.inspect, h.snapshot
        def observe(*args):
            locked.append(self.store.db.in_transaction)
            return inspect(*args)
        with mock.patch.object(h.content_gate, 'inspect', side_effect=observe), \
             mock.patch.object(h, 'snapshot', side_effect=snapshot) as snapshots:
            value, code = h.resume_job(self.store, job_id, answer, request_id='resume')
            rejected, rejected_code = h.resume_job(self.store, job_id, answer, request_id='again')
        self.assertEqual((code, value['state'], rejected_code), (0, 'queued', 2))
        self.assertTrue(value['content_check']['ok'] and rejected['content_check']['ok'])
        self.assertTrue(locked)
        self.assertFalse(any(locked))
        snapshots.assert_called_once()

    def test_resume_input_and_fingerprint_share_one_read(self):
        job_id = self.resumable_job()
        answer = self.base / 'answer.txt'
        answer.write_text('처음 답')
        revision = self.store.get(job_id)['revision']
        expected = h.request_fingerprint('resume', job_id, dict(
            input=str(answer), session_id=SESSION, expect_revision=revision, expect_epoch=1))
        prepare = h.prepare_write_parents
        def replaced(*args):
            answer.write_text('바뀐 답')
            return prepare(*args)
        with mock.patch.object(h, 'prepare_write_parents', side_effect=replaced):
            value, code = h.resume_job(self.store, job_id, answer, request_id='resume', expect_revision=revision)
        self.assertEqual((code, value['state']), (0, 'queued'), value['reason'])
        self.assertEqual(self.run_input(value).decode(), '처음 답')
        self.assertEqual(self.fingerprint('resume'), expected)


class FinishedGuardTests(AdmissionFixture):
    def launch(self, source):
        job = self.job('quick', 'running', work_dir=str(self.target), policy_hash='policy', mcp_names=[],
                       thread_id='thread', codex_command=['/usr/bin/true'], supervisor=None)
        self.store.patch('quick', instruction=dict(
            mode='edit', model='fake', model_reason='시험', reasoning_effort='low',
            acceptance_criteria=['파일 수정'], write_scope=['doc.txt'], checks=[]))
        prompt = self.base / 'input.txt'
        prompt.write_text('시험')
        self.store.patch_run(job['latest_run_id'], input_path=str(prompt),
                             coalition=dict(coalition=1), usage={})
        identify = h.proc_identity
        def after_exit(pid):
            # A zombie is None on some systems and an uncertain identity on others.
            deadline = time.monotonic() + 10
            while True:
                identity = identify(pid)
                if pid == os.getpid() or identity is None:
                    return identity
                if time.monotonic() > deadline:
                    raise AssertionError('guard did not exit')
                time.sleep(.01)
        with contextlib.ExitStack() as stack:
            for obj, name, value in (
                    (h, 'check_worker_home', None), (h, 'prepare', None), (h, 'policy_fingerprint', 'policy'),
                    (h, 'permission_args', []), (h, 'command_for', ['fake']),
                    (h, 'model_cli_env', dict(REPORT=json.dumps(report()))), (h, 'allocate_run_tmp', self.base),
                    (h.brain_search, 'SearchIndex', None),
                    (h.brain_search, 'SearchRelay', contextlib.nullcontext())):
                stack.enter_context(mock.patch.object(obj, name, return_value=value))
            stack.enter_context(mock.patch.object(h, 'GUARD_ENTRY', [sys.executable, '-c', source]))
            stack.enter_context(mock.patch.object(h, 'proc_identity', side_effect=after_exit))
            h.execute(self.store, self.store.get('quick'))
        return self.store.get('quick')

    def test_result_left_by_a_finished_guard_is_used(self):
        job = self.launch(FINISHED_GUARD)
        self.assertEqual((job['state'], job['reason']), ('review_ready', 'completed'))
        self.assertEqual(job['actual_changes'], ['doc.txt'])
        self.assertEqual(self.store.run('quick-run')['exit_code'], 0)

    def test_exiting_child_is_awaited_before_it_counts_as_unidentified(self):
        for failure in (dict(return_value=None), dict(side_effect=h.HarnessError('프로세스 식별 불확실'))):
            with self.subTest(failure=failure), mock.patch.object(h, 'proc_identity', **failure):
                proc = h.subprocess.Popen(['/bin/sleep', '0.2'])
                self.addCleanup(proc.wait)
                self.assertIsNone(h.child_identity(proc))
                self.assertEqual(proc.returncode, 0)

    def test_running_guard_without_identity_is_still_an_error(self):
        job = self.job('unknown', 'running', codex_command=['/usr/bin/true'])
        self.store.patch_run(job['latest_run_id'], coalition=dict(coalition=1))
        run = self.store.run(job['latest_run_id'])
        with mock.patch.object(h, 'proc_identity', return_value=None), \
             mock.patch.object(h.subprocess, 'Popen') as popen, \
             self.assertRaisesRegex(h.HarnessError, '자원 식별 실패'):
            popen.return_value.poll.return_value = None
            popen.return_value._harness_group_killed = False
            h.guarded_popen(self.store, job, run, 'worker', ['fake'], 5, cwd=self.base, env={})
        popen.return_value.terminate.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
