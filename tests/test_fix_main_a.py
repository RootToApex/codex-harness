"""Regression tests for the supervisor's resume and verification decisions."""
import contextlib
import errno
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

import harness as h
from tests.test_lifecycle_v2 import report


class MainFixTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        temporary = tempfile.TemporaryDirectory(prefix='harness-main-', dir=os.environ.get('TMPDIR', tempfile.gettempdir()))
        self.base = Path(stack.enter_context(temporary)).resolve()
        stack.enter_context(mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.base / 'state'),
                                            HARNESS_WORKER_HOME=str(self.base / 'worker')))
        stack.enter_context(mock.patch.object(h.lc, 'write_snapshots'))
        self.store = h.Store()
        self.addCleanup(self.store.db.close)
        self.work = self.base / 'work'
        self.work.mkdir()
        self.input = self.base / 'input.txt'
        self.input.write_text('파일 작업을 이어서 한다')
        self.allocate_tmp = mock.Mock(return_value=self.base)
        instruction = dict(mode='edit', model='fake', model_reason='오프라인 시험',
                           reasoning_effort='low', acceptance_criteria=['파일 수정'],
                           write_scope=['doc.txt'], checks=[])
        self.job = dict(job_id='job', created=1, instruction_hash='instruction',
                        target_dir=str(self.work), work_dir=str(self.work), policy_hash='policy',
                        state='running', thread_id='thread', mcp_names=[], instruction=instruction)
        self.store.put(self.job)
        with self.store.transaction():
            self.store.add_run(self.job, self.input)
            self.store.put(self.job)

    def execute(self, worker):
        h.materialize_raw(self.store, self.job)
        self.store.patch('job', state='running')
        with contextlib.ExitStack() as stack:
            for obj, name, value in (
                    (h, 'check_worker_home', None), (h, 'prepare', None),
                    (h, 'policy_fingerprint', 'policy'), (h, 'permission_args', []),
                    (h, 'command_for', ['fake']), (h, 'model_cli_env', {}),
                    (h.brain_search, 'SearchIndex', None),
                    (h.brain_search, 'SearchRelay', contextlib.nullcontext())):
                stack.enter_context(mock.patch.object(obj, name, return_value=value))
            stack.enter_context(mock.patch.object(h, 'run_guarded', side_effect=worker))
            stack.enter_context(mock.patch.object(h, 'allocate_run_tmp', self.allocate_tmp))
            h.execute(self.store, self.store.get('job'))
        return self.store.get('job')

    def worker(self, value=None, *, scope_violation=False, rc=0, stop=None, extra_output='', stderr='', changes=True):
        def run(cmd, *, raw, **kwargs):
            doc = self.work / 'doc.txt'
            if changes:
                doc.write_text('일꾼이 수정한 파일')
            else:
                doc.unlink(missing_ok=True)
            outside = self.work / 'outside.txt'
            if scope_violation:
                outside.write_text('범위 밖 파일')
            else:
                outside.unlink(missing_ok=True)
            events = [{'type': 'thread.started', 'thread_id': 'thread'},
                      {'type': 'turn.completed', 'usage': {}}]
            (raw / 'stdout.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events) + extra_output)
            (raw / 'stderr.txt').write_text(stderr)
            if value is not None:
                h.save_json(raw / 'report.json', value)
            return rc, stop
        return run

    def set_checks(self, *, required=True):
        self.check = dict(id='verify', actor='harness', cwd='.', required=required,
                          command=['/usr/bin/python3', '-c', 'pass'])
        instruction = dict(self.job['instruction'], checks=[self.check])
        self.job = self.store.patch('job', instruction=instruction)

    def test_resume_restricts_file_work_only_for_report_contract(self):
        for reason in ('idle_timeout', 'total_timeout', 'usage_limit', 'transient_error',
                       'supervisor_lost', 'report_contract'):
            with self.subTest(reason=reason):
                self.job = self.store.patch('job', state='awaiting_continue', reason=reason,
                                            report_errors=['이전 실행의 보고 오류'])
                with self.store.transaction():
                    h.enqueue(self.store, self.job, self.input)
                observed = mock.Mock(side_effect=self.worker(rc=1, stop='usage_limit'))
                self.assertEqual(self.execute(observed)['reason'], 'usage_limit')
                observed.assert_called_once()
                prompt = observed.call_args.kwargs['input']
                repair = reason == 'report_contract'
                self.assertEqual('파일 작업을 더 하지 말고 보고만 다시 작성하라' in prompt, repair)
                self.assertEqual('이전 실행의 보고 오류' in prompt, repair)
                self.assertTrue(prompt.endswith('파일 작업을 이어서 한다'))

    def test_legacy_queued_resume_uses_prior_final_reason_for_report_repair(self):
        for reason in ('report_contract', 'supervisor_lost'):
            with self.subTest(reason=reason):
                h.materialize_raw(self.store, self.job)
                prior = self.store.patch_run(self.job['latest_run_id'], stop_reason='supervisor_lost')
                h.save_json(Path(prior['artifact_dir']) / 'execution.json', {'stop_reason': reason})
                self.job = self.store.patch('job', state='awaiting_continue', reason=reason,
                                            report_errors=['이전 실행의 보고 오류'])
                with self.store.transaction():
                    h.enqueue(self.store, self.job, self.input)
                queued = self.store.run(self.job['latest_run_id'])
                del queued['report_repair_errors']
                self.store.put_run(queued)
                observed = mock.Mock(side_effect=self.worker(rc=1, stop='usage_limit'))
                self.assertEqual(self.execute(observed)['reason'], 'usage_limit')
                prompt = observed.call_args.kwargs['input']
                self.assertEqual('보고만 다시 작성' in prompt, reason == 'report_contract')

    def test_cleanup_release_keeps_revision_from_review_ready_result(self):
        self.job = self.store.patch('job', state='review_ready', cleanup={'pending': True})
        rid = h.plan_resource(self.store, self.job, self.job['latest_run_id'], 'temporary',
                              {'path': str(self.base / 'released')})
        before = h.summary(self.store, self.store.get('job'))
        h._reconciler.resource_state(self.store, rid, 'released')
        after = h.summary(self.store, self.store.get('job'))
        self.assertEqual(after['cleanup'], {'ok': True, 'retained': False})
        self.assertEqual(after['revision'], before['revision'])

    def test_disposition_fields_alone_increment_revision_once_per_transaction(self):
        for fields in (dict(state='review_ready'), dict(reason='completed'),
                       dict(responsible={'kind': 'owner', 'id': None, 'epoch': 2}),
                       dict(reviewed_hash='reviewed'), dict(bundle_path='bundle'),
                       dict(change_hash='result'), dict(legacy_suspect=True),
                       dict(apply_result={'attempt': 'completed-attempt'})):
            with self.subTest(fields=fields):
                before = self.store.get('job')['revision']
                with self.store.transaction():
                    self.store.patch('job', summary='진행 기록')
                    self.assertEqual(self.store.get('job')['revision'], before)
                    self.store.patch('job', **fields)
                    self.store.patch('job', **fields)
                self.assertEqual(self.store.get('job')['revision'], before + 1)
                self.store.patch('job', **fields)
                self.assertEqual(self.store.get('job')['revision'], before + 1)

    def assert_check_preparation_failure(self, *, required):
        self.set_checks(required=required)
        value = report()
        final = self.execute(self.worker(value))
        expected = ('awaiting_continue', 'checks_failed') if required else ('review_ready', 'completed')
        self.assertEqual((final['state'], final['reason']), expected)
        self.assertTrue(h.resumable(final))
        self.assertEqual(h.checked_bundle(final)['entries'][0]['path'], 'doc.txt')
        run = self.store.run(final['latest_run_id'])
        raw = Path(run['artifact_dir'])
        self.assertEqual(h.read_json(raw / 'report.json'), value)
        self.assertEqual(h.digest(h.canonical(h.snapshot(self.work))), final['checkpoint_hash'])
        record, = run['verification']
        self.assertEqual(final['verification'], [record])
        self.assertEqual(h.read_json(raw / 'check-0.json'), record)
        self.assertEqual(h.read_json(raw / 'execution.json')['verification'], [record])
        h.verify_manifest(raw)
        self.assertEqual(record['change_hash'], final['change_hash'])
        self.assertFalse(record['passed'])
        self.assertIsNone(record['exit_code'])
        self.assertIn('check_preparation_error', record['error'])
        self.assertIn('injected', record['error'])
        if required:
            with self.assertRaisesRegex(h.HarnessError, '필수 harness 검증 미충족'):
                h.verify_evidence(self.store, final, None)
        else:
            self.assertEqual(h.verify_evidence(self.store, final, None), [record])

    def test_copy_failure_keeps_worker_result_available_for_review_and_retry(self):
        with mock.patch.object(h.shutil, 'copytree', side_effect=OSError(errno.ENOSPC, 'injected copy error')):
            self.assert_check_preparation_failure(required=True)

    def test_check_temp_failure_keeps_optional_check_from_blocking_review(self):
        self.allocate_tmp.side_effect = [self.base, h.HarnessError('injected temp error')]
        self.assert_check_preparation_failure(required=False)

    def test_checks_only_run_for_completed_and_usable_partial_results(self):
        self.set_checks(required=False)
        partial = dict(report('partial'), remaining_work=[dict(id='W1', what='남은 파일', criteria=['C1'])])
        question = dict(report('blocked'), blocking_questions=[dict(id='Q1', question='어느 파일인가요?',
                                                                    why='필수 선택', blocks=['C1'])])
        blocked = dict(report('blocked'), blockers=[dict(id='B1', what='자료 누락', needs='자료')])
        cases = [
            (report(), {}, 'review_ready', 'completed', True),
            (partial, {}, 'awaiting_continue', 'partial', True),
            (partial, {'scope_violation': True}, 'failed', 'scope_violation', False),
            (question, {}, 'awaiting_input', 'blocking_questions', False),
            (blocked, {}, 'awaiting_continue', 'blockers', True),
            (report('failed'), {}, 'failed', 'failed', False),
            (None, {}, 'awaiting_continue', 'report_contract', False),
            (None, {'rc': 1, 'stop': 'idle_timeout'}, 'awaiting_continue', 'idle_timeout', True),
            (report(), {'rc': 1}, 'failed', 'execution_error', False),
            (report(), {'stop': 'cancelled'}, 'cancelled', 'cancelled', False),
            (report(), {'changes': False}, 'review_ready', 'completed', True),
            (partial, {'changes': False}, 'awaiting_continue', 'partial', False),
        ]
        for value, kwargs, state, reason, should_run in cases:
            with self.subTest(reason=reason), mock.patch.object(h, 'run_harness_checks', return_value=[]) as checks:
                self.job = self.store.get('job')
                with self.store.transaction():
                    h.enqueue(self.store, self.job, self.input)
                final = self.execute(self.worker(value, **kwargs))
                self.assertEqual((final['state'], final['reason']), (state, reason))
                self.assertEqual(checks.call_count, int(should_run))
                if not should_run:
                    self.assertEqual(final['verification'], [])
                    self.assertEqual(self.store.run(final['latest_run_id'])['verification'], [])

    def test_required_check_failure_blocks_review_with_empty_bundle(self):
        self.set_checks()
        records = [dict(id=self.check['id'], actor='harness', command=self.check['command'],
                        exit_code=1, passed=False)]
        with mock.patch.object(h, 'run_harness_checks', return_value=records) as checks:
            final = self.execute(self.worker(report(), changes=False))

        self.assertEqual(h.checked_bundle(final)['entries'], [])
        self.assertEqual((final['state'], final['reason']), ('awaiting_continue', 'checks_failed'))
        checks.assert_called_once()
        self.assertEqual(final['verification'], records)

    def test_recoverable_changes_record_required_check_and_allow_partial_apply(self):
        self.set_checks()
        partial = dict(report('partial'), remaining_work=[dict(id='W1', what='남은 파일', criteria=['C1'])])
        blocked = dict(report('blocked'), blockers=[dict(id='B1', what='자료 누락', needs='자료')])
        cases = [
            ('partial', partial, {}),
            ('blockers', blocked, {}),
            ('idle_timeout', None, {'stop': 'idle_timeout'}),
            ('total_timeout', None, {'stop': 'total_timeout'}),
            ('usage_limit', None, {'rc': 1, 'stderr': '429 quota'}),
            ('transient_error', None, {'rc': 1, 'stderr': '503 unavailable'}),
        ]

        def passing_check(store, job, run, permissions):
            records = [dict(id=self.check['id'], actor='harness', command=self.check['command'],
                            change_hash=job['change_hash'], exit_code=0, passed=True,
                            run_id=run['run_id'], workspace_snapshot_hash=job['checkpoint_hash'])]
            store.patch_run(run['run_id'], check_confirmation=dict(
                change_hash=job['change_hash'], checkpoint_hash=job['checkpoint_hash'],
                records_hash=h.digest(h.canonical(records))))
            return records

        for reason, value, kwargs in cases:
            with self.subTest(reason=reason):
                target = self.base / reason
                target.mkdir()
                self.job = self.store.patch('job', target_dir=str(target), target_identity=h.directory_identity(target),
                                            responsible={'kind': 'session', 'id': 'partial-apply', 'epoch': 1})
                with self.store.transaction():
                    h.enqueue(self.store, self.job, self.input)
                with mock.patch.object(h, 'run_harness_checks', side_effect=passing_check) as checks:
                    final = self.execute(self.worker(value, **kwargs))
                self.assertEqual((final['state'], final['reason']), ('awaiting_continue', reason))
                self.assertEqual(final['actual_changes'], ['doc.txt'])
                self.assertEqual(checks.call_count, 1)
                run = self.store.run(final['latest_run_id'])
                self.assertEqual(final['verification'], passing_check(self.store, final, run, []))
                self.assertEqual(run['verification'], final['verification'])
                execution = h.read_json(Path(run['artifact_dir']) / 'execution.json')
                self.assertEqual(execution['verification'], final['verification'])

                fingerprint = final['change_hash']
                self.store.patch('job', reviewed_hash=fingerprint)
                with mock.patch.dict(os.environ, CLAUDE_CODE_SESSION_ID='partial-apply', CLAUDE_PID=str(os.getpid())), \
                        mock.patch.object(h.lc, 'boot_id', return_value='fixture-boot'):
                    result, code = h.apply_job(self.store, 'job', fingerprint, None, partial=True,
                                               remaining='dropped', note='남은 일을 제외', request_id=reason)
                self.assertEqual((code, result['state']), (0, 'applied'), result)
                self.assertEqual((target / 'doc.txt').read_text(), '일꾼이 수정한 파일')

    def test_execution_and_recovery_keep_their_state_and_reason(self):
        partial = dict(report('partial'), remaining_work=[dict(id='W1', what='남은 일', criteria=['C1'])])
        question = dict(report('blocked'), blocking_questions=[
            dict(id='Q1', question='어느 파일인가요?', why='필수 선택', blocks=['C1'])])
        blocked = dict(report('blocked'), blockers=[dict(id='B1', what='자료 누락', needs='자료')])
        cases = [
            ('completed', report(), {}, 'review_ready', 'review_ready', 'completed'),
            ('partial', partial, {}, 'awaiting_continue', 'awaiting_continue', 'partial'),
            ('question', question, {}, 'awaiting_input', 'awaiting_input', 'blocking_questions'),
            ('blocked', blocked, {}, 'awaiting_continue', 'awaiting_continue', 'blockers'),
            ('failed', report('failed'), {}, 'failed', 'failed', 'failed'),
            ('invalid report', {}, {}, 'awaiting_continue', 'awaiting_continue', 'report_contract'),
            ('no report', None, {}, 'awaiting_continue', 'awaiting_continue', 'report_contract'),
            ('idle', None, {'stop': 'idle_timeout'}, 'awaiting_continue', 'awaiting_continue', 'idle_timeout'),
            ('deadline', None, {'stop': 'total_timeout'}, 'awaiting_continue', 'awaiting_continue', 'total_timeout'),
            ('cancelled', report(), {'stop': 'cancelled'}, 'cancelled', 'cancelled', 'cancelled'),
            ('lost', None, {'stop': 'supervisor_lost'}, 'failed', 'awaiting_continue', 'supervisor_lost'),
            ('usage', report(), {'rc': 1, 'stderr': '429 quota'}, 'awaiting_continue', 'awaiting_continue', 'usage_limit'),
            ('transient', report(), {'rc': 1, 'stderr': '503 unavailable'}, 'awaiting_continue', 'awaiting_continue', 'transient_error'),
            ('permission', report(), {'rc': 1, 'stderr': 'permission denied'}, 'failed', 'failed', 'permission_denied'),
            ('infra', report(), {'rc': 1, 'stderr': 'DNS failure'}, 'failed', 'failed', 'infra_error'),
            ('exit 124', report(), {'rc': 124}, 'failed', 'failed', 'execution_error'),
            ('jsonl', report(), {'extra_output': 'not JSON\n'}, 'failed', 'failed', 'jsonl_format_error'),
            ('scope', report(), {'scope_violation': True}, 'failed', 'failed', 'scope_violation'),
        ]
        for name, value, worker_args, execute_state, recovery_state, reason in cases:
            recovery_reason = reason
            if name == 'no report':
                recovery_reason = 'supervisor_lost'
            self.assert_execution_and_recovery(name, value, worker_args,
                                               (execute_state, reason), (recovery_state, recovery_reason))

        for name, bad_evidence, reason in (
                ('incomplete turn', '', 'missing_completion_evidence'),
                ('different thread', '{"type":"thread.started","thread_id":"other"}\n', 'thread_mismatch')):
            self.assert_execution_and_recovery(name, report(), {}, ('failed', reason), ('failed', reason),
                                               stdout='{"type":"thread.started","thread_id":"thread"}\n' + bad_evidence)

        self.set_checks()
        self.assert_execution_and_recovery('legacy without check result', report(), {},
                                           ('review_ready', 'completed'), ('awaiting_continue', 'checks_failed'),
                                           legacy=True)
        self.assert_execution_and_recovery('no check result', report(), {},
                                           ('awaiting_continue', 'checks_failed'), ('awaiting_continue', 'checks_failed'))
        failed = [dict(id='verify', actor='harness', passed=False)]
        self.assert_execution_and_recovery('failed required check', report(), {},
                                           ('awaiting_continue', 'checks_failed'),
                                           ('awaiting_continue', 'checks_failed'), checks=failed)
        stale = [dict(id='verify', actor='harness', passed=True, change_hash='old')]
        self.assert_execution_and_recovery('legacy stale check result', report(), {},
                                           ('review_ready', 'completed'),
                                           ('awaiting_continue', 'checks_failed'), checks=stale, legacy=True)
        self.assert_execution_and_recovery('stale check result', report(), {},
                                           ('awaiting_continue', 'checks_failed'),
                                           ('awaiting_continue', 'checks_failed'), checks=stale)
        fingerprint = self.store.get('job')['change_hash']
        matching = [dict(id='verify', actor='harness', passed=True, change_hash=fingerprint)]
        self.assert_execution_and_recovery('legacy current check result', report(), {},
                                           ('review_ready', 'completed'), ('review_ready', 'completed'),
                                           checks=matching, legacy=True)
        self.assert_execution_and_recovery('unconfirmed current check result', report(), {},
                                           ('awaiting_continue', 'checks_failed'), ('awaiting_continue', 'checks_failed'),
                                           checks=matching)

    def test_cancel_readers_keep_legacy_triggers_and_final_reason(self):
        cases = [
            ({}, False, 'review_ready', 'completed'),
            ({'cancel_requested': '중단'}, False, 'cancelled', 'cancelled'),
            ({'cancel_requested': '중단', 'cancel_reason': None}, False, 'cancelled', None),
            ({'cancel_reason': '중단'}, True, 'cancelled', 'cancelled'),
            ({'cancel_requested': '표시', 'cancel_reason': '운영자 중단'}, True, 'cancelled', '운영자 중단'),
        ]
        for fields, stop_worker, state, reason in cases:
            with self.subTest(fields=fields):
                self.job = self.store.get('job')
                with self.store.transaction():
                    h.enqueue(self.store, self.job, self.input)
                    for key in ('cancel_requested', 'cancel_reason'):
                        self.job.pop(key, None)
                    self.job.update(fields)
                    self.store.put(self.job)

                def worker(cmd, *, cancelled, **kwargs):
                    self.assertEqual(cancelled(), stop_worker)
                    return self.worker(report())(cmd, **kwargs)

                final = self.execute(worker)
                self.assertEqual((final['state'], final['reason']), (state, reason))

    def assert_execution_and_recovery(self, name, value, worker_args, execute_expected, recovery_expected,
                                      *, stdout=None, checks=(), legacy=False):
        def worker(cmd, *, raw, **kwargs):
            result = self.worker(value, **worker_args)(cmd, raw=raw, **kwargs)
            if stdout is not None:
                (raw / 'stdout.jsonl').write_text(stdout)
            return result

        for recovery, expected in ((False, execute_expected), (True, recovery_expected)):
            with self.subTest(case=name, recovery=recovery):
                self.job = self.store.patch('job', thread_id='thread')
                with self.store.transaction():
                    h.enqueue(self.store, self.job, self.input)
                    if legacy:
                        run = self.store.run(self.job['latest_run_id'])
                        run.pop('check_confirmation_version', None)
                        self.store.put_run(run)
                with mock.patch.object(h, 'run_harness_checks', return_value=list(checks)):
                    if recovery:
                        h.materialize_raw(self.store, self.job)
                        run = self.store.run(self.job['latest_run_id'])
                        rc, stop = worker(None, raw=Path(run['artifact_dir']))
                        self.store.patch_run(run['run_id'], exit_code=rc, stop_reason=stop)
                        self.store.patch('job', state='running', verification=list(checks))
                        h.reconcile_running(self.store, 'job', time.monotonic() + 4)
                        final = self.store.get('job')
                    else:
                        final = self.execute(worker)
                self.assertEqual((final['state'], final['reason']), expected)
                if name == 'different thread':
                    self.assertEqual(final['thread_id'], 'thread')
                    self.assertEqual(self.store.run(final['latest_run_id'])['observed_thread_id'], 'other')
