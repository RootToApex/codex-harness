import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
from unittest import mock
from tools import install_v2 as install

ROOT=Path(__file__).resolve().parents[1]

class InstallV2Tests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(dir=ROOT,prefix='.install-test-');self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name)
        patch=mock.patch.dict(os.environ,HOME=str(self.home),HARNESS_STATE_DIR=str(self.home/'state'))
        patch.start();self.addCleanup(patch.stop)
        self.calls=[];self.loaded=False
        self.settings=self.home/'.claude/settings.json';self.settings.parent.mkdir()
        self.original={'unrelated':True,'hooks':{'Stop':[{'matcher':'','hooks':[{'type':'command','command':'existing-stop'}]}]}}
        self.settings.write_text(json.dumps(self.original))
        self.status=self.home/'.claude/statusline/usage-status.sh';self.status.parent.mkdir()
        self.status.write_text('#!/bin/sh\ninput=$(cat)\nCODEX_STATUS_PY=/old/status.py\nprintf "base "\n/usr/bin/python3 "$CODEX_STATUS_PY"\n')

    def launchctl(self,*args):
        self.calls.append(args)
        if args[0]=='print':return subprocess.CompletedProcess(args,0 if self.loaded else 113,'','')
        if args[0]=='bootstrap':self.loaded=True
        if args[0]=='bootout':self.loaded=False
        return subprocess.CompletedProcess(args,0,'','')

    def run_install(self,**kw):
        with contextlib.redirect_stdout(io.StringIO()):return install.install(launchctl=self.launchctl,**kw)

    def test_dry_run_is_read_only(self):
        before={str(p):p.read_bytes() for p in self.home.rglob('*') if p.is_file()}
        self.run_install(dry_run=True)
        self.assertEqual(before,{str(p):p.read_bytes() for p in self.home.rglob('*') if p.is_file()});self.assertEqual(self.calls,[])

    def test_install_repeat_uninstall_preserves_other_hooks_and_status(self):
        original_status=self.status.read_bytes();self.run_install()
        settings=json.loads(self.settings.read_text())
        self.assertEqual(settings['hooks']['Stop'][0],self.original['hooks']['Stop'][0])
        for event,timeout in [('SessionStart',2),('UserPromptSubmit',2),('Stop',5)]:
            self.assertEqual(settings['hooks'][event][-1]['hooks'][0]['timeout'],timeout)
        self.assertTrue(list((self.home/'.claude/backups').glob('settings.json.*')))
        self.assertIn(str(ROOT/'tools/status_line.py'),self.status.read_text());self.assertIn('"$input"',self.status.read_text())
        self.assertEqual((self.home/'.codex-worker/AGENTS.md').read_bytes(),(ROOT/'worker_home/AGENTS.md').read_bytes())
        plist=plistlib.loads(next((self.home/'Library/LaunchAgents').glob('*.plist')).read_bytes())
        self.assertEqual(plist['ProgramArguments'][-1],'reconcile')
        first=self.settings.read_bytes();status=self.status.read_bytes();self.calls.clear()
        self.run_install();self.assertEqual(first,self.settings.read_bytes());self.assertEqual(status,self.status.read_bytes())
        self.assertFalse(any(c[0]=='bootstrap' for c in self.calls))
        self.run_install(uninstall=True)
        self.assertEqual(json.loads(self.settings.read_text()),self.original)
        self.assertEqual(self.status.read_bytes(),original_status)
        self.assertFalse(list((self.home/'Library/LaunchAgents').glob('*.plist')))
        self.run_install(uninstall=True)

    def test_reconciler_only_has_no_claude_or_worker_writes(self):
        before=self.settings.read_bytes();status=self.status.read_bytes()
        self.run_install(reconciler_only=True)
        self.assertEqual(before,self.settings.read_bytes());self.assertEqual(status,self.status.read_bytes())
        self.assertFalse((self.home/'.codex-worker').exists())

    def test_failed_bootstrap_retries_on_next_install(self):
        calls=[]
        def failed(*args):
            calls.append(args);return subprocess.CompletedProcess(args,1,'','injected failure')
        with self.assertRaises(RuntimeError):
            with contextlib.redirect_stdout(io.StringIO()):install.install(launchctl=failed)
        self.run_install();self.assertTrue(self.loaded)

    def test_actual_status_wrapper_shape_is_idempotent_and_passes_stdin(self):
        text = '#!/bin/bash\nSTDIN_JSON=$(cat)\nCODEX_PY="${CODEX_STATUS_PY:-/old/status.py}"\ncodex_line() {\n local out\n out=$(/usr/bin/perl -e \'alarm 1; exec @ARGV or exit 0\' /usr/bin/python3 "$CODEX_PY" </dev/null 2>/dev/null) || out=""\n printf \'%s\\n\' "$out"\n}\ntrap codex_line EXIT\n'
        self.status.write_text(text)
        self.run_install();first=self.status.read_bytes();self.run_install();self.assertEqual(first,self.status.read_bytes())
        self.assertNotIn('</dev/null',self.status.read_text())
        self.assertIn('"$STDIN_JSON" |',self.status.read_text())
        # Execute the installed wrapper with a read-only stand-in at its rendered
        # Codex path, preserving the actual shell pipeline and stdin contract.
        probe=self.home/'probe.py';probe.write_text('import sys; print(sys.stdin.read())')
        wrapper=self.home/'wrapper.sh';wrapper.write_text(self.status.read_text().replace(str(ROOT/'tools/status_line.py'),str(probe)))
        result=subprocess.run(['/bin/bash',str(wrapper)],input='{"session_id":"fixture"}',text=True,capture_output=True)
        self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(json.loads(result.stdout),{'session_id':'fixture'})

    def test_uninstall_preserves_new_user_hooks(self):
        self.run_install();data=json.loads(self.settings.read_text())
        addition={'matcher':'','hooks':[{'type':'command','command':'later-user-hook'}]}
        data['hooks']['Stop'].append(addition);self.settings.write_text(json.dumps(data))
        self.run_install(uninstall=True)
        self.assertEqual(json.loads(self.settings.read_text())['hooks']['Stop'],[self.original['hooks']['Stop'][0],addition])

    def test_unknown_status_shape_fails_before_any_mutation(self):
        self.status.write_text('#!/bin/sh\necho custom\n');before=self.settings.read_bytes()
        with self.assertRaises(ValueError):self.run_install()
        self.assertEqual(before,self.settings.read_bytes());self.assertEqual(self.calls,[])

    def test_changed_status_refuses_uninstall_before_mutation(self):
        self.run_install();before=self.settings.read_bytes();self.status.write_text(self.status.read_text()+'# user edit\n')
        with self.assertRaises(ValueError):self.run_install(uninstall=True)
        self.assertEqual(before,self.settings.read_bytes())

    def test_manifest_write_failure_retry_uninstall_restores_original(self):
        original=self.status.read_bytes();atomic=install.atomic_bytes
        def fail_manifest(path,*args,**kw):
            if Path(path).name=='harness-v2-install.json':raise OSError('injected manifest storage failure')
            return atomic(path,*args,**kw)
        with mock.patch.object(install,'atomic_bytes',side_effect=fail_manifest):
            with self.assertRaises(OSError):self.run_install()
        self.run_install();self.run_install(uninstall=True)
        self.assertEqual(self.status.read_bytes(),original)
        self.assertEqual(json.loads(self.settings.read_text()),self.original)
