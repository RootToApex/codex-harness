"""Explicit unit-test backend. Production has no environment-selected fallback."""
import json
import os
from pathlib import Path
import plistlib
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest import mock

from tests import launchctl_fixture  # Install the process guard in fixture subprocesses too.

ROOT=Path(__file__).resolve().parents[1]

CHECK_READY = "from pathlib import Path; import os; Path(os.environ['TMPDIR'], 'check-ready').touch()"


def await_ready(predicate, message):
    deadline = time.monotonic() + 8
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(message)
        time.sleep(0.01)


def expire_check_on_ready(proc, tmp, check_timeout):
    wait = proc.wait
    ready = Path(tmp) / 'check-ready'

    def wait_for_check(timeout=None):
        if timeout != check_timeout:
            return wait(timeout=timeout)
        proc.wait = wait
        await_ready(ready.is_file, 'check did not signal readiness')
        raise subprocess.TimeoutExpired(proc.args, timeout)

    proc.wait = wait_for_check
    return proc


def worker_idle_after_ready(run_guarded, h, cmd, **kwargs):
    ready = Path(kwargs['env']['TMPDIR']) / 'worker-ready'
    stdout = kwargs['raw'] / 'stdout.jsonl'
    cancelled = kwargs['cancelled']
    supervisor = threading.current_thread()
    elapsed = 0

    def expire_idle():
        nonlocal elapsed
        await_ready(lambda: ready.is_file() and
                    stdout.is_file() and 'thread.started' in stdout.read_text(),
                    'worker did not complete startup')
        elapsed = kwargs['idle_timeout']
        return cancelled()

    clock = SimpleNamespace(monotonic=lambda: elapsed if threading.current_thread() is supervisor else 0,
                            monotonic_ns=time.monotonic_ns, sleep=time.sleep, time=time.time)
    with mock.patch.object(h, 'time', clock):
        return run_guarded(cmd, **dict(kwargs, cancelled=expire_idle))


def install(h):
    patches=[]
    children=[]
    def patch(obj,name,value):
        p=mock.patch.object(obj,name,value); p.start(); patches.append(p)
    def labels():
        path=h.state_dir()/'test-launchd'; path.mkdir(parents=True,exist_ok=True); return path
    def launchctl(*args,timeout=4):
        code=0; stdout=''; stderr=''
        if args[0]=='bootstrap':
            value=plistlib.loads(Path(args[2]).read_bytes())
            if value.get('KeepAlive') or not value.get('RunAtLoad'):
                raise AssertionError(value)
            label=value['Label']
            command=value['ProgramArguments']
            log=Path(value['StandardOutPath'])
            with log.open('ab') as output:
                proc=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=output,stderr=output,start_new_session=True)
            children.append(proc)
            (labels()/label).write_text(json.dumps(h.proc_identity(proc.pid)))
        elif args[0]=='list':
            if len(args)==1:
                stdout='PID\tStatus\tLabel\n'+''.join('-\t0\t'+path.name+'\n' for path in labels().iterdir())
            else:
                path=labels()/args[1]
                if path.exists():
                    ident=json.loads(path.read_text())
                    if h.same_process(ident): stdout='"PID" = %d;'%ident['pid']
                else: code=113
        elif args[0]=='remove':
            path=labels()/args[1]
            if path.exists(): path.unlink()
            else: code=113
        elif args[0]!='kickstart':
            raise AssertionError(args)
        for child in children: child.poll()
        return subprocess.CompletedProcess(args,code,stdout,stderr)
    def members(record):
        if record['boot']!='offline-test-boot':return []
        rows=[]
        lib=h.ctypes.CDLL('/usr/lib/libproc.dylib',use_errno=True)
        for pid in h.process_ids():
            buf=h.ctypes.create_string_buffer(136)
            if lib.proc_pidinfo(pid,3,0,buf,136)==136:
                status=h.struct.unpack_from('I',buf.raw,4)[0]
                if status!=5:
                    rows.append((pid,h.struct.unpack_from('I',buf.raw,16)[0],h.struct.unpack_from('I',buf.raw,100)[0]))
        seeds={record['coalition']}
        # Known watcher groups also locate descendants orphaned within the fixture.
        db=h.sqlite3.connect(h.state_dir()/'harness.sqlite3')
        try:
            for ident, in db.execute("SELECT identity FROM resources WHERE owner_run=? AND kind IN ('watcher','worker','check','diagnostic')",(record['label'].split('.')[-1],)):
                value=json.loads(ident) if ident else {}
                if value and value.get('pid'): seeds.add(value['pid'])
        finally: db.close()
        changed=True
        while changed:
            old=set(seeds)
            seeds.update(p for p,pp,g in rows if pp in seeds or g in seeds)
            changed=seeds!=old
        return [p for p,pp,g in rows if p in seeds]
    def identity(pid,label): return dict(host='offline-test-host',boot='offline-test-boot',coalition=pid,label=label)
    def signal_members(record,sig,exclude=()):
        for pid in members(record):
            if pid not in exclude:
                try: os.kill(pid,sig)
                except ProcessLookupError: pass
    patch(h,'SUPERVISOR_ENTRY',[sys.executable,str(ROOT/'tests/run_session_fixture.py'),'harness'])
    patch(h,'GUARD_ENTRY',[sys.executable,str(ROOT/'tests/run_session_fixture.py'),'guard'])
    patch(h.coalition,'launchctl',launchctl)
    patch(h.coalition,'host',lambda:'offline-test-host')
    patch(h.coalition,'identity',identity)
    patch(h.coalition,'current',lambda rec:rec['boot']=='offline-test-boot')
    patch(h.coalition,'members',members)
    patch(h.coalition,'signal_members',signal_members)
    scenario = os.environ.get('FAKE_CODEX_SCENARIO')
    if scenario in ('idle_ready', 'killed_usage'):
        run_guarded = h.run_guarded
        patch(h, 'run_guarded', lambda cmd, **kw: worker_idle_after_ready(run_guarded, h, cmd, **kw))
    if scenario == 'check_timeout_after_ready':
        guarded_popen = h.guarded_popen

        def launch(store, job, run, kind, command, timeout, **kwargs):
            proc = guarded_popen(store, job, run, kind, command, timeout, **kwargs)
            if kind == 'check':
                expire_check_on_ready(proc, kwargs['env']['TMPDIR'], timeout)
            return proc

        patch(h, 'guarded_popen', launch)
    def stop():
        for child in children: child.poll()
        for p in reversed(patches): p.stop()
    return stop


def collect(store, cycles=4):
    import harness as h
    for _ in range(cycles):
        h.reconcile(store)
