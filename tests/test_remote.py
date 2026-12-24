"""Remote lifecycle contracts; no SSH server, real model or home-state writes."""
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
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import harness as h

ROOT = Path(__file__).resolve().parents[1]


class RemoteTests(unittest.TestCase):
    def setUp(self):
        wake = mock.patch.object(h, 'wake_reconciler', return_value=None)
        wake.start(); self.addCleanup(wake.stop)
        boot = mock.patch.object(h.lc, 'boot_id', return_value='offline-remote-test')
        boot.start(); self.addCleanup(boot.stop)
        temp = tempfile.TemporaryDirectory(dir=ROOT, prefix='.remote-test-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.local = self.base / 'local'; self.local.mkdir()
        self.remote_home = self.base / 'my-remote'
        self.target = self.base / 'target'; self.target.mkdir()
        self.mode = self.base / 'mode'; self.mode.write_text('normal')
        env = mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.local),
                              CLAUDE_CODE_SESSION_ID='remote-tests', CLAUDE_PID=str(os.getpid()),
                              PYTHONDONTWRITEBYTECODE='1')
        env.start(); self.addCleanup(env.stop)
        h.save_json(self.local / 'config.json', {'remote_hosts': {'my-remote': {
            'ssh': [sys.executable, str(ROOT / 'tests/fake_ssh.py'), str(self.remote_home), str(self.mode)],
            'harness': [sys.executable, str(ROOT / 'harness.py')]}}, 'hub_roots': []})
        self.store = h.Store(); self.addCleanup(self.store.db.close)

    def cli(self, *args, code=0):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            actual = h.main(['remote', 'my-remote', *args])
        value = json.loads(output.getvalue())
        self.assertEqual(actual, code, value)
        return value

    def instruction(self):
        worker = self.base / 'worker'; worker.mkdir(exist_ok=True)
        (worker / 'AGENTS.md').write_bytes((ROOT / 'worker_home/AGENTS.md').read_bytes())
        doc = h.read_json(ROOT / 'examples/instruction-edit.json')
        doc.update(target_dir=str(self.target), read_scope=['.'], write_scope=['.'], checks=[])
        doc['empty_reasons']['checks'] = '원격 접수 시험'
        path = self.base / 'instruction.json'; h.save_json(path, doc)
        return path

    def start(self, rid='start', code=0):
        return self.cli('start', '--instruction', str(self.instruction()), '--local-dir', str(self.target),
                        '--request-id', rid, code=code)

    def test_remote_start_persists_payload_and_local_owner(self):
        value = self.start()
        self.assertEqual(value['state'], 'queued')
        self.assertEqual(value['responsible']['id'], 'remote-tests')
        row = self.store.db.execute('SELECT data FROM remote_jobs').fetchone()
        job = json.loads(row[0])
        self.assertEqual(job['local_dir'], str(self.target))
        self.assertEqual(job['origin_cwd'], os.getcwd())
        request = json.loads(self.store.db.execute('SELECT data FROM remote_requests').fetchone()[0])
        self.assertTrue(request['payload']['files']['instruction'])
        self.assertEqual(request['state'], 'confirmed')

    def test_handoff_rejected_without_owner_change(self):
        jid = self.start()['job_id']
        before = self.ledger(jid)['responsible']
        result = self.mutate('handoff', jid, '--to', 'owner', '--note', '판단', code=2)
        self.assertIn('close --outcome rejected --note', result['reason'])
        self.assertIn('cancel', result['reason'])
        self.assertEqual(self.ledger(jid)['responsible'], before)

    def test_lost_response_requery_without_duplicate_start(self):
        self.mode.write_text('lose')
        self.start(code=3)
        self.mode.write_text('normal')
        h.reconcile_stage(self.store, 8, time.monotonic() + 10)
        rows = self.store.db.execute('SELECT data FROM remote_requests').fetchall()
        self.assertEqual(json.loads(rows[0][0])['state'], 'confirmed')
        with contextlib.closing(h.sqlite3.connect(self.remote_home / 'harness.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0], 1)

    def test_withdrawn_tombstone_rejects_late_original(self):
        self.mode.write_text('offline')
        self.start(code=3)
        self.mode.write_text('normal')
        result = self.cli('cancel-request', 'start', '--request-id', 'withdraw', '--expect-epoch', '1')
        self.assertEqual(result['state'], 'withdrawn')
        row = json.loads(self.store.db.execute("SELECT data FROM remote_requests WHERE request_id='start'").fetchone()[0])
        import remote
        late = remote.transport(self.store, 'my-remote', row['payload'])
        self.assertTrue(late['result']['rejected'])
        remote.confirm(self.store,'start',late)
        self.assertEqual(remote.get(self.store,'remote_requests','start')['state'],'withdrawn')
        with contextlib.closing(h.sqlite3.connect(self.remote_home / 'harness.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0], 0)

    def test_fence_done_is_conditional_and_max(self):
        value = self.start()
        import remote
        job_id = value['job_id']
        with self.store.transaction():
            remote.pending_fence(self.store, job_id, 8)
            remote.finish_fence(self.store, job_id, 3)
        self.assertEqual(self.store.db.execute('SELECT target_epoch,stage FROM remote_fences').fetchone(), (8, 'pending'))
        remote.sync_fence(self.store, job_id)
        reply = remote.transport(self.store, 'my-remote', {'command': 'fence', 'job_id': job_id, 'at_least': 2})
        self.assertEqual(reply['fence'], 8)

    def test_unconfirmed_visible_in_obligations_and_status_line(self):
        self.mode.write_text('offline')
        self.start(code=3)
        value, _ = h.lc.load_obligations(self.local, 'remote-tests')
        self.assertEqual(len(value['obligations']), 1)
        self.assertIn('원격', h.lc.describe(value['obligations']))
        from tools import status_line
        self.assertIn('원격미확정 1', status_line.render(status_line.collect('remote-tests')))

    def ledger(self, jid):
        import remote
        return remote.get(self.store, 'remote_jobs', jid)

    def legacy_owner(self, jid):
        import remote
        value = self.ledger(jid)
        value['responsible'] = dict(kind='owner', id=None,
                                    epoch=value['responsible']['epoch']+1, reason='handoff')
        remote.put(self.store, 'remote_jobs', value)

    def mutate(self, command, jid, *options, code=0, rid=None):
        job = self.ledger(jid)
        return self.cli(command, jid, *options, '--request-id', rid or uuid.uuid4().hex,
                        '--expect-revision', str(job['revision']), '--expect-epoch', str(job['responsible']['epoch']), code=code)

    @contextlib.contextmanager
    def backend(self):
        with mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.remote_home)):
            store = h.Store()
            try:
                yield store
            finally:
                store.db.close()

    def result_fixture(self, jid, state='review_ready', edit=False):
        from tests.test_apply_v2 import entry
        with self.backend() as store:
            job = store.get(jid)
            entries = [dict(path='a',before=entry('before'),after=entry('after'))] if edit else []
            if edit:
                (self.target/'a').write_text('before')
            bundle = dict(job_id=jid,entries=entries,violations=[])
            path = self.remote_home/'bundle.json'; h.save_json(path,bundle)
            hash_value = h.digest(h.canonical(bundle))
            store.patch(jid,state=state,change_hash=hash_value,reviewed_hash=None,bundle_path=str(path),
                preservation={'ok':True},scope_check={'ok':True})
        self.cli('status',jid)
        return hash_value

    def payload(self, command, jid, rid, **options):
        job = self.ledger(jid)
        return dict(command=command,owner_session='remote-tests',owner_epoch=job['responsible']['epoch'],files={},
            arguments=dict(command=command,job_id=jid,request_id=rid,expect_revision=job['revision'],
                           expect_epoch=job['responsible']['epoch'],**options))

    def test_legacy_owner_take_local_commit_and_pending_blocks_disposition(self):
        jid = self.start()['job_id']
        self.mode.write_text('offline')
        self.legacy_owner(jid)
        value = self.mutate('take',jid)
        self.assertEqual(value['responsible']['epoch'],3)
        self.assertIn('remote_fence',value)
        result = self.mutate('cancel',jid,'--reason','중단',code=4)
        self.assertIn('펜스',result['reason'])
        self.mode.write_text('normal')
        h.reconcile_stage(self.store,8,time.monotonic()+10)
        self.assertEqual(self.mutate('cancel',jid,'--reason','중단')['state'],'cancelled')

    def test_other_session_cannot_dispose_or_withdraw(self):
        jid = self.start()['job_id']
        who = h.lc.caller()
        with self.store.transaction():
            h.lc.register(self.store.db,dict(who,session_id='other'),h.lc.process_start(os.getpid())+1,True)
        with mock.patch.dict(os.environ,CLAUDE_CODE_SESSION_ID='other'):
            for cmd,opts in [('handoff',['--to','owner','--note','x']),('take',[]),('cancel',['--reason','x'])]:
                self.mutate(cmd,jid,*opts,code=2)

    def test_old_epoch_before_and_after_fence_and_no_server_owner(self):
        import remote
        jid = self.start()['job_id']
        before = self.payload('cancel',jid,'before',reason='중단')
        result = remote.transport(self.store,'my-remote',before)
        self.assertEqual(result['result']['state'],'cancelled')
        remote.transport(self.store,'my-remote',dict(command='fence',job_id=jid,at_least=4))
        after = self.payload('cancel',jid,'after',reason='중단')
        after['arguments']['expect_revision'] = result['result']['revision']
        result = remote.transport(self.store,'my-remote',after)
        self.assertTrue(result['result']['rejected'])
        self.assertEqual(result['result']['code'],4)
        with self.backend() as store:
            self.assertNotIn('responsible',store.get(jid))
            self.assertEqual(store.get(jid)['fence'],4)
            self.assertEqual(h.lc.reconcile(store)['changed'],[])

    def test_same_id_overlap_and_changed_payload_rejected(self):
        import remote
        self.mode.write_text('offline')
        self.start(code=3)
        row = remote.get(self.store,'remote_requests','start')
        self.mode.write_text('delay')
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda _:remote.transport(self.store,'my-remote',row['payload']),range(2)))
        self.assertEqual(replies[0],replies[1])
        with self.backend() as store:
            self.assertEqual(len(store.jobs()),1)
        changed = json.loads(json.dumps(row['payload']))
        changed['owner_epoch'] += 1
        self.assertIn('다른 인자',remote.transport(self.store,'my-remote',changed)['reason'])

    def test_unsent_crash_and_deleted_instruction_retransmitted_from_copy(self):
        import remote
        path = self.instruction()
        args = h.parse_args(['start','--instruction',str(path),'--request-id','unsent'])
        remote.begin(self.store,'my-remote',args,remote.caller(self.store),str(self.target))
        path.unlink()
        h.reconcile_stage(self.store,8,time.monotonic()+10)
        self.assertEqual(remote.get(self.store,'remote_requests','unsent')['state'],'confirmed')

    def test_request_owner_dies_and_multiple_transfers_inherit_latest_fence(self):
        import remote
        self.mode.write_text('offline')
        self.start(code=3)
        who = h.lc.caller()
        newer = dict(who,session_id='new-session',cwd=str(self.target))
        with self.store.transaction():
            h.lc.register(self.store.db,newer,h.lc.process_start(os.getpid())+1,True)
        h.lc.reconcile(self.store)
        row = remote.get(self.store,'remote_requests','start')
        self.assertEqual(row['responsible']['id'],'new-session')
        self.assertEqual(row['responsible']['epoch'],2)
        with self.store.transaction():
            h.lc.register(self.store.db,dict(newer,session_id='last-session'),h.lc.process_start(os.getpid())+2,True)
        h.lc.reconcile(self.store)
        row = remote.get(self.store,'remote_requests','start')
        self.assertEqual(row['responsible']['epoch'],3)
        self.mode.write_text('normal')
        h.reconcile_stage(self.store,8,time.monotonic()+10)
        row = remote.get(self.store,'remote_requests','start')
        job = self.ledger(row['job_id'])
        self.assertEqual(job['responsible']['id'],'last-session')
        with self.backend() as store:
            self.assertEqual(store.get(job['job_id'])['fence'],3)

    def test_refresh_preserves_owner_revision_and_last_state_on_failure(self):
        import remote
        jid = self.start()['job_id']
        self.legacy_owner(jid)
        with self.backend() as store:
            store.patch(jid,state='failed',reason='fixture')
        self.cli('status',jid)
        before = self.ledger(jid)
        self.mode.write_text('offline')
        h.reconcile_stage(self.store,8,time.monotonic()+10)
        after = self.ledger(jid)
        for key in ('state','revision','responsible','last_checked'):
            self.assertEqual(after[key],before[key])
        self.assertIn('원격 미확인',remote.display(self.store,after)['remote_status'])

    def test_remote_apply_result_wait_and_close(self):
        jid = self.start()['job_id']
        hash_value = self.result_fixture(jid,edit=True)
        self.assertEqual(self.cli('wait',jid,'--timeout','1')['state'],'review_ready')
        self.mutate('result',jid,'--reviewed',hash_value)
        value = self.mutate('apply',jid,'--reviewed-hash',hash_value)
        self.assertEqual(value['state'],'applied')
        self.assertEqual((self.target/'a').read_text(),'after')
        jid = self.start('second')['job_id']
        self.result_fixture(jid)
        self.assertEqual(self.mutate('close',jid,'--outcome','accepted','--note','검토')['state'],'closed')

    def test_rejection_response_loss_stored_and_local_op_released(self):
        import remote
        jid = self.start()['job_id']
        with self.backend() as store:
            store.patch(jid,reason='revision advanced')
        self.mode.write_text('lose')
        self.mutate('cancel',jid,'--reason','중단',code=3,rid='stale')
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM ops').fetchone()[0],1)
        self.mode.write_text('normal')
        result,code = remote.send(self.store,'stale',query=True)
        self.assertEqual(code,4)
        self.assertTrue(result['rejected'])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM ops').fetchone()[0],0)

    def test_remote_dir_map_missing_folder_not_auto_adopted(self):
        import remote
        with mock.patch.object(Path,'home',return_value=self.base):
            folder = self.base/'work/projects/example'; folder.mkdir(parents=True)
            self.assertEqual(remote.local_dir(self.store,'/Users/my-remote/projects/example'),str(folder))
            self.assertIsNone(remote.local_dir(self.store,'/Users/my-remote/projects/missing'))
        job = dict(job_id='mapped',host='my-remote',local_dir=None,origin_cwd=str(self.target))
        self.assertIsNone(h.lc.match_rank(job,dict(cwd=str(self.target)),{str(self.target)},{}))

    def test_duplicate_start_returns_saved_admission_even_after_execution(self):
        jid = self.start()['job_id']
        self.result_fixture(jid)
        repeated = self.start()
        self.assertEqual(repeated['state'],'queued')

    def test_transport_failure_during_read_returns_cached_unconfirmed_state(self):
        jid = self.start()['job_id']
        self.mode.write_text('offline')
        result = self.cli('result',jid,code=3)
        self.assertEqual(result['state'],'queued')
        self.assertIn('원격 미확인',result['remote_status'])

    def test_live_remote_apply_disconnect_blocks_transfer_until_finished(self):
        import remote
        jid = self.start()['job_id']
        hash_value = self.result_fixture(jid,edit=True)
        self.mutate('result',jid,'--reviewed',hash_value)
        self.mode.write_text('detach')
        self.addCleanup(lambda:(self.base/'release').touch())
        self.mutate('apply',jid,'--reviewed-hash',hash_value,code=3,rid='apply-live')
        op = json.loads(self.store.db.execute('SELECT process FROM ops').fetchone()[0])
        self.assertEqual((op['kind'],op['request_id']),('remote','apply-live'))
        self.assertTrue(h.lc.op_alive(op))
        self.assertNotIn('decision',h.lc.stop(self.local,'remote-tests'))
        self.mutate('handoff',jid,'--to','owner','--note','x',code=4)
        # Server also enforces exclusivity independently of the wrapper.
        reply = remote.transport(self.store,'my-remote',self.payload('cancel',jid,'competing',reason='x'))
        self.assertEqual(reply['result']['code'],4)
        who = h.lc.caller()
        with self.store.transaction():
            h.lc.register(self.store.db,dict(who,session_id='next',cwd=str(self.target)),
                          h.lc.process_start(os.getpid())+1,True)
        h.lc.reconcile(self.store)
        self.assertEqual(self.ledger(jid)['responsible']['kind'],'owner')
        self.assertEqual(self.ledger(jid)['responsible']['reason'],'orphaned')
        h.lc.reconcile(self.store)
        self.assertEqual(self.ledger(jid)['responsible']['kind'],'owner')
        self.mode.write_text('normal')
        remote.send(self.store,'apply-live',query=True)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM ops').fetchone()[0],1)
        (self.base/'release').touch()
        deadline = time.monotonic()+5
        while self.store.db.execute('SELECT count(*) FROM ops').fetchone()[0]:
            self.assertLess(time.monotonic(),deadline)
            remote.send(self.store,'apply-live',query=True)
            time.sleep(.02)
        self.assertEqual(self.ledger(jid)['state'],'applied')
        self.assertEqual(self.ledger(jid)['responsible']['kind'],'owner')
        self.assertEqual((self.target/'a').read_text(),'after')

    def test_wrapper_death_retains_op_while_remote_process_finishes(self):
        import remote
        jid = self.start()['job_id']
        hash_value = self.result_fixture(jid,edit=True)
        self.mutate('result',jid,'--reviewed',hash_value)
        self.mode.write_text('holdlink')
        job = self.ledger(jid)
        self.addCleanup(lambda:(self.base/'release').touch())
        child = subprocess.Popen([sys.executable,str(ROOT/'tests/remote_fixture.py'),'-','remote','my-remote','apply',jid,
            '--reviewed-hash',hash_value,'--request-id','dead-wrapper','--expect-revision',str(job['revision']),
            '--expect-epoch','1'],stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=dict(os.environ))
        try:
            deadline = time.monotonic()+5
            while not (self.base/'accepted').exists():
                self.assertIsNone(child.poll())
                self.assertLess(time.monotonic(),deadline)
                time.sleep(.02)
            child.kill(); child.communicate(timeout=5)
            self.assertEqual(self.store.db.execute('SELECT count(*) FROM ops').fetchone()[0],1)
            self.mode.write_text('normal')
            remote.send(self.store,'dead-wrapper',query=True)
            self.assertEqual(self.store.db.execute('SELECT count(*) FROM ops').fetchone()[0],1)
            (self.base/'release').touch()
            while self.store.db.execute('SELECT count(*) FROM ops').fetchone()[0]:
                self.assertLess(time.monotonic(),deadline+5)
                remote.send(self.store,'dead-wrapper',query=True)
                time.sleep(.02)
            self.assertEqual(self.ledger(jid)['state'],'applied')
        finally:
            (self.base/'release').touch()
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)

    def test_remote_apply_process_death_accepted_and_journaled_recovery(self):
        import remote
        for mode in ('accepted-death','write-death'):
            with self.subTest(mode=mode):
                self.mode.write_text('normal')
                jid = self.start(mode)['job_id']
                hash_value = self.result_fixture(jid,edit=True)
                self.mutate('result',jid,'--reviewed',hash_value)
                self.mode.write_text(mode)
                self.mutate('apply',jid,'--reviewed-hash',hash_value,code=3,rid=mode+'-apply')
                self.mode.write_text('normal')
                with self.backend() as store:
                    self.assertEqual(h.request_status(store,mode+'-apply')['status'],'running')
                    h.apply_v2.reconcile_job(store,jid)
                    saved = h.request_status(store,mode+'-apply')
                    self.assertEqual(saved['status'],'finished')
                    self.assertTrue(saved['result']['interrupted'])
                    if mode=='accepted-death':
                        self.assertFalse(saved['result']['started'])
                        self.assertEqual(store.get(jid)['state'],'review_ready')
                self.assertEqual(self.store.db.execute('SELECT count(*) FROM ops').fetchone()[0],1)
                remote.send(self.store,mode+'-apply',query=True)
                self.assertEqual(self.store.db.execute('SELECT count(*) FROM ops').fetchone()[0],0)

    def test_close_dies_before_commit_then_same_id_starts_again(self):
        import remote
        jid = self.start()['job_id']
        self.result_fixture(jid)
        self.mode.write_text('close-death')
        self.mutate('close',jid,'--outcome','accepted','--note','검토',rid='close-dead',code=3)
        with self.backend() as store:
            self.assertEqual(h.request_status(store,'close-dead')['status'],'unknown')
            self.assertEqual(store.get(jid)['state'],'review_ready')
        self.mode.write_text('normal')
        value,code = remote.send(self.store,'close-dead',query=True)
        self.assertEqual((value['state'],code),('closed',0))

    def test_owner_take_request_and_withdrawal_retry(self):
        import remote
        self.mode.write_text('offline')
        self.start(code=3)
        with self.store.transaction():
            self.store.db.execute('DELETE FROM instances')
        h.lc.reconcile(self.store)
        row = remote.get(self.store,'remote_requests','start')
        self.assertEqual(row['responsible']['kind'],'owner')
        value = self.cli('take-request','start','--request-id','take-req','--expect-epoch','2')
        self.assertEqual(value['responsible']['epoch'],3)
        self.cli('cancel-request','start','--request-id','withdraw','--expect-epoch','3',code=3)
        self.mode.write_text('normal')
        h.reconcile_stage(self.store,8,time.monotonic()+10)
        self.assertEqual(remote.get(self.store,'remote_requests','start')['state'],'withdrawn')

    def test_fence_target_advanced_while_response_in_flight(self):
        import remote
        jid = self.start()['job_id']
        with self.store.transaction():
            remote.pending_fence(self.store,jid,2)
        original = remote.transport
        def receive(*args,**kwargs):
            response = original(*args,**kwargs)
            with self.store.transaction():
                remote.pending_fence(self.store,jid,5)
            return response
        with mock.patch.object(remote,'transport',side_effect=receive):
            remote.sync_fence(self.store,jid)
        self.assertEqual(self.store.db.execute('SELECT target_epoch,stage FROM remote_fences').fetchone(),(5,'pending'))
        remote.sync_fence(self.store,jid)
        self.assertEqual(self.store.db.execute('SELECT stage FROM remote_fences').fetchone()[0],'done')

    def test_remote_resume_lost_response_keeps_saved_admission_and_input(self):
        import remote
        jid = self.start()['job_id']
        with self.backend() as store:
            job = store.get(jid)
            h.materialize_raw(store,job)
            work = self.remote_home/'work'/jid/'tree'; work.mkdir(parents=True)
            (work/'answer.txt').write_text('checkpoint')
            store.patch(jid,state='awaiting_input',work_dir=str(work),thread_id='thread',
                        checkpoint_hash=h.digest(h.canonical(h.snapshot(work))))
            h.plan_resource(store,job,job['latest_run_id'],'workspace',{'path':str(work)},resource_id='workspace')
            store.db.execute("UPDATE resources SET state='retained_for_resume' WHERE id='workspace'")
        self.cli('status',jid)
        answer = self.base/'answer.txt'; answer.write_text('후속 답변')
        self.mode.write_text('lose')
        self.mutate('resume',jid,'--input',str(answer),rid='resume',code=3)
        answer.unlink()
        self.mode.write_text('normal')
        result,code = remote.send(self.store,'resume',query=True)
        self.assertEqual((result['state'],code),('queued',0))
        with self.backend() as store:
            job = store.get(jid)
            run = store.run(job['latest_run_id'])
            self.assertEqual(h.base64.b64decode(run['pending_input']).decode(),'후속 답변')
            self.assertEqual(store.db.execute("SELECT owner_run,state FROM resources WHERE id='workspace'").fetchone(),
                             (run['run_id'],'retained_for_resume'))
            self.assertEqual(store.db.execute('SELECT count(*) FROM ops').fetchone()[0],0)
            store.patch(jid,state='running')
        self.cli('status',jid)
        result,code = remote.send(self.store,'resume',query=True)
        self.assertEqual(result['state'],'queued')
        self.mutate('cancel',jid,'--reason','종료')
        with self.backend() as store:
            self.assertEqual(store.get(jid)['cancel_requested'],'종료')

    def test_legacy_owner_take_then_recover_apply_both_directions(self):
        for direction in ('--resume','--rollback'):
            with self.subTest(direction=direction):
                jid = self.start(direction.lstrip('-'))['job_id']
                hash_value = self.result_fixture(jid,edit=True)
                self.mutate('result',jid,'--reviewed',hash_value)
                (self.target/'a').write_text('editor conflict')
                value = self.mutate('apply',jid,'--reviewed-hash',hash_value,code=4)
                self.assertEqual(value['state'],'apply_interrupted')
                self.legacy_owner(jid)
                self.mutate('take',jid)
                (self.target/'a').write_text('before')
                value = self.mutate('recover-apply',jid,direction)
                self.assertEqual(value['state'],'applied' if direction=='--resume' else 'review_ready')

    def test_old_instance_cannot_admit_between_caller_and_transaction(self):
        import remote
        who = remote.caller(self.store)
        path = self.instruction()
        with self.store.transaction():
            h.lc.register(self.store.db,dict(who,session_id='branched'),h.lc.process_start(os.getpid())+1,True)
        args = h.parse_args(['start','--instruction',str(path),'--request-id','old'])
        with self.assertRaisesRegex((ValueError,h.HarnessError),'옛 세션'):
            remote.begin(self.store,'my-remote',args,who,str(self.target))

    def test_replay_with_deleted_instruction_uses_saved_bytes(self):
        import remote
        self.mode.write_text('offline')
        self.start(code=3)
        (self.base/'instruction.json').unlink()
        self.mode.write_text('normal')
        value = self.cli('start','--instruction',str(self.base/'instruction.json'),'--request-id','start',
                         '--local-dir',str(self.target))
        self.assertEqual(value['state'],'queued')

    def test_withdrawal_rejects_already_admitted_start_and_resolves_job(self):
        self.mode.write_text('lose')
        self.start(code=3)
        self.mode.write_text('normal')
        value = self.cli('cancel-request','start','--request-id','withdraw','--expect-epoch','1',code=2)
        self.assertIn('cancel',value['reason'])
        self.assertTrue(self.store.db.execute('SELECT 1 FROM remote_jobs').fetchone())

    def test_local_rejection_is_durable_even_when_fence_later_completes(self):
        import remote
        jid = self.start()['job_id']
        with self.store.transaction():
            job = self.ledger(jid)
            job['responsible']['epoch'] = 2
            remote.put(self.store,'remote_jobs',job)
        self.mutate('cancel',jid,'--reason','중단',rid='local-rejected',code=4)
        self.assertEqual(h.request_status(self.store,'local-rejected')['status'],'finished')
        remote.sync_fence(self.store,jid)
        self.mutate('cancel',jid,'--reason','중단',rid='local-rejected',code=4)
        self.assertEqual(self.ledger(jid)['state'],'queued')

    def test_status_by_request_id_finds_locally_handled_requests_without_transport(self):
        import remote
        jid = self.start()['job_id']
        self.mode.write_text('offline')
        self.legacy_owner(jid)
        taken = self.mutate('take', jid, rid='local-take')
        with self.store.transaction():
            job = self.ledger(jid)
            job['responsible']['epoch'] = 9
            remote.put(self.store, 'remote_jobs', job)
        self.mutate('cancel', jid, '--reason', '중단', rid='local-rejected', code=4)
        found = self.cli('status', '--request-id', 'local-take')
        self.assertEqual((found['request_id'], found['status'], found['result']['job_id']),
                         ('local-take', 'finished', jid))
        self.assertEqual(found['result']['responsible'], taken['responsible'])
        rejected = self.cli('status', '--request-id', 'local-rejected')
        self.assertTrue(rejected['result']['rejected'])
        self.assertEqual(rejected['result']['job_id'], jid)
        with self.store.transaction():
            self.store.db.execute("UPDATE remote_jobs SET host='elsewhere'")
        for rid in ('local-take', 'local-rejected'):
            self.assertIn('호스트 불일치', self.cli('status', '--request-id', rid, code=2)['reason'])

    def test_status_by_request_id_of_local_take_request_and_unattributable_requests(self):
        self.mode.write_text('offline')
        self.start(code=3)
        with self.store.transaction():
            self.store.db.execute('DELETE FROM instances')
        h.lc.reconcile(self.store)
        self.cli('take-request', 'start', '--request-id', 'take-req', '--expect-epoch', '2')
        self.assertEqual(self.cli('status', '--request-id', 'take-req')['result']['request_id'], 'start')
        with self.store.transaction():
            self.store.db.execute("INSERT INTO requests(request_id,command,fingerprint,status,result,job_id) "
                                  "VALUES('plain-local','start','x','finished','{\"job_id\":\"local-only\"}','local-only')")
        for rid in ('plain-local', 'never-seen'):
            self.assertIn('없는 원격 장부 ID', self.cli('status', '--request-id', rid, code=2)['reason'])

    def test_remote_hook_and_status_line_never_use_transport(self):
        import remote
        from tools import status_line
        jid = self.start()['job_id']
        self.result_fixture(jid)
        with mock.patch.object(remote,'transport',side_effect=AssertionError('hook used transport')):
            self.assertEqual(h.lc.stop(self.local,'remote-tests')['decision'],'block')
            value,_ = h.lc.load_obligations(self.local,'remote-tests')
            self.assertEqual(value['obligations'][0]['job_id'],jid)
            self.assertIn('📋1',status_line.render(status_line.collect('remote-tests')))

    def test_existing_job_unconfirmed_request_also_changes_owner(self):
        import remote
        jid = self.start()['job_id']
        self.mode.write_text('offline')
        self.mutate('cancel',jid,'--reason','취소',rid='pending-cancel',code=3)
        with self.store.transaction():
            self.store.db.execute('DELETE FROM instances')
        h.lc.reconcile(self.store)
        self.assertEqual(self.ledger(jid)['responsible']['kind'],'owner')
        request = remote.get(self.store,'remote_requests','pending-cancel')
        self.assertEqual(request['responsible']['kind'],'owner')
        self.assertEqual(request['job_id'],jid)
        value = self.cli('take-request','pending-cancel','--request-id','take-cancel','--expect-epoch','2')
        self.assertEqual(value['responsible']['kind'],'session')
        self.mode.write_text('normal')
        self.cli('cancel-request','pending-cancel','--request-id','withdraw-cancel','--expect-epoch','3')
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM ops').fetchone()[0],0)

    def test_implicit_local_dir_replay_uses_stored_mapping_after_file_removed(self):
        path = self.instruction()
        config = h.read_json(self.local/'config.json')
        config['remote_dir_map'] = {str(self.target):str(self.target)}
        h.save_json(self.local/'config.json',config)
        self.mode.write_text('offline')
        self.cli('start','--instruction',str(path),'--request-id','implicit',code=3)
        path.unlink()
        self.mode.write_text('normal')
        value = self.cli('start','--instruction',str(path),'--request-id','implicit')
        self.assertEqual(value['local_dir'],str(self.target))

    def test_take_holds_its_own_op_only_inside_transaction(self):
        import remote
        jid = self.start()['job_id']
        self.legacy_owner(jid)
        original = remote.put
        seen = []
        def observe(store,table,value):
            if table=='remote_jobs' and value['responsible']['reason'] == 'take':
                row = store.db.execute('SELECT command FROM ops WHERE job_id=?',(jid,)).fetchone()
                self.assertIsNotNone(row)
                seen.append(row[0])
            return original(store,table,value)
        with mock.patch.object(remote,'put',side_effect=observe):
            self.mutate('take',jid)
        self.assertEqual(seen,['take'])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM ops').fetchone()[0],0)
