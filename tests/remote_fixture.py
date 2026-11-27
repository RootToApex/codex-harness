"""Explicit process/fault injection around the real harness entry point."""
import os
from pathlib import Path
import sys
import time
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import harness as h
from tests import launchctl_fixture

mode_file = Path(sys.argv[1]) if sys.argv[1] != '-' else None
mode = mode_file.read_text().strip() if mode_file else 'normal'
h.lc.boot_id = lambda: 'offline-remote-test'
h.spawn_supervisor = lambda *args: None
h.wake_reconciler = lambda *args: None

def fault(event,*args):
    if mode=='accepted-death' and event=='accepted':
        os._exit(73)
    if mode=='write-death' and event=='after_rename':
        os._exit(73)
    if mode in ('detach','holdlink') and event=='accepted':
        (mode_file.parent/'accepted').write_text(str(os.getpid()))
        deadline = time.monotonic()+20
        while not (mode_file.parent/'release').exists():
            if time.monotonic()>deadline:
                os._exit(74)
            time.sleep(.02)

h.apply_v2.checkpoint = fault
original_put = h.Store.put
def put(store,job):
    original_put(store,job)
    if mode=='close-death' and job['state']=='closed':
        os._exit(73)  # Inside the admission transaction, before COMMIT.
h.Store.put = put
sys.exit(h.main(sys.argv[2:]))
