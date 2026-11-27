"""Fixed-slot admission, permission profiles and reconciliation without a real worker."""
import ast
import concurrent.futures
import contextlib
import io
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock

import harness as h
import reconcile as r

ROOT = Path(__file__).resolve().parents[1]


class FixedSlotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='fixed-slots-',
                                                dir=os.environ.get('TMPDIR', tempfile.gettempdir()))
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        env = mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.base / 'state'),
                              HARNESS_TMP_BASE=str(self.base), HARNESS_WORKER_HOME=str(self.base / 'worker'),
                              HARNESS_CODEX_CMD=json.dumps(['/usr/bin/true']))
        env.start()
        self.addCleanup(env.stop)
        boot = mock.patch.object(h.lc, 'boot_id', return_value='fixed-slots-test-boot')
        boot.start()
        self.addCleanup(boot.stop)
        self.store = h.Store()
        self.addCleanup(self.store.db.close)

    def job(self, name, state='running', *, store=None):
        store = self.store if store is None else store
        raw = store.root / 'jobs' / name / 'raw'
        raw.mkdir(parents=True)
        job = dict(job_id=name, latest_run_id=name + '-run', created=1,
                   instruction_hash='fixture', state=state)
        store.put(job)
        store.put_run(dict(job_id=name, run_id=job['latest_run_id'], sequence=1,
                           artifact_dir=str(raw), usage={}))
        return job

    def claim(self, job):
        return h.claim_run_slot(self.store, job)

    def test_worker_and_check_filesystem_profiles(self):
        job = self.job('profile')
        slot = self.claim(job)
        run = self.store.run(job['latest_run_id'])
        tmp = h.allocate_run_tmp(self.store, job, run, 'worker')
        work = self.base / 'work'
        check_work = h.allocate_run_tmp(self.store, job, run, 'check-copy') / 'tree'
        check_tmp = h.allocate_run_tmp(self.store, job, run, 'check-0')
        check_work.mkdir()
        (check_work / 'allowed.txt').write_text('fixture')
        self.assertEqual(set(h.snapshot(check_work)), {'allowed.txt'})
        self.assertEqual([p.parent for p in (tmp, check_work.parent, check_tmp)], [slot] * 3)
        self.assertEqual(stat.S_IMODE(slot.parent.stat().st_mode), 0o300)
        self.assertEqual(stat.S_IMODE(slot.stat().st_mode), 0o700)
        for mode, tree, outputs, scratch in (
                ('research', work, self.base / 'outputs', tmp),
                ('edit', work, self.base / 'outputs', tmp),
                ('edit', check_work, None, check_tmp)):
            with self.subTest(mode=mode, check=outputs is None):
                instruction = dict(mode=mode, target_dir='/unused', read_scope=['.'],
                                   write_scope=['allowed.txt'] if mode == 'edit' else [])
                args = h.permission_args(instruction, tree, outputs, self.store.root, [], scratch)
                raw = next(a.split('=', 1)[1] for a in args if a.startswith('permissions.harness.filesystem='))
                permissions = json.loads(re.sub(r'("(?:[^"\\]|\\.)*")=', r'\1:', raw))
                expected = {str(slot.parent): 'read', str(scratch): 'write'}
                expected.update({str(slot.parent / ('slot-%02d' % index)): 'deny'
                                 for index in range(16)})
                expected[str(slot)] = 'read'
                if outputs is None:
                    expected.update({str(tree): 'read', str(tree / 'allowed.txt'): 'write',
                                     str(tree / '.harness-tmp'): 'write', str(tree / '.git'): 'deny'})
                self.assertEqual({path: level for path, level in permissions.items()
                                  if Path(path) == slot.parent or slot.parent in Path(path).parents},
                                 expected)

    def test_concurrent_dispatchers_get_different_slots(self):
        jobs = [self.job('one'), self.job('two')]
        ready = threading.Barrier(len(jobs))
        def borrow(job):
            store = h.Store()
            try:
                ready.wait(timeout=10)
                return h.claim_run_slot(store, job)
            finally:
                store.db.close()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            slots = list(workers.map(borrow, jobs))
        self.assertEqual({slot.name for slot in slots}, {'slot-00', 'slot-01'})

    def test_shared_pool_excludes_independent_state_databases(self):
        first = self.claim(self.job('one'))
        with mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.base / 'other-state')):
            other = h.Store()
            self.addCleanup(other.db.close)
            second = h.claim_run_slot(other, self.job('two', store=other))
        self.assertEqual((first.name, second.name), ('slot-00', 'slot-01'))

    def test_last_slot_is_held_until_processes_and_temp_are_gone(self):
        dead, next_job = self.job('dead'), self.job('next', state='queued')
        with mock.patch.object(h, 'RUN_SLOT_COUNT', 1):
            slot = self.claim(dead)
            run_id = dead['latest_run_id']
            tmp = h.allocate_run_tmp(self.store, dead, self.store.run(run_id), 'worker')
            check = h.allocate_run_tmp(self.store, dead, self.store.run(run_id), 'check-0')
            (check / 'check-0.stdout').write_text('check evidence')
            copy_root = h.allocate_run_tmp(self.store, dead, self.store.run(run_id), 'check-copy')
            copy = copy_root / 'tree'
            (copy / '.harness-tmp').mkdir(parents=True)
            (copy / '.harness-tmp/receipt').write_text('copy evidence')
            copy_id = h.plan_resource(self.store, dead, run_id, 'check_copy', {'path': str(copy)},
                                      details={'parent': str(copy_root)})
            h.activate_resource(self.store, copy_id, h.folder_identity(copy))
            identity = dict(host=h.coalition.host(), boot=h.lc.boot_id(), coalition=43, label='fixture')
            proc = h.plan_resource(self.store, dead, run_id, 'coalition', identity)
            h.activate_resource(self.store, proc, identity)
            temps = {row['details']['purpose']: row['id'] for row in h.resource_status(self.store, dead)
                     if row['kind'] == 'temporary'}
            lease = next(row for row in h.resource_status(self.store, dead) if row['kind'] == 'tmp_slot')
            deadline = time.monotonic() + 15
            with mock.patch.object(h.coalition, 'reap', side_effect=(False, True)) as reap, \
                 mock.patch.object(h, 'preserve', return_value=[]):
                r.reconcile_running(self.store, dead['job_id'], deadline)
                self.assertIsNone(self.claim(next_job))
                self.assertTrue(tmp.is_dir())
                self.assertEqual(self.store.get(dead['job_id'])['state'], 'running')
                r.reconcile_running(self.store, dead['job_id'], deadline)
                self.assertEqual(self.store.get(dead['job_id'])['reason'], 'supervisor_lost')
                r.reconcile_resource(self.store, lease['id'], deadline)
                self.assertIsNone(self.claim(next_job))
                self.assertTrue(tmp.is_dir())
                self.assertEqual([call.args[1] for call in reap.call_args_list], ['term', 'kill'])
            with mock.patch.object(r, 'remove_tree_incremental', side_effect=PermissionError('fixture')):
                with self.assertRaises(PermissionError):
                    r.reconcile_resource(self.store, temps['worker'], deadline)
                r.reconcile_resource(self.store, lease['id'], deadline)
                self.assertIsNone(self.claim(next_job))
            for rid in temps.values():
                r.reconcile_resource(self.store, rid, deadline)
            r.reconcile_resource(self.store, lease['id'], deadline)
            self.assertFalse(any(path.exists() for path in (tmp, check, copy_root)))
            raw = Path(self.store.run(run_id)['artifact_dir'])
            self.assertEqual((raw / 'check-0.stdout').read_text(), 'check evidence')
            self.assertEqual((raw / ('receipt-' + copy_id + '-receipt')).read_text(), 'copy evidence')
            self.assertEqual(list(slot.iterdir()), [])
            self.assertEqual(self.claim(next_job), slot)

    def test_full_pool_keeps_supervisor_queued(self):
        with mock.patch.object(h, 'RUN_SLOT_COUNT', 1):
            self.claim(self.job('occupant'))
            queued = self.job('queued', 'queued')
            self.store.patch(queued['job_id'], max_workers=None)
            identity = dict(host=h.coalition.host(), boot=h.lc.boot_id(), coalition=42, label='queued')
            def waiting(_):
                current = self.store.get(queued['job_id'])
                self.assertEqual((current['state'], current.get('reason')), ('queued', '실행 자리 대기'))
                self.assertNotIn('tmp_slot', self.store.run(queued['latest_run_id']))
                self.store.patch(queued['job_id'], state='cancelled')
            self.store.patch(queued['job_id'], reason='실행 자리 대기')
            with mock.patch.object(h.coalition, 'identity', return_value=identity), \
                 mock.patch.object(h.time, 'sleep', side_effect=waiting) as sleep, \
                 mock.patch.object(h, 'execute') as execute:
                h.supervise(self.store, queued['job_id'], queued['latest_run_id'])
            sleep.assert_called_once()
            execute.assert_not_called()

    def test_dirty_and_linked_slots_are_quarantined(self):
        job = self.job('clean')
        first = self.claim(job)
        self.store.patch(job['job_id'], state='failed')
        lease = next(row for row in h.resource_status(self.store, job) if row['kind'] == 'tmp_slot')
        r.reconcile_resource(self.store, lease['id'], time.monotonic() + 10)
        (first / 'unknown').write_text('fixture')
        second = first.with_name('slot-01')
        second.rmdir()
        second.symlink_to(first, target_is_directory=True)
        third = first.with_name('slot-02')
        third.chmod(0o755)
        self.assertEqual(self.claim(self.job('another')).name, 'slot-03')
        self.assertEqual({row['slot'] for row in h.unavailable_tmp_slots(self.store)},
                         {first.name, second.name, third.name})
        self.assertTrue((first / 'unknown').is_file())

    def test_slotless_status_cleanup_and_resume_with_original_fingerprint(self):
        job = self.job('a' * 32, state='awaiting_continue')
        work = self.base / 'work'
        work.mkdir()
        (work / 'doc.txt').write_text('fixture')
        instruction = dict(mode='edit', reasoning_effort='low', model='fixture', model_reason='회귀 시험',
                           read_scope=['doc.txt'], write_scope=['doc.txt'])
        prompt = self.base / 'instruction.json'
        h.save_json(prompt, instruction)
        job.update(instruction=instruction, instruction_path=str(prompt),
                   instruction_hash=h.digest(h.canonical(instruction)), work_dir=str(work),
                   target_dir=str(work), thread_id='thread',
                   responsible=dict(kind='session', id='slot-fixture', epoch=1),
                   checkpoint_hash=h.digest(h.canonical(h.snapshot(work))))
        job['policy_hash'] = h.policy_fingerprint(self.store, job, legacy=True)
        self.store.put(job)
        old_run = self.store.run(job['latest_run_id'])
        temporary = h.allocate_run_tmp(self.store, job, old_run, 'worker')
        self.assertEqual(temporary.parent, self.base)
        resource = next(row for row in h.resource_status(self.store, job) if row['kind'] == 'temporary')
        r.reconcile_resource(self.store, resource['id'], time.monotonic() + 10)
        self.assertFalse(temporary.exists())
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(h.main(['status', job['job_id']]), 0)
        summary = json.loads(stdout.getvalue())
        self.assertEqual(summary['state'], 'awaiting_continue')
        self.assertNotIn('tmp_slot', summary)
        answer = self.base / 'answer.txt'
        answer.write_text('continue')
        with mock.patch.dict(os.environ, CLAUDE_PID=str(os.getpid()), CLAUDE_CODE_SESSION_ID='slot-fixture'), \
             mock.patch.object(h, 'check_worker_home'), mock.patch.object(h, 'spawn_supervisor'):
            resumed, code = h.resume_job(self.store, job['job_id'], answer)
        self.assertEqual((code, resumed['state']), (0, 'queued'))
        self.assertNotEqual(resumed['run_id'], old_run['run_id'])
        current = self.store.get(job['job_id'])
        policy = h.policy_fingerprint(self.store, current)
        self.assertEqual(current['policy_hash'], policy)
        first = self.claim(self.job('occupant'))
        second = self.claim(current)
        self.assertNotEqual(first, second)
        self.assertEqual(h.policy_fingerprint(self.store, current), policy)
        self.assertEqual(h.summary(self.store, current)['tmp_slot'], second.name)

    def test_changed_files_use_python39_grammar(self):
        for name in ('harness.py', 'reconcile.py', 'tests/isolation/run_isolation.py', 'tests/test_fix_slots.py'):
            with self.subTest(name=name):
                ast.parse((ROOT / name).read_text(), filename=name, feature_version=(3, 9))
