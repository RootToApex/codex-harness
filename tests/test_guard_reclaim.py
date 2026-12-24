"""Recovery of collector leases and of children that exit before identification."""
import contextlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import harness as h
import process_guard
import reconcile as r

DAY = 86400
# Same-boot collector in its own process; it is killed at the requested point.
COLLECTOR = '''
import os, signal, subprocess, sys, time
import harness as h
import reconcile as r
h.lc.boot_id = lambda: 'guard-test-boot'
h.subprocess.run = lambda command, **kwargs: subprocess.CompletedProcess(command, 1, '', '')
point, slot = sys.argv[1], h.Path(sys.argv[2])
def die(*args, **kwargs):
    os.kill(os.getpid(), signal.SIGKILL)
remove = r.remove_tree_incremental
if point == 'before-delete':
    r.remove_tree_incremental = die
elif point == 'half-deleted':
    def half(path, deadline, **kwargs):
        os.unlink(path / 'brain-bin/request')
        die()
    r.remove_tree_incremental = half
elif point == 'after-delete':
    def after(path, deadline, **kwargs):
        remove(path, deadline, **kwargs)
        die()
    r.remove_tree_incremental = after
elif point == 'while-writing':
    os.fdopen = die
elif point == 'before-publish':
    r.publish_lease = die
elif point == 'hold':
    def hold(*args, **kwargs):
        print('ready', flush=True)
        sys.stdin.readline()
    r.remove_tree_incremental = hold
r.reconcile_orphan_slot(h.Store(), slot, time.monotonic() + 30)
'''


class GuardReclaimTests(unittest.TestCase):
    def setUp(self):
        scratch = h.ROOT / '.harness-tmp'
        scratch.mkdir(exist_ok=True)
        directory = tempfile.TemporaryDirectory(prefix='guard-', dir=scratch)
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        for patch in (mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.base / 'state'),
                                      HARNESS_TMP_BASE=str(self.base)),
                      mock.patch.object(h.lc, 'boot_id', return_value='guard-test-boot')):
            patch.start()
            self.addCleanup(patch.stop)
        self.store = h.Store()
        self.addCleanup(self.store.db.close)

    def job(self, name='job', state='failed'):
        raw = self.store.root / 'jobs' / name / 'raw'
        raw.mkdir(parents=True)
        job = dict(job_id=name, latest_run_id=name + '-run', created=1, instruction_hash='fixture', state=state)
        self.store.put(job)
        self.store.put_run(dict(job_id=name, run_id=job['latest_run_id'], sequence=1,
                                artifact_dir=str(raw), usage={}))
        return job


