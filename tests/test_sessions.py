"""Session contracts. All files and fake session state stay in this repository."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest import mock

import harness as h
from tests import launchctl_fixture

ROOT = Path(__file__).resolve().parents[1]


class SessionContracts(unittest.TestCase):
    def test_phase_two_schema(self):
        with tempfile.TemporaryDirectory(dir=ROOT / 'tests') as tmp:
            with mock.patch.dict(os.environ, HARNESS_STATE_DIR=tmp):
                store = h.Store()
                try:
                    tables = {r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    self.assertTrue({'instances', 'instance_meta', 'waiters'} <= tables)
                finally:
                    store.db.close()


if __name__ == '__main__':
    unittest.main()

import contextlib
import io
import time
import lifecycle as lc


class LedgerTests(unittest.TestCase):
    def setUp(self):
        identity_patch = mock.patch.object(lc, 'boot_id', return_value='offline-test-boot')
        identity_patch.start(); self.addCleanup(identity_patch.stop)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT / 'tests', prefix='sessions-')
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / 'state'
        self.sid = uuid.uuid4().hex
        self.env = dict(os.environ, HARNESS_STATE_DIR=str(self.root), GIT_CEILING_DIRECTORIES=str(self.base), CLAUDE_PID=str(os.getpid()),
                        CLAUDE_CODE_SESSION_ID=self.sid, PYTHONDONTWRITEBYTECODE='1')
        patch = mock.patch.dict(os.environ, self.env, clear=True)
        patch.start(); self.addCleanup(patch.stop)
        self.store = h.Store(); self.addCleanup(self.store.db.close)
        self.who = lc.caller()
        self.register(self.who, 1)
        self.markers = lc.FailureMarkers(self.root, self.sid)
        self.addCleanup(self.unlink)

    def unlink(self):
        try:
            self.markers.unlink()
        except FileNotFoundError:
            pass

    def register(self, who, ts, hook=True):
        with self.store.transaction():
            return lc.register(self.store.db, who, ts, hook)

    def other(self, sid='other', pid=987654, cwd=None):
        value = dict(self.who, session_id=sid, pid=pid, start=pid,
                     cwd=str(cwd or self.root))
        value['instance'] = str(pid)
        return value

    def job(self, name=None, state='review_ready', **fields):
        jid = name or uuid.uuid4().hex
        job = dict(job_id=jid, state=state, created=1, instruction_hash=jid,
                   instruction={'title': '시험 작업'}, target_dir=str(self.root),
                   created_by=self.sid, origin_cwd=self.who['cwd'], latest_run_id='r'+jid,
                   responsible=dict(kind='session', id=self.sid, epoch=1, since=1, reason='created'))
        job.update(fields)
        self.store.put(job)
        self.store.put_run(dict(run_id='r'+jid, job_id=jid, sequence=1, artifact_dir=str(self.root), usage={}))
        return job

    def test_kernel_monotonic_identity_and_pid_reuse(self):
        self.assertGreater(lc.process_start(os.getpid()), 0)
        self.assertTrue(lc.alive(lc.process_identity()))
        self.assertFalse(lc.alive(dict(lc.process_identity(), start=0)))
        self.assertFalse(lc.alive(dict(lc.process_identity(), boot='old-boot')))
        self.assertTrue(lc.alive(lc.process_identity(), probe=mock.Mock(side_effect=OSError('ps temporary'))))

    def test_clear_late_hook_and_wall_clock_rollback(self):
        newer = dict(self.who, session_id='branched')
        with mock.patch.object(lc.time, 'time', return_value=-100):
            self.register(newer, 30)
            self.register(self.who, 20)
            self.register(self.who, 30)
        with self.assertRaisesRegex(ValueError, '옛 세션'):
            self.register(self.who, 40, False)
        self.assertEqual(lc.instances(self.store.db)[0]['session_id'], 'branched')
        self.assertEqual(self.register(newer, 40, False)['session_id'], 'branched')

    def test_absent_registration_insert_only_and_required_environment(self):
        other = self.other()
        self.register(other, 10, False)
        self.assertEqual(len(lc.instances(self.store.db)), 2)
        for key in ('CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID'):
            env = dict(self.env); env.pop(key)
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(h.HarnessError) as caught:
                    h.accept_request(self.store, 'start', None, {}, lambda: {})
                self.assertEqual(caught.exception.code, 2)
        with mock.patch.object(lc, 'process_start', side_effect=OSError('unavailable')):
            with self.assertRaises(ValueError):
                lc.caller()

    def test_all_dispositions_require_owner_including_review(self):
        job = self.job(responsible=dict(kind='session', id='someone-else', epoch=1))
        for command in ('resume','apply','recover-apply','close','cancel','handoff','result','take'):
            called = mock.Mock()
            result, code, _ = h.accept_request(self.store, command, job['job_id'], {}, called)
            self.assertEqual(code, 2, (command, result))
            called.assert_not_called()

    def test_take_legacy_handoff_and_immutable_creator(self):
        job = self.job(responsible=dict(kind='owner', id=None, epoch=2, reason='handoff'))
        result, code = h.dispose_job(self.store, 'take', job['job_id'], {}, expect_epoch=2)
        self.assertEqual(code, 0)
        self.assertEqual(result['responsible']['id'], self.sid)
        self.assertEqual(result['responsible']['epoch'], 3)
        self.assertEqual(self.store.get(job['job_id'])['created_by'], self.sid)

    def test_handoff_rejected_without_owner_change(self):
        job = self.job()
        result, code = h.dispose_job(self.store, 'handoff', job['job_id'], dict(note='넘김'))
        self.assertEqual(code, 2)
        self.assertIn('close --outcome rejected --note', result['reason'])
        self.assertIn('cancel', result['reason'])
        self.assertEqual(self.store.get(job['job_id'])['responsible'], job['responsible'])

    def test_guidance_never_recommends_handoff(self):
        for state in ('queued', 'running', 'review_ready', 'awaiting_continue', 'apply_interrupted'):
            job = self.job(state=state)
            items = [lc.obligation_item(job, '내 작업')]
            self.assertNotIn('handoff', lc.describe(items))
            self.assertNotIn('handoff', lc.describe(items, prompt=True))
            self.assertNotIn('handoff', lc.stop(self.root, self.sid).get('reason', ''))

    def test_orphan_waits_for_hub_then_becomes_obligation(self):
        job = self.job(target_dir=str(self.root/'missing'), origin_cwd=str(self.root/'old'))
        hub = self.root/'hub'; hub.mkdir()
        (self.root/'config.json').write_text(json.dumps({'hub_roots':[str(hub)]}))
        with mock.patch.object(lc, 'alive', return_value=False):
            lc.reconcile(self.store)
        self.assertEqual(self.store.get(job['job_id'])['responsible']['reason'], 'orphaned')
        since = self.store.get(job['job_id'])['responsible']['since']
        candidate = self.other('hub', cwd=hub); self.register(candidate, 10)
        with mock.patch.object(lc, 'alive', side_effect=lambda i:i.get('pid')==candidate['pid']), \
             mock.patch.object(lc.time, 'time', return_value=since+6*3600):
            lc.reconcile(self.store)
        self.assertEqual(self.store.get(job['job_id'])['responsible']['id'], 'hub')
        value, _ = lc.load_obligations(self.root, 'hub')
        self.assertEqual(value['obligations'][0]['category'], '인수')

    def test_ancestor_adoption_prefers_deepest_without_grace(self):
        hub = self.root / 'hub'
        parent = hub / 'project'
        deep = parent / 'work'
        (self.root/'config.json').write_text(json.dumps({'hub_roots':[str(hub)]}))
        for sid, pid, cwd, ts in [('hub', 901, hub, 100), ('parent', 902, parent, 90),
                                  ('deep', 903, deep, 1)]:
            self.register(self.other(sid, pid, cwd), ts)
        for field in ('target_dir', 'origin_cwd'):
            with self.subTest(field=field):
                fields = dict(target_dir=str(self.root/'elsewhere'), origin_cwd='/unrelated')
                fields[field] = str(deep/'child')
                job = self.job(state='running', **fields)
                with mock.patch.object(lc, 'alive', side_effect=lambda i:i['pid']!=self.who['pid']), \
                     mock.patch.object(lc, 'process_start', return_value=1), \
                     mock.patch.object(lc, 'project', side_effect=os.path.realpath):
                    lc.reconcile(self.store, publish=False)
                current = self.store.get(job['job_id'])
                self.assertEqual(current['responsible']['id'], 'deep')
                self.assertEqual(current['adoption_rank'], 2)

    def test_last_hub_adoption_waits_six_hours_from_orphaning(self):
        hub = self.root/'hub'
        (self.root/'config.json').write_text(json.dumps({'hub_roots':[str(hub)]}))
        self.register(self.other('hub', 901, hub), 10)
        job = self.job(target_dir=str(self.root/'missing'), origin_cwd='/unrelated')
        with mock.patch.object(lc, 'alive', side_effect=lambda i:i['pid']==901), \
             mock.patch.object(lc.time, 'time', return_value=100) as now:
            lc.reconcile(self.store, publish=False)
            self.assertEqual(self.store.get(job['job_id'])['responsible']['kind'], 'owner')
            now.return_value = 100 + 6*3600 - 1
            lc.reconcile(self.store, publish=False)
            self.assertEqual(self.store.get(job['job_id'])['responsible']['kind'], 'owner')
            now.return_value += 1
            lc.reconcile(self.store, publish=False)
            current = self.store.get(job['job_id'])
            self.assertEqual(current['responsible']['id'], 'hub')
            self.assertEqual(current['adoption_rank'], 3)

    def test_adopted_hub_reevaluates_rank_return_and_ops(self):
        hub = self.root/'hub'
        parent = self.root/'project'
        (self.root/'config.json').write_text(json.dumps({'hub_roots':[str(hub)]}))
        self.register(self.other('hub', 901, hub), 10)
        self.register(self.other('better', 902, parent), 20)
        for rank in (None, 3):
            for returning in (False, True):
                for blocked in (False, True):
                    with self.subTest(rank=rank, returning=returning, blocked=blocked):
                        job = self.job(target_dir=str(parent/'child'), origin_cwd='/unrelated',
                                       adopted_from=self.sid,
                                       responsible=dict(kind='session', id='hub', epoch=2, reason='adopted'))
                        if rank is not None:
                            self.store.patch(job['job_id'], adoption_rank=rank)
                        if blocked:
                            with self.store.transaction():
                                self.store.db.execute('INSERT INTO ops VALUES(?,?,?,?,?,?)',
                                    (job['job_id'],job['job_id'],'apply',self.who['instance'],
                                     json.dumps(lc.process_identity()),2))
                        with mock.patch.object(lc, 'alive', side_effect=lambda i:
                                               returning or i.get('pid')!=self.who['pid']), \
                             mock.patch.object(lc, 'process_start', return_value=1), \
                             mock.patch.object(lc, 'project', side_effect=os.path.realpath):
                            lc.reconcile(self.store, job_id=job['job_id'], publish=False)
                        current = self.store.get(job['job_id'])
                        self.assertEqual(current['responsible']['id'],
                                         'hub' if blocked else self.sid if returning else 'better')
                        self.assertEqual(current['responsible']['epoch'], 2 if blocked else 3)

    def test_adopted_same_rank_does_not_move_to_newer_session(self):
        hub = self.root/'hub'
        (self.root/'config.json').write_text(json.dumps({'hub_roots':[str(hub)]}))
        self.register(self.other('hub', 901, hub), 10)
        self.register(self.other('newer', 902, hub), 20)
        job = self.job(target_dir=str(self.root/'missing'), origin_cwd='/unrelated',
                       adopted_from=self.sid,
                       responsible=dict(kind='session', id='hub', epoch=2, reason='adopted'))
        with mock.patch.object(lc, 'alive', side_effect=lambda i:i['pid']!=self.who['pid']), \
             mock.patch.object(lc, 'process_start', return_value=1):
            self.assertEqual(lc.reconcile(self.store, publish=False)['changed'], [])
        self.assertEqual(self.store.get(job['job_id'])['responsible']['epoch'], 2)

    def test_adopted_owner_probe_failure_keeps_responsibility(self):
        self.register(self.other('hub', 901, self.root/'hub'), 10)
        self.register(self.other('better', 902, self.root), 20)
        job = self.job(adopted_from=self.sid, adoption_rank=3,
                       responsible=dict(kind='session', id='hub', epoch=2, reason='adopted'))
        with mock.patch.object(lc, 'process_start', side_effect=OSError('temporary')):
            self.assertEqual(lc.reconcile(self.store, publish=False)['changed'], [])
        self.assertEqual(self.store.get(job['job_id'])['responsible']['id'], 'hub')

    def test_wait_registration_and_finally_removal(self):
        job = self.job(state='running')
        def observe(*args):
            row = self.store.db.execute('SELECT job_id,run_id,session_id,process FROM waiters').fetchone()
            self.assertEqual(row[:3], (job['job_id'], job['latest_run_id'], self.sid))
            self.assertTrue(lc.alive(json.loads(row[3])))
            self.assertEqual(lc.stop(self.root, self.sid), {})
            raise RuntimeError('interrupted')
        with mock.patch.object(h, '_wait_job', side_effect=observe):
            with self.assertRaises(RuntimeError):
                h.wait_job(self.store, job['job_id'])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM waiters').fetchone()[0], 0)
        self.assertEqual(lc.stop(self.root, self.sid)['decision'], 'block')

    def test_other_terminal_wait_and_reused_pid(self):
        job = self.job(state='queued')
        other = self.other(sid=self.sid)
        self.register(other, 2)
        with self.store.transaction():
            self.store.db.execute('INSERT INTO waiters VALUES(?,?,?,?,?,?)',
                ('w', job['job_id'], job['latest_run_id'], self.sid, other['instance'], json.dumps(lc.process_identity())))
        with mock.patch.object(lc, 'alive', return_value=True):
            self.assertEqual(lc.stop(self.root, self.sid), {})
        # Reused/dead Claude instance cannot contribute a live wait.
        self.assertEqual(lc.stop(self.root, self.sid)['decision'], 'block')

    def test_stop_op_exclusion_and_disposition_states(self):
        for state in ('review_ready','awaiting_input','awaiting_continue','failed','apply_interrupted','running','queued'):
            job = self.job(state=state)
            self.assertEqual(lc.stop(self.root, self.sid)['decision'], 'block')
            with self.store.transaction():
                self.store.db.execute('INSERT INTO ops VALUES(?,?,?,?,?,?)',
                    ('op'+job['job_id'],job['job_id'],'apply',self.who['instance'],json.dumps(lc.process_identity()),1))
        self.assertEqual(lc.stop(self.root, self.sid), {})
        with self.store.transaction():
            self.store.db.execute('DELETE FROM ops')
        self.assertEqual(lc.stop(self.root, self.sid)['decision'], 'block')

    def test_stop_storage_probes_are_rollback_only(self):
        self.job()
        generation = self.store.db.execute('SELECT generation FROM meta').fetchone()[0]
        self.assertEqual(lc.stop(self.root, self.sid)['decision'], 'block')
        self.assertEqual(self.store.db.execute('SELECT generation FROM meta').fetchone()[0], generation)
        (self.root / 'stop-fingerprints' / (self.sid + '.json')).unlink()
        with mock.patch.object(lc.os, 'statvfs', return_value=mock.Mock(f_bavail=1, f_frsize=4096)):
            self.assertNotIn('decision', lc.stop(self.root, self.sid))
        self.store.db.execute('BEGIN IMMEDIATE')
        try:
            self.assertNotIn('decision', lc.stop(self.root, self.sid))
        finally:
            self.store.db.execute('ROLLBACK')
        path = self.root / 'harness.sqlite3'; path.chmod(0o444)
        try:
            result = lc.stop(self.root, self.sid)
            self.assertNotIn('decision', result)
            self.assertIn('저장소', result['systemMessage'])
        finally:
            path.chmod(0o644)

    def test_shared_memory_three_failures_and_conditional_clear(self):
        job = self.job(); jid = job['job_id']
        fingerprint_path = self.root / 'stop-fingerprints' / (self.sid + '.json')
        for count in (1,2,3):
            self.markers.update(jid, failed_at=count*10)
            result = lc.stop(self.root, self.sid)
            self.assertEqual('decision' in result, count < 3)
            if count < 3:
                fingerprint_path.unlink()
        self.assertIn('사용자 확인', result['systemMessage'])
        self.markers.update('different-job', commit=100)
        self.markers.update(jid, commit=20)
        self.assertEqual(self.markers.read()[jid]['count'], 3)
        self.markers.update(jid, commit=30)
        self.assertIn(jid, self.markers.read())
        # Same 12-byte prefix but a different session cannot clear it.
        other = lc.FailureMarkers(self.root, self.sid[:12]+'different')
        other.update(jid, commit=100)
        self.assertIn(jid, self.markers.read())
        self.markers.update(jid, commit=31)
        self.assertNotIn(jid, self.markers.read())
        self.assertEqual(lc.stop(self.root, self.sid)['decision'], 'block')

    def test_shared_memory_survives_writer_exit_and_disk_full(self):
        code = 'import lifecycle as l,os; l.FailureMarkers(os.environ["HARNESS_STATE_DIR"],os.environ["CLAUDE_CODE_SESSION_ID"]).update("job")'
        child = subprocess.run([sys.executable, '-c', code], env=self.env, capture_output=True, text=True)
        self.assertEqual((child.returncode,child.stderr), (0,''))
        with mock.patch.object(Path, 'write_text', side_effect=OSError(28, 'disk full')):
            self.markers.update('job')
        self.assertEqual(self.markers.read()['job']['count'], 2)

    def test_storage_errors_exit_five_and_success_clears_only_same_job(self):
        job = self.job(state='failed'); jid = job['job_id']
        args = ['close',jid,'--outcome','failure_acknowledged','--note','확인','--request-id','failed',
                '--expect-revision',str(job['revision'])]
        with mock.patch.object(h, 'Store', side_effect=sqlite3.OperationalError('database is locked')), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(h.main(args), 5)
        self.assertIn('storage_error', json.loads(out.getvalue()))
        self.assertEqual(self.markers.read()[jid]['count'], 1)
        self.markers.update('another')
        value, code = h.dispose_job(self.store, 'close', jid, dict(outcome='failure_acknowledged',note='확인'))
        self.assertEqual(code, 0)
        self.assertNotIn(jid, self.markers.read())
        self.assertIn('another', self.markers.read())

    def test_snapshot_generation_order_and_fallback(self):
        job = self.job()
        path = lc.snapshot_path(self.root, self.sid)
        value = json.loads(path.read_text())
        self.assertEqual(len(value['obligations']), 1)
        self.assertFalse(lc.publish_snapshot(self.root, self.sid, dict(generation=value['generation']-1,obligations=[])))
        self.assertEqual(json.loads(path.read_text()), value)
        # A successful commit whose publication was interrupted is repaired by reconcile.
        with mock.patch.object(lc, 'write_snapshots', side_effect=OSError('crashed before snapshot')):
            self.store.patch(job['job_id'], state='failed')
        self.assertEqual(json.loads(path.read_text()), value)
        lc.reconcile(self.store)
        self.assertGreater(json.loads(path.read_text())['generation'], value['generation'])
        with mock.patch.object(lc, 'read_only', side_effect=sqlite3.OperationalError('unreadable')):
            output = lc.stop(self.root, self.sid)
        self.assertNotIn('decision',output)
        self.assertIn('이후 변경은 빠졌을 수 있음',output['systemMessage'])
        self.assertIn(job['job_id'],output['systemMessage'])

    def test_snapshot_generation_and_list_one_read_transaction(self):
        job = self.job()
        db = lc.read_only(self.root)
        self.addCleanup(db.close)
        trace = []
        def traced(sql):
            trace.append(sql)
            if sql == 'SELECT data FROM jobs':
                with mock.patch.object(lc, 'write_snapshots'):
                    self.store.patch(job['job_id'], state='failed')
        db.set_trace_callback(traced)
        view = lc.read_view(db)
        self.assertEqual(view['jobs'][0]['state'], 'review_ready')
        self.assertLess(view['generation'], self.store.db.execute('SELECT generation FROM meta').fetchone()[0])
        self.assertEqual((trace[0],trace[-1]),('BEGIN','ROLLBACK'))

    def test_reconcile_matching_restore_handoff_and_two_terminals(self):
        job = self.job()
        candidate = self.other(cwd=self.root)
        self.register(candidate, 10)
        # One surviving terminal keeps the original owner.
        second = self.other(self.sid, pid=987655)
        self.register(second, 11)
        with mock.patch.object(lc, 'alive', side_effect=lambda i: i['pid'] != self.who['pid']):
            self.assertEqual(lc.reconcile(self.store)['changed'], [])
        with mock.patch.object(lc, 'alive', side_effect=lambda i: i['pid'] == candidate['pid']):
            lc.reconcile(self.store)
        current = self.store.get(job['job_id'])
        self.assertEqual(current['responsible']['id'], 'other')
        self.assertEqual(current['responsible']['epoch'], 2)
        self.assertEqual(current['adopted_from'], self.sid)
        value,_ = lc.load_obligations(self.root,self.sid)
        self.assertEqual(value['obligations'][0]['category'],'다른 세션으로 넘어감')
        # A registered but now dead owner becomes owner/orphaned.
        with mock.patch.object(lc, 'alive', return_value=False):
            lc.reconcile(self.store)
        self.assertEqual(self.store.get(job['job_id'])['responsible']['reason'],'orphaned')
        with mock.patch.object(lc, 'alive', side_effect=lambda i: i['pid'] == candidate['pid']):
            lc.reconcile(self.store)
        self.assertEqual(self.store.get(job['job_id'])['responsible']['reason'],'returned')
        self.store.patch(job['job_id'],responsible=dict(kind='owner',id=None,epoch=5,reason='handoff'))
        with mock.patch.object(lc, 'alive', return_value=True):
            self.assertEqual(lc.reconcile(self.store)['changed'],[])

    def test_reconcile_op_blocks_adoption_but_not_orphaning_or_return(self):
        job = self.job(target_dir=str(self.root/'missing'))
        candidate = self.other(cwd=self.root); self.register(candidate,10)
        (self.root/'config.json').write_text(json.dumps({'hub_roots':[str(self.root)]}))
        with self.store.transaction():
            self.store.db.execute('INSERT INTO ops VALUES(?,?,?,?,?,?)',
                ('op',job['job_id'],'apply',self.who['instance'],json.dumps(lc.process_identity()),1))
        with mock.patch.object(lc,'alive',side_effect=lambda i: i.get('instance') != self.who['instance']):
            lc.reconcile(self.store)
        self.assertEqual(self.store.get(job['job_id'])['responsible']['reason'],'orphaned')
        with mock.patch.object(lc,'alive',return_value=True):
            lc.reconcile(self.store)
        self.assertEqual(self.store.get(job['job_id'])['responsible']['id'],self.sid)
        self.assertEqual(self.store.get(job['job_id'])['responsible']['reason'],'returned')

    def test_reconcile_serialization_and_write_failure_retry(self):
        job = self.job(); self.register(self.other(),10)
        original = lc.project_map
        def changed(*args):
            self.register(dict(self.who,session_id='changed'),20)
            return original(*args)
        with mock.patch.object(lc,'project_map',side_effect=changed), mock.patch.object(lc,'alive',return_value=False):
            self.assertIn('skipped',lc.reconcile(self.store))
        self.assertEqual(self.store.get(job['job_id'])['responsible']['epoch'],1)
        with mock.patch.object(lc,'alive',return_value=False), mock.patch.object(self.store,'put',side_effect=sqlite3.OperationalError('disk is full')):
            with self.assertRaises(sqlite3.OperationalError):
                lc.reconcile(self.store)
        self.assertEqual(self.store.get(job['job_id'])['responsible']['epoch'],1)
        with mock.patch.object(lc,'alive',return_value=False):
            lc.reconcile(self.store)
        self.assertEqual(self.store.get(job['job_id'])['responsible']['epoch'],2)

    def test_hub_roots_home_and_project_priority(self):
        target = self.root/'target'; target.mkdir()
        hub = self.root/'hub'; hub.mkdir()
        job = self.job(target_dir=str(target),origin_cwd=str(self.root/'old'))
        a,b = self.other('hub',cwd=hub), self.other('project',987655,cwd=target)
        self.register(a,100); self.register(b,5)
        (self.root/'config.json').write_text(json.dumps({'hub_roots':[str(hub)]}))
        with mock.patch.object(lc,'alive',side_effect=lambda i:i['pid']!=self.who['pid']):
            lc.reconcile(self.store)
        self.assertEqual(self.store.get(job['job_id'])['responsible']['id'],'project')
        second = self.job(target_dir=str(self.root/'elsewhere'),origin_cwd=str(hub))
        third = self.job(target_dir=str(self.root/'elsewhere'),origin_cwd=str(Path.home()))
        with mock.patch.object(lc,'alive',side_effect=lambda i:i['pid']!=self.who['pid']), \
             mock.patch.object(lc.time, 'time', return_value=100) as now:
            lc.reconcile(self.store)
            self.assertEqual(self.store.get(third['job_id'])['responsible']['kind'], 'owner')
            now.return_value += 6*3600
            lc.reconcile(self.store)
        self.assertEqual(self.store.get(second['job_id'])['responsible']['id'],'hub')
        self.assertEqual(self.store.get(third['job_id'])['responsible']['id'],'hub')

    def test_project_common_dir_worktrees_and_different_repositories(self):
        repo,worktree,other = (self.root/n for n in ('repo','worktree','otherrepo'))
        for path in (repo,other):
            subprocess.run(['git','init',str(path)],check=True,capture_output=True)
        subprocess.run(['git','-C',str(repo),'-c','user.name=fixture','-c','user.email=fixture@invalid',
                        'commit','--allow-empty','-m','fixture'],check=True,capture_output=True)
        subprocess.run(['git','-C',str(repo),'worktree','add','--detach',str(worktree)],check=True,capture_output=True)
        self.assertEqual(lc.project(repo),lc.project(worktree))
        self.assertNotEqual(lc.project(repo),lc.project(other))
        job = self.job(target_dir=str(repo)); candidate=self.other(cwd=worktree); self.register(candidate,2)
        with mock.patch.object(lc,'alive',side_effect=lambda i:i['pid']==candidate['pid']):
            lc.reconcile(self.store)
        self.assertEqual(self.store.get(job['job_id'])['responsible']['id'],'other')

    def test_hook_json_limits_next_turn_and_full_obligations(self):
        jobs = []
        with self.store.transaction():
            for index in range(100):
                job = self.job(instruction={'title':'긴 제목'*100}, state='running' if index%2 else 'failed')
                jobs.append(job['job_id'])
        for script,event in [('stop','Stop'),('session_start','SessionStart'),('user_prompt_submit','UserPromptSubmit')]:
            output=subprocess.run([sys.executable,str(ROOT/'tests/run_session_fixture.py'),event], env=self.env,
                input=json.dumps(dict(session_id=self.sid,hook_event_name=event,transcript_path='/unused',stop_hook_active=True)),
                text=True,capture_output=True,timeout=5)
            self.assertEqual((output.returncode,output.stderr),(0,''))
            value=json.loads(output.stdout)
            if event == 'UserPromptSubmit':
                self.assertEqual(value,{})
                continue
            message=value.get('reason') or value['hookSpecificOutput']['additionalContext']
            self.assertIn('100건',message)
            self.assertIn('harness.py obligations',message)
            if event == 'Stop':
                self.assertLess(len(output.stdout),10000)
                self.assertLessEqual(len(message.splitlines()),23)
            else:
                for job_id in jobs:
                    self.assertIn(job_id, message)
        value=subprocess.run([sys.executable,str(ROOT/'tests/run_session_fixture.py'),'harness','obligations','--session',self.sid],
                             env=self.env,text=True,capture_output=True)
        self.assertEqual(len(json.loads(value.stdout)['obligations']),100)

    def test_same_instruction_different_sessions_and_old_command(self):
        target=self.base/'target'; target.mkdir(); (target/'doc.txt').write_text('fixture')
        worker=self.base/'worker'; worker.mkdir(); (worker/'AGENTS.md').write_text((ROOT/'worker_home/AGENTS.md').read_text())
        ins=json.loads((ROOT/'examples/instruction-edit.json').read_text())
        ins.update(target_dir=str(target),read_scope=['doc.txt'],write_scope=['doc.txt'])
        path=self.root/'instruction.json'; h.save_json(path,ins)
        with mock.patch.dict(os.environ,HARNESS_WORKER_HOME=str(worker),HARNESS_CODEX_CMD=json.dumps([sys.executable,str(ROOT/'tests/fake_codex.py')])), \
             mock.patch.object(h,'spawn_supervisor'):
            a,_=h.start(self.store,path)
            b,_=h.start(self.store,path)
            self.assertEqual(a['job_id'],b['job_id'])
            self.register(dict(self.who,session_id='branch'),2)
            with self.assertRaises(h.HarnessError) as exc:
                h.start(self.store,path)
            self.assertEqual(exc.exception.code,2)
            with mock.patch.dict(os.environ,CLAUDE_CODE_SESSION_ID='branch'):
                b,_=h.start(self.store,path)
            self.assertNotEqual(a['job_id'],b['job_id'])
            self.store.patch(a['job_id'],responsible=dict(kind='session',id='branch',epoch=2,reason='adopted'))
            self.register(self.who,3)
            c,_=h.start(self.store,path)
            self.assertNotIn(c['job_id'],(a['job_id'],b['job_id']))
        self.assertEqual(self.store.get(a['job_id'])['created_by'],self.sid)

    def test_unregistered_returning_session_cannot_use_old_epoch(self):
        job = self.job()
        candidate = self.other(cwd=self.root); self.register(candidate,10)
        with mock.patch.object(lc, 'alive', side_effect=lambda i:i['pid']==candidate['pid']):
            lc.reconcile(self.store)
        value, code, _ = h.accept_request(self.store,'close',job['job_id'],{},mock.Mock(),
                                        expect_revision=job['revision'],expect_epoch=1)
        self.assertEqual(code,4)
        self.assertEqual(value['responsible']['id'],'other')
        value,_=lc.load_obligations(self.root,self.sid)
        self.assertEqual(value['obligations'][0]['category'],'다른 세션으로 넘어감')

    def test_latest_matching_session_wins_and_owner_details_are_scoped(self):
        job=self.job(target_dir=str(self.root/'a')); (self.root/'a').mkdir()
        a,b=self.other('a',cwd=self.root/'a'),self.other('b',987655,cwd=self.root/'a')
        self.register(a,10); self.register(b,20)
        with mock.patch.object(lc,'alive',side_effect=lambda i:i['pid']!=self.who['pid']):
            lc.reconcile(self.store)
        self.assertEqual(self.store.get(job['job_id'])['responsible']['id'],'b')
        self.store.patch(job['job_id'],responsible=dict(kind='owner',id=None,epoch=3,reason='handoff'))
        value,_=lc.load_obligations(self.root,'b')
        self.assertEqual(value['obligations'][0]['category'],'주인 없음')
        value,_=lc.load_obligations(self.root,'unrelated')
        self.assertEqual(value['obligations'],[])

    def test_failure_marker_writers_serialize_without_losing_counts(self):
        import concurrent.futures
        import threading
        gate=threading.Barrier(8)
        def update(index):
            gate.wait(timeout=3)
            self.markers.update('job',failed_at=index+1)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(update,range(8)))
        self.assertEqual(self.markers.read()['job'],dict(count=8,last_failure=8))

    def test_snapshot_two_writers_cannot_regress(self):
        import concurrent.futures
        import threading
        high_done=threading.Event()
        def older():
            high_done.wait(timeout=3)
            return lc.publish_snapshot(self.root,self.sid,dict(generation=100,obligations=[]))
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            old=pool.submit(older)
            lc.publish_snapshot(self.root,self.sid,dict(generation=101,obligations=[{'job_id':'new'}]))
            high_done.set()
            self.assertFalse(old.result())
        self.assertEqual(json.loads(lc.snapshot_path(self.root,self.sid).read_text())['generation'],101)

    def test_wrapped_bundle_io_error_is_storage_failure(self):
        job=self.job(change_hash='hash',preservation={'ok':True},bundle_path='injected')
        args=['result',job['job_id'],'--reviewed','hash','--request-id','io-failure',
              '--expect-revision',str(job['revision'])]
        with mock.patch.object(h,'read_json',side_effect=OSError(5,'injected I/O')), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(h.main(args),5)
        self.assertIn('storage_error',json.loads(out.getvalue()))
        self.assertEqual(self.markers.read()[job['job_id']]['count'],1)

    def test_hook_budget_and_terminal_projects_not_queried(self):
        self.job(state='closed')
        with contextlib.closing(lc.read_only(self.root)) as db:
            view=lc.read_view(db)
        with mock.patch.object(lc,'project',wraps=lc.project) as query:
            self.assertEqual(lc.obligations(view,self.sid,set()),[])
        self.assertNotIn(str(self.root),[str(c.args[0]) for c in query.call_args_list])
        self.job()
        payload=json.dumps({'session_id':self.sid})
        def slow(*args):
            time.sleep(5)
        for event,limit in [('Stop',1.2),('UserPromptSubmit',2.2)]:
            start=time.monotonic()
            with mock.patch.object(lc,'load_obligations',side_effect=slow), \
                 mock.patch.object(sys,'stdin',io.StringIO(payload)), contextlib.redirect_stdout(io.StringIO()) as out:
                lc.hook_main(event)
            self.assertLess(time.monotonic()-start,limit)
            value=json.loads(out.getvalue())
            self.assertNotIn('decision',value)
            self.assertIn('스냅숏',out.getvalue())

    def test_hook_entrypoints_stdin_and_failed_registration_fallback(self):
        job=self.job()
        for script in ('session_start','user_prompt_submit','stop'):
            # Actual files, with no session process identity: injection must still work.
            env=dict(self.env); env.pop('CLAUDE_PID')
            child=subprocess.run([sys.executable,str(ROOT/'tools/hooks'/(script+'.py'))],env=env,
                input=json.dumps({'session_id':self.sid,'stop_hook_active':True}),text=True,capture_output=True,timeout=3)
            self.assertEqual(child.returncode,0)
            self.assertIn(job['job_id'],child.stdout)
            self.assertIsInstance(json.loads(child.stdout),dict)
        with mock.patch.object(lc,'read_only',side_effect=sqlite3.OperationalError('unreadable')), \
             mock.patch.object(sys,'stdin',io.StringIO(json.dumps({'session_id':self.sid}))), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            lc.hook_main('UserPromptSubmit')
        self.assertIn('이후 변경은 빠졌을 수 있음',out.getvalue())

    def test_creation_metadata_immutable_and_worker_environment_has_no_session(self):
        job=self.job()
        self.store.patch(job['job_id'],created_by='someone',origin_cwd='/somewhere')
        current=self.store.get(job['job_id'])
        self.assertEqual(current['created_by'],self.sid)
        self.assertEqual(current['origin_cwd'],self.who['cwd'])
        self.assertNotIn('CLAUDE_PID',h.model_cli_env())
        self.assertNotIn('CLAUDE_CODE_SESSION_ID',h.model_cli_env())

    def test_real_boot_uuid_ctypes_contract(self):
        # Same implementation as production, with the sandbox-independent libc
        # boundary injected; process_start itself is exercised against our PID.
        import ctypes
        function=mock.Mock()
        def sysctl(name,buf,size,new,new_size):
            self.assertEqual(name,b'kern.bootsessionuuid')
            ctypes.memmove(buf,b'fixture-boot\0',13)
            return 0
        function.sysctlbyname.side_effect=sysctl
        # The implementation was replaced in setUp; load an isolated copy.
        import importlib.util
        spec=importlib.util.spec_from_file_location('kernel_fixture',ROOT/'lifecycle.py')
        module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        with mock.patch.object(module.sys,'platform','darwin'), mock.patch.object(module.ctypes,'CDLL',return_value=function):
            self.assertEqual(module.boot_id(),'fixture-boot')

    def test_identity_probe_permission_is_not_storage_error(self):
        with mock.patch.object(lc,'process_start',side_effect=PermissionError(13,'identity unavailable')), \
             mock.patch.object(h,'Store') as store, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(h.main(['start','--instruction','unused','--request-id','identity']),2)
        store.assert_not_called()
        self.assertNotIn('storage_error',json.loads(out.getvalue()))


class StopFingerprintTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.items = []
        self.view = dict(ops=[], instances=[], waiters=[])
        self.now = 10000
        for patch in (mock.patch.object(lc, 'load_obligations', return_value=(dict(obligations=self.items), self.view)),
                      mock.patch.object(lc, 'writable'), mock.patch.object(lc, 'marker_values', return_value={}),
                      mock.patch.object(lc.time, 'time', side_effect=lambda: self.now)):
            patch.start()
            self.addCleanup(patch.stop)
        self.path = self.root / 'stop-fingerprints' / 'session.json'
        self.add_job('first')

    def add_job(self, jid):
        self.items.append(dict(job_id=jid, state='review_ready', category='내 작업', title='시험',
                               responsible=dict(kind='session', id='session')))

    def test_same_list_is_silent_even_if_order_and_title_change(self):
        self.add_job('second')
        self.assertEqual(lc.stop(self.root, 'session')['decision'], 'block')
        record = self.path.read_text()
        self.items.reverse()
        self.items[0]['title'] = '새 제목'
        self.now += 1
        self.assertEqual(lc.stop(self.root, 'session'), {})
        self.assertEqual(self.path.read_text(), record)

    def test_empty_list_leaves_record_alone(self):
        item = self.items.pop()
        self.assertEqual(lc.stop(self.root, 'session'), {})
        self.assertFalse(self.path.parent.exists())
        self.items.append(item)
        self.assertEqual(lc.stop(self.root, 'session')['decision'], 'block')
        record = self.path.read_text()
        self.items.clear()
        self.assertEqual(lc.stop(self.root, 'session'), {})
        self.assertEqual(self.path.read_text(), record)

    def test_add_delete_and_state_changes_block_again(self):
        self.assertEqual(lc.stop(self.root, 'session')['decision'], 'block')
        self.add_job('second')
        self.assertIn('second', lc.stop(self.root, 'session')['reason'])
        self.items.pop()
        self.assertEqual(lc.stop(self.root, 'session')['decision'], 'block')
        self.items[0]['state'] = 'failed'
        self.assertIn('failed', lc.stop(self.root, 'session')['reason'])

    def test_blocks_again_at_thirty_minutes(self):
        self.assertEqual(lc.stop(self.root, 'session')['decision'], 'block')
        self.now += 1799
        self.assertEqual(lc.stop(self.root, 'session'), {})
        self.now += 1
        self.assertEqual(lc.stop(self.root, 'session')['decision'], 'block')
        self.assertEqual(lc.stop(self.root, 'session'), {})

    def test_future_record_blocks_again(self):
        self.assertEqual(lc.stop(self.root, 'session')['decision'], 'block')
        self.now -= 1
        self.assertEqual(lc.stop(self.root, 'session')['decision'], 'block')
        self.assertEqual(lc.stop(self.root, 'session'), {})

    def test_invalid_record_blocks_again(self):
        self.assertEqual(lc.stop(self.root, 'session')['decision'], 'block')
        record = json.loads(self.path.read_text())
        for invalid in ('{', '[]', json.dumps(dict(record, blocked_at=str(self.now)))):
            with self.subTest(invalid=invalid):
                self.path.write_text(invalid)
                self.assertEqual(lc.stop(self.root, 'session')['decision'], 'block')
                self.assertEqual(lc.stop(self.root, 'session'), {})

    def test_unreadable_record_blocks_again(self):
        self.assertEqual(lc.stop(self.root, 'session')['decision'], 'block')
        with mock.patch.object(Path, 'read_text', side_effect=PermissionError('unreadable')):
            self.assertEqual(lc.stop(self.root, 'session')['decision'], 'block')
        self.assertEqual(lc.stop(self.root, 'session'), {})

    def test_sessions_keep_independent_records(self):
        self.assertEqual(lc.stop(self.root, 'session')['decision'], 'block')
        self.items[0]['responsible']['id'] = 'other'
        self.assertEqual(lc.stop(self.root, 'other')['decision'], 'block')
        self.assertEqual(lc.stop(self.root, 'other'), {})
        self.items[0]['responsible']['id'] = 'session'
        self.assertEqual(lc.stop(self.root, 'session'), {})

    def test_failed_message_survives_suppression(self):
        self.add_job('unrecordable')
        with mock.patch.object(lc, 'marker_values', return_value={'unrecordable': {'count': 3}}):
            first = lc.stop(self.root, 'session')
            self.assertEqual(first['decision'], 'block')
            self.assertIn('사용자 확인', first['systemMessage'])
            self.assertEqual(lc.stop(self.root, 'session'), {'systemMessage': first['systemMessage']})

    def test_record_write_failure_keeps_blocking(self):
        for error in (OSError('write failed'), lc.HookDeadline()):
            with self.subTest(error=type(error)), mock.patch.object(lc.os, 'replace', side_effect=error):
                self.assertEqual(lc.stop(self.root, 'session')['decision'], 'block')
                self.assertFalse(self.path.exists())
                self.assertEqual(list(self.path.parent.iterdir()), [])


class PromptFingerprintTests(unittest.TestCase):
    def setUp(self):
        (ROOT / '.harness-tmp').mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT / '.harness-tmp')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.items = [dict(job_id='job', state='running', category='진행', title='시험')]
        self.value = dict(obligations=self.items)
        patches = [mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.root)),
                   mock.patch.object(lc, 'caller', return_value={}),
                   mock.patch.object(lc, 'process_start', return_value=1),
                   mock.patch.object(lc.sqlite3, 'connect'),
                   mock.patch.object(lc, 'register'),
                   mock.patch.object(lc, 'marker_values', return_value={}),
                   mock.patch.object(lc, 'load_obligations', return_value=(self.value, None))]
        self.mocks = [patch.start() for patch in patches]
        for patch in patches:
            self.addCleanup(patch.stop)

    def hook(self, event='UserPromptSubmit', sid='session'):
        with mock.patch.object(sys, 'stdin', io.StringIO(json.dumps({'session_id': sid}))), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(lc.hook_main(event), 0)
        return json.loads(out.getvalue())

    def test_same_list_is_silent_and_add_delete_state_changes_reappear(self):
        self.assertIn('의무 1건', self.hook()['hookSpecificOutput']['additionalContext'])
        self.assertEqual(self.hook(), {})
        self.items.append(dict(self.items[0], job_id='second'))
        self.assertIn('의무 2건', self.hook()['hookSpecificOutput']['additionalContext'])
        self.assertEqual(self.hook(), {})
        self.items.pop()
        self.assertIn('의무 1건', self.hook()['hookSpecificOutput']['additionalContext'])
        self.items[0]['state'] = 'failed'
        self.assertIn('failed', self.hook()['hookSpecificOutput']['additionalContext'])
        self.assertEqual(self.hook(), {})
        self.assertTrue((self.root / 'prompt-fingerprints' / 'session.sha256').is_file())

    def test_session_start_always_emits_and_sessions_are_independent(self):
        self.hook('SessionStart')
        self.assertIn('hookSpecificOutput', self.hook('SessionStart'))
        self.assertEqual(self.hook(), {})
        self.assertIn('hookSpecificOutput', self.hook(sid='other'))
        self.assertEqual(self.hook(sid='other'), {})

    def test_warnings_always_emit_with_unchanged_list(self):
        self.hook()
        for unused in range(2):
            with mock.patch.object(lc, 'caller', side_effect=ValueError('등록 오류')):
                self.assertIn('세션 등록 실패', self.hook()['hookSpecificOutput']['additionalContext'])
        self.value['warning'] = '조회 경고'
        for unused in range(2):
            self.assertIn('조회 경고', self.hook()['hookSpecificOutput']['additionalContext'])

    def test_hidden_item_changes_and_marker_changes_reappear(self):
        self.items[:] = [dict(self.items[0], job_id=str(i)) for i in range(21)]
        self.hook()
        self.assertEqual(self.hook(), {})
        self.items[-1]['state'] = 'failed'
        self.assertIn('hookSpecificOutput', self.hook())
        with mock.patch.object(lc, 'marker_values', return_value={'0': {'count': 3}}):
            self.assertIn('처분 기록 불가', self.hook()['hookSpecificOutput']['additionalContext'])

    def test_fingerprint_storage_failure_still_emits(self):
        (self.root / 'prompt-fingerprints').write_text('디렉터리 생성 불가')
        for unused in range(2):
            self.assertIn('hookSpecificOutput', self.hook())

    def test_cached_list_does_not_suppress_deadline_or_query_failure(self):
        self.hook()
        with mock.patch.object(lc, 'load_obligations', side_effect=lc.HookDeadline()):
            self.assertIn('시간 예산 초과', self.hook()['hookSpecificOutput']['additionalContext'])
        with mock.patch.object(lc, 'load_obligations', side_effect=sqlite3.OperationalError('조회 실패')):
            self.assertIn('하네스 의무 확인 불가', self.hook()['systemMessage'])
