#!/bin/sh
# Explicit installation only. Never run this during implementation/tests.
set -eu
if [ "$#" -ne 2 ]; then
  echo "usage: $0 /absolute/python /absolute/state-directory" >&2
  exit 2
fi
python=$1
state=$2
case "$python:$state" in /*:/*) ;; *) echo 'absolute paths required' >&2; exit 2 ;; esac
root=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
plist="$HOME/Library/LaunchAgents/com.codex-harness.reconcile.plist"
mkdir -p "$(dirname -- "$plist")"
"$python" - "$root" "$state" "$plist" <<'PY'
import os, pathlib, plistlib, sys
root, state, output = sys.argv[1:]
value=plistlib.loads(pathlib.Path(root,'tools/launchd/com.codex-harness.reconcile.plist').read_bytes())
value['ProgramArguments']=[sys.executable,str(pathlib.Path(root,'harness.py')),'reconcile']
value['EnvironmentVariables']['HARNESS_STATE_DIR']=state
# Preserve a usable tool path in launchd's sparse environment.
value['EnvironmentVariables']['PATH']=os.environ.get('PATH','/usr/bin:/bin:/usr/sbin:/sbin')
pathlib.Path(output).write_bytes(plistlib.dumps(value))
PY
/bin/launchctl bootstrap "gui/$(id -u)" "$plist"
