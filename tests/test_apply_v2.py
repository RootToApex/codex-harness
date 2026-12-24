"""Real APFS rename operations; all fixtures live inside the repository."""
import base64
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest import mock

import harness as h

ROOT = Path(__file__).resolve().parents[1]


def entry(text, mode=0o644):
    data = text.encode()
    return dict(kind='file', content=base64.b64encode(data).decode(), sha256=h.digest(data), mode=mode)


class ApplyV2Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT, prefix='.apply-test-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.target = self.base/'target'; self.target.mkdir()
        patch = mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.base/'state'),
                                CLAUDE_CODE_SESSION_ID='apply-tests', CLAUDE_PID=str(os.getpid()))
        patch.start(); self.addCleanup(patch.stop)
        boot=mock.patch.object(h.lc,'boot_id',return_value='fixture-boot')
        boot.start(); self.addCleanup(boot.stop)
        self.store = h.Store(); self.addCleanup(self.store.db.close)
        self.job_id = uuid.uuid4().hex
        self.make_job([dict(path='a', before=entry('before'), after=entry('after'))])

    def make_job(self, entries, state='review_ready', reason='completed'):
        for e in entries:
            if e['before']:
                p=self.target/e['path']; p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(base64.b64decode(e['before']['content'])); p.chmod(e['before']['mode'])
        bundle=dict(job_id=self.job_id, entries=entries, violations=[])
        path=self.base/'bundle.json'; h.save_json(path,bundle)
        self.hash=h.digest(h.canonical(bundle))
        self.store.put(dict(job_id=self.job_id, state=state, reason=reason, created=time.time(),
            instruction_hash='fixture', latest_run_id='run', target_dir=str(self.target),
            target_identity=h.directory_identity(self.target), change_hash=self.hash, reviewed_hash=self.hash,
            bundle_path=str(path), preservation={'ok':True}, scope_check={'ok':True},
            instruction={'write_scope':['.'], 'checks':[]},
            responsible={'kind':'session','id':'apply-tests','epoch':1}))
        self.store.put_run(dict(run_id='run',job_id=self.job_id,sequence=1,artifact_dir=str(self.base),usage={}))

    def apply(self, **kw):
        return h.apply_job(self.store,self.job_id,self.hash,None,request_id=uuid.uuid4().hex,**kw)

    def recover(self, direction):
        return h.recover_apply(self.store,self.job_id,direction,request_id=uuid.uuid4().hex)

    def journal(self):
        path=self.store.db.execute('SELECT journal_path FROM apply_attempts ORDER BY rowid DESC LIMIT 1').fetchone()[0]
        return h.read_json(path)

    def test_review_ready_job_with_old_device_applies_and_writes_new_identity(self):
        info = self.target.stat()
        self.store.patch(self.job_id, target_identity=[info.st_dev + 1, info.st_ino])
        result, code = self.apply()
        self.assertEqual((code, result['state']), (0, 'applied'))
        self.assertEqual((self.target/'a').read_text(), 'after')
        self.assertEqual(self.journal()['target_identity'], h.directory_identity(self.target))
        self.assertIn('volume_uuid', self.journal()['target_identity'])

    def test_replaced_target_with_old_device_is_refused_before_apply(self):
        info = self.target.stat()
        self.store.patch(self.job_id, target_identity=[info.st_dev + 1, info.st_ino])
        self.target.rename(self.base/'original-target')
        self.target.mkdir()
        (self.target/'a').write_text('before')
        result, code = self.apply()
        self.assertEqual((code, result['reason']), (4, '대상 디렉터리 교체 감지'))
        self.assertEqual((self.target/'a').read_text(), 'before')

    def test_reconcile_finishes_an_old_journal_with_a_different_device(self):
        with mock.patch.object(h.apply_v2, 'checkpoint', side_effect=self.stop_at('after_rename')):
            with self.assertRaises(SystemExit):
                self.apply()
        journal = self.journal()
        info = self.target.stat()
        journal['target_identity'] = [info.st_dev + 1, info.st_ino]
        h.apply_v2.save(journal)
        self.assertEqual(self.collect()['state'], 'applied')
        self.assertEqual((self.target/'a').read_text(), 'after')

    def test_real_apfs_swap_preserves_original_inode_and_full_journal(self):
        self.assertEqual(subprocess.run(['/bin/df','-T','apfs',str(self.base)],capture_output=True).returncode,0)
        inode=(self.target/'a').stat().st_ino
        result,code=self.apply()
        self.assertEqual((code,result['state']),(0,'applied'))
        held=list((self.store.root/'raw'/self.job_id/'held').rglob('a'))
        self.assertEqual(len(held),1)
        self.assertEqual(held[0].stat().st_ino,inode)
        j=self.journal()
        self.assertEqual(j['file_count'],1)
        self.assertEqual(j['origin_state'],{'state':'review_ready','reason':'completed'})
        self.assertTrue(j['files'][0]['checked'])
        self.assertEqual(j['files'][0]['decision'],'match')
        self.assertTrue(all(s['done'] for s in j['files'][0]['steps']))

    def test_structure_rejected_before_any_write(self):
        self.make_job([dict(path='a',before=entry('before'),after=entry('after')),
                       dict(path='p/child',before=entry('x'),after=None),
                       dict(path='p',before=None,after=entry('file'))])
        result,code=self.apply()
        self.assertEqual(code,2)
        self.assertIn('구조 변경 미지원',result['reason'])
        self.assertEqual(result['state'],'review_ready')
        self.assertEqual((self.target/'a').read_text(),'before')

    def test_recover_cli_requires_one_direction(self):
        args=h.parse_args(['recover-apply',self.job_id,'--rollback','--request-id','r','--expect-revision','1'])
        self.assertTrue(args.rollback)
        for flags in ([],['--resume','--rollback']):
            with self.assertRaises(h.HarnessError):
                h.parse_args(['recover-apply',self.job_id,'--request-id','r','--expect-revision','1']+flags)

    def test_editor_save_before_swap_is_restored_and_preserved(self):
        def race(event,j=None,f=None,s=None):
            if event=='before_rename' and s['n']==1:
                p=self.target/'editor'; p.write_text('external'); os.replace(p,self.target/'a')
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=race):
            result,code=self.apply()
        self.assertEqual((code,result['state']),(4,'apply_interrupted'))
        self.assertEqual((self.target/'a').read_text(),'external')
        self.assertEqual(self.journal()['files'][0]['decision'],'conflict')

    def test_accepted_death_is_unstarted_and_releases_request(self):
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=SystemExit),self.assertRaises(SystemExit):
            self.apply()
        request=self.store.db.execute('SELECT request_id FROM requests').fetchone()[0]
        with mock.patch.object(h.lc,'alive',return_value=False):
            h.reconcile_stage(self.store,6,time.monotonic()+4)
        result=h.request_status(self.store,request)
        self.assertEqual(result['status'],'finished')
        self.assertFalse(result['result']['started'])
        self.assertEqual(self.store.get(self.job_id)['state'],'review_ready')
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM ops').fetchone()[0],0)

    def stop_at(self, event, ordinal=1, action=None):
        seen = []
        def stop(name,j=None,f=None,s=None):
            if name == event:
                seen.append(True)
                if len(seen) == ordinal:
                    if action:
                        action(j,f,s)
                    raise SystemExit('simulated process death')
        return stop

    def collect(self):
        with mock.patch.object(h.lc,'alive',return_value=False):
            h.reconcile_stage(self.store,6,time.monotonic()+4)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM ops').fetchone()[0],0)
        return self.store.get(self.job_id)

    def interrupted(self):
        self.store.patch(self.job_id,state='apply_interrupted')

    def test_every_forward_rename_death_and_before_compare(self):
        for event,n in [('after_rename',1),('after_rename',2),('before_compare',1),('decision',1)]:
            with self.subTest(event=event,n=n):
                self.job_id=uuid.uuid4().hex
                self.make_job([dict(path='a',before=entry('before'),after=entry('after'))])
                with mock.patch.object(h.apply_v2,'checkpoint',side_effect=self.stop_at(event,n)),self.assertRaises(SystemExit):
                    self.apply()
                self.assertEqual(self.collect()['state'],'applied')
                self.assertEqual((self.target/'a').read_text(),'after')
                self.assertEqual(self.journal()['files'][0]['decision'],'match')

    def test_displaced_inode_missing_at_crash_is_recorded_from_temp(self):
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=self.stop_at('after_rename')),self.assertRaises(SystemExit):
            self.apply()
        self.assertIsNone(self.journal()['files'][0]['displaced_inode'])
        self.assertEqual(self.collect()['state'],'applied')
        self.assertIsNotNone(self.journal()['files'][0]['displaced_inode'])

    def test_every_reverse_rename_death_keeps_direction_and_origin(self):
        for n in (1,2):
            with self.subTest(n=n):
                self.job_id=uuid.uuid4().hex
                self.make_job([dict(path='a',before=entry('before'),after=entry('after'))],
                              state='awaiting_continue',reason='partial')
                self.apply(partial=True,remaining='dropped',note='승인')
                lineage=self.journal()['lineage_id']
                self.interrupted()
                with mock.patch.object(h.apply_v2,'checkpoint',side_effect=self.stop_at('after_rename',n)),self.assertRaises(SystemExit):
                    self.recover('rollback')
                value=self.collect()
                self.assertEqual((value['state'],value['reason']),('awaiting_continue','partial'))
                self.assertEqual((self.target/'a').read_text(),'before')
                self.assertEqual(self.journal()['lineage_id'],lineage)
                self.assertEqual(self.journal()['direction'],'rollback')

    def test_conflict_compensation_death_does_not_swap_twice(self):
        def race(event,j=None,f=None,s=None):
            if event=='before_rename' and s['role']=='primary':
                (self.target/'a').write_text('external')
            if event=='after_rename' and s['role']=='compensate':
                raise SystemExit
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=race),self.assertRaises(SystemExit):
            self.apply()
        self.assertEqual((self.target/'a').read_text(),'external')
        self.assertEqual(self.collect()['state'],'apply_interrupted')
        self.assertEqual((self.target/'a').read_text(),'external')

    def test_reverse_conflict_compensation_death(self):
        self.apply(); self.interrupted()
        def race(event,j=None,f=None,s=None):
            if event=='before_rename' and s['role']=='primary':
                (self.target/'a').write_text('reverse external')
            if event=='after_rename' and s['role']=='compensate':
                raise SystemExit
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=race),self.assertRaises(SystemExit):
            self.recover('rollback')
        self.assertEqual(self.collect()['state'],'apply_interrupted')
        self.assertEqual((self.target/'a').read_text(),'reverse external')

    def test_editor_saves_again_during_compensation_preserves_both(self):
        def race(event,j=None,f=None,s=None):
            if event=='before_rename':
                if s['role']=='primary':
                    (self.target/'a').write_text('editor1')
                if s['role']=='compensate':
                    p=self.target/'save';p.write_text('editor2');os.replace(p,self.target/'a')
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=race):
            self.apply()
        self.assertEqual((self.target/'a').read_text(),'editor1')
        self.assertEqual(Path(self.journal()['files'][0]['held']).read_text(),'editor2')

    def test_external_save_erases_known_inode_is_unidentifiable(self):
        def erase(j,f,s):
            p=self.target/'save';p.write_text('editor');os.replace(p,self.target/'a')
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=self.stop_at('after_rename',action=erase)),self.assertRaises(SystemExit):
            self.apply()
        self.assertEqual(self.collect()['state'],'apply_interrupted')
        self.assertEqual(self.journal()['files'][0]['decision'],'unidentifiable')
        self.assertEqual((self.target/'a').read_text(),'editor')
        self.assertTrue(Path(self.journal()['files'][0]['source']).exists())

    def test_open_old_inode_write_after_match_is_preserved_without_recomparison(self):
        with open(self.target/'a','r+') as old:
            def late(event,j=None,f=None,s=None):
                if event=='decision':
                    old.seek(0);old.write('late old edit');old.truncate();old.flush()
                    raise SystemExit
            with mock.patch.object(h.apply_v2,'checkpoint',side_effect=late),self.assertRaises(SystemExit):
                self.apply()
            self.assertEqual(self.collect()['state'],'applied')
        self.assertEqual(Path(self.journal()['files'][0]['held']).read_text(),'late old edit')
        self.assertEqual(self.journal()['files'][0]['decision'],'match')

    def test_new_attempt_rechecks_owner_resolution_and_new_lineage_after_rollback(self):
        (self.target/'a').write_text('conflict')
        self.assertEqual(self.apply()[0]['state'],'apply_interrupted')
        first=self.journal()
        (self.target/'a').write_text('after')
        self.assertEqual(self.recover('forward')[0]['state'],'applied')
        second=self.journal()
        self.assertNotEqual(first['attempt'],second['attempt'])
        self.assertEqual(first['lineage_id'],second['lineage_id'])
        self.interrupted()
        self.assertEqual(self.recover('rollback')[0]['state'],'review_ready')
        self.assertEqual((self.target/'a').read_text(),'before')
        self.store.patch(self.job_id,state='awaiting_continue',reason='new result')
        self.apply(partial=True,remaining='dropped',note='승인')
        self.assertNotEqual(self.journal()['lineage_id'],first['lineage_id'])
        self.interrupted(); value,code=self.recover('rollback')
        self.assertEqual((code,value['state'],value['reason']),(0,'awaiting_continue','new result'))

    def test_all_before_with_conflict_stays_interrupted_until_new_attempt(self):
        def race(event,j=None,f=None,s=None):
            if event=='before_rename' and s['role']=='primary':
                (self.target/'a').write_text('external')
            if event=='checked':
                (self.target/'a').write_text('before')
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=race):
            value,code=self.apply()
        self.assertEqual((code,value['state']),(4,'apply_interrupted'))
        self.assertEqual((self.target/'a').read_text(),'before')
        value,code=self.recover('rollback')
        self.assertEqual((code,value['state']),(0,'review_ready'))

    def test_create_delete_mode_and_reverse_preserve_inodes(self):
        self.make_job([dict(path='a',before=entry('before'),after=None),
                       dict(path='nested/new',before=None,after=entry('new')),
                       dict(path='mode',before=entry('same'),after=entry('same',0o755))])
        original=(self.target/'a').stat().st_ino
        self.assertEqual(self.apply()[0]['state'],'applied')
        self.assertFalse((self.target/'a').exists())
        self.assertEqual((self.target/'mode').stat().st_mode & 0o777,0o755)
        self.assertIn(str(self.target/'nested'),self.journal()['created_parents'])
        self.interrupted()
        self.assertEqual(self.recover('rollback')[0]['state'],'review_ready')
        self.assertEqual((self.target/'a').stat().st_ino,original)
        self.assertFalse((self.target/'nested/new').exists())
        self.assertEqual((self.target/'mode').stat().st_mode & 0o777,0o644)

    def test_create_race_and_exclusive_failure_preserves_editor(self):
        self.make_job([dict(path='new',before=None,after=entry('new'))])
        def race(event,j=None,f=None,s=None):
            if event=='before_rename':
                (self.target/'new').write_text('editor')
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=race):
            value,code=self.apply()
        self.assertEqual((code,value['state']),(4,'apply_interrupted'))
        self.assertEqual((self.target/'new').read_text(),'editor')
        self.assertTrue(self.journal()['files'][0]['checked'])
        self.job_id=uuid.uuid4().hex
        self.make_job([dict(path='new2',before=None,after=entry('new'))])
        def moved_back(event,j=None,f=None,s=None):
            if event=='after_rename':
                (self.target/'new2').rename(f['source'])
                (self.target/'new2').write_text('editor')
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=moved_back):
            value,code=self.apply()
        self.assertEqual((code,value['state']),(4,'apply_interrupted'))
        f=self.journal()['files'][0]
        self.assertEqual(f['decision'],'unidentifiable')
        self.assertEqual(Path(f['source']).read_text(),'new')

    def test_delete_race_recreation_preserves_both_files(self):
        self.make_job([dict(path='a',before=entry('before'),after=None)])
        def race(event,j=None,f=None,s=None):
            if event=='before_rename' and s['role']=='primary':
                (self.target/'a').write_text('editor1')
            if event=='before_rename' and s['role']=='compensate':
                (self.target/'a').write_text('editor2')
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=race):
            value,code=self.apply()
        self.assertEqual((code,value['state']),(4,'apply_interrupted'))
        self.assertEqual((self.target/'a').read_text(),'editor2')
        self.assertEqual(Path(self.journal()['files'][0]['held']).read_text(),'editor1')

    def test_parent_swapped_for_outside_link_after_check_never_writes_outside(self):
        original=h.secure_parent
        for kind in ('create','modify','delete'):
            for direction in ('forward','rollback'):
                with self.subTest(kind=kind,direction=direction):
                    self.target=self.base/('target-%s-%s'%(kind,direction));self.target.mkdir()
                    outside=self.base/('outside-%s-%s'%(kind,direction));outside.mkdir()
                    self.job_id=uuid.uuid4().hex
                    before=None if kind=='create' else entry('before')
                    after=None if kind=='delete' else entry('after')
                    self.make_job([dict(path='sub/f',before=before,after=after)])
                    if direction=='rollback':
                        self.assertEqual(self.apply()[1],0);self.interrupted()
                    if kind!='create' or direction=='rollback':
                        (outside/'f').write_text('outside')
                    seen=set(outside.iterdir())
                    armed=[]
                    def arm(event,j=None,f=None,s=None):
                        armed.append(event=='before_rename')
                    @contextlib.contextmanager
                    def swap_after_open(root,rel,create=False):
                        with original(root,rel,create) as value:
                            if any(armed) and Path(root)==self.target/'sub':
                                armed.clear()
                                (self.target/'sub').rename(self.base/('moved-%s-%s'%(kind,direction)))
                                (self.target/'sub').symlink_to(outside,target_is_directory=True)
                            yield value
                    with mock.patch.object(h.apply_v2,'checkpoint',side_effect=arm),\
                            mock.patch.object(h,'secure_parent',swap_after_open):
                        value,code=self.apply() if direction=='forward' else self.recover('rollback')
                    self.assertEqual(code,4,value)
                    self.assertEqual(set(outside.iterdir()),seen)
                    if (outside/'f').exists():
                        self.assertEqual((outside/'f').read_text(),'outside')

    def test_missing_parent_replaced_by_outside_link_is_not_followed_when_created(self):
        outside=self.base/'outside';outside.mkdir()
        j=dict(created_parents=[],journal_path=str(self.base/'journal.json'))
        def swap(journal):
            (self.target/'d1').symlink_to(outside,target_is_directory=True)
        with mock.patch.object(h.apply_v2,'save',side_effect=swap),self.assertRaises(OSError):
            h.apply_v2.parents(j,self.target/'d1'/'d2'/'f')
        self.assertEqual(list(outside.iterdir()),[])

    def test_rename_failure_keeps_displaced_file_and_marks_checked(self):
        original=h.apply_v2.renameatx_np
        def fail(fromfd,a,tofd,b,op):
            if op=='EXCL':
                raise OSError('injected failure')
            return original(fromfd,a,tofd,b,op)
        with mock.patch.object(h.apply_v2,'renameatx_np',side_effect=fail):
            value,code=self.apply()
        self.assertEqual((code,value['state']),(4,'apply_interrupted'))
        f=self.journal()['files'][0]
        self.assertTrue(f['checked'])
        self.assertEqual(Path(f['source']).read_text(),'before')

    def test_parent_symlink_and_file_to_directory_are_rejected(self):
        self.make_job([dict(path='new/child',before=None,after=entry('new'))])
        (self.target/'new').symlink_to(self.base,target_is_directory=True)
        self.assertEqual(self.apply()[1],2)
        (self.target/'new').unlink();(self.target/'new').write_text('file')
        self.assertEqual(self.apply()[1],2)
        self.assertFalse((self.base/'child').exists())

    def test_journal_written_before_db_stage_death_is_still_unstarted(self):
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=self.stop_at('journal_written')),self.assertRaises(SystemExit):
            self.apply()
        request=self.store.db.execute('SELECT request_id FROM requests').fetchone()[0]
        self.assertEqual(self.collect()['state'],'review_ready')
        self.assertFalse(h.request_status(self.store,request)['result']['started'])
        self.assertEqual((self.target/'a').read_text(),'before')

    def test_completion_db_failure_leaves_durable_recoverable_op(self):
        original=self.store.patch
        def fail(job_id,**fields):
            if fields.get('state')=='applied':
                raise OSError('completion failure')
            return original(job_id,**fields)
        with mock.patch.object(self.store,'patch',side_effect=fail),self.assertRaises(OSError):
            self.apply()
        self.assertEqual(self.store.db.execute('SELECT status FROM requests').fetchone()[0],'running')
        self.assertEqual((self.target/'a').read_text(),'after')
        self.assertEqual(self.collect()['state'],'applied')

    def test_cross_volume_fallback_linked_worktree_exclude_and_status(self):
        repo=self.base/'repo';repo.mkdir()
        def git(*args):
            subprocess.run(['git','-C',str(repo),*args],check=True,capture_output=True)
        git('init');git('-c','user.name=fixture','-c','user.email=fixture@example.invalid','commit','--allow-empty','-m','fixture')
        work=self.base/'linked';git('worktree','add','--detach',str(work))
        self.target=work
        self.make_job([dict(path='a',before=entry('before'),after=entry('after'))])
        with mock.patch.object(h.apply_v2,'same_volume',return_value=False):
            result,code=self.apply()
        self.assertEqual(code,0)
        self.assertTrue(result['apply_result']['held_root'].startswith(str(work/'.harness-held')))
        path=subprocess.check_output(['git','-C',str(work),'rev-parse','--git-path','info/exclude'],text=True).strip()
        self.assertIn('.harness-held/',Path(path).read_text())
        self.assertNotIn('.harness-held',subprocess.check_output(['git','-C',str(work),'status','--porcelain'],text=True))
        self.target=work/'subproject';self.target.mkdir()
        self.job_id=uuid.uuid4().hex
        self.make_job([dict(path='a',before=entry('before'),after=entry('after'))])
        with mock.patch.object(h.apply_v2,'same_volume',return_value=False):
            result,code=self.apply()
        self.assertEqual(code,0)
        held=Path(result['apply_result']['held_root'])/'a'
        self.assertEqual(subprocess.run(['git','-C',str(work),'check-ignore','--quiet',str(held)]).returncode,0)

    def test_legacy_suspect_does_not_auto_finish(self):
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=self.stop_at('journaled')),self.assertRaises(SystemExit):
            self.apply()
        j=self.journal();j['legacy_suspect']=True;j['approved']=False;h.apply_v2.save(j)
        self.assertEqual(self.collect()['state'],'apply_interrupted')

    def test_real_process_exit_after_swap_collector_finishes(self):
        code = """import os,sys
import harness as h
h.lc.boot_id=lambda: 'fixture-boot'
def die(event,j=None,f=None,s=None):
    if event=='after_rename':
        os._exit(73)
h.apply_v2.checkpoint=die
store=h.Store()
h.apply_job(store,sys.argv[1],sys.argv[2],None,request_id='process-death')
"""
        child=subprocess.run([sys.executable,'-c',code,self.job_id,self.hash],
                             capture_output=True,text=True,timeout=15)
        self.assertEqual(child.returncode,73,child.stderr)
        h.reconcile_stage(self.store,6,time.monotonic()+4)
        self.assertEqual(self.store.get(self.job_id)['state'],'applied')
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM ops').fetchone()[0],0)

    def test_recover_after_accepted_crash_skips_unstarted_journal(self):
        (self.target/'a').write_text('conflict');self.apply()
        original=self.journal()
        (self.target/'a').write_text('after')
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=self.stop_at('accepted')),self.assertRaises(SystemExit):
            self.recover('forward')
        self.collect()
        value,code=self.recover('rollback')
        self.assertEqual((code,value['state']),(0,'review_ready'))
        self.assertEqual(self.journal()['lineage_id'],original['lineage_id'])

    def test_delete_editor_new_inode_is_restored(self):
        self.make_job([dict(path='a',before=entry('before'),after=None)])
        def race(event,j=None,f=None,s=None):
            if event=='before_rename' and s['role']=='primary':
                p=self.target/'save';p.write_text('external');os.replace(p,self.target/'a')
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=race):
            value,code=self.apply()
        self.assertEqual((code,value['state']),(4,'apply_interrupted'))
        self.assertEqual((self.target/'a').read_text(),'external')
        self.assertEqual(self.journal()['files'][0]['decision'],'conflict')

    def test_all_create_delete_rename_crashes_both_directions(self):
        for kind in ('create','delete'):
            for direction in ('forward','rollback'):
                for number in ((1,2) if kind=='delete' and direction=='rollback' else (1,)):
                    with self.subTest(kind=kind,direction=direction,number=number):
                        self.job_id=uuid.uuid4().hex
                        rel=uuid.uuid4().hex
                        before=entry('before') if kind=='delete' else None
                        after=entry('after') if kind=='create' else None
                        self.make_job([dict(path=rel,before=before,after=after)])
                        if direction=='rollback':
                            self.apply();self.interrupted()
                        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=self.stop_at('after_rename',number)),self.assertRaises(SystemExit):
                            self.apply() if direction=='forward' else self.recover('rollback')
                        state=self.collect()['state']
                        self.assertEqual(state,'applied' if direction=='forward' else 'review_ready')
                        self.assertEqual(h.current_entry(self.target,rel),after if direction=='forward' else before)

    def test_initial_journal_precedes_first_original_write_and_live_collector_skips(self):
        observed=[]
        def check(event,j=None,f=None,s=None):
            if event=='before_rename':
                row=self.store.db.execute('SELECT stage FROM apply_attempts WHERE attempt_id=?',(j['attempt'],)).fetchone()
                self.assertEqual(row[0],'journaled')
                disk=h.read_json(j['journal_path'])
                self.assertEqual(disk['file_count'],len(disk['files']))
                self.assertEqual(disk['files'][0]['steps'][-1]['done'],False)
                with mock.patch.object(h.lc,'alive',return_value=True):
                    h.reconcile_stage(self.store,6,time.monotonic()+4)
                self.assertEqual(h.request_status(self.store,j['request_id'])['status'],'running')
                observed.append(True)
        with mock.patch.object(h.apply_v2,'checkpoint',side_effect=check):
            self.apply()
        self.assertTrue(observed)

    def test_missing_or_symlink_target_after_crash_finishes_as_conflict(self):
        for replacement in ('missing','symlink','file'):
            with self.subTest(replacement=replacement):
                self.target=self.base/('target-'+replacement);self.target.mkdir()
                self.job_id=uuid.uuid4().hex
                self.make_job([dict(path='a',before=entry('before'),after=entry('after'))])
                with mock.patch.object(h.apply_v2,'checkpoint',side_effect=self.stop_at('after_rename')),self.assertRaises(SystemExit):
                    self.apply()
                moved=self.base/('moved-'+replacement);self.target.rename(moved)
                if replacement=='symlink':
                    self.target.symlink_to(moved,target_is_directory=True)
                elif replacement=='file':
                    self.target.write_text('external file')
                self.assertEqual(self.collect()['state'],'apply_interrupted')
                self.assertEqual((moved/'a').read_text(),'after')


if __name__=='__main__':
    unittest.main()
