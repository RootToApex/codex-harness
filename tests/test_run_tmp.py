"""Run-private temporary directories; no real CLI calls."""
import os
from pathlib import Path
import stat
import json
import tempfile
import time
import unittest
from unittest import mock
import harness as h

ROOT = Path(__file__).resolve().parents[1]


class RunTemporaryTests(unittest.TestCase):
    def setUp(self):
        base = tempfile.TemporaryDirectory(dir=ROOT / 'tests', prefix='tmp-base-')
        self.addCleanup(base.cleanup)
        self.base = Path(base.name)
        patch = mock.patch.dict(os.environ, HARNESS_TMP_BASE=base.name)
        patch.start()
        self.addCleanup(patch.stop)

    def test_private_unique_policy_and_snapshot(self):
        paths = []
        for mode in ('edit', 'research'):
            for sequence in (1, 2):
                with self.subTest(mode=mode, sequence=sequence):
                    tmp = h.create_run_tmp('12345678abcdef')
                    paths.append(tmp)
                    self.assertTrue(tmp.name.startswith('codex-harness-12345678-'))
                    self.assertFalse(tmp.is_symlink())
                    self.assertEqual(stat.S_IMODE(tmp.stat().st_mode), 0o700)
                    self.assertEqual(tmp.stat().st_uid, os.getuid())
                    work = self.base / 'tree'
                    work.mkdir(exist_ok=True)
                    (tmp / 'db').write_text('scratch')
                    ins = dict(mode=mode, target_dir='/unused', read_scope=['.'], write_scope=[])
                    args = h.permission_args(ins, work, self.base / 'jobs/job/run/outputs', work / 'state', [], tmp)
                    self.assertTrue(any(str(tmp) in a and '"write"' in a for a in args))
                    self.assertTrue(any('shell_environment_policy.set=' in a and str(tmp) in a for a in args))
                    self.assertEqual(h.model_cli_env(tmp)['TMPDIR'], str(tmp))
                    self.assertEqual(h.snapshot(work), {})
                    record = h.tmp_identity(tmp)
                    h.remove_run_tmp(record, '12345678abcdef')
                    self.assertFalse(tmp.exists())
        self.assertEqual(len(set(paths)), 4)

    def test_cleanup_refuses_replacement_symlink_and_wrong_identity(self):
        tmp = h.create_run_tmp('12345678abcdef')
        record = h.tmp_identity(tmp)
        with self.assertRaises(h.HarnessError):
            h.remove_run_tmp(dict(record, inode=-1), '12345678abcdef')
        tmp.rmdir()
        target = self.base / 'keep'
        target.mkdir()
        tmp.symlink_to(target, target_is_directory=True)
        with self.assertRaises(h.HarnessError):
            h.remove_run_tmp(record, '12345678abcdef')
        self.assertTrue(target.is_dir())
        tmp.unlink()

    def test_cleanup_does_not_follow_child_symlink(self):
        tmp = h.create_run_tmp('12345678abcdef')
        target = self.base / 'retained'
        target.mkdir()
        (target / 'file').write_text('keep')
        (tmp / 'link').symlink_to(target, target_is_directory=True)
        h.remove_run_tmp(h.tmp_identity(tmp), '12345678abcdef')
        self.assertEqual((target / 'file').read_text(), 'keep')

    def test_default_base_is_outside_users(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(h.tempfile, 'mkdtemp', side_effect=RuntimeError) as mk:
            with self.assertRaises(RuntimeError):
                h.create_run_tmp('12345678abcdef')
            self.assertEqual(mk.call_args.kwargs['dir'], '/private/tmp')

    def store_fixture(self):
        env = mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.base), HARNESS_WORKER_HOME=str(ROOT / 'worker_home'))
        env.start(); self.addCleanup(env.stop)
        store = h.Store()
        self.addCleanup(store.db.close)
        (self.base / 'work').mkdir(exist_ok=True)
        raw = self.base / 'raw'
        raw.mkdir(exist_ok=True)
        prompt = raw / 'input.txt'
        prompt.write_text('fixture')
        self.run = dict(run_id='run', artifact_dir=str(raw), input_path=str(prompt),
                        sequence=1, usage={}, model='gpt-6.1-sol', reasoning_effort='medium',
                        model_reason='모의 실행의 임시 폴더 수명과 격리 설정을 검증한다.')
        self.job = dict(job_id='12345678abcdef', latest_run_id='run', work_dir=str(self.base / 'work'),
                        policy_hash='policy', mcp_names=[], state='running',
                        instruction=dict(mode='edit', checks=[], target_dir='/unused',
                                         read_scope=['.'], write_scope=[], model='gpt-6.1-sol', reasoning_effort='medium',
                                         model_reason='모의 실행의 임시 폴더 수명과 격리 설정을 검증한다.'),
                        codex_command=['fake'], supervisor=None)
        self.job.update(created=time.time(), instruction_hash='fixture')
        self.job['instruction']['acceptance_criteria'] = ['기준']
        self.run.update(job_id=self.job['job_id'])
        (self.base / 'jobs' / self.job['job_id']).mkdir(parents=True, exist_ok=True)  # 운영에서는 첫 실행 준비가 jobs/<id> 를 만든다
        store.put(self.job)
        store.put_run(self.run)
        original_patch, original_patch_run = store.patch, store.patch_run
        def patch_run(run_id, **fields):
            result = original_patch_run(run_id, **fields)
            self.run.update(result)
            return result
        def patch(job_id, **fields):
            result = original_patch(job_id, **fields)
            self.job.update(result)
            return result
        store.patch_run = patch_run
        store.patch = patch
        return store

    def test_execute_new_resume_normal_cancel_failure_timeout_and_exception_cleanup(self):
        store = self.store_fixture()
        previous = None
        for mode in ('edit', 'research'):
            for sequence, stop in ((1, None), (2, 'cancelled'), (2, 'total_timeout'), (2, 'error'), (2, 'exception')):
                with self.subTest(mode=mode, sequence=sequence, stop=stop):
                    self.job['instruction']['mode'] = mode
                    self.job['thread_id'] = 'thread'
                    raw = self.base / ('raw-' + mode + '-' + str(sequence) + '-' + str(stop))
                    raw.mkdir()
                    prompt = raw / 'input.txt'
                    prompt.write_text('fixture')
                    self.run.update(artifact_dir=str(raw), input_path=str(prompt))
                    self.run.update(sequence=sequence, temporary_dirs=[])
                    self.job.update(state='running', cancel_requested=None, cleanup={})
                    store.put(self.job)
                    store.put_run(self.run)
                    def guarded(cmd, **kwargs):
                        tmp = Path(kwargs['env']['TMPDIR'])
                        self.assertTrue(tmp.is_dir())
                        self.assertTrue(any(str(tmp) in arg for arg in cmd))
                        if stop == 'exception':
                            raise OSError('fake start failure')
                        raw = Path(self.run['artifact_dir'])
                        (raw / 'stdout.jsonl').write_text(json.dumps({'type': 'turn.completed', 'usage': {}}) + '\n')
                        (raw / 'stderr.txt').write_text('')
                        (raw / 'report.json').write_text(json.dumps(dict(status='done', summary='', questions=[], blockers=[], extension_request=None)))
                        return (1 if stop == 'error' else 0), stop
                    with mock.patch.object(h, 'policy_fingerprint', return_value='policy'), \
                         mock.patch.object(h, 'prepare'), mock.patch.object(h, 'preserve', return_value=[]), \
                         mock.patch.object(h, 'validate_schema'), mock.patch.object(h, 'run_guarded', side_effect=guarded), \
                         mock.patch.object(h, 'run_harness_checks', return_value=[]), \
                         mock.patch.object(h, 'cleanup', side_effect=lambda s, j: s.patch(j['job_id'], cleanup={'ok': True})):
                        h.execute(store, dict(self.job))
                    h.reconcile(store)
                    record = self.run['temporary_dirs'][0]
                    self.assertFalse(Path(record['path']).exists())
                    self.assertNotEqual(previous, record['path'])
                    previous = record['path']
                    self.assertTrue(self.job['cleanup']['ok'])

    def test_orphan_cleanup_and_live_process_retention(self):
        store = self.store_fixture()
        tmp = h.allocate_run_tmp(store, self.job, self.run, 'worker')
        self.job['state'] = 'running'
        self.job['supervisor'] = h.proc_identity(os.getpid())
        store.put(self.job)
        h.recover_orphans(store)
        self.assertTrue(tmp.exists())
        self.job['state'] = 'awaiting_continue'
        store.put(self.job)
        h.recover_orphans(store)
        self.assertFalse(tmp.exists())