class CollectorLeaseTests(GuardReclaimTests):
    def setUp(self):
        super().setUp()
        h.prepare_run_tmp_slots(h.run_tmp_parent())
        self.slot = h.run_tmp_slots(h.run_tmp_parent())[0]
        self.lease = self.slot / h.RUN_SLOT_LEASE

    def orphan(self, age=2 * DAY):
        old = time.time() - age
        path = self.slot / 't-0123456789abcdef'
        brain = path / 'brain-bin'
        brain.mkdir(parents=True, mode=0o700)
        path.chmod(0o700)
        for name in ('request', 'response'):
            (brain / name).write_text('fixture')
            os.utime(brain / name, (old, old))
        for folder in (brain, path):
            os.utime(folder, (old, old))
        return path

    def mark(self, content, *, age=0, mode=0o600):
        self.lease.write_text(content)
        self.lease.chmod(mode)
        os.utime(self.lease, (time.time() - age,) * 2)

    def collector(self, point):
        return subprocess.Popen([sys.executable, '-W', 'ignore', '-c', COLLECTOR, point, str(self.slot)],
                                cwd=h.ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def cycle(self):
        with mock.patch.object(h.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '', '')):
            r.reconcile_orphan_slot(self.store, self.slot, time.monotonic() + 10)

    def dead_owner(self):
        proc = subprocess.Popen([sys.executable, '-c', 'input()'], stdin=subprocess.PIPE)
        identity = h.proc_identity(proc.pid)
        proc.communicate(b'\n')
        return 'reconcile-' + json.dumps(dict(identity, boot=h.lc.boot_id()))

    def assert_claimable(self):
        self.assertEqual(os.listdir(self.slot), [])
        self.assertEqual(h.claim_run_slot(self.store, self.job('next', 'running')), self.slot)

    def test_killed_collector_frees_slot_next_cycle(self):
        points = ('while-writing', 'before-publish', 'before-delete', 'half-deleted', 'after-delete')
        for point, slot in zip(points, h.run_tmp_slots(self.slot.parent)):
            with self.subTest(point=point):
                self.slot, self.lease = slot, slot / h.RUN_SLOT_LEASE
                self.orphan()
                proc = self.collector(point)
                _, stderr = proc.communicate(timeout=30)
                self.assertEqual(proc.returncode, -signal.SIGKILL, stderr)
                if self.lease.exists():
                    self.assertGreater(self.lease.stat().st_size, 0)
                self.cycle()
                self.assertEqual(os.listdir(slot), [])
                self.assertEqual(sorted(os.listdir(slot.parent)),
                                 [item.name for item in h.run_tmp_slots(slot.parent)])
        for point, slot in zip(points, h.run_tmp_slots(self.slot.parent)):
            self.assertEqual(h.claim_run_slot(self.store, self.job(point, 'running')), slot)

    def test_other_slot_loans_do_not_block_collection(self):
        # Every loan records the pool folder; only this slot's own path is a use of it.
        other = self.job('loan', 'running')
        claimed = h.claim_run_slot(self.store, other)
        slots = [slot for slot in h.run_tmp_slots(self.slot.parent) if slot != claimed]
        self.slot = slots[0]
        path = self.orphan()
        self.cycle()
        self.assertFalse(path.exists())
        self.slot = slots[1]
        path = self.orphan()
        h.plan_resource(self.store, other, other['latest_run_id'], 'temporary', {'path': str(path)})
        self.cycle()
        self.assertTrue(path.exists())

    def test_live_collector_lease_is_preserved(self):
        path = self.orphan()
        proc = self.collector('hold')
        try:
            self.assertEqual(proc.stdout.readline(), 'ready\n')
            before = self.lease.read_bytes()
            self.cycle()
            self.assertEqual(self.lease.read_bytes(), before)
            self.assertTrue(path.exists())
        finally:
            _, stderr = proc.communicate('\n', timeout=30)
        self.assertEqual(proc.returncode, 0, stderr)
        self.assertFalse(self.lease.exists())

    def test_unowned_and_unreadable_leases_are_preserved(self):
        dead = self.dead_owner()
        for name, content, mode in (
                ('run', 'a' * 32, 0o600), ('empty', '', 0o600), ('prefix', 'reconcile-', 0o600),
                ('garbage', 'reconcile-{"pid":', 0o600), ('list', 'reconcile-[]', 0o600),
                ('fields', 'reconcile-{"pid":1}', 0o600), ('binary', 'reconcile-\udcff', 0o600),
                ('pid', 'reconcile-{"birth":[1,2],"boot":"old","pgid":1,"pid":"1"}', 0o600),
                ('long', dead + ' ' * 5000, 0o600), ('mode', dead, 0o644)):
            with self.subTest(name=name):
                self.lease.write_bytes(content.encode(errors='surrogateescape'))
                self.lease.chmod(mode)
                os.utime(self.lease, (time.time() - 2 * DAY,) * 2)
                self.cycle()
                self.assertTrue(self.lease.exists())
        for name, link in (('hardlink', os.link), ('symlink', os.symlink)):
            with self.subTest(name=name):
                self.lease.unlink()
                other = self.base / name
                other.write_text(dead)
                other.chmod(0o600)
                link(other, self.lease)
                self.cycle()
                self.assertTrue(os.path.lexists(self.lease))

    def test_unknown_liveness_preserves_lease(self):
        self.mark(self.dead_owner())
        with mock.patch.object(h, 'proc_identity', side_effect=h.HarnessError('unknown')), \
                self.assertRaisesRegex(h.HarnessError, 'unknown'):
            self.cycle()
        self.assertTrue(self.lease.exists())

    def test_previous_boot_lease_is_collected(self):
        self.mark('reconcile-' + json.dumps(dict(h.proc_identity(os.getpid()), boot='previous')))
        self.cycle()
        self.assert_claimable()

    def test_old_format_lease_waits_a_day(self):
        content = 'reconcile-' + 'a' * 32
        self.mark(content, age=DAY - 60)
        self.cycle()
        self.assertTrue(self.lease.exists())
        self.mark(content, age=DAY + 60)
        self.cycle()
        self.assert_claimable()

    def test_collected_lease_does_not_excuse_recent_contents(self):
        path = self.orphan()
        brain = path / 'brain-bin'
        now = time.time()
        for name, change in (('file', lambda: os.utime(brain / 'request', (now, now))),
                             ('folder changed later', lambda: os.utime(brain, (now, now + 120))),
                             ('folder changed earlier', lambda: os.utime(brain, (now, now - 600))),
                             ('new folder', lambda: (path / 'new').mkdir())):
            with self.subTest(name=name):
                old = now - 2 * DAY
                for item in (brain / 'request', brain, path):
                    os.utime(item, (old, old))
                self.mark(self.dead_owner())
                os.utime(self.lease, (now - 1, now - 1))
                change()
                self.cycle()
                self.assertFalse(self.lease.exists())
                self.assertTrue((brain / 'request').exists())

    def test_racing_collectors_keep_the_new_live_lease(self):
        path = self.orphan()
        self.mark(self.dead_owner())
        checking, replaced = threading.Event(), threading.Event()
        same = h.same_process
        failures = []

        def slow(identity):
            if threading.current_thread() is late:
                checking.set()
                replaced.wait(10)
            return same(identity)

        def reclaim():
            try:
                r.reclaim_dead_lease(self.slot, self.slot.lstat())
            except BaseException as exc:
                failures.append(exc)

        late = threading.Thread(target=reclaim)
        with mock.patch.object(h, 'same_process', side_effect=slow):
            late.start()
            self.assertTrue(checking.wait(10))
            # The second collector cannot take the lease while the first is judging it.
            self.cycle()
            self.assertTrue(self.lease.exists())
            self.assertTrue(path.exists())
            # Even a replacement made without the lock survives the first collector.
            self.lease.unlink()
            self.mark('reconcile-' + json.dumps(dict(h.proc_identity(os.getpid()), boot=h.lc.boot_id())))
            live = self.lease.read_bytes()
            replaced.set()
            late.join(10)
        self.assertEqual(failures, [])
        self.assertEqual(self.lease.read_bytes(), live)

    def test_publishing_never_replaces_another_lease(self):
        path = self.orphan()
        def claim(command, **kwargs):
            self.mark('another-store')
            return subprocess.CompletedProcess(command, 1, '', '')
        with mock.patch.object(h.subprocess, 'run', side_effect=claim):
            r.reconcile_orphan_slot(self.store, self.slot, time.monotonic() + 10)
        self.assertEqual(self.lease.read_text(), 'another-store')
        self.assertTrue(path.exists())


