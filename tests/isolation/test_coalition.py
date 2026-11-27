#!/usr/bin/env python3
"""Opt-in real macOS test. No model, install, home-state access or retained label."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
import coalition


def parent(folder,label):
    folder=Path(folder)
    (folder/'coalition.json').write_text(json.dumps(coalition.identity(os.getpid(),label)))
    code='''import os,signal,subprocess,sys,time
child = subprocess.Popen([sys.executable,'-c',"import os,signal,time; from pathlib import Path; signal.signal(signal.SIGTERM,signal.SIG_IGN); Path(%r).write_text(str(os.getpid())); time.sleep(120)"], start_new_session=True)
''' % str(folder/'grandchild.pid')
    subprocess.run([sys.executable,'-c',code],check=True)
    # Both ancestors exit. The setsid grandchild is reparented to launchd.


class RealCoalitionTests(unittest.TestCase):
    def test_periodic_collector_runs_after_sixty_seconds_without_commands(self):
        import contextlib
        import plistlib
        from unittest import mock
        import harness as h
        label='harness.isolation.reconcile.'+uuid.uuid4().hex
        with tempfile.TemporaryDirectory(prefix='harness-periodic-',dir=ROOT) as tmp:
            base=Path(tmp);root=base/'state';raw=root/'jobs/job/run'
            with mock.patch.dict(os.environ,HARNESS_STATE_DIR=str(root),HARNESS_TMP_BASE=tmp):
                store=h.Store()
                try:
                    job=dict(job_id='job',state='failed',created=time.time(),instruction_hash='fixture',latest_run_id='run',
                             responsible=dict(kind='owner',id=None,epoch=1,reason='handoff'),instruction={'checks':[]})
                    store.put(job)
                    run=dict(run_id='run',job_id='job',sequence=1,artifact_dir=str(raw),usage={})
                    store.put_run(run);raw.mkdir(parents=True)
                    initial=h.allocate_run_tmp(store,job,run,'worker')
                    value=plistlib.loads((ROOT/'tools/launchd/com.codex-harness.reconcile.plist').read_bytes())
                    value.update(Label=label,ProgramArguments=[sys.executable,str(ROOT/'harness.py'),'reconcile'],
                                 StandardOutPath=str(base/'stdout'),StandardErrorPath=str(base/'stderr'))
                    value['EnvironmentVariables']={'HARNESS_STATE_DIR':str(root),'PYTHONDONTWRITEBYTECODE':'1','PATH':os.environ['PATH']}
                    plist=base/'agent.plist';plist.write_bytes(plistlib.dumps(value))
                    result=coalition.launchctl('bootstrap','gui/%d'%os.getuid(),str(plist))
                    self.assertEqual(result.returncode,0,result.stderr)
                    deadline=time.monotonic()+12
                    while initial.exists():
                        self.assertLess(time.monotonic(),deadline,{name:(base/name).read_text() if (base/name).exists() else '' for name in ('stdout','stderr')})
                        time.sleep(.05)
                    # New ended-run resource, with no wakeup or mutating CLI command.
                    later=h.allocate_run_tmp(store,job,run,'worker')
                    deadline=time.monotonic()+72
                    while later.exists():
                        self.assertLess(time.monotonic(),deadline)
                        time.sleep(.1)
                    # Resource removal is stage 4, while the cycle is reported
                    # after stage 8. Observe completion, not just deletion.
                    results=[]
                    while len(results)<2:
                        self.assertLess(time.monotonic(),deadline)
                        results=[json.loads(line) for line in (base/'stdout').read_text().splitlines(keepends=True)
                                 if line.endswith('\n')]
                        if len(results)<2:
                            time.sleep(.05)
                    self.assertTrue(all(r['visited']==list(range(1,9)) and not r['errors'] for r in results),results)
                finally:
                    coalition.launchctl('remove',label)
                    self.assertNotEqual(coalition.launchctl('list',label).returncode,0)
                    store.db.close()

    def test_launchd_orphan_setsid_grandchild_term_then_kill(self):
        self.assertEqual(sys.platform,'darwin')
        label='harness.isolation.'+uuid.uuid4().hex
        with tempfile.TemporaryDirectory(prefix='harness-coalition-',dir=ROOT) as tmp:
            folder=Path(tmp); record=None; pid=None
            try:
                result=coalition.launchctl('submit','-l',label,'-o',str(folder/'stdout'),'-e',str(folder/'stderr'),'--',
                    '/usr/bin/env','PYTHONDONTWRITEBYTECODE=1',sys.executable,str(Path(__file__).resolve()),'--parent',tmp,label)
                self.assertEqual(result.returncode,0,result.stderr)
                deadline=time.monotonic()+10
                while not (folder/'grandchild.pid').exists():
                    self.assertLess(time.monotonic(),deadline,(folder/'stderr').read_text() if (folder/'stderr').exists() else 'not started')
                    time.sleep(.05)
                pid=int((folder/'grandchild.pid').read_text())
                record=json.loads((folder/'coalition.json').read_text())
                self.assertEqual(coalition.coalition_id(pid),record['coalition'])
                self.assertEqual(os.getpgid(pid),pid)
                # Verify both parents have actually exited, not just called setsid.
                while True:
                    ppid=subprocess.check_output(['/bin/ps','-p',str(pid),'-o','ppid='],text=True).strip()
                    if ppid=='1': break
                    self.assertLess(time.monotonic(),deadline)
                    time.sleep(.03)
                self.assertIn(pid,coalition.members(record))
                self.assertFalse(coalition.reap(record,'term'))
                self.assertIn(pid,coalition.members(record)) # ignores TERM
                self.assertFalse(coalition.reap(record,'kill'))
                while not coalition.reap(record,'kill'):
                    self.assertLess(time.monotonic(),deadline)
                    time.sleep(.03)
                self.assertEqual(coalition.members(record),[])
            finally:
                if record:
                    coalition.signal_members(record,signal.SIGKILL)
                elif pid:
                    try: os.kill(pid,signal.SIGKILL)
                    except ProcessLookupError: pass
                coalition.launchctl('remove',label)
                self.assertNotEqual(coalition.launchctl('list',label).returncode,0)


if __name__=='__main__':
    if len(sys.argv)>1 and sys.argv[1]=='--parent': parent(*sys.argv[2:])
    else: unittest.main()
