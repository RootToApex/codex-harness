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
from tools import status_line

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

    def test_waiting_supervisors_do_not_take_poll_write_locks(self):
        for size in (2, 2000):
            with self.subTest(jobs=size), self.store.transaction():
                for index in range(size):
                    self.store.put(dict(job_id='history-%d' % index, state='closed',
                                        created=1, instruction_hash='fixture', payload='x' * 1024))
            occupant = self.job('occupant-%d' % size, 'running')
            with mock.patch.object(h, 'RUN_SLOT_COUNT', 1):
                h.claim_run_slot(self.store, occupant)
                queued = [self.job('waiting-%d-%d' % (size, i), 'queued') for i in range(3)]
                for job in queued:
                    self.store.patch(job['job_id'], max_workers=None)
                ready = threading.Barrier(4)
                finish = threading.Event()
                traces = []
                def sleep(_):
                    ready.wait(timeout=15)
                    if not finish.wait(15):
                        raise AssertionError('collector did not finish')
                def wait(job):
                    store = h.Store()
                    statements = []
                    store.db.set_trace_callback(statements.append)
                    try:
                        h.supervise(store, job['job_id'])
                    finally:
                        traces.append(statements)
                        store.db.close()
                # Keep the collector's clock real; only supervisor waiting is coordinated.
                clock = mock.Mock(wraps=time)
                clock.sleep = sleep
                with mock.patch.object(h.coalition, 'launchctl', return_value=h.subprocess.CompletedProcess([], 0, '', '')), \
                     mock.patch.object(h, 'time', clock), \
                     mock.patch.object(h.coalition, 'identity', return_value={
                         'host': h.coalition.host(), 'boot': 'fixed-slots-test-boot',
                         'coalition': 42, 'label': 'fixture'}), \
                     mock.patch.object(h, 'execute') as execute, \
                     concurrent.futures.ThreadPoolExecutor(max_workers=3) as workers:
                    futures = [workers.submit(wait, job) for job in queued]
                    try:
                        ready.wait(timeout=15)
                        self.store.db.execute('PRAGMA busy_timeout=100')
                        finished = self.job('finished-%d' % size, 'failed')
                        tmp = h.allocate_run_tmp(self.store, finished,
                                                 self.store.run(finished['latest_run_id']), 'worker')
                        h.reconcile_stage(self.store, 4, time.monotonic() + 4)
                        self.assertFalse(tmp.exists())
                    finally:
                        for job in queued:
                            self.store.patch(job['job_id'], state='cancelled')
                        finish.set()
                    for future in futures:
                        future.result(timeout=15)
                    execute.assert_not_called()
                # Only initial supervisor registration may acquire a write lock.
                self.assertEqual([sql.count('BEGIN IMMEDIATE') for sql in traces], [1, 1, 1])
                self.store.patch(occupant['job_id'], state='failed')
                lease = next(row for row in h.resource_status(self.store, occupant) if row['kind'] == 'tmp_slot')
                r.reconcile_resource(self.store, lease['id'], time.monotonic() + 4)

    def test_orphan_slot_recovery_preserves_leases_references_and_recent_files(self):
        parent = h.run_tmp_parent()
        h.prepare_run_tmp_slots(parent)
        paths = []
        old = time.time() - 2 * 86400
        for slot in h.run_tmp_slots(parent)[:10]:
            path = slot / 't-0123456789abcdef'
            brain = path / 'brain-bin'
            brain.mkdir(parents=True, mode=0o700)
            path.chmod(0o700)
            for name in ('request', 'response'):
                os.mkfifo(brain / name, 0o600)
                os.utime(brain / name, (old, old))
            os.utime(brain, (old, old))
            os.utime(path, (old, old))
            paths.append(path)
        (paths[1].parent / h.RUN_SLOT_LEASE).write_text('another-store')
        job = self.job('record', 'failed')
        h.plan_resource(self.store, job, job['latest_run_id'], 'temporary',
                        {'path': str(paths[2])})
        self.store.patch_run(job['latest_run_id'], temporary_dirs=[{'path': str(paths[3])}])
        released = h.plan_resource(self.store, job, job['latest_run_id'], 'temporary', {'path': str(paths[9])})
        r.resource_state(self.store, released, 'released')
        waiting = self.job('blocked', 'queued')
        os.utime(paths[4] / 'brain-bin/request', None)
        def probe(command, **kwargs):
            if str(paths[5]) in command:
                return h.subprocess.CompletedProcess(command, 0, 'p123\n', '')
            if str(paths[6]) in command:
                return h.subprocess.CompletedProcess(command, 1, '', 'permission denied')
            if str(paths[7]) in command:
                os.utime(paths[7] / 'brain-bin/request', None)
            if str(paths[8]) in command:
                self.store.patch_run(job['latest_run_id'], late_reference=str(paths[8]))
            return h.subprocess.CompletedProcess(command, 1, '', '')
        with mock.patch.object(h.coalition, 'launchctl', return_value=h.subprocess.CompletedProcess([], 0, '', '')), \
             mock.patch.object(h.subprocess, 'run', side_effect=probe):
            h.reconcile_stage(self.store, 4, time.monotonic() + 4)
        self.assertFalse(paths[0].exists())
        self.assertTrue(all(path.exists() for path in paths[1:]))
        self.assertEqual((paths[1].parent / h.RUN_SLOT_LEASE).read_text(), 'another-store')
        waiting = self.store.get(waiting['job_id'])
        self.assertTrue(all(not (path.parent / h.RUN_SLOT_LEASE).exists()
                            for index, path in enumerate(paths) if index != 1))
        self.assertEqual(waiting['blocked_tmp_slots'], 9)
        item = h.lc.obligation_item(waiting, '내 작업')
        self.assertIn('실행 자리 막힘 9', h.lc.describe([item]))
        self.assertIn('실행 자리 막힘 9', status_line.render(status_line.collect()))

    def test_supervisor_race_keeps_enqueue_order_and_worker_limit(self):
        jobs = [self.job('later', 'queued'), self.job('first', 'queued')]
        for job, sequence in zip(jobs, (2, 1)):
            self.store.patch(job['job_id'], max_workers=1, enqueue_seq=sequence)
        ready = threading.Barrier(2)
        started, finish = threading.Event(), threading.Event()
        executed = []
        def execute(store, job):
            executed.append(job['job_id'])
            started.set()
        def wait(job):
            store = h.Store()
            try:
                ready.wait(timeout=10)
                h.supervise(store, job['job_id'])
            finally:
                store.db.close()
        clock = mock.Mock(wraps=time)
        clock.sleep = lambda _: finish.wait(.01)
        with mock.patch.object(h, 'time', clock), \
             mock.patch.object(h, 'execute', side_effect=execute), \
             mock.patch.object(h.coalition, 'identity', return_value={
                 'host': 'fixture', 'boot': 'fixed-slots-test-boot', 'coalition': 42, 'label': 'fixture'}), \
             concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            futures = [workers.submit(wait, job) for job in jobs]
            try:
                self.assertTrue(started.wait(10))
                self.assertEqual(executed, ['first'])
                self.assertEqual(self.store.get('later')['state'], 'queued')
                self.assertEqual(self.store.db.execute("SELECT count(*) FROM jobs WHERE state='running'").fetchone()[0], 1)
            finally:
                self.store.patch('later', state='cancelled')
                finish.set()
            for future in futures:
                future.result(timeout=10)

    def test_dispatch_retries_if_queue_changes_after_read(self):
        job = self.job('surveyed', 'queued')
        self.store.patch(job['job_id'], max_workers=1, enqueue_seq=2)
        my_turn, turns = h.my_turn, []
        def change_queue(*args):
            turns.append(my_turn(*args))
            if len(turns) == 1:
                earlier = self.job('earlier', 'queued')
                self.store.patch(earlier['job_id'], max_workers=1, enqueue_seq=1)
            return turns[-1]
        def waiting(_):
            self.assertEqual(self.store.get(job['job_id'])['state'], 'queued')
            self.assertNotIn('tmp_slot', self.store.run(job['latest_run_id']))
            self.store.patch(job['job_id'], state='cancelled')
        with mock.patch.object(h, 'my_turn', side_effect=change_queue), \
             mock.patch.object(h.time, 'sleep', side_effect=waiting), \
             mock.patch.object(h.coalition, 'identity', return_value={
                 'host': 'fixture', 'boot': 'fixed-slots-test-boot', 'coalition': 42, 'label': 'fixture'}), \
             mock.patch.object(h, 'execute') as execute:
            h.supervise(self.store, job['job_id'])
        self.assertEqual(turns, [True, False])
        execute.assert_not_called()

    def test_dispatch_claims_despite_unrelated_write_after_read(self):
        job = self.job('busy-ledger', 'queued')
        self.store.patch(job['job_id'], max_workers=1, enqueue_seq=1)
        other = self.job('unrelated', 'review_ready')
        my_turn = h.my_turn
        def unrelated_write(*args):
            turn = my_turn(*args)
            self.store.patch(other['job_id'], summary='progress')  # e.g. a running job's event
            return turn
        def waiting(_):
            self.store.patch(job['job_id'], state='cancelled')
        with mock.patch.object(h, 'my_turn', side_effect=unrelated_write), \
             mock.patch.object(h.time, 'sleep', side_effect=waiting), \
             mock.patch.object(h.coalition, 'identity', return_value={
                 'host': 'fixture', 'boot': 'fixed-slots-test-boot', 'coalition': 42, 'label': 'fixture'}), \
             mock.patch.object(h, 'execute') as execute:
            h.supervise(self.store, job['job_id'])
        execute.assert_called_once()
        self.assertEqual(self.store.get(job['job_id'])['state'], 'running')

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
        self.assertEqual([p.parent for p in (tmp, check_work.parent, check_tmp)], [slot] * 3)
        self.assertEqual(stat.S_IMODE(slot.parent.stat().st_mode), 0o700)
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

    def test_snapshot_reads_slotted_check_copy(self):
        job = self.job('snapshot')
        self.claim(job)
        run = self.store.run(job['latest_run_id'])
        check_work = h.allocate_run_tmp(self.store, job, run, 'check-copy') / 'tree'
        check_work.mkdir()
        (check_work / 'allowed.txt').write_text('fixture')
        self.assertEqual(set(h.snapshot(check_work)), {'allowed.txt'})

    def test_prepare_opens_new_parent_and_upgrades_old_parent(self):
        parent = h.run_tmp_parent()
        for old_mode in (None, 0o300):
            with self.subTest(old_mode=old_mode):
                if old_mode is not None:
                    parent.chmod(old_mode)
                h.prepare_run_tmp_slots(parent)
                self.assertEqual(stat.S_IMODE(parent.lstat().st_mode), 0o700)
                fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    self.assertEqual(sorted(os.listdir(fd)), ['slot-%02d' % i for i in range(16)])
                finally:
                    os.close(fd)

    def test_prepare_rejects_link_to_old_parent(self):
        parent = h.run_tmp_parent()
        target = self.base / 'other-parent'
        target.mkdir(mode=0o300)
        parent.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(h.HarnessError, '임시 폴더 소유/형식/권한 불일치'):
            h.prepare_run_tmp_slots(parent)
        self.assertEqual(stat.S_IMODE(target.lstat().st_mode), 0o300)

    def test_status_and_cleanup_accept_old_parent_but_reject_other_modes(self):
        job = self.job('old-parent', state='failed')
        slot = self.claim(job)
        parent = slot.parent
        run = self.store.run(job['latest_run_id'])
        temporary = h.allocate_run_tmp(self.store, job, run, 'worker')
        resources = {row['kind']: row for row in h.resource_status(self.store, job)}
        deadline = time.monotonic() + 10
        for mode in (0o755, 0o777):
            with self.subTest(mode=mode):
                parent.chmod(mode)
                for check in (lambda: h.prepare_run_tmp_slots(parent),
                              lambda: r.reconcile_resource(self.store, resources['temporary']['id'], deadline)):
                    with self.assertRaisesRegex(h.HarnessError, '임시 폴더 소유/형식/권한 불일치'):
                        check()
                self.assertTrue(temporary.is_dir())
                self.assertEqual(h.unavailable_tmp_slots(self.store), [dict(
                    path=str(parent), reason='임시 폴더 소유/형식/권한 불일치: ' + str(parent))])

        parent.chmod(0o300)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(h.main(['status']), 0)
        self.assertEqual(json.loads(stdout.getvalue())['unavailable_tmp_slots'], [])
        for kind in ('temporary', 'tmp_slot'):
            rid = resources[kind]['id']
            r.reconcile_resource(self.store, rid, deadline)
            self.assertEqual(r.resource(self.store, rid)['state'], 'released')
        self.assertFalse(temporary.exists())
        self.assertEqual(list(slot.iterdir()), [])
        self.assertEqual(stat.S_IMODE(parent.lstat().st_mode), 0o300)

    def test_default_slot_temporary_path_lengths(self):
        job = self.job('12345678' * 4)
        run_id = job['latest_run_id']
        parent = h.run_tmp_parent({'PATH': '/usr/bin'})
        slot = h.run_tmp_slots(parent)[-1]
        self.assertEqual(slot, Path('/private/tmp/codex-harness-runs/slot-15'))
        self.store.patch_run(run_id, tmp_slot={'path': str(slot)})
        run = self.store.run(run_id)
        # Exercise allocation's actual path construction without touching the default pool.
        with mock.patch.object(h, 'checked_run_slot', return_value=slot), \
             mock.patch.object(h, 'verify_slot_lease'), \
             mock.patch.object(Path, 'mkdir', autospec=True) as mkdir, \
             mock.patch.object(h, 'tmp_identity', side_effect=lambda path: {'path': str(path)}):
            paths = {kind: h.allocate_run_tmp(self.store, job, run, kind)
                     for kind in ('worker', 'check-0', 'check-copy')}
        self.assertEqual(mkdir.call_args_list, [mock.call(path, mode=0o700) for path in paths.values()])
        for kind, path in paths.items():
            with self.subTest(kind=kind):
                self.assertLessEqual(len(str(path)), 68)
                self.assertRegex(path.name, r'^t-[0-9a-f]{16}$')
        self.assertLessEqual(len(str(paths['check-copy'] / 'tree')), 73)

    def test_reconcile_old_long_slot_paths(self):
        job = self.job('0123456789abcdef', state='failed')
        slot = self.claim(job)
        run_id = job['latest_run_id']
        deadline = time.monotonic() + 10
        for purpose, suffix in (('worker', 'a'), ('check-0', 'b'), ('check-copy', 'c')):
            parent = slot / ('codex-harness-01234567-' + suffix * 32)
            rid = h.plan_resource(self.store, job, run_id, 'temporary', {'path': str(parent)},
                                  details={'purpose': purpose})
            parent.mkdir(mode=0o700)
            h.activate_resource(self.store, rid, h.tmp_identity(parent))
            if purpose == 'check-copy':
                tree = parent / 'tree'
                tree.mkdir()
                child_id = h.plan_resource(self.store, job, run_id, 'check_copy', {'path': str(tree)},
                                           details={'parent': str(parent)})
                h.activate_resource(self.store, child_id, h.folder_identity(tree))
            r.reconcile_resource(self.store, rid, deadline)
            self.assertEqual(r.resource(self.store, rid)['state'], 'released')
            self.assertFalse(parent.exists())
        self.assertEqual(r.resource(self.store, child_id)['state'], 'released')
        self.assertEqual([path.name for path in slot.iterdir()], [h.RUN_SLOT_LEASE])

    def test_slotted_resume_policy_fingerprint_matches_baseline(self):
        job = dict(job_id='ab' * 16, target_dir='/fixture/target',
                   instruction={'reasoning_effort': 'low'},
                   supervisor_environment={'PATH': '/usr/bin:/bin', 'LANG': 'C'})
        with mock.patch.object(h, 'worker_home', return_value=Path('/fixture/worker')), \
             mock.patch.object(Path, 'home', return_value=Path('/fixture/home')), \
             mock.patch.object(Path, 'is_file', return_value=False), \
             mock.patch.object(h, 'configured_command', return_value=['/fixture/codex']):
            store = mock.Mock(root=Path('/fixture/state'))
            self.assertEqual(h.policy_fingerprint(store, job),
                             '00d2d8d202283149dcbd623dc1b78c9dfc11b94cd3e78104ca9a8a1640d08e9a')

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
        self.assert_slotless_resume(with_file=True)

    def test_slotless_empty_tree_cleanup_and_resume_with_original_fingerprint(self):
        self.assert_slotless_resume(with_file=False)

    def assert_slotless_resume(self, *, with_file):
        job = self.job('a' * 32, state='awaiting_continue')
        work = self.base / 'work'
        work.mkdir()
        if with_file:
            (work / 'doc.txt').write_text('fixture')
        instruction = dict(mode='edit', reasoning_effort='low', model='fixture', model_reason='회귀 시험',
                           read_scope=['doc.txt'] if with_file else ['.'],
                           write_scope=['doc.txt'] if with_file else [])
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
        self.assertRegex(temporary.name, r'^codex-harness-aaaaaaaa-[0-9a-f]{32}$')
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
        for name in ('harness.py', 'reconcile.py', 'tests/isolation/run_isolation.py',
                     'tests/test_fix_slots.py', 'tests/test_isolation.py'):
            with self.subTest(name=name):
                ast.parse((ROOT / name).read_text(), filename=name, feature_version=(3, 9))
