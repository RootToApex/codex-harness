#!/usr/bin/env python3
"""Install lifecycle v2 hooks/reconciler. All destinations derive from HOME."""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import subprocess
import sys
import time
import uuid

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from harness import atomic_bytes
import setup_worker_home

LABEL='com.codex-harness.reconcile'
EVENTS={'SessionStart':('session_start.py',2),'UserPromptSubmit':('user_prompt_submit.py',2),'Stop':('stop.py',5)}


def launchctl(*args):
    return subprocess.run(['/bin/launchctl',*args],capture_output=True,text=True,timeout=10)


def load(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def backup(path, home):
    folder=home/'.claude/backups';folder.mkdir(parents=True,exist_ok=True)
    target=folder/(path.name+'.'+time.strftime('%Y%m%dT%H%M%S')+'-'+uuid.uuid4().hex)
    atomic_bytes(target,path.read_bytes(),path.stat().st_mode & 0o777)
    return str(target)


def status_text(text):
    desired=shlex.quote(str(ROOT/'tools/status_line.py'))
    if not text:
        return '#!/bin/sh\ninput=$(cat)\nCODEX_STATUS_PY='+desired+'\nprintf \'%s\' "$input" | '+shlex.quote(sys.executable)+' "$CODEX_STATUS_PY"\n'
    match=re.search(r'^([A-Za-z_][A-Za-z_0-9]*)=\$\(cat\)\s*$',text,re.M)
    if not match:raise ValueError('상태줄 stdin 저장 구문을 확인할 수 없음: 파일을 보존하고 중단')
    var=match.group(1)
    lines=text.splitlines(True);result=[];assignment=False;invocation=False
    for line in lines:
        if re.match(r'^CODEX_STATUS_PY=',line):
            result.append('CODEX_STATUS_PY='+desired+'\n');assignment=True
        elif re.match(r'^CODEX_PY=',line):
            result.append('CODEX_STATUS_PY='+desired+'\nCODEX_PY="$CODEX_STATUS_PY"\n');assignment=True
        elif re.search(r'"\$CODEX_(?:PY|STATUS_PY)"',line):
            line=line.replace('</dev/null','')
            if not re.search(r'printf\s+.*\$'+re.escape(var),line):
                prefix='printf \'%s\' "$'+var+'" | '
                if '$(' in line:line=line.replace('$(', '$('+prefix,1)
                else:line=prefix+line
            result.append(line);invocation=True
        else:result.append(line)
    if not assignment or not invocation:raise ValueError('상태줄 Codex 호출 구문을 확인할 수 없음: 파일을 보존하고 중단')
    # A previous installation emits both assignments; avoid duplicate insertion.
    value=''.join(result)
    value=value.replace('CODEX_STATUS_PY='+desired+'\nCODEX_STATUS_PY='+desired+'\n', 'CODEX_STATUS_PY='+desired+'\n')
    return value


def hook_commands(state):
    return {event:dict(type='command',command=shlex.join(['env','HARNESS_STATE_DIR='+str(state),
                       sys.executable,str(ROOT/'tools/hooks'/name)]),timeout=timeout)
            for event,(name,timeout) in EVENTS.items()}


def managed_hook(item, event, recorded):
    if not isinstance(item, dict) or item.get('type') != 'command':
        return False
    command = item.get('command')
    if not isinstance(command, str):
        return False
    if command in recorded:
        return True
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    return (len(parts) == 4 and parts[0] == 'env' and parts[1].startswith('HARNESS_STATE_DIR=')
            and Path(parts[3]) == ROOT / 'tools/hooks' / EVENTS[event][0])


def update_hooks(hooks, commands, manifest, uninstall):
    history = {}
    for event, command in commands.items():
        recorded = list(manifest.get('hook_history', {}).get(event, []))
        previous = manifest.get('hooks', {}).get(event)
        if previous and previous['command'] not in recorded:
            recorded.append(previous['command'])
        if not uninstall and command['command'] not in recorded:
            recorded.append(command['command'])
        history[event] = recorded
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise ValueError(event + ' 훅 배열 형식 오류')
        result = []
        replaced = False
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get('hooks', []), list):
                raise ValueError(event + ' 훅 그룹 형식 오류')
            items = group.get('hooks', [])
            updated = []
            for item in items:
                if not managed_hook(item, event, recorded):
                    updated.append(item)
                elif not uninstall and not replaced:
                    updated.append(dict(item, **command))
                    replaced = True
            if items == updated:
                result.append(group)
            elif updated:
                result.append(dict(group, hooks=updated))
        if not uninstall and not replaced:
            result.append(dict(matcher='', hooks=[command]))
        if result or (event in hooks and not groups) or event in manifest.get('original_events', []):
            hooks[event] = result
        else:
            hooks.pop(event, None)
    return history


