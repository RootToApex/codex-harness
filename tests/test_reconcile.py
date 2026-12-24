"""Reconciler contracts; launchd and kernel probes are injected in unit tests."""
import contextlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

import harness as h


class FakeLaunchctl:
    def __init__(self):
        self.jobs = {}
        self.calls = []

    def __call__(self, *args, timeout=4):
        self.calls.append(args)
        code=0; stdout=''; stderr=''
        if args[0]=='list':
            if len(args)==1:
                stdout='PID\tStatus\tLabel\n'+''.join('-\t0\t'+label+'\n' for label in self.jobs)
            elif args[1] not in self.jobs:
                code=113
            elif self.jobs[args[1]].get('PID'):
                stdout='"PID" = %d;'%self.jobs[args[1]]['PID']
        elif args[0]=='remove':
            if self.jobs.pop(args[1],None) is None: code=113
        elif args[0]=='bootstrap':
            value=plistlib.loads(Path(args[2]).read_bytes())
            self.jobs[value['Label']]=dict(value, runs=1)
        elif args[0]=='submit':
            self.jobs[args[args.index('-l')+1]]=dict(KeepAlive=True,runs=1)
        elif args[0]!='kickstart':
            raise AssertionError(args)
        return subprocess.CompletedProcess(args,code,stdout,stderr)

    def exited(self, label, exit_code=0):
        job=self.jobs[label]
        job['LastExitStatus']=exit_code
        job.pop('PID',None)
        if job.get('KeepAlive'): job['runs']+=1


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / '.harness-tmp'
        scratch.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(prefix='reconcile-', dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        env = mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.root / 'state'), HARNESS_TMP_BASE=str(self.root))
        env.start(); self.addCleanup(env.stop)
        self.launchd=FakeLaunchctl()
        launch=mock.patch.object(h.coalition,'launchctl',side_effect=self.launchd)
        launch.start(); self.addCleanup(launch.stop)
        self.store = h.Store(); self.addCleanup(self.store.db.close)

    def job(self, name='job', state='failed'):
        raw = self.store.root / 'jobs' / name / 'run'
        raw.mkdir(parents=True)
        job = dict(job_id=name, state=state, created=time.time(), instruction_hash=name,
                   latest_run_id=name+'-run', supervisor=None, enqueue_seq=1,
                   instruction=dict(checks=[], acceptance_criteria=['criterion'], write_scope=[]),
                   responsible=dict(kind='owner', id=None, epoch=1, reason='handoff'),
                   target_dir=str(self.root), cleanup={'ok': False})
        self.store.put(job)
        self.store.put_run(dict(run_id=job['latest_run_id'], job_id=name, sequence=1,
                                artifact_dir=str(raw), usage={}))
        return self.store.get(name)

    def test_supervisor_registration_runs_once_for_initial_and_resume(self):
        for sequence in (1,2):
            with self.subTest(sequence=sequence):
                job=self.job('job%d'%sequence,state='queued')
                job['codex_command']=['fake']; job['supervisor_environment']={'PATH':'/usr/bin:/bin'}
                self.store.patch_run(job['latest_run_id'],sequence=sequence)
                h.spawn_supervisor(self.store,job)
                label=h.supervisor_label(job)
                registered=self.launchd.jobs[label]
                self.assertFalse(registered['KeepAlive'])
                self.assertTrue(registered['RunAtLoad'])
                self.assertIn('_supervise',registered['ProgramArguments'])
                self.assertIn(job['latest_run_id'],registered['ProgramArguments'])
                for exit_code in (0,1,0): self.launchd.exited(label,exit_code)
                self.assertEqual(registered['runs'],1)
                self.assertEqual(self.launchd.calls[-1][0],'bootstrap')
                self.assertEqual(self.launchd.calls[-1][1],'gui/%d'%os.getuid())

    def test_finished_planned_coalition_unregisters_before_release(self):
        job=self.job(state='closed'); label=h.supervisor_label(job)
        rid=h.plan_resource(self.store,job,job['latest_run_id'],'coalition',{'label':label})
        self.launchd.jobs[label]={'KeepAlive':True}
        h.reconcile_planned(self.store,rid,time.monotonic()+4)
        self.assertNotIn(label,self.launchd.jobs)
        self.assertEqual(self.store.db.execute('SELECT state FROM resources WHERE id=?',(rid,)).fetchone()[0],'released')

    def test_one_shot_registration_preserves_duplicate_and_retry_fences(self):
        job=self.job(state='queued')
        job.update(codex_command=['fake'],supervisor_environment={'PATH':'/usr/bin:/bin'})
        h.spawn_supervisor(self.store,job)
        label=h.supervisor_label(job)
        self.launchd.jobs[label]['PID']=123
        with mock.patch.object(h,'proc_identity',return_value={'pid':123}):
            h.spawn_supervisor(self.store,job)
        self.assertEqual(sum(c[0]=='bootstrap' for c in self.launchd.calls),1)
        self.launchd.exited(label,1)
        h.spawn_supervisor(self.store,job)
        self.assertEqual(sum(c[0]=='bootstrap' for c in self.launchd.calls),2)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM resources WHERE kind='coalition'").fetchone()[0],1)
        self.assertEqual(self.store.get('job')['latest_run_id'],job['latest_run_id'])

    def test_finished_and_stale_supervisors_return_without_execution(self):
        job=self.job(state='closed')
        with mock.patch.object(h,'execute') as execute, mock.patch.object(h.coalition,'identity') as identity:
            h.supervise(self.store,'job',job['latest_run_id'])
            self.store.patch('job',state='queued',latest_run_id='new-run')
            h.supervise(self.store,'job',job['latest_run_id'])
        execute.assert_not_called(); identity.assert_not_called()

    def test_old_planned_coalition_never_adopts_current_supervisor(self):
        job=self.job(state='running'); label=h.supervisor_label(job)
        rid=h.plan_resource(self.store,job,job['latest_run_id'],'coalition',{'label':label})
        self.store.patch('job',latest_run_id='new-run',supervisor={'pid':456})
        self.launchd.jobs[label]={'KeepAlive':True}
        with mock.patch.object(h,'same_process',return_value=True), \
             mock.patch.object(h.coalition,'identity',return_value={'coalition':456,'label':label}) as identity:
            h.reconcile_planned(self.store,rid,time.monotonic()+4)
        identity.assert_not_called()
        self.assertNotIn(label,self.launchd.jobs)

    def test_registration_sweep_covers_finished_released_and_untracked_runs(self):
        for state in ('applied','closed','cancelled','failed','review_ready','awaiting_input','awaiting_continue'):
            job=self.job(state,state=state); label=h.supervisor_label(job)
            rid=h.plan_resource(self.store,job,job['latest_run_id'],'coalition',{'label':label})
            h._reconciler.resource_state(self.store,rid,'released')
            self.launchd.jobs[label]={'KeepAlive':True}
        job=self.job('untracked',state='closed')
        self.launchd.jobs[h.supervisor_label(job)]={'KeepAlive':True}
        self.launchd.jobs['harness.unknown.run']={'KeepAlive':True}
        self.launchd.jobs['unrelated']={}
        h.reconcile_stage(self.store,4,time.monotonic()+4)
        self.assertEqual(set(self.launchd.jobs),{'harness.unknown.run','unrelated'})

    def test_registration_sweep_preserves_current_queued_and_running(self):
        for state in ('queued','running'):
            job=self.job(state,state=state); label=h.supervisor_label(job)
            old=state+'-old'
            self.store.put_run(dict(run_id=old,job_id=job['job_id'],sequence=0,artifact_dir=str(self.root)))
            self.launchd.jobs['harness.'+state+'.'+old]={'KeepAlive':True}
            self.launchd.jobs[label]={'PID':456,'KeepAlive':True}
        with mock.patch.object(h.coalition,'signal_members') as send, mock.patch.object(os,'kill') as kill:
            h.reconcile_stage(self.store,4,time.monotonic()+4)
        self.assertEqual(set(self.launchd.jobs),{'harness.queued.queued-run','harness.running.running-run'})
        send.assert_not_called(); kill.assert_not_called()

    def test_registration_sweep_waits_for_final_evidence_publication(self):
        job=self.job(state='cancelled'); label=h.supervisor_label(job)
        self.store.patch_run(job['latest_run_id'],supervisor={'pid':123})
        self.launchd.jobs[label]={'KeepAlive':False}
        with mock.patch.object(h,'same_process',return_value=True):
            h.reconcile_stage(self.store,4,time.monotonic()+4)
        self.assertIn(label,self.launchd.jobs)
        with mock.patch.object(h,'same_process',return_value=False):
            h.reconcile_stage(self.store,4,time.monotonic()+4)
        self.assertNotIn(label,self.launchd.jobs)

    def test_registration_remove_failure_retries_without_blocking_other_jobs(self):
        for name in ('a','b'):
            job=self.job(name,state='closed')
            self.launchd.jobs[h.supervisor_label(job)]={'KeepAlive':True}
        label='harness.a.a-run'
        def fail_one(*args,**kwargs):
            if args==('remove',label):
                return subprocess.CompletedProcess(args,1,'','injected remove failure')
            return self.launchd(*args,**kwargs)
        with mock.patch.object(h.coalition,'launchctl',side_effect=fail_one):
            h.reconcile_stage(self.store,4,time.monotonic()+4)
        self.assertEqual(set(self.launchd.jobs),{label})
        self.assertIn('injected',self.store.db.execute('SELECT error FROM reconcile_failures WHERE item=?',(label,)).fetchone()[0])
        h.reconcile_stage(self.store,4,time.monotonic()+4)
        self.assertFalse(self.launchd.jobs)
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM reconcile_failures WHERE item=?',(label,)).fetchone())

    def test_coalition_reap_keeps_term_kill_and_unregister_contract(self):
        record=dict(host='host',boot='boot',coalition=42,label='label')
        self.launchd.jobs['label']={'KeepAlive':True}
        with mock.patch.object(h.coalition,'current',return_value=True), \
             mock.patch.object(h.coalition,'members',side_effect=[[123],[123],[],[]]), \
             mock.patch.object(h.coalition,'signal_members') as send:
            self.assertFalse(h.coalition.reap(record,'term'))
            self.assertFalse(h.coalition.reap(record,'kill'))
            self.assertTrue(h.coalition.reap(record,'kill'))
        self.assertEqual([c.args[1] for c in send.call_args_list],[signal.SIGTERM,signal.SIGKILL])
        self.assertNotIn('label',self.launchd.jobs)

    def test_cycle_all_stages_alarm_and_nonblocking_lock(self):
        with mock.patch.object(h, 'reconcile_stage', return_value=[]) as stage, \
             mock.patch.object(h.signal, 'alarm', wraps=h.signal.alarm) as alarm:
            result = h.reconcile(self.store)
        self.assertEqual(result['visited'], list(range(1,9)))
        self.assertEqual([c.args[1] for c in stage.call_args_list], list(range(1,9)))
        alarm.assert_not_called()
        with h.file_lock(self.store.root/'reconcile.lock'):
            with mock.patch.object(h, 'reconcile_stage') as stage:
                self.assertTrue(h.reconcile(self.store)['busy'])
                stage.assert_not_called()

    def watchdog_process(self, mode):
        code = textwrap.dedent('''
            import ctypes
            import signal
            import sys
            import threading
            import time
            from unittest import mock
            import harness as h
            from tests import launchctl_fixture

            r = h._reconciler
            r.RECONCILE_HARD_TIMEOUT = 0.25
            h.reconcile_stage = mock.Mock(return_value=[])
            ready = threading.Event()
            def waiting_thread():
                ready.set()
                threading.Event().wait()
            def native_stall():
                signal.setitimer(signal.ITIMER_REAL, 0)
                threading.Thread(target=waiting_thread, daemon=True).start()
                ready.wait()
                # PyDLL keeps the GIL: a Python watchdog thread cannot run here.
                ctypes.PyDLL(None).sleep(30)
            def stalled_stage(*args):
                native_stall()
            def stalled_initialize(self):
                native_stall()
            def stalled_close():
                native_stall()
            mode = sys.argv[1]
            if mode in ('stage', 'direct'):
                h.reconcile_stage = stalled_stage
            elif mode == 'initialize':
                h.Store._initialize = stalled_initialize
            elif mode == 'close':
                original_store = h.Store
                class ClosingStore(original_store):
                    def __init__(self):
                        super().__init__()
                        self.db = mock.Mock(wraps=self.db)
                        self.db.close.side_effect = stalled_close
                h.Store = ClosingStore
            elif mode == 'normal':
                assert h.main(['reconcile']) == 0
                time.sleep(0.4)
                store = h.Store()
                original_handler = signal.getsignal(signal.SIGALRM)
                for _ in range(2):
                    assert h.reconcile(store)['visited'] == list(range(1,9))
                    assert signal.getsignal(signal.SIGALRM) == original_handler
                    time.sleep(0.4)
                with h.file_lock(store.root/'reconcile.lock'):
                    assert h.reconcile(store) == {'busy':True, 'visited':[]}
                time.sleep(0.4)
                try:
                    with r.reconcile_watchdog(store.root):
                        raise RuntimeError('injected')
                except RuntimeError:
                    pass
                time.sleep(0.4)
                store.db.close()
                sys.exit(0)
            if mode == 'direct':
                h.reconcile(h.Store())
                sys.exit(0)
            sys.exit(h.main(['reconcile']))
        ''')
        return subprocess.run([sys.executable, '-c', code, mode],
                              cwd=Path(__file__).resolve().parents[1],
                              capture_output=True, text=True, timeout=8)

    def test_watchdog_exits_native_stall_dumps_all_threads_and_releases_lock(self):
        trace = self.store.root/'reconcile-timeout.log'
        trace.write_text('previous timeout\n')
        for mode in ('stage', 'direct'):
            with self.subTest(mode=mode):
                before = trace.read_text()
                result = self.watchdog_process(mode)
                self.assertEqual(result.returncode, 1, result.stderr)
                stacks = trace.read_text()
                self.assertTrue(stacks.startswith(before))
                new_stacks = stacks[len(before):]
                self.assertIn('Timeout (', new_stacks)
                self.assertIn('stalled_stage', new_stacks)
                self.assertIn('waiting_thread', new_stacks)
                with mock.patch.object(h, 'reconcile_stage', return_value=[]):
                    self.assertEqual(h.reconcile(self.store)['visited'], list(range(1,9)))

    def test_cli_watchdog_covers_store_initialization_and_close(self):
        for mode in ('initialize', 'close'):
            with self.subTest(mode=mode):
                result = self.watchdog_process(mode)
                self.assertEqual(result.returncode, 1, result.stderr)
                stacks = (self.store.root/'reconcile-timeout.log').read_text()
                self.assertIn('stalled_' + mode, stacks)
                self.assertIn('waiting_thread', stacks)

    def test_watchdog_disarms_after_success_busy_and_exception(self):
        result = self.watchdog_process('normal')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.store.root/'reconcile-timeout.log').read_text(), '')

    def test_cursor_advances_failed_item_and_three_failures_visible(self):
        for name in ('a','b','c'):
            self.job(name)
        seen=[]
        def attempt(key, deadline):
            seen.append(key)
            raise TimeoutError('budget')
        for _ in range(3):
            h.reconcile_items(self.store, 4, ['a','b','c'], attempt, time.monotonic()+2)
        self.assertEqual(seen, ['a','b','c']*3)
        self.assertEqual(self.store.db.execute('SELECT item FROM reconcile_cursor WHERE stage=4').fetchone()[0], 'c')
        self.assertIn('정리 실패', h.summary(self.store, self.store.get('a'))['cleanup']['reason'])
        # An interrupted first item still moves the durable cursor.
        def interrupt(key, deadline):
            seen.append(key); raise h.ReconcileBudget()
        h.reconcile_items(self.store, 4, ['a','b','c'], interrupt, time.monotonic()+2)
        self.assertEqual(self.store.db.execute('SELECT item FROM reconcile_cursor WHERE stage=4').fetchone()[0], 'a')
        h.reconcile_items(self.store, 4, ['a','b','c'], interrupt, time.monotonic()+2)
        self.assertEqual(seen[-2:], ['a','b'])

    def test_identical_cleanup_failures_do_not_change_revision(self):
        job = self.job(state='closed')
        path = self.root / 'temp'
        path.mkdir()
        ident = h.folder_identity(path)
        rid = h.plan_resource(self.store, job, job['latest_run_id'], 'temporary', ident)
        h.activate_resource(self.store, rid, ident)
        with mock.patch.object(h._reconciler, 'remove_tree_incremental',
                               side_effect=OSError('still failing')):
            for _ in range(3):
                self.assertEqual(h.reconcile(self.store)['errors'], {})
            before = self.store.get('job')
            self.assertIn('still failing', before['cleanup']['reason'])
            for _ in range(3):
                self.assertEqual(h.reconcile(self.store)['errors'], {})
                self.assertEqual(self.store.get('job')['revision'], before['revision'])
        row = self.store.db.execute(
            'SELECT failures FROM reconcile_failures WHERE stage=4 AND item=?', (rid,)).fetchone()
        self.assertEqual(row, (6,))

    def test_external_command_timeout_is_remaining_budget(self):
        with mock.patch.object(h.subprocess, 'run') as run:
            with h.reconcile_budget(time.monotonic()+0.3):
                h.git(self.root, 'status', check=False)
            self.assertGreater(run.call_args.kwargs['timeout'], 0)
            self.assertLessEqual(run.call_args.kwargs['timeout'], 0.3)

    def test_planned_tmp_precedes_mkdir_and_identifies_crash_window(self):
        job=self.job()
        original=Path.mkdir
        def mkdir(path, *args, **kwargs):
            if path.name.startswith('codex-harness-'):
                rows=self.store.db.execute("SELECT state,identity FROM resources WHERE kind='temporary'").fetchall()
                self.assertEqual(len(rows),1); self.assertEqual(rows[0][0],'planned')
                self.assertEqual(json.loads(rows[0][1])['path'],str(path))
                original(path,*args,**kwargs)
                raise SystemExit('crash before identity')
            return original(path,*args,**kwargs)
        with mock.patch.object(Path,'mkdir',mkdir), self.assertRaises(SystemExit):
            h.allocate_run_tmp(self.store,job,self.store.run(job['latest_run_id']),'worker')
        row=self.store.db.execute('SELECT id FROM resources').fetchone()
        h.reconcile_planned(self.store,row[0],time.monotonic()+4)
        state,identity=self.store.db.execute('SELECT state,identity FROM resources').fetchone()
        self.assertEqual(state,'live'); self.assertIn('inode',json.loads(identity))

    def test_evidence_copy_precedes_cleanup_and_hash_failure_retains(self):
        job=self.job()
        tmp=h.allocate_run_tmp(self.store,job,self.store.run(job['latest_run_id']),'check-0')
        (tmp/'check-0.stdout').write_text('durable evidence')
        rid=self.store.db.execute("SELECT id FROM resources WHERE kind='temporary'").fetchone()[0]
        with mock.patch.object(h,'atomic_bytes',side_effect=OSError('copy failed')):
            with self.assertRaises(OSError):
                h.reconcile_resource(self.store,rid,time.monotonic()+4)
        self.assertTrue(tmp.exists())
        h.reconcile_resource(self.store,rid,time.monotonic()+4)
        raw=Path(self.store.run(job['latest_run_id'])['artifact_dir'])
        self.assertEqual((raw/'check-0.stdout').read_text(),'durable evidence')
        self.assertFalse(tmp.exists()); self.assertTrue(raw.exists())

    def test_worker_temp_cannot_replace_check_output(self):
        job = self.job()
        run = self.store.run(job['latest_run_id'])
        raw = Path(run['artifact_dir'])
        check = raw / 'check-0.stdout'
        check.write_text('original')
        h.write_manifest(raw, run)
        temp = h.allocate_run_tmp(self.store, job, run, 'worker')
        (temp / check.name).write_text('worker file')
        (temp / 'check-1.stdout').write_text('worker file without a collision')
        rid = self.store.run(run['run_id'])['temporary_dirs'][-1]['resource_id']
        h.reconcile_resource(self.store, rid, time.monotonic() + 4)
        self.assertEqual(check.read_text(), 'original')
        self.assertFalse((raw / 'check-1.stdout').exists())
        self.assertFalse(temp.exists())
        h.verify_manifest(raw)

    def test_check_temp_recovers_only_its_outputs_and_preserves_raw_collision(self):
        job = self.job()
        run = self.store.run(job['latest_run_id'])
        raw = Path(run['artifact_dir'])
        (raw / 'check-0.stdout').write_text('original')
        temp = h.allocate_run_tmp(self.store, job, run, 'check-0')
        for name in ('check-0.stdout', 'check-0.diagnostic.stderr', 'check-1.stdout', 'other.stderr'):
            (temp / name).write_text(name)
        rid = self.store.run(run['run_id'])['temporary_dirs'][-1]['resource_id']
        h.reconcile_resource(self.store, rid, time.monotonic() + 4)
        self.assertEqual((raw / 'check-0.stdout').read_text(), 'original')
        self.assertEqual((raw / ('evidence-' + rid) / 'check-0.stdout').read_text(), 'check-0.stdout')
        self.assertEqual((raw / 'check-0.diagnostic.stderr').read_text(), 'check-0.diagnostic.stderr')
        self.assertFalse((raw / 'check-1.stdout').exists())
        self.assertFalse((raw / 'other.stderr').exists())

    def test_reboot_coalition_never_signals(self):
        import coalition
        identity=dict(host=coalition.host(),boot='previous-boot',coalition=12,label='harness.job.run')
        with mock.patch.object(coalition.lc,'boot_id',return_value='current-boot'), mock.patch.object(coalition,'members') as members, mock.patch.object(os,'kill') as kill:
            self.assertTrue(coalition.reap(identity, 'term'))
            members.assert_not_called(); kill.assert_not_called()

    def test_dead_running_term_then_kill_before_verdict_and_slot_release(self):
        job=self.job(state='running')
        ident=dict(host=h.coalition.host(),boot='boot',coalition=42,label='label')
        h.plan_resource(self.store,job,job['latest_run_id'],'coalition',ident,resource_id='coalition')
        h.activate_resource(self.store,'coalition',ident)
        with mock.patch.object(h.coalition,'reap',side_effect=[False,True]) as reap:
            h.reconcile_running(self.store,job['job_id'],time.monotonic()+4)
            self.assertEqual(self.store.get(job['job_id'])['state'],'running')
            h.reconcile_running(self.store,job['job_id'],time.monotonic()+4)
        self.assertEqual([c.args[1] for c in reap.call_args_list],['term','kill'])
        self.assertEqual(self.store.get(job['job_id'])['state'],'failed')

    def test_queued_restart_preserves_sequence_and_resume_folder(self):
        job=self.job(state='queued')
        tree=self.root/'resume'; tree.mkdir()
        self.store.patch(job['job_id'],work_dir=str(tree),checkpoint_hash='hash',thread_id='thread')
        with mock.patch.object(h,'launched_pid',return_value=None), mock.patch.object(h,'spawn_supervisor') as spawn:
            h.reconcile_queued(self.store,job['job_id'],time.monotonic()+4)
            spawn.assert_called_once()
        self.assertEqual(self.store.get(job['job_id'])['enqueue_seq'],1)
        with mock.patch.object(h,'launched_pid',return_value=None), mock.patch.object(h,'spawn_supervisor',side_effect=OSError('launchd unavailable')):
            h.reconcile_queued(self.store,job['job_id'],time.monotonic()+4)
        self.assertEqual(self.store.get(job['job_id'])['state'],'awaiting_continue')
        self.assertTrue(tree.exists())

    def test_incremental_delete_does_not_follow_links(self):
        tree=self.root/'tree'; tree.mkdir()
        keep=self.root/'keep'; keep.write_text('keep')
        for i in range(100): (tree/str(i)).write_text('x')
        (tree/'link').symlink_to(keep)
        with self.assertRaises(h.ReconcileBudget): h.remove_tree_incremental(tree,time.monotonic()-1)
        self.assertTrue(tree.exists())
        h.remove_tree_incremental(tree,time.monotonic()+4)
        self.assertFalse(tree.exists()); self.assertEqual(keep.read_text(),'keep')

    def test_worktree_resource_cannot_bypass_preservation(self):
        job=self.job()
        tree=self.root/'unpreserved'; tree.mkdir(); (tree/'only-copy').write_text('must survive')
        ident=dict(path=str(tree),git_root=str(self.root))
        rid=h.plan_resource(self.store,job,job['latest_run_id'],'worktree',ident)
        h.activate_resource(self.store,rid,ident)
        with mock.patch.object(h,'git') as git, self.assertRaises(OSError):
            h.reconcile_resource(self.store,rid,time.monotonic()+4)
        git.assert_not_called(); self.assertTrue((tree/'only-copy').exists())

    def test_recovery_execution_errors_precede_valid_completed_report(self):
        from tests.test_lifecycle_v2 import report
        for name,fields,stdout,expected in (
            ('exit',dict(exit_code=1),'{"type":"turn.completed"}\n','execution_error'),
            ('json',{},'{"type":"turn.completed"}\ninvalid\n','jsonl_format_error'),
            ('thread',dict(sequence=2),'{"type":"thread.started","thread_id":"different"}\n{"type":"turn.completed"}\n','thread_mismatch'),
            ('timeout',dict(stop_reason='total_timeout'),'{"type":"turn.completed"}\n','total_timeout')):
            with self.subTest(name=name):
                job=self.job(name,state='running')
                self.store.patch(name,thread_id='original')
                self.store.patch_run(job['latest_run_id'],**fields)
                raw=Path(self.store.run(job['latest_run_id'])['artifact_dir'])
                h.save_json(raw/'report.json',report())
                (raw/'stdout.jsonl').write_text(stdout)
                h.reconcile_running(self.store,name,time.monotonic()+4)
                current=self.store.get(name)
                self.assertEqual(current['state'],'failed')
                self.assertEqual(current['reason'],expected)

    def test_stalled_first_stage_and_remote_do_not_skip_local_stages(self):
        visited=[]
        def stage(store, number, deadline):
            visited.append(number)
            if number==1: time.sleep(4.2)
            if number==8: raise subprocess.TimeoutExpired('ssh-placeholder',20)
        with mock.patch.object(h,'reconcile_stage',side_effect=stage):
            result=h.reconcile(self.store)
        self.assertEqual(visited,list(range(1,9)))
        self.assertIn(1,result['errors']); self.assertIn(8,result['errors'])

    def test_whole_cycle_deadline_preserves_visits(self):
        def stage(store,number,deadline):
            if number==1: raise h.ReconcileBudget('50 second alarm')
        with mock.patch.object(h,'reconcile_stage',side_effect=stage):
            result=h.reconcile(self.store)
        self.assertEqual(result['visited'],list(range(1,9)))
        self.assertEqual(result['errors'][1],'50 second alarm')

    def test_guard_excludes_self_and_supervisor_for_both_signals(self):
        import coalition
        record={'coalition':1}
        self_pid=os.getpid(); supervisor=999
        with mock.patch.object(coalition,'members',side_effect=[[self_pid,supervisor,123],[self_pid,supervisor]]) as members, \
             mock.patch.object(coalition,'signal_members') as send, mock.patch.object(coalition.time,'sleep') as sleep:
            coalition.guard_reap(record,supervisor)
        self.assertEqual([c.args[1] for c in send.call_args_list],[signal.SIGTERM,signal.SIGKILL])
        for call in send.call_args_list:self.assertEqual(call.args[2],{self_pid,supervisor})
        sleep.assert_called_once_with(2)

    def test_term_and_kill_never_happen_in_same_collector_cycle(self):
        job=self.job(state='running')
        ident=dict(host=h.coalition.host(),boot='boot',coalition=42,label='label')
        rid=h.plan_resource(self.store,job,job['latest_run_id'],'coalition',ident)
        h.activate_resource(self.store,rid,ident)
        with mock.patch.object(h.coalition,'reap',return_value=False) as reap, \
             mock.patch.object(h.lc,'reconcile',return_value={}):
            h.reconcile(self.store)
            self.assertEqual(reap.call_count,1)
            self.assertEqual(reap.call_args.args[1],'term')
            h.reconcile(self.store)
            self.assertEqual(reap.call_count,2)
            self.assertEqual(reap.call_args.args[1],'kill')

    def test_completed_open_job_delete_failure_retries_other_resources(self):
        job=self.job(state='review_ready')
        run=self.store.run(job['latest_run_id'])
        first=h.allocate_run_tmp(self.store,job,run,'check-0')
        second=h.allocate_run_tmp(self.store,job,run,'worker')
        remove=h.remove_tree_incremental
        import reconcile as r
        def fail_one(path,deadline):
            if path==first: raise PermissionError('unlink denied')
            return remove(path,deadline)
        with mock.patch.object(r,'remove_tree_incremental',side_effect=fail_one):
            for _ in range(3): h.reconcile(self.store)
        self.assertTrue(first.exists()); self.assertFalse(second.exists())
        self.assertIn('정리 실패',h.summary(self.store,self.store.get('job'))['cleanup']['reason'])
        h.reconcile(self.store)
        self.assertFalse(first.exists())
        self.assertTrue(self.store.get('job')['cleanup']['ok'])

    def test_retained_workspace_transfers_and_survives_queued_running(self):
        job=self.job(state='queued'); owner=self.root/'owner';owner.mkdir();tree=owner/'tree';tree.mkdir()
        self.store.patch('job',work_dir=str(tree),checkpoint_hash='checkpoint',thread_id='thread')
        rid=h.plan_resource(self.store,job,job['latest_run_id'],'workspace',h.folder_identity(owner))
        h.activate_resource(self.store,rid,h.folder_identity(owner))
        self.store.db.execute("UPDATE resources SET state='retained_for_resume' WHERE id=?",(rid,))
        for state in ('queued','running','awaiting_input','awaiting_continue'):
            self.store.patch('job',state=state)
            h.reconcile_resource(self.store,rid,time.monotonic()+4)
            self.assertTrue(tree.exists())
        value=h.summary(self.store,self.store.get('job'))['resources'][0]
        self.assertEqual(value['release_when'],'처분되면 삭제')
        self.assertEqual(value['responsible']['kind'],'owner')

    def test_retries_workspace_identity_errors_with_old_and_new_records(self):
        cases = ('old', 'new', 'missing', 'replaced')
        ids = {}
        for name in cases:
            job = self.job(name, state='review_ready' if name == 'old' else 'closed')
            path = self.root / name
            path.mkdir()
            info = path.stat()
            identity = (h.folder_identity(path) if name == 'new' else
                        dict(path=str(path), device=info.st_dev + 1, inode=info.st_ino))
            self.store.patch(name, work_dir=str(path/'tree'))
            rid = h.plan_resource(self.store, job, job['latest_run_id'], 'workspace', identity)
            ids[name] = rid
            self.store.db.execute("UPDATE resources SET state='error',error=? WHERE id=?",
                                  ('자원 폴더 식별 불일치', rid))
            self.store.db.execute('INSERT INTO reconcile_failures VALUES(4,?,3,?)',
                                  (rid, '자원 폴더 식별 불일치'))
            if name == 'missing':
                path.rmdir()
            if name == 'replaced':
                path.rename(self.root/'original-workspace')
                path.mkdir()
        with mock.patch.object(h._reconciler, 'verify_workspace_evidence'):
            h.reconcile_stage(self.store, 4, time.monotonic()+4)
        for name in cases:
            with self.subTest(name=name):
                replaced = name == 'replaced'
                state, error = self.store.db.execute(
                    'SELECT state,error FROM resources WHERE id=?', (ids[name],)).fetchone()
                failure = self.store.db.execute(
                    'SELECT failures FROM reconcile_failures WHERE stage=4 AND item=?', (ids[name],)).fetchone()
                self.assertEqual((state, error), ('error', '자원 폴더 식별 불일치') if replaced else ('released', None))
                self.assertEqual(failure, (4,) if replaced else None)
                self.assertEqual((self.root/name).exists(), replaced)
        self.assertEqual(self.store.get('old')['state'], 'review_ready')

    def test_missing_worktree_folder_releases_only_owned_registration(self):
        job=self.job(); path=self.root/'missing'
        ident=dict(path=str(path),git_root=str(self.root))
        rid=h.plan_resource(self.store,job,job['latest_run_id'],'worktree',ident)
        h.activate_resource(self.store,rid,ident)
        common = self.root / '.git'
        registration = common / 'worktrees' / 'missing'
        registration.mkdir(parents=True)
        (registration / 'gitdir').write_bytes(os.fsencode(path / '.git') + b'\n')
        listed = subprocess.CompletedProcess([],0,b'worktree '+os.fsencode(path)+b'\0\0worktree /unrelated\0',b'')
        common_dir = subprocess.CompletedProcess([],0,os.fsencode(common)+b'\n',b'')
        with mock.patch.object(h,'git',side_effect=[listed, common_dir]) as git:
            h.reconcile_resource(self.store,rid,time.monotonic()+4)
        self.assertEqual(git.call_args_list, [
            mock.call(self.root,'worktree','list','--porcelain','-z'),
            mock.call(self.root,'rev-parse','--path-format=absolute','--git-common-dir'),
        ])
        self.assertFalse(registration.exists())
        self.assertEqual(self.store.db.execute('SELECT state FROM resources WHERE id=?',(rid,)).fetchone()[0],'released')

    def test_half_deleted_worktree_and_workspace_errors_clear_in_stage_four(self):
        job = self.job(state='cancelled')
        owner = self.root / 'job-folder'
        tree = owner / 'tree'
        tree.mkdir(parents=True)
        (tree / 'residue').write_text('leftover')
        raw = Path(self.store.run(job['latest_run_id'])['artifact_dir'])
        bundle = raw / 'changes.json'
        h.save_json(bundle, {})
        h.write_manifest(raw, {})
        self.store.patch('job', work_dir=str(tree), git_root=str(self.root),
                         preservation={'ok': True}, bundle_path=str(bundle),
                         change_hash=h.digest(h.canonical({})))
        common = self.root / '.git'
        registration = common / 'worktrees' / 'tree'
        registration.mkdir(parents=True)
        (registration / 'gitdir').write_bytes(os.fsencode(tree / '.git') + b'\n')
        other = common / 'worktrees' / 'tree-other'
        other.mkdir()
        other_gitdir = os.fsencode(owner / 'tree-other' / '.git') + b'\n'
        (other / 'gitdir').write_bytes(other_gitdir)
        outside = self.root / 'outside-registration'
        outside.mkdir()
        (outside / 'gitdir').write_bytes((registration / 'gitdir').read_bytes())
        alias = common / 'worktrees' / 'alias'
        alias.symlink_to(outside, target_is_directory=True)
        for kind, ident in (('workspace', h.folder_identity(owner)),
                            ('worktree', dict(path=str(tree), git_root=str(self.root)))):
            h.plan_resource(self.store, job, job['latest_run_id'], kind, ident, resource_id=kind)
            self.store.db.execute("UPDATE resources SET state='error',error='git failure' WHERE id=?", (kind,))
            self.store.db.execute('INSERT INTO reconcile_failures VALUES(4,?,3,?)', (kind, 'git failure'))

        def git(root, *args):
            if args == ('worktree','list','--porcelain','-z'):
                stdout = b'worktree '+os.fsencode(tree)+b'\0' if registration.exists() else b''
            elif args[:2] == ('worktree','remove'):
                raise h.HarnessError('git 실패: 작업 폴더에 .git이 없음')
            else:
                self.assertEqual(args, ('rev-parse','--path-format=absolute','--git-common-dir'))
                stdout = os.fsencode(common)+b'\n'
            return subprocess.CompletedProcess([], 0, stdout, b'')

        with mock.patch.object(h, 'git', side_effect=git):
            h.reconcile_stage(self.store, 4, time.monotonic()+4)

        for kind in ('workspace', 'worktree'):
            res = h._reconciler.resource(self.store, kind)
            self.assertEqual((res['state'], res['error']), ('released', None))
        self.assertFalse(self.store.db.execute('SELECT 1 FROM reconcile_failures').fetchone())
        self.assertEqual(self.store.get('job')['cleanup'], {'ok': True, 'retained': False})
        self.assertFalse(owner.exists())
        self.assertFalse(registration.exists())
        self.assertEqual((other / 'gitdir').read_bytes(), other_gitdir)
        self.assertTrue(alias.is_symlink())
        self.assertTrue((outside / 'gitdir').is_file())

    def test_deleted_repository_releases_worktree_without_touching_its_path(self):
        job = self.job()
        path = self.root/'still-present'
        path.mkdir()
        ident = dict(path=str(path), git_root=str(self.root/'missing-repository'))
        rid = h.plan_resource(self.store, job, job['latest_run_id'], 'worktree', ident)
        h.activate_resource(self.store, rid, ident)
        with mock.patch.object(h, 'git') as git:
            h.reconcile_stage(self.store, 4, time.monotonic()+4)
        git.assert_not_called()
        self.assertTrue(path.is_dir())
        self.assertEqual(h._reconciler.resource(self.store, rid)['state'], 'released')

    def test_removed_git_directory_releases_workspace_and_worktree_in_one_stage(self):
        job = self.job(state='closed')
        repo = self.root / 'repo'
        repo.mkdir()
        h.git(repo, 'init', '-q')
        h.git(repo, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
              'commit', '--allow-empty', '-m', 'fixture')
        owner = self.root / 'job-folder'
        owner.mkdir()
        tree = owner / 'tree'
        h.git(repo, 'worktree', 'add', '--detach', '--no-checkout', str(tree), 'HEAD')
        h.save_json(owner / 'owner.json', {'job_id': job['job_id']})
        raw = Path(self.store.run(job['latest_run_id'])['artifact_dir'])
        bundle = raw / 'changes.json'
        h.save_json(bundle, {})
        h.write_manifest(raw, {})
        self.store.patch(job['job_id'], work_dir=str(tree), git_root=str(repo),
                         preservation={'ok': True}, bundle_path=str(bundle),
                         change_hash=h.digest(h.canonical({})))
        for kind, ident in (('worktree', dict(path=str(tree), git_root=str(repo))),
                            ('workspace', h.folder_identity(owner))):
            h.plan_resource(self.store, job, job['latest_run_id'], kind, ident, resource_id=kind)
            self.store.db.execute("UPDATE resources SET state='error',error='git failure' WHERE id=?", (kind,))
            self.store.db.execute('INSERT INTO reconcile_failures VALUES(4,?,3,?)', (kind, 'git failure'))
        shutil.rmtree(repo / '.git')
        shutil.rmtree(tree)

        # 저장소가 아닌 폴더에서 git 을 부르면 실패한다. 상위 폴더가 git 저장소인
        # 환경에서도 같은 결과가 나오도록 실패를 고정한다.
        with mock.patch.object(h, 'git', side_effect=h.HarnessError('git 실패: 저장소 아님')):
            h.reconcile_stage(self.store, 4, time.monotonic()+4)

        for kind in ('worktree', 'workspace'):
            res = h._reconciler.resource(self.store, kind)
            self.assertEqual((res['state'], res['error']), ('released', None))
        self.assertFalse(owner.exists())
        self.assertTrue(repo.is_dir())
        self.assertEqual(self.store.get(job['job_id'])['cleanup'], {'ok': True, 'retained': False})
        self.assertFalse(self.store.db.execute('SELECT 1 FROM reconcile_failures').fetchone())

    def test_existing_repository_git_failure_still_retries(self):
        h.git(self.root, 'init', '-q')
        job = self.job()
        ident = dict(path=str(self.root/'missing-worktree'), git_root=str(self.root))
        rid = h.plan_resource(self.store, job, job['latest_run_id'], 'worktree', ident)
        h.activate_resource(self.store, rid, ident)
        with mock.patch.object(h, 'git', side_effect=h.HarnessError('git failure')):
            for _ in range(3):
                h.reconcile_stage(self.store, 4, time.monotonic()+4)
        res = h._reconciler.resource(self.store, rid)
        self.assertEqual((res['state'], res['error']), ('error', 'git failure'))

    def test_old_host_resources_retire_in_regular_cycle_without_local_cleanup(self):
        from tools import status_line
        job = self.job(state='review_ready')
        run_id = job['latest_run_id']
        error = 'foreign-host coalition'
        identity = dict(host='old-host', boot='old-boot', coalition=42,
                        label='harness.'+job['job_id']+'.'+run_id)
        foreign_label = identity['label']
        self.launchd.jobs[foreign_label] = {}
        self.store.patch_run(run_id, coalition=identity)
        folder = self.root/'same-path'
        folder.mkdir()
        for kind in ('coalition', 'temporary', 'workspace', 'worktree', 'supervisor',
                     'watcher', 'worker', 'check_copy', 'check', 'diagnostic'):
            ident = identity if kind == 'coalition' else dict(path=str(folder), pid=42)
            h.plan_resource(self.store, job, run_id, kind, ident, resource_id=kind)
            state = 'planned' if kind == 'diagnostic' else 'error'
            self.store.db.execute('UPDATE resources SET state=?,error=?,next_action=? WHERE id=?',
                                  (state, error, 'kill', kind))
            self.store.db.execute('INSERT INTO reconcile_failures VALUES(?,?,?,?)',
                                  (3 if state == 'planned' else 4, kind, 25000, error))
        self.store.patch(job['job_id'], cleanup=dict(ok=False, reason='정리 실패: '+error))
        self.assertEqual(status_line.collect()['cleanup_failed'], 1)
        with mock.patch.object(h.coalition, 'host', return_value='this-host'), \
                mock.patch.object(h.lc, 'boot_id', return_value='this-boot'), \
                mock.patch.object(h.coalition, 'pids') as pids, \
                mock.patch.object(os, 'kill') as kill, mock.patch.object(h, 'git') as git:
            self.assertEqual(h.reconcile(self.store)['errors'], {})
            revision = self.store.get(job['job_id'])['revision']
            self.assertEqual(h.reconcile(self.store)['errors'], {})
            self.assertEqual(self.store.get(job['job_id'])['revision'], revision)
        pids.assert_not_called()
        kill.assert_not_called()
        git.assert_not_called()
        self.assertTrue(folder.exists())
        self.assertIn(foreign_label, self.launchd.jobs)
        self.assertFalse(self.store.db.execute('SELECT 1 FROM reconcile_failures').fetchone())
        for res in h.resource_status(self.store, job):
            self.assertEqual((res['state'], res['error'], res['next_action']), ('released', None, None))
            self.assertIn('다른 호스트', res['details']['foreign_host_cleanup']['reason'])
        self.assertEqual(status_line.collect()['cleanup_failed'], 0)

    def test_same_boot_host_rename_uses_normal_collection(self):
        ident = dict(host='before-rename', boot='same-boot', coalition=42, label='label')
        for name, members, expected in (('empty', [], ('released', None)), ('occupied', [123], ('live', 'kill'))):
            with self.subTest(name=name):
                job = self.job(name)
                rid = h.plan_resource(self.store, job, job['latest_run_id'], 'coalition', ident)
                h.activate_resource(self.store, rid, ident)
                with mock.patch.object(h.coalition, 'host', return_value='after-rename'), \
                        mock.patch.object(h.lc, 'boot_id', return_value='same-boot'), \
                        mock.patch.object(h.coalition, 'pids', return_value=members), \
                        mock.patch.object(h.coalition, 'coalition_id', return_value=42), \
                        mock.patch.object(os, 'kill') as kill:
                    h.reconcile_resource(self.store, rid, time.monotonic()+4)
                self.assertEqual(kill.call_args_list, [mock.call(pid, signal.SIGTERM) for pid in members])
                res = h._reconciler.resource(self.store, rid)
                self.assertEqual((res['state'], res['next_action']), expected)

    def test_stage_four_retires_errors_across_many_runs(self):
        error = 'foreign-host coalition'
        ident = dict(host='old-host', boot='old-boot', coalition=42, label='old-label')
        with self.store.transaction():
            for i in range(54):
                job = self.job('old-%02d' % i, state='closed')
                for n in range(11 if i < 40 else 10):
                    rid = '%s-%02d' % (job['job_id'], n)
                    kind, identity = ('coalition', ident) if n == 0 else ('worker', dict(pid=42))
                    self.store.db.execute(
                        'INSERT INTO resources(id,job_id,kind,identity,owner_run,state,error) VALUES(?,?,?,?,?,?,?)',
                        (rid, job['job_id'], kind, json.dumps(identity), job['latest_run_id'], 'error', error))
                    self.store.db.execute('INSERT INTO reconcile_failures VALUES(4,?,?,?)',
                                          (rid, 25000, error))
        with mock.patch.object(h.coalition, 'host', return_value='this-host'), \
                mock.patch.object(h.lc, 'boot_id', return_value='this-boot'), \
                mock.patch.object(h.coalition, 'pids') as pids, mock.patch.object(os, 'kill') as kill:
            self.assertEqual(h.reconcile(self.store)['errors'], {})
        pids.assert_not_called()
        kill.assert_not_called()
        self.assertEqual(self.store.db.execute(
            "SELECT count(*) FROM resources WHERE state='released' AND error IS NULL").fetchone(), (580,))
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM reconcile_failures').fetchone(), (0,))

    def test_foreign_previous_run_does_not_retire_current_live_resources(self):
        job = self.job(state='running')
        run_id = job['latest_run_id']
        ident = dict(host='this-host', boot='this-boot', coalition=42, label='local-label')
        self.store.patch_run(run_id, coalition=ident)
        local = h.plan_resource(self.store, job, run_id, 'coalition', ident)
        h.activate_resource(self.store, local, ident)
        old_ident = dict(ident, host='old-host', boot='old-boot')
        self.store.put_run(dict(run_id='old-run', job_id=job['job_id'], sequence=2, coalition=old_ident))
        old = h.plan_resource(self.store, job, 'old-run', 'worker', dict(pid=42))
        h.activate_resource(self.store, old, dict(pid=42))
        with mock.patch.object(h.coalition, 'host', return_value='this-host'), \
                mock.patch.object(h.lc, 'boot_id', return_value='this-boot'), \
                mock.patch.object(h, 'same_process', return_value=True), \
                mock.patch.object(h.coalition, 'reap') as reap:
            self.assertEqual(h.reconcile(self.store)['errors'], {})
        reap.assert_not_called()
        self.assertEqual(self.store.get(job['job_id'])['state'], 'running')
        self.assertEqual(h._reconciler.resource(self.store, local)['state'], 'live')
        self.assertEqual(h._reconciler.resource(self.store, old)['state'], 'released')

    def test_planned_process_matches_exact_job_run_and_watcher_tokens(self):
        job=self.job(state='running')
        rid=h.plan_resource(self.store,job,job['latest_run_id'],'watcher',resource_id='watcher-token')
        output='101 1 python process_guard.py other job-run watcher-token file\n102 1 python process_guard.py job job-run watcher-token file\n'
        ident=dict(pid=102,birth=[1,2],pgid=102)
        with mock.patch.object(h.subprocess,'run',return_value=subprocess.CompletedProcess([],0,output,'')), \
             mock.patch.object(h,'proc_identity',return_value=ident):
            h.reconcile_planned(self.store,rid,time.monotonic()+4)
        self.assertEqual(json.loads(self.store.db.execute('SELECT identity FROM resources WHERE id=?',(rid,)).fetchone()[0]),ident)

    def test_all_guard_processes_planned_committed_before_popen(self):
        job=self.job(state='running'); job['codex_command']=['fake']
        self.store.patch_run(job['latest_run_id'],coalition={'coalition':1})
        import sqlite3
        for kind in ('worker','check','diagnostic'):
            def crash(*args,**kwargs):
                with sqlite3.connect(self.store.root/'harness.sqlite3') as db:
                    rows=db.execute("SELECT kind,state FROM resources WHERE kind IN ('watcher',?)",(kind,)).fetchall()
                self.assertIn((kind,'planned'),rows);self.assertIn(('watcher','planned'),rows)
                raise SystemExit('Popen before parent publication')
            with mock.patch.object(h.lc,'write_snapshots'), mock.patch.object(h.subprocess,'Popen',side_effect=crash), self.assertRaises(SystemExit):
                h.guarded_popen(self.store,job,self.store.run(job['latest_run_id']),kind,['fake'],2,cwd=self.root,env={})

    def test_command_wakeup_has_no_inline_collection(self):
        with mock.patch.object(h.coalition,'launchctl') as launch, mock.patch.object(h,'reconcile') as collect:
            h.wake_reconciler(self.store)
        self.assertEqual(launch.call_args.args,('kickstart','gui/%d/com.codex-harness.reconcile'%os.getuid()))
        collect.assert_not_called()

    def test_reboot_process_records_never_signal_reused_pids(self):
        job=self.job()
        ident=dict(host=h.coalition.host(),boot='old-boot',coalition=42,label='label')
        cid=h.plan_resource(self.store,job,job['latest_run_id'],'coalition',ident)
        h.activate_resource(self.store,cid,ident)
        pid=h.plan_resource(self.store,job,job['latest_run_id'],'worker',dict(pid=123,birth=[1,2],pgid=123))
        h.activate_resource(self.store,pid,dict(pid=123,birth=[1,2],pgid=123))
        with mock.patch.object(h.lc,'boot_id',return_value='new-boot'), \
             mock.patch.object(h,'same_process',return_value=True), mock.patch.object(os,'kill') as kill:
            h.reconcile_resource(self.store,pid,time.monotonic()+4)
        kill.assert_not_called()

    def test_missing_report_with_nonzero_exit_preserves_execution_fact(self):
        job=self.job(state='running')
        self.store.patch_run(job['latest_run_id'],exit_code=7)
        h.reconcile_running(self.store,'job',time.monotonic()+4)
        self.assertEqual(self.store.run(job['latest_run_id'])['exit_code'],7)
        self.assertEqual(self.store.get('job')['reason'],'execution_error')

    def test_planned_child_is_found_under_recorded_watcher(self):
        job=self.job(state='running')
        self.store.patch_run(job['latest_run_id'],coalition=dict(host=h.coalition.host(),boot='boot',coalition=42))
        watcher=h.plan_resource(self.store,job,job['latest_run_id'],'watcher')
        h.activate_resource(self.store,watcher,dict(pid=101,birth=[1,2],pgid=101))
        rid=h.plan_resource(self.store,job,job['latest_run_id'],'check',details={'watcher':watcher})
        output='102 101 python actual-check.py\n'
        ident=dict(pid=102,birth=[2,3],pgid=101)
        with mock.patch.object(h.subprocess,'run',return_value=subprocess.CompletedProcess([],0,output,'')), \
             mock.patch.object(h,'proc_identity',return_value=ident),mock.patch.object(h.coalition,'current',return_value=True), \
             mock.patch.object(h.coalition,'coalition_id',return_value=42):
            h.reconcile_planned(self.store,rid,time.monotonic()+4)
        self.assertEqual(json.loads(self.store.db.execute('SELECT identity FROM resources WHERE id=?',(rid,)).fetchone()[0]),ident)

    def test_reconcile_cli_does_not_require_legacy_once_flag(self):
        self.assertEqual(h.parse_args(['reconcile']).command,'reconcile')
        self.assertTrue(h.parse_args(['reconcile','--once']).once)

    def test_status_line_marks_cleanup_failure_only_after_three_attempts(self):
        from tools import status_line
        import reconcile as r
        job=self.job(state='review_ready')
        self.store.patch('job',cleanup=dict(ok=False,pending=True,reason='정리 대기'))
        tmp=h.allocate_run_tmp(self.store,job,self.store.run(job['latest_run_id']),'worker')
        self.assertEqual(status_line.collect()['cleanup_failed'],0)
        with mock.patch.object(r,'remove_tree_incremental',side_effect=PermissionError('delete failed')):
            h.reconcile(self.store);self.assertEqual(status_line.collect()['cleanup_failed'],0)
            h.reconcile(self.store);self.assertEqual(status_line.collect()['cleanup_failed'],0)
            h.reconcile(self.store);self.assertEqual(status_line.collect()['cleanup_failed'],1)
        h.reconcile(self.store)
        self.assertEqual(status_line.collect()['cleanup_failed'],0)
        self.assertFalse(tmp.exists())

    def test_two_processes_lock_and_kernel_release_after_owner_death(self):
        import sys
        path=self.store.root/'reconcile.lock'
        code="import fcntl,sys,time; f=open(sys.argv[1],'a'); fcntl.flock(f,fcntl.LOCK_EX); print('locked',flush=True); time.sleep(30)"
        proc=subprocess.Popen([sys.executable,'-c',code,str(path)],stdout=subprocess.PIPE,text=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(),'locked')
            self.assertTrue(h.reconcile(self.store)['busy'])
        finally:
            proc.kill();proc.wait();proc.stdout.close()
        with mock.patch.object(h,'reconcile_stage',return_value=[]):
            self.assertEqual(h.reconcile(self.store)['visited'],list(range(1,9)))

    def test_large_folder_delete_resumes_after_partial_progress(self):
        import reconcile as r
        tree=self.root/'large';tree.mkdir()
        for index in range(30):(tree/str(index)).write_text('x')
        count=[0];unlink=os.unlink;clock=time.monotonic;deadline=clock()+4
        def remove(*args,**kwargs):
            unlink(*args,**kwargs);count[0]+=1
        with mock.patch.object(r.os,'unlink',side_effect=remove), \
             mock.patch.object(r.time,'monotonic',side_effect=lambda:clock() if count[0]<5 else deadline+1), \
             self.assertRaises(h.ReconcileBudget):
            h.remove_tree_incremental(tree,deadline)
        self.assertEqual(len(list(tree.iterdir())),25)
        h.remove_tree_incremental(tree,clock()+4)
        self.assertFalse(tree.exists())

    def test_launchd_template_and_install_scripts(self):
        import plistlib
        base=Path(__file__).resolve().parents[1]/'tools/launchd'
        value=plistlib.loads((base/'com.codex-harness.reconcile.plist').read_bytes())
        self.assertTrue(value['RunAtLoad']); self.assertEqual(value['StartInterval'],60)
        for name in ('install.sh','uninstall.sh'):
            self.assertIn('gui/',(base/name).read_text())

if __name__ == '__main__': unittest.main()
