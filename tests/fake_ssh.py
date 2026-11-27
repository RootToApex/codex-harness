#!/usr/bin/env python3
"""Executable transport fixture: a separate state DB, response loss and delay."""
import os
import json
from pathlib import Path
import shlex
import subprocess
import sys
import time

root, mode_file, command = sys.argv[1:]
mode = Path(mode_file).read_text().strip()
payload = sys.stdin.buffer.read()
if mode == 'offline':
    sys.exit(255)
if mode == 'delay':
    time.sleep(.2)
env = dict(os.environ, HARNESS_STATE_DIR=root, HARNESS_WORKER_HOME=str(Path(root).parent/'worker'),
           HARNESS_CODEX_CMD='["/never-call-model"]', PYTHONDONTWRITEBYTECODE='1')
env.pop('CLAUDE_PID', None)
env.pop('CLAUDE_CODE_SESSION_ID', None)
args = shlex.split(command)
# The fixture calls this repository's harness.main; only launch/faults are injected.
command = [args[0], str(Path(args[1]).parent/'tests/remote_fixture.py'), mode_file, *args[2:]]
if mode in ('detach','holdlink') and json.loads(payload).get('command')=='apply':
    folder = Path(mode_file).parent
    with (folder/'backend.stdout').open('wb') as out, (folder/'backend.stderr').open('wb') as err:
        child = subprocess.Popen(command,stdin=subprocess.PIPE,stdout=out,stderr=err,env=env,start_new_session=True)
        child.communicate(payload,timeout=25) if mode=='holdlink' else None
        if mode=='detach':
            child.stdin.write(payload); child.stdin.close()
            deadline = time.monotonic()+5
            while not (folder/'accepted').exists():
                if child.poll() is not None or time.monotonic()>deadline:
                    sys.exit(254)
                time.sleep(.02)
    sys.exit(255)
proc = subprocess.run(command,input=payload,capture_output=True,env=env)
if mode == 'lose':
    sys.exit(255)
sys.stdout.buffer.write(proc.stdout)
sys.stderr.buffer.write(proc.stderr)
sys.exit(proc.returncode)
