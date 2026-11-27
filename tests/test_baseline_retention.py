"""Baseline retention contracts; all state lives in the isolated scratch folder."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import harness as h


class BaselineRetentionTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / '.harness-tmp'
        scratch.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(prefix='retention-', dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.root / 'state'),
                              HARNESS_TMP_BASE=str(self.root))
        env.start(); self.addCleanup(env.stop)
        launch = mock.patch.object(h.coalition, 'launchctl', return_value=
                                   subprocess.CompletedProcess([], 0, 'PID\tStatus\tLabel\n', ''))
        launch.start(); self.addCleanup(launch.stop)
        self.store = h.Store()
        self.addCleanup(self.store.db.close)

    def job(self, name='job', state='closed', resource='released', **fields):
        raw = self.store.root / 'jobs' / name / 'run'
        raw.mkdir(parents=True)
        baseline = raw.parent / 'baseline.json'
        h.save_json(baseline, {})
        bundle = dict(version=1, job_id=name, entries=[], violations=['outside.txt'])
        h.save_json(raw / 'changes.json', bundle)
        job = dict(job_id=name, state=state, created=time.time(), instruction_hash=name,
                   latest_run_id=name+'-run', baseline_path=str(baseline),
                   work_dir=str(self.store.root / 'work' / name / 'tree'),
                   bundle_path=str(raw / 'changes.json'), change_hash=h.digest(h.canonical(bundle)),
                   preservation={'ok': True}, cleanup={'ok': True},
                   responsible=dict(kind='owner', id=None, epoch=1),
                   instruction=dict(checks=[], acceptance_criteria=['criterion'], write_scope=[]))
        job.update(fields)
        self.store.put(job)
        self.store.put_run(dict(run_id=job['latest_run_id'], job_id=name, sequence=2,
                                artifact_dir=str(raw), usage={}))
        if resource:
            self.store.db.execute('INSERT INTO resources(id,job_id,kind,state) VALUES(?,?,?,?)',
                                  (name+'-res', name, 'watcher', resource))
        return self.store.get(name)

    def prune(self, name='job', deadline=None):
        import retention
        return retention.prune_baseline(self.store, name, deadline or time.monotonic()+4)

    def stage(self, deadline=None):
        return h.reconcile_stage(self.store, 4, deadline or time.monotonic()+4)

    def cli(self, *args):
        """Read CLI output without the existing helper's automatic collection."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = h.main(list(args))
        self.assertEqual(code, 0, out.getvalue())
        return json.loads(out.getvalue())

    def test_01_terminal_released_prunes_only_baseline(self):
        for state in sorted(h.TERMINAL):
            with self.subTest(state=state):
                job = self.job(state, state=state)
                folder = Path(job['baseline_path']).parent
                for name in ('raw.txt', 'backup.json', 'execution.json'):
                    (folder / name).write_text('keep')
                before = {str(p): p.read_bytes() for p in folder.rglob('*') if p.is_file()}
                size = Path(job['baseline_path']).stat().st_size
                result = self.prune(state)
                self.assertEqual(result['status'], 'pruned')
                self.assertFalse(Path(job['baseline_path']).exists())
                current = self.store.get(state)
                mark = current['baseline_pruned']
                self.assertEqual(mark['status'], 'pruned')
                self.assertEqual(mark['bytes'], size)
                self.assertGreater(mark['at'], 0)
                self.assertEqual(current['baseline_path'], job['baseline_path'])
                for path, content in before.items():
                    if path != job['baseline_path']:
                        self.assertEqual(Path(path).read_bytes(), content)
                self.assertEqual(self.store.db.execute('SELECT count(*) FROM runs WHERE job_id=?',
                                                       (state,)).fetchone()[0], 1)

    def test_02_nonterminal_keeps_baseline(self):
        for state in ('awaiting_continue', 'review_ready', 'running', 'queued', 'failed',
                      'awaiting_input', 'apply_interrupted'):
            with self.subTest(state=state):
                job = self.job(state, state=state)
                self.assertEqual(self.prune(state)['status'], 'deferred')
                self.assertTrue(Path(job['baseline_path']).is_file())
                self.assertNotIn('baseline_pruned', self.store.get(state))

    def test_03_activity_and_legacy_evidence_defer(self):
        for state in ('live', 'planned', 'error', 'retained_for_resume'):
            with self.subTest(resource=state):
                job = self.job(state, resource=state)
                result = self.prune(state)
                self.assertEqual(result['status'], 'deferred')
                self.assertTrue(result['reason'])
                self.assertTrue(Path(job['baseline_path']).exists())
        for kind in ('apply', 'op', 'request'):
            with self.subTest(kind=kind):
                self.job(kind)
                if kind == 'apply':
                    self.store.db.execute('INSERT INTO apply_attempts VALUES(?,?,?,?,?,?,?,?,?,?)',
                        ('a', kind, 'r', 'o', 'l', 'review_ready', 'review_ready', 'forward', None, 'accepted',))
                elif kind == 'op':
                    self.store.db.execute('INSERT INTO ops VALUES(?,?,?,?,?,?)', ('o', kind, 'apply', None, None, 1))
                else:
                    self.store.db.execute('INSERT INTO requests(request_id,command,fingerprint,status,job_id) VALUES(?,?,?,?,?)',
                                           ('r', 'apply', 'f', 'running', kind))
                self.assertEqual(self.prune(kind)['status'], 'deferred')
                if kind == 'apply':
                    self.store.db.execute("UPDATE apply_attempts SET stage='finished' WHERE job_id=?", (kind,))
                elif kind == 'op':
                    self.store.db.execute('DELETE FROM ops WHERE job_id=?', (kind,))
                else:
                    self.store.db.execute("UPDATE requests SET status='finished' WHERE job_id=?", (kind,))
                self.assertEqual(self.prune(kind)['status'], 'pruned')
        job = self.job('legacy', resource=None)
        work = Path(job['work_dir']); work.mkdir(parents=True)
        self.assertEqual(self.prune('legacy')['status'], 'deferred')
        work.rmdir()
        self.assertEqual(self.prune('legacy')['status'], 'pruned')
        self.job('unknown', resource=None, work_dir=None)
        self.assertEqual(self.prune('unknown')['status'], 'deferred')

    def test_04_supervisor_lock_in_another_process_defers(self):
        job = self.job()
        lock = Path(job['baseline_path']).parent / 'supervisor.lock'
        script = ('import fcntl,sys; f=open(sys.argv[1],"a"); '
                  'fcntl.flock(f,fcntl.LOCK_EX); print("locked",flush=True); sys.stdin.read()')
        proc = subprocess.Popen([sys.executable, '-c', script, str(lock)], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(), 'locked')
            start = time.monotonic()
            self.assertEqual(self.prune()['status'], 'deferred')
            self.assertLess(time.monotonic()-start, 1)
            self.assertTrue(Path(job['baseline_path']).exists())
        finally:
            proc.communicate('', timeout=5)
        self.assertEqual(self.prune()['status'], 'pruned')

    def test_05_cancelled_resume_without_ended_prunes(self):
        job = self.job(state='cancelled')
        self.assertEqual(self.store.run(job['latest_run_id'])['sequence'], 2)
        self.assertNotIn('ended', self.store.run(job['latest_run_id']))
        self.assertIn('baseline:job', self.stage())
        self.assertEqual(self.store.get('job')['baseline_pruned']['status'], 'pruned')

    def test_06_missing_baseline_status_result_and_full_cycle(self):
        name = 'a'*32
        job = self.job(name)
        Path(job['baseline_path']).unlink()
        self.assertIsNone(self.cli('status', name).get('baseline_pruned'))
        cycle = h.reconcile(self.store)
        self.assertEqual(cycle['visited'], list(range(1, 9)))
        self.assertEqual(cycle['errors'], {})
        for command in ('status', 'result'):
            value = self.cli(command, name)
            self.assertEqual(value['baseline_pruned']['status'], 'already_missing')
            self.assertIsNone(value['baseline_pruned']['bytes'])
        revision = self.store.get(name)['revision']
        self.stage()
        self.assertEqual(self.store.get(name)['revision'], revision)

    def test_07_finish_storage_failure_reuses_verified_terminal_bundle(self):
        job = self.job(state='running')
        original_save = h.save_json
        def fail_execution(path, data):
            if Path(path).name == 'execution.json':
                Path(job['baseline_path']).unlink()
                raise OSError('execution write failed')
            return original_save(path, data)
        def finish_before_worker():
            self.assertEqual(h.preserve(self.store, job, self.store.run(job['latest_run_id'])), ['outside.txt'])
            h.finish(self.store, 'job', 'cancelled', 'cancelled')
        with mock.patch.object(h, 'check_worker_home', side_effect=finish_before_worker), \
                mock.patch.object(h, 'save_json', side_effect=fail_execution), \
                mock.patch.object(h, 'snapshot', side_effect=AssertionError('work read')):
            h.execute(self.store, job)
        current = self.store.get('job')
        self.assertEqual(current['state'], 'cancelled')
        self.assertTrue(current['preservation']['ok'])
        self.assertEqual(self.store.run(job['latest_run_id'])['error'], 'execution write failed')
        self.assertEqual(h.preserve(self.store, job, {}), ['outside.txt'])
        bundle_path = Path(current['bundle_path'])
        valid = bundle_path.read_bytes()
        for defect in ('path', 'hash', 'missing', 'json', 'job', 'fingerprint'):
            with self.subTest(defect=defect):
                bundle_path.write_bytes(valid)
                self.store.patch('job', bundle_path=str(bundle_path), change_hash=job['change_hash'])
                if defect in ('path', 'hash'):
                    self.store.patch('job', **{('bundle_path' if defect == 'path' else 'change_hash'): None})
                elif defect == 'missing':
                    bundle_path.unlink()
                elif defect == 'json':
                    bundle_path.write_text('{')
                else:
                    bundle = json.loads(valid)
                    bundle['job_id'] = 'other'
                    h.save_json(bundle_path, bundle)
                    if defect == 'job':
                        self.store.patch('job', change_hash=h.digest(h.canonical(bundle)))
                with self.assertRaises(h.HarnessError):
                    h.preserve(self.store, job, {})

    def test_08_nonterminal_missing_baseline_is_explicit(self):
        job = self.job(state='review_ready')
        Path(job['baseline_path']).unlink()
        with self.assertRaisesRegex(h.HarnessError, 'baseline 없음: 재보존 불가'):
            h.preserve(self.store, job, self.store.run(job['latest_run_id']))
        for error in (PermissionError('denied'), json.JSONDecodeError('bad', '{', 0)):
            with mock.patch.object(h, 'read_json', side_effect=error):
                with self.assertRaises(type(error)):
                    h.preserve(self.store, job, {})
        self.store.patch('job', baseline_path=None)
        current = self.store.get('job')
        self.assertEqual(h.preserve(self.store, current, self.store.run(job['latest_run_id'])), ['outside.txt'])

    def test_09_invalid_paths_and_nonregular_files_error(self):
        for kind in ('mismatch', 'parent_link', 'jobs_link', 'file_link', 'directory', 'fifo'):
            with self.subTest(kind=kind):
                job = self.job(kind)
                path = Path(job['baseline_path'])
                if kind == 'mismatch':
                    self.store.patch(kind, baseline_path=str(path.parent / 'changes.json'))
                elif kind == 'parent_link':
                    dest = path.parent.with_name(kind+'-saved')
                    path.parent.rename(dest); path.parent.symlink_to(dest, target_is_directory=True)
                elif kind == 'jobs_link':
                    jobs = path.parent.parent
                    dest = jobs.with_name('jobs-saved')
                    jobs.rename(dest); jobs.symlink_to(dest, target_is_directory=True)
                else:
                    path.unlink()
                    if kind == 'file_link': path.symlink_to(path.parent / 'run' / 'changes.json')
                    elif kind == 'directory': path.mkdir()
                    else: os.mkfifo(path)
                self.assertEqual(self.prune(kind)['status'], 'error')
                self.assertTrue(path.exists())
                self.assertNotIn('baseline_pruned', self.store.get(kind))
                if kind == 'jobs_link':
                    jobs.unlink(); dest.rename(jobs)

    def test_10_unlink_then_marker_crash_converges_without_lost_updates(self):
        job = self.job()
        patch = self.store.patch
        def crash(job_id, **fields):
            if 'baseline_pruned' in fields:
                raise KeyboardInterrupt('after unlink')
            return patch(job_id, **fields)
        with mock.patch.object(self.store, 'patch', side_effect=crash):
            with self.assertRaises(KeyboardInterrupt):
                self.prune()
        self.assertFalse(Path(job['baseline_path']).exists())
        self.assertNotIn('baseline_pruned', self.store.get('job'))
        self.store.patch('job', concurrent_note='keep latest')
        self.assertEqual(self.prune()['status'], 'already_missing')
        current = self.store.get('job')
        self.assertIsNone(current['baseline_pruned']['bytes'])
        self.assertEqual(current['concurrent_note'], 'keep latest')
        other = self.job('unlink-missing')
        unlink = os.unlink
        def vanished(path, **kwargs):
            unlink(path, **kwargs)
            raise FileNotFoundError('removed before unlink')
        with mock.patch('retention.os.unlink', side_effect=vanished):
            self.assertEqual(self.prune(other['job_id'])['status'], 'already_missing')
        self.assertIsNone(self.store.get(other['job_id'])['baseline_pruned']['bytes'])
        denied = self.job('unlink-denied')
        with mock.patch('retention.os.unlink', side_effect=PermissionError('unlink denied')):
            self.stage()
        self.assertTrue(Path(denied['baseline_path']).exists())
        self.assertNotIn('baseline_pruned', self.store.get(denied['job_id']))
        failure = self.store.db.execute('SELECT error FROM reconcile_failures WHERE item=?',
                                        ('baseline:unlink-denied',)).fetchone()
        self.assertIn('unlink denied', failure[0])
        self.stage()
        self.assertEqual(self.store.get(denied['job_id'])['baseline_pruned']['status'], 'pruned')

    def test_11_budget_cap_cursor_and_three_failures(self):
        import retention
        job = self.job('a')
        with self.assertRaises(h.ReconcileBudget):
            self.stage(time.monotonic()-1)
        self.assertTrue(Path(job['baseline_path']).exists())
        with mock.patch.object(retention, 'time') as clock:
            clock.monotonic.side_effect = [0, 0, 0, 999]
            with self.assertRaises(h.ReconcileBudget):
                self.prune('a', 100)
        self.assertTrue(Path(job['baseline_path']).exists())
        self.store.patch('a', baseline_path=str(self.root / 'wrong'))
        for _ in range(3): self.stage()
        row = self.store.db.execute('SELECT failures,error FROM reconcile_failures WHERE item=?', ('baseline:a',)).fetchone()
        self.assertEqual(row[0], 3)
        self.assertIn('정리 실패', h.summary(self.store, self.store.get('a'))['cleanup']['reason'])
        self.assertIn('정리 실패', self.store.get('a')['cleanup']['reason'])
        self.store.patch('a', baseline_path=job['baseline_path'])
        self.stage()
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM reconcile_failures WHERE item=?', ('baseline:a',)).fetchone())
        self.assertTrue(h.summary(self.store, self.store.get('a'))['cleanup']['ok'])
        for i in range(55): self.job('cap-%02d' % i)
        with mock.patch.object(self.store, 'jobs', side_effect=AssertionError('full decode')):
            first = self.stage()
            self.assertEqual(len([i for i in first if i.startswith('baseline:cap-')]), 50)
            self.stage()
        self.assertEqual(sum('baseline_pruned' in self.store.get('cap-%02d' % i) for i in range(55)), 55)
        for i in range(55):
            self.job('defer-%02d' % i, resource='planned' if i < 50 else 'released')
        self.stage(); self.stage()
        self.assertTrue(all('baseline_pruned' in self.store.get('defer-%02d' % i) for i in range(50,55)))
        for i in range(3): self.job('interrupt-%d' % i)
        real_prune = retention.prune_baseline
        def interrupt(store, name, deadline):
            if name.startswith('interrupt-'):
                raise h.ReconcileBudget('interrupted item')
            return real_prune(store, name, deadline)
        with mock.patch.object(retention, 'prune_baseline', side_effect=interrupt):
            self.stage()
        cursor = self.store.db.execute('SELECT item FROM reconcile_cursor WHERE stage=?',
                                       (retention.BASELINE_CURSOR_STAGE,)).fetchone()[0]
        self.assertEqual(cursor, 'baseline:interrupt-0')
        self.stage()
        self.assertTrue(all('baseline_pruned' in self.store.get('interrupt-%d' % i) for i in (1,2)))
        self.stage()
        self.assertTrue(all('baseline_pruned' in self.store.get('interrupt-%d' % i) for i in range(3)))

    def test_deferred_baselines_rotate_even_when_resource_replaces_stage_cursor(self):
        for i in range(51):
            self.job('deferred-%02d' % i, resource='planned' if i < 50 else 'released')
        self.store.db.execute("INSERT INTO resources(id,job_id,kind,state) VALUES(?,?,?,?)",
                              ('z-retry', 'deferred-00', 'watcher', 'live'))
        with mock.patch.object(h._reconciler, 'reconcile_resource', side_effect=OSError('retry')):
            self.stage()
            self.assertIsNone(self.store.get('deferred-50').get('baseline_pruned'))
            self.assertEqual(self.store.db.execute(
                'SELECT item FROM reconcile_cursor WHERE stage=4').fetchone(), ('z-retry',))
            self.stage()
        self.assertIn('baseline_pruned', self.store.get('deferred-50'))
        self.assertNotIn('baseline_pruned', self.store.get('deferred-00'))

    def test_12_remote_host_uses_local_rows_only(self):
        for name, resource in (('host-ok', 'released'), ('host-busy', 'planned')):
            self.job(name, remote_managed=True, resource=resource)
        remote_path = self.root / 'remote-baseline.json'
        remote_path.write_text('keep')
        self.store.db.execute('INSERT INTO remote_jobs VALUES(?,?,?)',
            ('client-only', 'elsewhere', json.dumps(dict(job_id='client-only', state='closed',
             baseline_path=str(remote_path)))))
        self.store.db.execute('INSERT INTO remote_requests VALUES(?,?,?)',
            ('remote-request', 'elsewhere', json.dumps(dict(status='sent_unconfirmed'))))
        self.stage()
        self.assertEqual(self.store.get('host-ok')['baseline_pruned']['status'], 'pruned')
        self.assertNotIn('baseline_pruned', self.store.get('host-busy'))
        self.assertEqual(remote_path.read_text(), 'keep')
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM reconcile_failures WHERE item=?', ('baseline:client-only',)).fetchone())