class EarlyExitTests(GuardReclaimTests):
    def setUp(self):
        super().setUp()
        for name in ('SIGTERM', 'SIGINT'):
            number = getattr(signal, name)
            self.addCleanup(signal.signal, number, signal.getsignal(number))
        self.record = self.job(state='running')
        run_id = self.record['latest_run_id']
        self.watcher = h.plan_resource(self.store, self.record, run_id, 'watcher')
        self.child = h.plan_resource(self.store, self.record, run_id, 'worker', details={'watcher': self.watcher})
        self.spec = self.base / 'guard.json'

    def guard(self, command, *, popen=None, identify=None, reap=None):
        h.save_json(self.spec, dict(command=command, cwd=str(self.base), env={}, timeout=20,
                                    coalition={'coalition': 1}, supervisor=1, process_id=self.child))
        real, identity = subprocess.Popen, h.proc_identity
        def finished(*args, **kwargs):
            proc = real(*args, **kwargs)
            # Leave the zombie unreaped, as when it exits just after launch.
            with contextlib.suppress(h.HarnessError):
                while identity(proc.pid):
                    time.sleep(.01)
            return proc
        with mock.patch.object(process_guard.subprocess, 'Popen', side_effect=popen or finished), \
                mock.patch.object(h, 'proc_identity', side_effect=identify or identity), \
                mock.patch.object(h.coalition, 'guard_reap', side_effect=reap) as self.reap:
            return process_guard.main(['job', self.record['latest_run_id'], self.watcher, str(self.spec)])

    def result(self):
        return h.read_json(self.spec.with_suffix('.result.json'))

    def state(self, rid):
        return r.resource(self.store, rid)['state']

    def test_exit_code_survives_when_child_ends_before_identification(self):
        for code in (0, 7):
            with self.subTest(code=code):
                status = self.guard(['/bin/sh', '-c', 'exit %d' % code])
                self.assertEqual(status, code)
                self.assertEqual(self.result(), {'exit_code': code, 'timed_out': False})
                self.reap.assert_called_once_with({'coalition': 1}, 1)
                self.assertEqual(self.state(self.child), 'planned')

    def test_dead_identity_before_exit_code_waits_for_the_code(self):
        own = os.getpid()
        def dying(pid):
            return {'pid': own} if pid == own else None
        status = self.guard(['/bin/sh', '-c', 'sleep .2; exit 7'], popen=subprocess.Popen, identify=dying)
        self.assertEqual((status, self.result()['exit_code']), (7, 7))
        self.reap.assert_called_once()

    def test_unidentified_live_child_is_still_an_error(self):
        own, children = os.getpid(), []
        real = subprocess.Popen
        def launch(*args, **kwargs):
            children.append(real(*args, **kwargs))
            return children[-1]
        def unknown(pid):
            if pid == own:
                return {'pid': own}
            raise h.HarnessError('unknown')
        try:
            with self.assertRaisesRegex(h.HarnessError, '자원 식별 실패|unknown'):
                self.guard(['/bin/sleep', '30'], popen=launch, identify=unknown, reap=lambda *_: children[0].kill())
        finally:
            children[0].kill()
            children[0].wait()
        self.reap.assert_called()
        self.assertFalse(self.spec.with_suffix('.result.json').exists())

    def test_descendants_are_reaped_when_guard_fails_after_child_exit(self):
        with mock.patch.object(process_guard.time, 'monotonic', side_effect=RuntimeError('fixture')), \
                self.assertRaisesRegex(RuntimeError, 'fixture'):
            self.guard(['/bin/sh', '-c', 'exit 0'])
        self.reap.assert_called_once_with({'coalition': 1}, 1)

    def test_planned_child_converges_after_the_run_ends(self):
        self.guard(['/bin/sh', '-c', 'exit 0'])
        listing = subprocess.CompletedProcess([], 0, '1 0 /sbin/launchd\n', '')
        with mock.patch.object(h.subprocess, 'run', return_value=listing):
            r.reconcile_planned(self.store, self.child, time.monotonic() + 4)
            self.assertEqual(self.state(self.child), 'planned')
            self.store.patch('job', state='failed')
            r.reconcile_planned(self.store, self.child, time.monotonic() + 4)
        self.assertEqual(self.state(self.child), 'released')


