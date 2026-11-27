"""v1 copies only; never migrate the snapshot or any operational path."""
import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import harness as h
import migration as m

ROOT = Path(__file__).resolve().parents[1]


@contextlib.contextmanager
def connection(path):
    with contextlib.closing(sqlite3.connect(path)) as db:
        with db:
            yield db


def file_hash(path):
    digest=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):digest.update(block)
    return digest.hexdigest()


def entry(text):
    data=text.encode()
    return dict(kind='file',content=base64.b64encode(data).decode(),sha256=h.digest(data),mode=0o644)


class MigrationTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / '.harness-tmp'
        scratch.mkdir(exist_ok=True)
        temp=tempfile.TemporaryDirectory(dir=scratch,prefix='.migration-test-')
        self.addCleanup(temp.cleanup)
        self.base=Path(temp.name);self.root=self.base/'state';self.root.mkdir()
        self.target=self.base/'target';self.target.mkdir()
        patch=mock.patch.dict(os.environ,HARNESS_STATE_DIR=str(self.root),HOME=str(self.base/'home'),
                              CLAUDE_CODE_SESSION_ID='migration-tests',CLAUDE_PID=str(os.getpid()))
        patch.start();self.addCleanup(patch.stop)
        boot=mock.patch.object(h.lc,"boot_id",return_value="fixture-boot");boot.start();self.addCleanup(boot.stop)
        launch = mock.patch.object(h.coalition, 'launchctl', return_value=
                                   subprocess.CompletedProcess([], 0, 'PID\tStatus\tLabel\n', ''))
        launch.start();self.addCleanup(launch.stop)
        with connection(self.root/'harness.sqlite3') as db:
            db.executescript('CREATE TABLE jobs(job_id TEXT PRIMARY KEY,state TEXT NOT NULL,created REAL NOT NULL,updated REAL NOT NULL,instruction_hash TEXT NOT NULL,data TEXT NOT NULL); CREATE TABLE runs(run_id TEXT PRIMARY KEY,job_id TEXT NOT NULL REFERENCES jobs(job_id),sequence INTEGER NOT NULL,data TEXT NOT NULL,UNIQUE(job_id,sequence));')

    def job(self, jid='a'*32, state='review_ready', reason='completed', entries=None, resumable=True):
        work=self.root/'work'/jid/'tree';work.mkdir(parents=True)
        bundle=dict(version=1,job_id=jid,entries=entries or [],violations=[])
        path=self.root/'jobs'/jid/'changes.json';h.save_json(path,bundle)
        job=dict(job_id=jid,state=state,reason=reason,created=1,updated=1,instruction_hash='original',
                 instruction={'checks':[],'write_scope':['.']},latest_run_id=jid+'run',target_dir=str(self.target),
                 target_identity=h.directory_identity(self.target),bundle_path=str(path),change_hash=h.digest(h.canonical(bundle)),
                 reviewed_hash=h.digest(h.canonical(bundle)),preservation={'ok':True},scope_check={'ok':True},
                 work_dir=str(work),thread_id='thread' if resumable else None,checkpoint_hash='checkpoint',
                 questions=['원문 질문'],status='needs_input')
        with connection(self.root/'harness.sqlite3') as db:
            db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?)',(jid,state,1,1,'original',json.dumps(job)))
            db.execute('INSERT INTO runs VALUES(?,?,?,?)',(jid+'run',jid,1,json.dumps(dict(run_id=jid+'run',job_id=jid,sequence=1,artifact_dir=str(path.parent),usage={})) ))
        return job

    def migrate(self, **kw):
        with contextlib.redirect_stdout(io.StringIO()):
            return m.migrate(self.root,**kw)

    def rows(self):
        with connection(self.root/'harness.sqlite3') as db:
            return [json.loads(r[0]) for r in db.execute('select data from jobs order by job_id')]

    def test_dry_run_real_repeat_restore(self):
        self.job(state='awaiting_resume',reason='questions')
        before=(self.root/'harness.sqlite3').read_bytes()
        paths=set(self.base.rglob('*'))
        self.migrate(dry_run=True)
        self.assertEqual(paths,set(self.base.rglob('*')))
        self.assertEqual(before,(self.root/'harness.sqlite3').read_bytes())
        self.migrate()
        job=self.rows()[0]
        self.assertEqual(job['state'],'awaiting_input')
        self.assertEqual(job['legacy_state'],'awaiting_resume')
        self.assertEqual(job['questions'],['원문 질문']);self.assertEqual(job['status'],'needs_input')
        self.assertEqual(job['responsible']['kind'],'owner');self.assertEqual(job['responsible']['reason'],'orphaned')
        self.assertIsNone(job['created_by']);self.assertIsNone(job['origin_cwd'])
        after=(self.root/'harness.sqlite3').read_bytes()
        self.migrate();self.assertEqual(after,(self.root/'harness.sqlite3').read_bytes())
        backup=next((self.root/'backups').glob('*.sqlite3'))
        self.migrate(restore=backup)
        with connection(self.root/'harness.sqlite3') as db:
            self.assertEqual(len(db.execute('pragma table_info(jobs)').fetchall()),6)
        self.assertEqual(self.rows()[0]['state'],'awaiting_resume')

    def test_awaiting_resume_six_reasons_and_missing_resume(self):
        for i,reason in enumerate(('questions','partial','timeout','usage_limit','execution_error','checks_failed')):
            self.job(jid='%032x'%i,state='awaiting_resume',reason=reason,resumable=i!=4)
        self.migrate()
        self.assertEqual([j['state'] for j in self.rows()],['awaiting_input','awaiting_continue','awaiting_continue','awaiting_continue','failed','awaiting_continue'])
        with connection(self.root/'harness.sqlite3') as db:
            self.assertEqual(db.execute("select count(*) from resources where state='retained_for_resume'").fetchone()[0],6)

    def large_baselines(self):
        jobs=[]
        for i,state in enumerate(('review_ready','awaiting_resume','applied','cancelled','failed')):
            job=self.job(jid='%032x'%i,state=state)
            job['work_baseline']={'doc.txt':{'content':'x'*(512*1024)}}
            job['baseline_path']=str(self.root/'jobs'/job['job_id']/'baseline.json')
            h.save_json(job['baseline_path'],{})
            bundle=Path(job['bundle_path'])
            h.save_json(bundle.parent/'manifest.json',{'changes.json':file_hash(bundle)})
            job['report']={'status':'needs_input','questions':['원문 질문\n그대로']}
            with connection(self.root/'harness.sqlite3') as db:
                db.execute('UPDATE jobs SET data=? WHERE job_id=?',(json.dumps(job),job['job_id']))
            jobs.append(job)
        return jobs

    def test_large_work_baselines_removed_compacted_and_restored(self):
        original=self.large_baselines()
        before=(self.root/'harness.sqlite3').read_bytes()
        output=io.StringIO()
        with contextlib.redirect_stdout(output):m.migrate(self.root,dry_run=True)
        count=len(original)
        size=sum(len(json.dumps(j['work_baseline']).encode()) for j in original)
        preview=output.getvalue()
        self.assertEqual(before,(self.root/'harness.sqlite3').read_bytes())
        with connection(self.root/'harness.sqlite3') as db:
            before_columns=db.execute('SELECT job_id,state,created,updated,instruction_hash FROM jobs ORDER BY job_id').fetchall()
            before_runs=db.execute('SELECT * FROM runs ORDER BY run_id').fetchall()
        # The cleanup must leave the existing v1 conversion identical in every
        # field except the removed key. This also covers terminal rows.
        convert=m.convert
        converted={};vacuum_locks=[]
        def observe(statement):
            if statement!='VACUUM':return
            held=[]
            for name in ('migration-admission.lock','reconcile.lock','dispatch.lock','migration-write.lock'):
                try:
                    with m.lock(self.root/name,exclusive=True):held.append(False)
                except h.HarnessError as exc:held.append(exc.code==3)
            vacuum_locks.append(held)
        def record_conversion(store, rows, remote_execution=False):
            convert(store,rows,remote_execution)
            converted.update({jid:json.loads(raw) for jid,raw in store.db.execute('SELECT job_id,data FROM jobs')})
            store.db.set_trace_callback(observe)
        with mock.patch.object(m,'convert',side_effect=record_conversion):self.migrate()
        after=self.rows()
        self.assertFalse(any('work_baseline' in j for j in after))
        self.assertEqual(vacuum_locks,[[True]*4])
        self.assertIn('| work_baseline | %d행 · %d바이트 (값 JSON UTF-8) |'%(count,size),preview)
        for job in after:
            expected=converted[job['job_id']].copy();expected.pop('work_baseline')
            self.assertEqual(job,expected)
        with connection(self.root/'harness.sqlite3') as db:
            columns=db.execute('SELECT job_id,state,created,updated,instruction_hash FROM jobs ORDER BY job_id').fetchall()
            self.assertEqual(before_columns[2:4],columns[2:4])
            self.assertEqual(before_runs,db.execute('SELECT * FROM runs ORDER BY run_id').fetchall())
        after_size=(self.root/'harness.sqlite3').stat().st_size
        self.assertLess(after_size,len(before)//2)
        output=io.StringIO()
        with contextlib.redirect_stdout(output):m.migrate(self.root)
        self.assertEqual(output.getvalue().strip(),'이행 완료: 변경 없음')
        backup=next((self.root/'backups').glob('*.sqlite3'))
        self.migrate(restore=backup)
        self.assertEqual(self.rows(),original)
        print('WORK_BASELINE_COMPACTION',json.dumps(dict(rows=count,value_bytes=size,before_bytes=len(before),after_bytes=after_size)))

    def test_migrated_large_database_reconcile_processes_open_jobs(self):
        original=self.large_baselines();self.migrate()
        store=h.Store();self.addCleanup(store.db.close)
        open_ids=[j['job_id'] for j in original if j['state'] not in h.TERMINAL]
        # Reproduce a dead session needing stage 5 responsibility repair.
        for jid in open_ids:
            store.patch(jid,responsible=dict(kind='session',id='dead-session',epoch=1,reason='created'))
        with mock.patch.object(h.lc,'reconcile',wraps=h.lc.reconcile) as repair:
            result=h.reconcile(store)
        self.assertEqual(result['errors'],{})
        self.assertEqual(result['visited'],list(range(1,9)))
        self.assertEqual(sorted(c.kwargs['job_id'] for c in repair.call_args_list),open_ids)
        for jid in open_ids:
            self.assertEqual(store.get(jid)['responsible']['kind'],'owner')
            self.assertEqual(store.get(jid)['responsible']['epoch'],2)
        self.assertEqual(store.db.execute('SELECT item FROM reconcile_cursor WHERE stage=5').fetchone()[0],open_ids[-1])
        self.assertEqual(store.db.execute('SELECT stage,item,error FROM reconcile_failures').fetchall(),[])
        print('WORK_BASELINE_RECONCILE',json.dumps(dict(errors=result['errors'],stage5_processed=open_ids)))

    def test_mixed_apply_before_copy_no_auto_disposition_and_rollback(self):
        entries=[dict(path=p,before=entry('before'),after=entry('after')) for p in ('a','b')]
        self.job(entries=entries)
        (self.target/'a').write_text('after');(self.target/'b').write_text('before')
        self.migrate()
        job=self.rows()[0];self.assertEqual(job['state'],'apply_interrupted');self.assertTrue(job['legacy_suspect'])
        store=h.Store();self.addCleanup(store.db.close)
        journal=h.apply_v2.latest(store,job['job_id'])
        self.assertEqual(Path(journal['files'][0]['held']).read_text(),'before')
        (self.target/'b').write_text('after')
        h.apply_v2.reconcile_job(store,job['job_id']);self.assertEqual(store.get(job['job_id'])['state'],'apply_interrupted')
        result,code=h.dispose_job(store,'take',job['job_id'],{})
        self.assertEqual(code,0)
        result,code=h.recover_apply(store,job['job_id'],'rollback',expect_epoch=result['responsible']['epoch'],request_id='rollback')
        self.assertEqual(code,0,result);self.assertEqual(result['state'],'review_ready')
        self.assertEqual([(self.target/p).read_text() for p in ('a','b')],['before','before'])
        result,code=h.apply_job(store,job['job_id'],job['change_hash'],None,expect_epoch=result['responsible']['epoch'],request_id='reapply')
        self.assertEqual(code,0,result);self.assertEqual(result['state'],'applied')

    def test_all_after_and_before_preserve_state(self):
        for i,text in enumerate(('before','after')):
            p=str(i);(self.target/p).write_text(text)
            self.job(jid='%032x'%i,entries=[dict(path=p,before=entry('before'),after=entry('after'))])
        self.migrate();jobs=self.rows()
        self.assertEqual([j['state'] for j in jobs],['review_ready','review_ready'])
        self.assertFalse(jobs[0].get('legacy_after_match'));self.assertTrue(jobs[1]['legacy_after_match'])

    def test_stale_preserves_state_without_apply_journal(self):
        for i,state in enumerate(('review_ready','failed','awaiting_resume')):
            entries=[dict(path=str(i)+p,before=entry('before'),after=entry('after')) for p in ('a','b')]
            self.job(jid='%032x'%i,state=state,entries=entries)
            (self.target/entries[0]['path']).write_text('external')
            (self.target/entries[1]['path']).write_text('before')
        self.migrate()
        for job,state in zip(self.rows(),('review_ready','failed','awaiting_continue')):
            self.assertEqual(job['state'],state)
            self.assertTrue(job['legacy_stale'])
            self.assertEqual(job['legacy_observation'],'stale')
            self.assertFalse(job.get('legacy_suspect'))
            self.assertFalse(job.get('legacy_after_match'))
        with connection(self.root/'harness.sqlite3') as db:
            self.assertEqual(db.execute('select sum(legacy_stale) from jobs').fetchone()[0],3)
            self.assertEqual(db.execute('select count(*) from apply_attempts').fetchone()[0],0)

    def test_comparison_uses_existence_hash_and_mode(self):
        cases=[('before','before',0o644,entry('before'),entry('after'),'before'),
               ('after','after',0o644,entry('before'),entry('after'),'after'),
               ('external','external',0o644,entry('before'),entry('after'),'stale'),
               ('mode','after',0o755,entry('before'),entry('after'),'stale'),
               ('missing',None,None,entry('before'),entry('after'),'stale'),
               ('created','after',0o644,None,entry('after'),'after'),
               ('deleted',None,None,entry('before'),None,'after')]
        for path,text,mode,before,after,expected in cases:
            with self.subTest(path=path):
                if text is not None:
                    (self.target/path).write_text(text);(self.target/path).chmod(mode)
                self.assertEqual(m.comparison(dict(target_dir=str(self.target)),
                    dict(entries=[dict(path=path,before=before,after=after)])),expected)

    def test_after_and_external_is_suspect(self):
        self.job(entries=[dict(path=p,before=entry('before'),after=entry('after')) for p in ('a','b')])
        (self.target/'a').write_text('after');(self.target/'b').write_text('external')
        self.migrate();job=self.rows()[0]
        self.assertEqual(job['state'],'apply_interrupted');self.assertTrue(job['legacy_suspect'])
        self.assertFalse(job.get('legacy_stale'))

    def test_stale_apply_rejects_conflict_without_writing(self):
        job=self.job(entries=[dict(path='a',before=entry('before'),after=entry('after'))])
        (self.target/'a').write_text('external');self.migrate()
        store=h.Store();self.addCleanup(store.db.close)
        self.assertEqual(store.get(job['job_id'])['state'],'review_ready')
        self.assertTrue(store.get(job['job_id'])['legacy_stale'])
        result,code=h.dispose_job(store,'take',job['job_id'],{});self.assertEqual(code,0,result)
        result,code=h.apply_job(store,job['job_id'],job['change_hash'],None,
                               expect_epoch=result['responsible']['epoch'],request_id='stale-apply')
        self.assertEqual(code,4,result);self.assertIn('충돌',result['reason'])
        self.assertEqual((self.target/'a').read_text(),'external')

    def test_stale_dispositions_require_exact_current_nonbefore_ack(self):
        for i,outcome in enumerate(('rejected','superseded','cancel')):
            jid='%032x'%i
            self.job(jid=jid,entries=[dict(path=jid+p,before=entry('before'),after=entry('after')) for p in ('a','b')])
            (self.target/(jid+'a')).write_text('external');(self.target/(jid+'b')).write_text('before')
        self.migrate();store=h.Store();self.addCleanup(store.db.close)
        for i,outcome in enumerate(('rejected','superseded','cancel')):
            with self.subTest(outcome=outcome):
                jid='%032x'%i;a,b=jid+'a',jid+'b'
                self.assertTrue(store.get(jid)['legacy_stale'])
                result,code=h.dispose_job(store,'take',jid,{});self.assertEqual(code,0,result)
                epoch=result['responsible']['epoch']
                command='cancel' if outcome=='cancel' else 'close'
                options=dict(reason='확인') if command=='cancel' else dict(outcome=outcome,note='확인')
                if outcome=='superseded':
                    successor=store.get('%032x'%2);successor['parent_job_id']=jid;store.put(successor)
                    options['successor']=successor['job_id']
                # Recompute at disposition time: include both after and external,
                # not only files different from before at migration time.
                (self.target/b).write_text('after')
                for ack,keep in ((None,False),([a,b],False),([],True),([a],True),([b],True),
                                 ([a,b,'extra'],True),([a,b,b],True)):
                    result,code=h.dispose_job(store,command,jid,dict(options,keep_current=keep,ack_files=ack),expect_epoch=epoch)
                    self.assertEqual(code,4,result);self.assertIn('이행 작업 확인',result['reason'])
                    self.assertEqual(store.get(jid)['state'],'review_ready')
                result,code=h.dispose_job(store,command,jid,dict(options,keep_current=True,ack_files=[b,a]),expect_epoch=epoch)
                self.assertEqual(code,0,result)
                self.assertEqual(result['state'],'cancelled' if command=='cancel' else 'closed')
                self.assertEqual([(self.target/p).read_text() for p in (a,b)],['external','after'])

    def test_stale_restored_to_before_closes_without_ack(self):
        job=self.job(entries=[dict(path='a',before=entry('before'),after=entry('after'))])
        (self.target/'a').write_text('external');self.migrate()
        store=h.Store();self.addCleanup(store.db.close)
        self.assertTrue(store.get(job['job_id'])['legacy_stale'])
        result,code=h.dispose_job(store,'take',job['job_id'],{});self.assertEqual(code,0,result)
        (self.target/'a').write_text('before')
        result,code=h.dispose_job(store,'close',job['job_id'],dict(outcome='rejected',note='확인'),
                                 expect_epoch=result['responsible']['epoch'])
        self.assertEqual(code,0,result);self.assertEqual(result['state'],'closed')

    def test_legacy_close_requires_exact_nonbefore_ack(self):
        self.job(entries=[dict(path='a',before=entry('before'),after=entry('after'))])
        (self.target/'a').write_text('external')
        self.migrate();store=h.Store();self.addCleanup(store.db.close)
        result,code=h.dispose_job(store,'take','a'*32,{})
        epoch=result['responsible']['epoch']
        options=dict(outcome='rejected',note='확인')
        result,code=h.dispose_job(store,'close','a'*32,options,expect_epoch=epoch)
        self.assertEqual(code,4,result)
        result,code=h.dispose_job(store,'close','a'*32,dict(options,keep_current=True,ack_files=['a']),expect_epoch=epoch)
        self.assertEqual(code,0,result);self.assertEqual((self.target/'a').read_text(),'external')

    def test_legacy_all_after_explicit_apply_requires_review_and_finishes(self):
        job=self.job(entries=[dict(path='a',before=entry('before'),after=entry('after'))])
        (self.target/'a').write_text('external');self.migrate()
        store=h.Store();self.addCleanup(store.db.close)
        result,_=h.dispose_job(store,'take',job['job_id'],{});epoch=result['responsible']['epoch']
        (self.target/'a').write_text('after');ino=(self.target/'a').stat().st_ino
        result,code=h.dispose_job(store,'result',job['job_id'],dict(reviewed=job['change_hash']),expect_epoch=epoch)
        self.assertEqual(code,0,result)
        result,code=h.apply_job(store,job['job_id'],job['change_hash'],None,expect_epoch=epoch,request_id='apply')
        self.assertEqual(code,0,result);self.assertEqual(result['state'],'applied');self.assertEqual((self.target/'a').stat().st_ino,ino)

    def test_wait_timeout_releases_admission_and_preserves_v1(self):
        self.job(state='queued');before=(self.root/'harness.sqlite3').read_bytes()
        with self.assertRaises(h.HarnessError) as caught:self.migrate(wait_seconds=0)
        self.assertEqual(caught.exception.code,3)
        self.assertEqual(before,(self.root/'harness.sqlite3').read_bytes())
        with m.admission(self.root,'start'):pass

    def test_phase_one_allows_cleanup_and_disposition_but_blocks_admission(self):
        self.job();store=h.Store();self.addCleanup(store.db.close)
        with m.lock(self.root/'migration-admission.lock',exclusive=True):
            for cmd in ('start','resume','apply'):
                with self.assertRaises(h.HarnessError):
                    h.accept_request(store,cmd,None,{},lambda:dict(job_id=None))
            with store.transaction():store.db.execute("update jobs set state='failed'")
            with m.admission(self.root,'close'):pass
            self.assertFalse(h.reconcile(store).get('busy'))

    def test_phase_two_blocks_store_writes(self):
        self.job();store=h.Store();self.addCleanup(store.db.close)
        with m.lock(self.root/'migration-write.lock',exclusive=True):
            with self.assertRaises(h.HarnessError):
                store.patch('a'*32,reason='must not commit')
        self.assertEqual(store.get('a'*32)['reason'],'completed')

    def test_wait_dead_queued_can_be_cleared_during_phase_one(self):
        self.job(state='queued')
        observed=[]
        def clear():
            deadline=time.monotonic()+5
            while time.monotonic()<deadline:
                try:
                    with m.admission(self.root,'start'):pass
                except h.HarnessError:
                    observed.append(True)
                    with connection(self.root/'harness.sqlite3') as db:
                        j=json.loads(db.execute('select data from jobs').fetchone()[0]);j['state']='failed'
                        db.execute('update jobs set state=?,data=?',('failed',json.dumps(j)))
                    return
                time.sleep(.01)
        thread=threading.Thread(target=clear);thread.start()
        try:self.migrate(wait_seconds=3)
        finally:thread.join(5)
        self.assertEqual(observed,[True]);self.assertEqual(self.rows()[0]['state'],'failed')

    def test_live_process_or_apply_blocks_migration(self):
        job=self.job();store=h.Store();self.addCleanup(store.db.close)
        for kind in ('supervisor','watcher','worker','check'):
            with self.subTest(kind=kind):
                with store.transaction():
                    store.db.execute('insert into resources(id,job_id,kind,identity,state) values(?,?,?,?,?)',(kind,job['job_id'],kind,json.dumps(h.proc_identity(os.getpid())),'live'))
                with self.assertRaises(h.HarnessError) as caught:self.migrate(wait_seconds=0)
                self.assertEqual(caught.exception.code,3)
                with store.transaction():store.db.execute('delete from resources')
        with store.transaction():store.db.execute('insert into ops values(?,?,?,?,?,?)',('op',job['job_id'],'apply',None,json.dumps(h.lc.process_identity()),1))
        with self.assertRaises(h.HarnessError) as caught:self.migrate(wait_seconds=0)
        self.assertEqual(caught.exception.code,3)

    def test_start_accepted_before_lock_is_observed_and_timeout_unlocks(self):
        entered=threading.Event();release=threading.Event()
        def admitted():
            with m.admission(self.root,'start'):
                entered.set();release.wait(3)
                self.job(state='queued')
        thread=threading.Thread(target=admitted);thread.start();self.assertTrue(entered.wait(2))
        timer=threading.Timer(.1,release.set);timer.start()
        try:
            with self.assertRaises(h.HarnessError) as caught:self.migrate(wait_seconds=.3)
            self.assertEqual(caught.exception.code,3)
            self.assertEqual(self.rows()[0]['state'],'queued')
        finally:release.set();thread.join(3);timer.join()
        with m.admission(self.root,'resume'):pass

    def test_phase_two_rechecks_quiescence_before_backup(self):
        self.job();original=m.busy;calls=[]
        def changed(db):
            calls.append(True)
            return original(db) if len(calls)==1 else ['apply admitted during phase one']
        with mock.patch.object(m,'busy',side_effect=changed):
            with self.assertRaises(h.HarnessError) as caught:self.migrate(wait_seconds=0)
        self.assertEqual(caught.exception.code,3);self.assertEqual(len(calls),2)
        self.assertFalse((self.root/'backups').exists())

    def test_restore_rejects_while_apply_is_active(self):
        self.job();self.migrate();backup=next((self.root/'backups').glob('*.sqlite3'))
        store=h.Store();self.addCleanup(store.db.close)
        with store.transaction():store.db.execute('insert into ops values(?,?,?,?,?,?)',('op','a'*32,'apply',None,'{}',1))
        with self.assertRaises(h.HarnessError) as caught:self.migrate(restore=backup,wait_seconds=0)
        self.assertEqual(caught.exception.code,3)
        self.assertEqual(store.get('a'*32)['state'],'review_ready')

    def test_restore_ignores_foreign_coalition_but_blocks_local_members(self):
        job = self.job(state='awaiting_resume', reason='questions')
        self.migrate()
        backup = next((self.root/'backups').glob('*.sqlite3'))
        local = dict(host='local-test', boot='fixture-boot', coalition=42, label='label')
        foreign = dict(local, host='foreign-test', boot='foreign-boot')
        with connection(self.root/'harness.sqlite3') as db:
            for rid, identity in (('local', local), ('foreign', foreign)):
                db.execute('INSERT INTO resources(id,job_id,kind,identity,owner_run,state) VALUES(?,?,?,?,?,?)',
                           (rid, job['job_id'], 'coalition', json.dumps(identity), job['latest_run_id'], 'error'))
        def live(identity):
            return [42] if h.coalition.current(identity) else []
        with mock.patch.object(h.coalition, 'host', return_value='local-test'):
            with mock.patch.object(h.coalition, 'members', side_effect=live):
                with self.assertRaises(h.HarnessError) as caught:
                    self.migrate(restore=backup, wait_seconds=0)
                self.assertEqual(caught.exception.code, 3)
            with mock.patch.object(h.coalition, 'pids', return_value=[]) as pids:
                self.assertEqual(self.migrate(restore=backup, wait_seconds=0), 0)
                self.assertEqual(pids.call_count, 2)
        self.assertEqual(self.rows()[0]['state'], 'awaiting_resume')

    def test_pending_remote_start_blocks_and_remote_admission_uses_gate(self):
        self.job();store=h.Store();self.addCleanup(store.db.close)
        with store.transaction():store.db.execute('insert into remote_requests values(?,?,?)',('req','my-remote',json.dumps({'state':'sent_unconfirmed'})))
        with self.assertRaises(h.HarnessError) as caught:self.migrate(wait_seconds=0)
        self.assertEqual(caught.exception.code,3)
        with m.lock(self.root/'migration-admission.lock',exclusive=True):
            with self.assertRaises(h.HarnessError):
                h.remote.begin(store,'my-remote',type('Args',(),dict(command='start'))(),{})

    def test_temporary_apply_files_are_preserved_not_deleted(self):
        self.job(entries=[dict(path='a',before=entry('before'),after=entry('after'))])
        (self.target/'a').write_text('before')
        temporary=self.target/('.harness-apply-'+'0'*32);temporary.write_text('incomplete')
        atomic=self.target/('a.'+'f'*32+'.tmp');atomic.write_text('atomic remainder')
        unrelated=self.target/'editor.tmp';unrelated.write_text('user')
        self.migrate();job=self.rows()[0]
        self.assertFalse(temporary.exists());self.assertEqual(unrelated.read_text(),'user')
        self.assertFalse(atomic.exists())
        self.assertEqual({Path(t['preserved']).read_text() for t in job['legacy_temps']},{'incomplete','atomic remainder'})

    def test_legacy_cancel_all_after_requires_ack(self):
        job=self.job(entries=[dict(path='a',before=entry('before'),after=entry('after'))])
        (self.target/'a').write_text('after');self.migrate()
        store=h.Store();self.addCleanup(store.db.close)
        result,_=h.dispose_job(store,'take',job['job_id'],{});epoch=result['responsible']['epoch']
        for ack in (None,[],['a','extra'],['a','a']):
            result,code=h.dispose_job(store,'cancel',job['job_id'],dict(reason='cancel',keep_current=True,ack_files=ack),expect_epoch=epoch)
            self.assertEqual(code,4,result)
        result,code=h.dispose_job(store,'cancel',job['job_id'],dict(reason='cancel',keep_current=True,ack_files=['a']),expect_epoch=epoch)
        self.assertEqual(code,0,result);self.assertEqual((self.target/'a').read_text(),'after')

    def test_suspect_apply_cannot_write_if_target_changes_after_admission(self):
        job=self.job(entries=[dict(path=p,before=entry('before'),after=entry('after')) for p in ('a','b')])
        (self.target/'a').write_text('external');(self.target/'b').write_text('after');self.migrate()
        store=h.Store();self.addCleanup(store.db.close)
        result,_=h.dispose_job(store,'take',job['job_id'],{});epoch=result['responsible']['epoch']
        (self.target/'a').write_text('after')
        def race(event,*args):
            if event=='journal_written':(self.target/'a').write_text('before')
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=race):
            result,code=h.apply_job(store,job['job_id'],job['change_hash'],None,expect_epoch=epoch,request_id='race')
        self.assertEqual(code,4,result);self.assertEqual((self.target/'a').read_text(),'before')

    def test_failed_backup_does_not_add_schema_or_leave_admission_locked(self):
        self.job();before=(self.root/'harness.sqlite3').read_bytes()
        with mock.patch.object(m,'backup_db',side_effect=h.HarnessError('backup failed',5)):
            with self.assertRaises(h.HarnessError):self.migrate()
        self.assertEqual(before,(self.root/'harness.sqlite3').read_bytes())
        with m.admission(self.root,'start'):pass

    def test_remote_execution_migration_fence_and_unmapped_import(self):
        job=self.job();self.migrate(remote_execution=True)
        store=h.Store();self.addCleanup(store.db.close)
        migrated=store.get(job['job_id']);self.assertTrue(migrated['remote_managed'])
        self.assertEqual(migrated['fence'],1);self.assertNotIn('responsible',migrated)
        response=h.summary(store,migrated)
        with mock.patch.object(h.remote,'transport',return_value={'jobs':[response]}):
            h.remote.refresh(store,'my-remote')
        ledger=h.remote.get(store,'remote_jobs',job['job_id'])
        self.assertIsNone(ledger['local_dir']);self.assertIsNone(ledger['created_by']);self.assertIsNone(ledger['origin_cwd'])
        self.assertEqual(ledger['responsible']['epoch'],1);self.assertEqual(ledger['responsible']['reason'],'orphaned')
        self.assertEqual(store.db.execute('select target_epoch from remote_fences').fetchone()[0],1)

    def test_wal_dry_run_and_completed_repeat_create_no_sidecars(self):
        self.job()
        with contextlib.closing(sqlite3.connect(self.root/'harness.sqlite3')) as db:
            db.execute('PRAGMA journal_mode=WAL')
        before={p.name for p in self.root.iterdir()}
        self.migrate(dry_run=True)
        self.assertEqual(before,{p.name for p in self.root.iterdir()})
        self.migrate()
        before={p.name for p in self.root.iterdir()}
        self.migrate()
        self.assertEqual(before,{p.name for p in self.root.iterdir()})

    def test_dry_run_includes_committed_wal_without_touching_source(self):
        job=self.job(state='awaiting_resume',reason='questions')
        db=sqlite3.connect(self.root/'harness.sqlite3');self.addCleanup(db.close)
        db.execute('PRAGMA journal_mode=WAL');db.execute('PRAGMA wal_autocheckpoint=0')
        job['reason']='timeout'
        db.execute('update jobs set data=?',(json.dumps(job),));db.commit()
        before={p.name:file_hash(p) for p in self.root.iterdir() if p.is_file()}
        output=io.StringIO()
        with contextlib.redirect_stdout(output):m.migrate(self.root,dry_run=True)
        self.assertIn('awaiting_continue',output.getvalue())
        self.assertEqual(before,{p.name:file_hash(p) for p in self.root.iterdir() if p.is_file()})

    def test_real_reconciler_clears_dead_queued_under_admission_lock(self):
        job=self.job(state='queued')
        store=h.Store();self.addCleanup(store.db.close)
        with m.lock(self.root/'migration-admission.lock',exclusive=True):
            with mock.patch.object(h,'launched_pid',return_value=None), mock.patch.object(h,'spawn_supervisor',side_effect=OSError('injected unavailable supervisor')):
                h.reconcile_queued(store,job['job_id'],time.monotonic()+3)
            self.assertEqual(store.get(job['job_id'])['state'],'awaiting_continue')
        self.migrate(wait_seconds=0)
        self.assertEqual(self.rows()[0]['responsible']['kind'],'owner')

    def test_live_snapshot_copy_cli_roundtrip(self):
        source=ROOT/'tests/.tmp/live-snapshot/harness.sqlite3'
        if not source.exists():self.skipTest('운영 사본이 제공되지 않음')
        original=file_hash(source);shutil.copyfile(source,self.root/'harness.sqlite3')
        expected={};after_matches=[]
        # Copy bundles and only their target files; retain workspace existence as
        # a fixture, without copying unrelated repositories or credentials.
        with connection(self.root/'harness.sqlite3') as db:
            before=dict(db.execute('select state,count(*) from jobs group by state'))
            for jid,raw in db.execute('select job_id,data from jobs').fetchall():
                j=json.loads(raw)
                if j['state'] in h.TERMINAL:continue
                target=self.base/'targets'/jid;target.mkdir(parents=True)
                source_target=Path(j['target_dir'])
                if j.get('bundle_path'):
                    bundle=h.read_json(j['bundle_path']);dest=self.root/'jobs'/jid/'changes.json';h.save_json(dest,bundle)
                    j['bundle_path']=str(dest)
                    for e in bundle['entries']:
                        src=h.safe_path(source_target,e['path']);dst=target/e['path']
                        if src.is_file():dst.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(src,dst)
                if j.get('baseline_path'):j['baseline_path']=str(self.root/'jobs'/jid/'baseline.json')
                if j.get('work_dir'):
                    work=self.root/'work'/jid/'tree'
                    if Path(j['work_dir']).is_dir():work.mkdir(parents=True)
                    j['work_dir']=str(work)
                j['target_dir']=str(target);j['target_identity']=h.directory_identity(target)
                if j.get('bundle_path') and bundle['entries']:
                    pairs=[(m.current_metadata(j,e['path'])==h.apply_v2.metadata(e['before']),
                            m.current_metadata(j,e['path'])==h.apply_v2.metadata(e['after'])) for e in bundle['entries']]
                    before_count=sum(pair[0] for pair in pairs);after_count=sum(pair[1] for pair in pairs)
                    expected[jid]=('before' if before_count==len(pairs) else 'after' if after_count==len(pairs)
                                   else 'mixed' if after_count else 'stale')
                    if after_count:after_matches.append(dict(job_id=jid,matched=after_count,total=len(pairs),match=expected[jid]))
                db.execute('update jobs set data=? where job_id=?',(json.dumps(j),jid))
        args=[sys.executable,str(ROOT/'harness.py'),'migrate']
        for extra in (['--dry-run'],[]):
            r=subprocess.run(args+extra,capture_output=True,text=True,env=os.environ.copy());self.assertEqual(r.returncode,0,r.stdout+r.stderr)
        after_bytes=file_hash(self.root/'harness.sqlite3')
        r=subprocess.run(args,capture_output=True,text=True);self.assertEqual(r.returncode,0,r.stdout+r.stderr)
        self.assertIn('이행 완료',r.stdout);self.assertEqual(after_bytes,file_hash(self.root/'harness.sqlite3'))
        with connection(self.root/'harness.sqlite3') as db:
            after=dict(db.execute('select state,count(*) from jobs group by state'))
            flags=dict(db.execute('select legacy_observation,count(*) from '
                "(select json_extract(data,'$.legacy_observation') as legacy_observation from jobs) "
                'where legacy_observation is not null group by legacy_observation'))
            for jid,match in expected.items():
                job=json.loads(db.execute('select data from jobs where job_id=?',(jid,)).fetchone()[0])
                self.assertEqual(job['legacy_observation'],match,jid)
                self.assertEqual(bool(job.get('legacy_stale')),match=='stale',jid)
                self.assertEqual(bool(job.get('legacy_suspect')),match=='mixed',jid)
        code = 'from tests import launchctl_fixture; import harness; raise SystemExit(harness.main())'
        r=subprocess.run([sys.executable,'-c',code,'reconcile','--once'],
                         cwd=ROOT,capture_output=True,text=True)
        self.assertEqual(r.returncode,0,r.stdout+r.stderr)
        errors=json.loads(r.stdout)['errors']
        print('LIVE_SNAPSHOT_RECONCILE_ERRORS',json.dumps(errors,sort_keys=True))
        self.assertEqual(errors,{})
        started=time.monotonic()
        r=subprocess.run([sys.executable,str(ROOT/'harness.py'),'status','--json'],capture_output=True,text=True)
        elapsed=time.monotonic()-started
        print('LIVE_SNAPSHOT_STATUS_SECONDS %.6f'%elapsed)
        self.assertEqual(r.returncode,0,r.stdout+r.stderr)
        json.loads(r.stdout)
        self.assertLess(elapsed,2)
        backup=next((self.root/'backups').glob('*.sqlite3'))
        r=subprocess.run(args+['--restore',str(backup)],capture_output=True,text=True);self.assertEqual(r.returncode,0,r.stdout+r.stderr)
        with connection(self.root/'harness.sqlite3') as db:
            restored=dict(db.execute('select state,count(*) from jobs group by state'))
            self.assertEqual(before,restored)
        self.assertEqual(original,file_hash(source))
        print('LIVE_SNAPSHOT_COUNTS',json.dumps(dict(before=before,after=after,restored=restored),sort_keys=True))
        print('LIVE_SNAPSHOT_COMPARISON',json.dumps(dict(observations=flags,
            after_match_job_ids=sorted(v['job_id'] for v in after_matches),
            after_matches=sorted(after_matches,key=lambda v:v['job_id'])),sort_keys=True))