def install(dry_run=False,uninstall=False,reconciler_only=False,launchctl=launchctl):
    home=Path.home();state=Path(os.environ.get('HARNESS_STATE_DIR',str(home/'.local/state/codex-harness'))).expanduser().resolve()
    settings_path=home/'.claude/settings.json';status_path=home/'.claude/statusline/usage-status.sh'
    manifest_path=home/'.claude/backups/harness-v2-install.json'
    plist_path=home/'Library/LaunchAgents'/ (LABEL+'.plist')
    domain='gui/%d'%os.getuid();service=domain+'/'+LABEL
    records=[]
    def record(step,action):records.append((step,action))
    manifest=load(manifest_path,{}) if not reconciler_only else {}
    settings=None;desired_status=None;worker=[]
    if not reconciler_only:
        settings_target=settings_path.resolve()
        settings=load(settings_target,{})
        if not isinstance(settings,dict) or not isinstance(settings.get('hooks',{}),dict):raise ValueError('settings.json hooks 형식 오류')
        desired_settings=copy.deepcopy(settings)
        hooks=desired_settings.setdefault('hooks',{})
        commands=hook_commands(state)
        history=update_hooks(hooks,commands,manifest,uninstall)
        if uninstall and not hooks and not manifest.get('had_hooks','hooks' in settings):desired_settings.pop('hooks',None)
        if status_path.exists():
            current_status=status_path.read_bytes()
            if uninstall:
                if manifest.get('status_backup'):
                    installed=manifest.get('status_installed_hash')
                    if (hashlib.sha256(current_status).hexdigest()!=installed and
                            current_status!=Path(manifest['status_backup']).read_bytes()):
                        raise ValueError('설치 후 상태줄이 수정됨: 자동 복원하지 않음; 백업 '+manifest['status_backup'])
                    desired_status=Path(manifest['status_backup']).read_bytes()
                elif manifest.get('status_created'):
                    if hashlib.sha256(current_status).hexdigest()!=manifest.get('status_installed_hash'):
                        raise ValueError('설치 후 상태줄이 수정됨: 자동 삭제하지 않음')
                    desired_status=b''
            else:desired_status=status_text(current_status.decode()).encode()
        elif not uninstall:desired_status=status_text('').encode()
        if not uninstall:
            worker=setup_worker_home.plan(home/'.codex-worker',home/'.codex/auth.json',update=True)
            if any(item['action']=='conflict' for item in worker):raise ValueError('일꾼 홈 충돌: setup_worker_home.py --update 출력 확인 필요')
        record('hooks','변경' if desired_settings!=settings else '건너뜀')
        record('statusline','변경' if desired_status is not None and (not status_path.exists() or desired_status!=status_path.read_bytes()) else '건너뜀')
        if not uninstall:
            worker_changes=any(a['action'] in ('create','update') for a in worker)
            record('worker home','갱신' if worker_changes else '건너뜀')
            if any(a['action']=='warning' for a in worker):
                record('worker home config.toml','템플릿과 다름: 기존 파일 유지, 실행 시 로드하지 않음')
    value=plistlib.loads((ROOT/'tools/launchd'/ (LABEL+'.plist')).read_bytes())
    value['ProgramArguments']=[sys.executable,str(ROOT/'harness.py'),'reconcile']
    value['EnvironmentVariables'].update(HARNESS_STATE_DIR=str(state),PATH=os.environ.get('PATH','/usr/bin:/bin:/usr/sbin:/sbin'),HOME=str(home))
    desired_plist=plistlib.dumps(value)
    plist_changed=not plist_path.exists() or plist_path.read_bytes()!=desired_plist
    record('launchd plist','제거' if uninstall and plist_path.exists() else '건너뜀' if uninstall or not plist_changed else '설치')
    record('launchctl','dry-run: 실행 안 함' if dry_run else '상태 확인 후 적용')
    if not dry_run:
        if not reconciler_only:
            if not uninstall and not manifest:
                manifest=dict(hooks=commands,original_events=list(settings.get('hooks',{})),had_hooks='hooks' in settings)
            if not uninstall:
                if desired_status is not None:
                    if status_path.exists() and desired_status!=status_path.read_bytes() and not manifest.get('status_backup'):
                        manifest['status_backup']=backup(status_path,home)
                    elif not status_path.exists():manifest['status_created']=True
                    manifest['status_installed_hash']=hashlib.sha256(desired_status).hexdigest()
                manifest['hooks']=commands
                manifest['hook_history']=history
                # Persist restoration intent before touching settings/statusline.
                intent=(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n').encode()
                if not manifest_path.exists() or manifest_path.read_bytes()!=intent:
                    atomic_bytes(manifest_path,intent)
            if desired_settings!=settings:
                if settings_path.exists():backup(settings_path,home)
                mode=settings_target.stat().st_mode & 0o777 if settings_target.exists() else 0o600
                atomic_bytes(settings_target,(json.dumps(desired_settings,ensure_ascii=False,indent=2)+'\n').encode(),mode)
            if desired_status is not None and (not status_path.exists() or desired_status!=status_path.read_bytes()):
                if uninstall and status_path.exists():backup(status_path,home)
                if uninstall and desired_status==b'' and manifest.get('status_created'):status_path.unlink()
                else:atomic_bytes(status_path,desired_status,0o755)
            if not uninstall:
                if worker_changes:
                    result=subprocess.run([sys.executable,str(ROOT/'setup_worker_home.py'),str(home/'.codex-worker'),'--update'],capture_output=True,text=True)
                    if result.returncode:raise RuntimeError('일꾼 홈 갱신 실패: '+result.stdout+result.stderr)
                expected=(ROOT/'worker_home/AGENTS.md').read_bytes()
                if (home/'.codex-worker/AGENTS.md').read_bytes()!=expected:raise RuntimeError('일꾼 홈 버전 확인 실패')
        loaded=launchctl('print',service).returncode==0
        if uninstall:
            if loaded:
                result=launchctl('bootout',service)
                if result.returncode:raise RuntimeError('launchctl bootout 실패: '+result.stderr)
            if plist_path.exists():plist_path.unlink()
            if not reconciler_only and manifest_path.exists():manifest_path.unlink()
        else:
            if plist_changed and loaded:
                result=launchctl('bootout',service)
                if result.returncode:raise RuntimeError('launchctl bootout 실패: '+result.stderr)
                loaded=False
            if plist_changed:atomic_bytes(plist_path,desired_plist,0o644)
            if not loaded:
                result=launchctl('bootstrap',domain,str(plist_path))
                if result.returncode:raise RuntimeError('launchctl bootstrap 실패: '+result.stderr)
    print('| 단계 | 결과 |\n|---|---|')
    for step,action in records:print('| %s | %s |'%(step,action))
    return 0


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run',action='store_true');parser.add_argument('--uninstall',action='store_true')
    parser.add_argument('--reconciler-only',action='store_true',help='원격 기기: 정리기만 설치/제거')
    args=parser.parse_args(argv)
    try:return install(**vars(args))
    except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as exc:
        print('| 단계 | 결과 |\n|---|---|\n| 설치/제거 | 실패: %s |'%exc,file=sys.stderr);return 1


if __name__=='__main__':raise SystemExit(main())
