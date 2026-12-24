"""A small independent watchdog; argv carries job/run/resource recovery tokens."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import harness as h


def main(argv=None):
    job_id, run_id, watcher_id, spec_path = (sys.argv[1:] if argv is None else argv)
    spec = h.read_json(Path(spec_path))
    store = h.Store()
    proc = None
    reaped = False
    stopped = [False]
    signal.signal(signal.SIGTERM, lambda *_: stopped.__setitem__(0, True))
    signal.signal(signal.SIGINT, lambda *_: stopped.__setitem__(0, True))
    try:
        h.activate_resource(store, watcher_id, h.proc_identity(os.getpid()))
        proc = subprocess.Popen(spec['command'], cwd=spec['cwd'], env=spec['env'])
        child = h.child_identity(proc)
        if child:
            h.activate_resource(store, spec['process_id'], child)
        deadline = time.monotonic() + spec['timeout']
        while proc.poll() is None and not stopped[0] and time.monotonic() < deadline:
            time.sleep(0.03)
        timed_out = proc.poll() is None and not stopped[0]
        h.coalition.guard_reap(spec['coalition'], spec['supervisor'])
        proc.wait(timeout=3)
        reaped = True
        h.save_json(Path(spec_path).with_suffix('.result.json'),
                    {'exit_code': proc.returncode, 'timed_out': timed_out})
        return proc.returncode
    finally:
        try:
            if proc is not None and not reaped:
                h.coalition.guard_reap(spec['coalition'], spec['supervisor'])
                proc.wait(timeout=3)
        finally:
            store.db.close()


if __name__ == '__main__':
    sys.exit(main())
