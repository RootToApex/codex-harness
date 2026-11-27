"""Regression cases for the feature survey, using isolated state and synthetic failures."""
import contextlib
import errno
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import harness as h
from tests.test_lifecycle_v2 import report


class SurveyTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        scratch = Path(__file__).resolve().parents[1] / '.harness-tmp'
        scratch.mkdir(exist_ok=True)
        self.base = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=scratch)))
        stack.enter_context(mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.base / 'state'),
                                            HARNESS_WORKER_HOME=str(self.base / 'worker'),
                                            CLAUDE_CODE_SESSION_ID='survey', CLAUDE_PID=str(os.getpid())))
        stack.enter_context(mock.patch.object(h.lc, 'boot_id', return_value='fixture-boot'))
        stack.enter_context(mock.patch.object(h.lc, 'write_snapshots'))
        self.store = h.Store()
        self.addCleanup(self.store.db.close)
        self.work = self.base / 'work'
        self.work.mkdir()
        self.job_id = 'a' * 32
        self.input = self.base / 'input.txt'
        self.input.write_text('입력')
        self.check = dict(id='check', actor='harness', command=['/usr/bin/python3', '-V'], required=True, cwd='.')
        self.job = dict(job_id=self.job_id, created=1, state='running', instruction_hash='fixture',
                        target_dir=str(self.work), work_dir=str(self.work), thread_id='approved',
                        responsible=dict(kind='session', id='survey', epoch=1),
                        instruction=dict(mode='edit', model='fake', model_reason='합성 시험', reasoning_effort='low',
                                         acceptance_criteria=['완료'], write_scope=['.'], checks=[]))
        self.store.put(self.job)
        self.new_run()

    def new_run(self):
        with self.store.transaction():
            self.run_record = self.store.add_run(self.job, self.input)
            self.store.put(self.job)
        h.materialize_raw(self.store, self.job)
        self.raw = Path(self.run_record['artifact_dir'])

    def preserve(self):
        h.save_json(self.raw / 'report.json', report())
        h.preserve(self.store, self.store.get(self.job_id), self.run_record)
        return self.store.get(self.job_id)

    def test_unfinalized_check_is_rejected_in_recovery_and_apply(self):
        self.assertEqual(self.store.run(self.run_record['run_id']).get('check_confirmation_version'), 1)
        self.store.patch(self.job_id, instruction=dict(self.job['instruction'], checks=[self.check]))
        job = self.preserve()
        check_copy = self.base / 'check-copy'
        check_copy.mkdir()
        (check_copy / 'doc').write_text('검사 중 변경')
        copy_id = h.plan_resource(self.store, job, self.run_record['run_id'], 'check_copy', {'path': str(check_copy)})
        h.activate_resource(self.store, copy_id, h.folder_identity(check_copy))
        provisional = dict(self.check, passed=True, exit_code=0, change_hash=job['change_hash'],
                           run_id=self.run_record['run_id'], workspace_snapshot_hash=job['checkpoint_hash'])
        self.store.patch(self.job_id, verification=[provisional])
        (self.raw / 'stdout.jsonl').write_text(
            '{"type":"thread.started","thread_id":"approved"}\n{"type":"turn.completed","usage":{}}\n')
        with mock.patch.object(h._reconciler, 'reap_run', return_value=True), \
                mock.patch.object(h, 'same_process', return_value=False):
            h.reconcile_running(self.store, self.job_id, float('inf'))
        job = self.store.get(self.job_id)
        with self.subTest(path='recovery'):
            self.assertEqual((job['state'], job['reason']), ('awaiting_continue', 'checks_failed'))
        with self.subTest(path='apply'):
            job = self.store.patch(self.job_id, reviewed_hash=job['change_hash'])
            result, code = h.apply_job(self.store, self.job_id, job['change_hash'], None, partial=True,
                                       remaining='dropped', note='남은 작업 제외', request_id='unconfirmed-apply')
            self.assertEqual((code, result['reason_code']), (4, 'harness_evidence_missing'))

    def test_legacy_check_pass_is_accepted_in_recovery_and_apply(self):
        self.run_record.pop('check_confirmation_version', None)
        self.store.put_run(self.run_record)
        self.store.patch(self.job_id, instruction=dict(self.job['instruction'], checks=[self.check]),
                         target_identity=h.directory_identity(self.work))
        job = self.preserve()
        record = dict(self.check, passed=True, exit_code=0, change_hash=job['change_hash'])
        self.store.patch(self.job_id, verification=[record], reviewed_hash=job['change_hash'])
        (self.raw / 'stdout.jsonl').write_text(
            '{"type":"thread.started","thread_id":"approved"}\n{"type":"turn.completed","usage":{}}\n')
        with self.subTest(path='recovery'), mock.patch.object(h._reconciler, 'reap_run', return_value=True), \
                mock.patch.object(h, 'same_process', return_value=False):
            h.reconcile_running(self.store, self.job_id, float('inf'))
            recovered = self.store.get(self.job_id)
            self.assertEqual((recovered['state'], recovered['reason']), ('review_ready', 'completed'))
        with self.subTest(path='apply'):
            self.store.patch(self.job_id, state='review_ready')
            result, code = h.apply_job(self.store, self.job_id, job['change_hash'], None, request_id='legacy-apply')
            self.assertEqual((code, result['state']), (0, 'applied'))

    def test_legacy_finished_run_has_no_publication_barrier(self):
        self.preserve()
        job = self.store.patch(self.job_id, state='review_ready', reason='completed')
        run_id = self.run_record['run_id']
        label = h.supervisor_label(job)
        with mock.patch.object(h._reconciler, 'registered_runs', return_value={label: (self.job_id, run_id)}), \
                mock.patch.object(h.coalition, 'launchctl', return_value=mock.Mock(returncode=0)) as launchctl:
            self.assertIn(label, h.reconcile_stage(self.store, 4, float('inf')))
        self.assertEqual(launchctl.call_args.args, ('remove', label))
        self.assertEqual(self.store.get(self.job_id)['revision'], job['revision'])
        self.assertNotIn('execution_published', h._wait_job(self.store, self.job_id)[0])
        self.assertFalse((self.raw / 'execution.json').exists())

    def test_reconcile_republishes_finished_prior_run(self):
        original_save = h.save_json
        for failure in (SystemExit('after commit'), OSError(errno.ENOSPC, 'disk full')):
            with self.subTest(failure=failure):
                self.preserve()
                finished = self.raw / 'execution.json'
                current_run = self.run_record['run_id']

                def fail_projection(path, value):
                    if Path(path) == finished:
                        raise failure
                    return original_save(path, value)

                with mock.patch.object(h, 'save_json', side_effect=fail_projection):
                    with contextlib.suppress(type(failure)):
                        h.finish(self.store, self.job_id, 'awaiting_continue', 'partial', current_run)
                self.assertEqual(self.store.get(self.job_id)['state'], 'awaiting_continue')
                self.assertFalse(h._wait_job(self.store, self.job_id)[0]['execution_published'])
                self.assertFalse(finished.exists())
                self.job = self.store.get(self.job_id)
                self.job.update(state='running', reason='새 실행')
                self.new_run()
                with mock.patch.object(h._reconciler, 'registered_runs', return_value={}):
                    h.reconcile_stage(self.store, 4, float('inf'))
                execution = h.read_json(finished)
                self.assertEqual((execution['run_id'], execution['state'], execution['stop_reason']),
                                 (current_run, 'awaiting_continue', 'partial'))
                self.assertTrue(self.store.run(current_run)['execution_published'])
                self.assertFalse((self.raw / 'execution.json').exists())

    def test_empty_bundle_close_requires_external_evidence(self):
        checks = [dict(self.check, id=actor, actor=actor) for actor in ('hub', 'ci')]
        self.store.patch(self.job_id, instruction=dict(self.job['instruction'], checks=checks))
        output = h.create_run_outputs(self.run_record) / 'findings.txt'
        output.write_text('검사 대상')
        self.run_record = self.store.patch_run(self.run_record['run_id'], outputs=h.collect_outputs(self.run_record))
        self.preserve()
        self.run_record.pop('check_confirmation_version', None)
        self.run_record.pop('outputs')
        self.store.put_run(self.run_record)
        job = self.store.patch(self.job_id, state='review_ready')
        options = dict(outcome='accepted', note='채택')
        result, code = h.dispose_job(self.store, 'close', self.job_id, options, request_id='without-evidence')
        self.assertEqual(code, 4)
        self.assertIn('--verification', result['next'])
        evidence_path = self.base / 'evidence.json'
        records = [dict(check, source='실행 로그', environment='검증 사본', passed=True, exit_code=0)
                   for check in checks]
        evidence = dict(job_id=self.job_id, run_id=self.run_record['run_id'], change_hash=job['change_hash'],
                        artifact_hash=result['artifact_hash'], checks=records)
        options['verification'] = str(evidence_path)
        for field, value in (('run_id', 'prior-run'), ('artifact_hash', 'wrong'), ('checks', records[:1])):
            h.save_json(evidence_path, dict(evidence, **{field: value}))
            with self.subTest(field=field):
                self.assertEqual(h.dispose_job(self.store, 'close', self.job_id, options,
                                               request_id=field)[1], 4)
        h.save_json(evidence_path, evidence)
        output.write_text('검사 후 변조')
        self.assertEqual(h.dispose_job(self.store, 'close', self.job_id, options, request_id='altered')[1], 4)
        output.write_text('검사 대상')
        result, code = h.dispose_job(self.store, 'close', self.job_id, options, request_id='verified')
        self.assertEqual((result['state'], code), ('closed', 0))

    def test_old_empty_bundle_without_external_checks_still_closes(self):
        self.preserve()
        self.store.patch(self.job_id, state='review_ready')
        self.assertNotIn('execution_published', self.store.run(self.run_record['run_id']))
        result, code = h.dispose_job(self.store, 'close', self.job_id, dict(outcome='accepted', note='채택'))
        self.assertEqual((result['state'], code), ('closed', 0))

    def test_apply_keeps_the_existing_external_evidence_contract(self):
        self.store.patch(self.job_id, instruction=dict(self.job['instruction'], checks=[dict(self.check, actor='hub')]))
        job = self.preserve()
        path = self.base / 'application-evidence.json'
        record = dict(self.check, actor='ci', source='실행 로그', environment='기존 검증',
                      passed=True, exit_code=0)
        h.save_json(path, dict(job_id=self.job_id, change_hash=job['change_hash'], checks=[record]))
        self.assertEqual(h.verify_evidence(self.store, job, path), [record])

    def test_cancel_revision_and_replay_preserve_first_reason(self):
        revision = self.store.get(self.job_id)['revision']
        first, code = h.cancel_job(self.store, self.job_id, '첫 사유', request_id='first', expect_revision=revision)
        self.assertEqual(code, 0)
        with self.subTest(event='first'):
            self.assertEqual(first['revision'], revision + 1)
        self.assertEqual(h.cancel_job(self.store, self.job_id, '첫 사유', request_id='first',
                                      expect_revision=revision), (first, 0))
        again, code = h.cancel_job(self.store, self.job_id, '다른 사유', request_id='second',
                                   expect_revision=first['revision'])
        self.assertEqual(code, 0)
        with self.subTest(event='second'):
            self.assertEqual(again['reason_code'], 'cancel_pending')
            self.assertEqual(self.store.get(self.job_id)['cancel_reason'], '첫 사유')
        h.finish(self.store, self.job_id, 'failed', '감독 종료')
        self.assertEqual(self.store.get(self.job_id)['reason'], '첫 사유')

    def test_cancel_preserves_legacy_worker_only_reason(self):
        job = self.store.patch(self.job_id, cancel_reason='기존 사유')
        self.assertNotIn('cancel_requested', job)
        result, code = h.cancel_job(self.store, self.job_id, '다른 사유', request_id='legacy-cancel',
                                    expect_revision=job['revision'])
        self.assertEqual((code, result['revision'], result.get('reason_code')),
                         (0, job['revision'], 'cancel_pending'))
        self.assertEqual(self.store.get(self.job_id)['cancel_reason'], '기존 사유')

    def test_snapshot_distinguishes_scan_failure_and_disappearance(self):
        (self.work / 'visible').mkdir()
        denied = self.work / 'visible'
        scandir = os.scandir
        for kind, reason in ((PermissionError(errno.EACCES, 'denied', denied), '디렉터리 탐색'),
                             (FileNotFoundError(errno.ENOENT, 'disappeared', denied), '원본 변경')):
            def scan(path):
                if Path(path) == denied:
                    raise kind
                return scandir(path)
            with self.subTest(kind=type(kind)), mock.patch.object(os, 'scandir', side_effect=scan):
                with self.assertRaisesRegex(h.HarnessError, reason + '.*visible'):
                    h.snapshot(self.work, ['visible', 'absent/new.txt'])
        secret = self.work / '.ssh'
        secret.mkdir()
        with mock.patch.object(os, 'scandir', side_effect=lambda path: scandir(path) if Path(path) != secret
                               else self.fail('비밀 디렉터리 탐색')):
            self.assertEqual(h.snapshot(self.work, ['.']), {'.ssh': {'kind': 'forbidden'}})
        listed = self.work / 'listed'
        listed.write_text('탐색 목록에 있었던 파일')
        with mock.patch.object(h, 'read_entry', side_effect=FileNotFoundError(errno.ENOENT, 'removed', listed)):
            with self.assertRaisesRegex(h.HarnessError, '원본 변경.*listed'):
                h.snapshot(self.work, ['listed'])

    def test_resume_mismatch_keeps_approved_thread_in_recovery(self):
        self.new_run()
        (self.raw / 'stdout.jsonl').write_text('{"type":"thread.started","thread_id":"observed"}\n')
        h.recover_run_record(self.store, self.job, self.run_record, 'supervisor_lost')
        self.assertEqual(self.store.get(self.job_id)['thread_id'], 'approved')
        self.assertEqual(self.store.run(self.run_record['run_id'])['observed_thread_id'], 'observed')

    def test_recovery_does_not_infer_thread_mismatch_from_legacy_run_thread(self):
        self.new_run()
        legacy = self.store.patch_run(self.run_record['run_id'], thread_id='previous-ledger-value')
        self.assertNotIn('observed_thread_id', legacy)
        (self.raw / 'stdout.jsonl').write_text('{"type":"turn.completed","usage":{}}\n')
        self.assertFalse(h.recover_run_record(self.store, self.job, legacy, 'supervisor_lost'))
        self.assertEqual(self.store.get(self.job_id)['thread_id'], 'approved')

    def test_disposition_and_wait_diagnostics(self):
        self.preserve()
        self.store.patch(self.job_id, state='awaiting_continue', reason='report_contract',
                         instruction=dict(self.job['instruction'], checks=[self.check]))
        result, code = h.dispose_job(self.store, 'close', self.job_id, dict(outcome='accepted', note='채택'))
        self.assertEqual(code, 2)
        self.assertIn('--outcome rejected', result['next'])
        self.assertIn('--input', result['next'])
        self.assertNotIn('--partial', result['next'])
        self.store.patch(self.job_id, state='running')
        with mock.patch.object(h, 'same_process', return_value=False):
            result, code = h._wait_job(self.store, self.job_id)
        self.assertEqual(code, 1)
        self.assertEqual(result['reason_code'], 'supervisor_lost')
        self.assertIn('reconcile', result['next'])

    def test_unstarted_apply_reports_new_request_and_reviewed_hash(self):
        job = self.preserve()
        job = self.store.patch(self.job_id, state='review_ready', reviewed_hash=job['change_hash'])
        with mock.patch.object(h.apply_v2, 'preflight'), \
                mock.patch.object(h.apply_v2, 'checkpoint', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                h.apply_job(self.store, self.job_id, job['change_hash'], None, request_id='interrupted')
        with mock.patch.object(h.lc, 'alive', return_value=False):
            h.apply_v2.reconcile_job(self.store, self.job_id)
        result = h.request_status(self.store, 'interrupted')['result']
        self.assertEqual((result['state'], result['reviewed_hash'], result.get('code', 0)),
                         ('review_ready', job['change_hash'], 0))
        self.assertTrue(result['interrupted'])
        self.assertFalse(result['started'])
        self.assertIn('apply JOB --reviewed-hash', result['next'])
        self.assertIn('--request-id <새 ID>', result['next'])

    def test_wait_brief_keeps_only_handoff_fields(self):
        self.store.patch(self.job_id, state='failed', summary='요약')
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(h.main(['wait', self.job_id, '--brief']), 0)
        brief = json.loads(out.getvalue())
        self.assertEqual(set(brief), {'state', 'summary', 'job_id', 'run_id', 'revision', 'epoch',
                                     'change_hash', 'artifact_paths', 'next'})
        self.assertIn('failure_acknowledged', brief['next'])
        self.assertIn('verification', h._wait_job(self.store, self.job_id)[0])

    def test_prompt_shows_all_session_items_and_only_owner_preview(self):
        def item(i, category):
            return dict(job_id=i, state='failed', title='', category=category)
        owners = [item('owner:%d' % i, '사용자판단') for i in range(15)]
        own = [item('own:%d' % i, '내 작업') for i in range(21)] + [item('last-adopted', '인수')]
        text = h.lc.describe(owners + own, prompt=True)
        self.assertIn('사용자판단 15', text)
        self.assertIn('last-adopted', text)
        self.assertLess(text.index('last-adopted'), text.index('owner:0'))
        self.assertNotIn('owner:14', text)
        self.assertIn('harness.py obligations', text)

    def test_remote_rejection_does_not_replace_job_reason(self):
        job = dict(job_id=self.job_id, host='fixture', state='running', revision=1,
                   responsible=dict(kind='session', id='survey', epoch=1),
                   remote_result=dict(reason='실행 중'))
        h.remote.put(self.store, 'remote_jobs', job)
        h.remote.put(self.store, 'remote_requests',
                     dict(request_id='remote-rejected', job_id=self.job_id, host='fixture',
                          state='sent_unconfirmed', command='cancel', responsible=job['responsible']))
        host_result = h.rejection(self.store, self.job_id, h.HarnessError('접수 거부', 4))
        result, code = h.remote.confirm(self.store, 'remote-rejected', dict(status='finished', result=host_result))
        self.assertEqual((code, result['reason']), (4, '접수 거부'))
        self.assertIn('cancel JOB --reason', result['next'])
        stored = h.remote.get(self.store, 'remote_jobs', self.job_id)
        self.assertEqual(stored['remote_result']['reason'], host_result['job_reason'])
        self.assertNotIn('next', stored['remote_result'])
        self.assertEqual(h.remote.send(self.store, 'remote-rejected', query=True), (result, code))

    def test_reconcile_cycle_counts_item_errors_and_streaks(self):
        def stage(store, number, deadline):
            if number == 1:
                def fail(key, end):
                    raise OSError('injected')
                h.reconcile_items(store, number, ['bad'], fail, deadline)
        with mock.patch.object(h, 'reconcile_stage', side_effect=stage), \
                mock.patch.object(h._reconciler.time, 'monotonic', return_value=100), \
                mock.patch.object(h._reconciler.time, 'time', return_value=500):
            for index in range(3):
                result = h._reconciler._reconcile(self.store)
        self.assertEqual(result['errors'], {})
        self.assertEqual(result['item_failures']['current'], 1)
        self.assertEqual(result['item_failures']['consecutive_at_least_three'], 1)
        self.assertGreater(result['item_failures']['next_retry_at'], 500)

    def test_readme_shows_revision_from_review_response(self):
        readme = (Path(__file__).resolve().parents[1] / 'README.md').read_text()
        self.assertIn('REVIEW_REPLY', readme)
        self.assertIn('`REVIEW_REPLY`의 `revision`', readme)
        self.assertIn('`stale_revision_or_epoch`', readme)