class RenamedHostTests(GuardReclaimTests):
    def resource(self, boot):
        job = self.job()
        identity = dict(host='before-rename', boot=boot, coalition=42, label='label')
        rid = h.plan_resource(self.store, job, job['latest_run_id'], 'coalition', identity)
        h.activate_resource(self.store, rid, identity)
        return rid, identity

    def test_guard_can_collect_after_host_rename(self):
        _, identity = self.resource('guard-test-boot')
        with mock.patch.object(h.coalition, 'host', return_value='after-rename'), \
                mock.patch.object(h.coalition, 'pids', return_value=[]) as pids:
            h.coalition.guard_reap(identity, 1)
        pids.assert_called()

    def test_foreign_host_and_boot_never_receive_signals(self):
        rid, identity = self.resource('other-boot')
        with mock.patch.object(h.coalition, 'host', return_value='after-rename'), \
                mock.patch.object(h.coalition, 'pids') as pids, mock.patch.object(os, 'kill') as kill:
            for collect in (lambda: h.coalition.reap(identity, 'term'), lambda: h.coalition.guard_reap(identity, 1)):
                with self.assertRaisesRegex(OSError, 'foreign-host coalition'):
                    collect()
            r.reconcile_resource(self.store, rid, time.monotonic() + 4)
        pids.assert_not_called()
        kill.assert_not_called()


if __name__ == '__main__':
    unittest.main()
