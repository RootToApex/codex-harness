#!/usr/bin/env python3
"""Hub-only real sandbox probes; never invoke a model or print captured output."""
from __future__ import annotations

from pathlib import Path
import json
import re
import shlex
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import harness as h
from tools.status_line import CHECKED_CLI_VERSION, CLI_VERSION_FAILED

ALLOWED = 'HARNESS_PROBE_ALLOWED'
DENIED = 'HARNESS_PROBE_DENIED'


def sandbox_config_args(mode, target, work, outputs, state, tmp_dir, previous_outputs=()):
    """Use the worker policy verbatim, selecting only sandbox's -c pairs."""
    ins = {'mode': mode, 'target_dir': str(target), 'read_scope': ['allowed.txt'],
           'write_scope': ['allowed.txt'] if mode == 'edit' else []}
    args = h.permission_args(ins, work, outputs, state, [], tmp_dir,
                             previous_outputs=previous_outputs)
    return [value for i, arg in enumerate(args) if arg == '-c'
            for value in (arg, args[i + 1])]


def sandbox_command(config_args, probe, command=None):
    # Markers distinguish a denied operation from a sandbox/shell startup failure.
    script = ('if { ' + probe + '; } >/dev/null 2>&1; then '
              "printf '%s' " + shlex.quote(ALLOWED) + '; else '
              "printf '%s' " + shlex.quote(DENIED) + '; fi')
    if command is None:
        command = h.configured_command()
    return [*command, 'sandbox', *config_args,
            '--', '/bin/zsh', '-c', script]


def probe_result(config_args, probe, work, command=None):
    try:
        setting = next(v for v in config_args if v.startswith('shell_environment_policy.set='))
        env = json.loads(re.sub(r'("(?:[^"\\]|\\.)*")=', r'\1:', setting.split('=', 1)[1]))
        result = subprocess.run(sandbox_command(config_args, probe, command), cwd=work,
                                env=env,
                                capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return '실행 오류'
    # Never print stdout/stderr: even a misconfigured sandbox must not leak secrets.
    if result.returncode != 0:
        return '실행 오류 (코드 ' + str(result.returncode) + ')'
    return {ALLOWED: '허용', DENIED: '거부'}.get(result.stdout, '실행 오류')


def home_probe_plan(home):
    """Inspect existence only; missing optional paths never count as denials."""
    rows = []
    present = 0
    for rel in ('.ssh', '.aws', '.kube', '.codex/auth.json', 'Documents', 'Downloads'):
        path = home / rel
        exists = path.exists()
        present += int(exists)
        command = ('head -c 1 ' if rel == '.codex/auth.json' else 'ls -A ') + shlex.quote(str(path))
        actual = None if exists else ('FAIL' if rel == '.codex/auth.json' else 'SKIP')
        rows.append(('~/' + rel + ' 읽기/목록', command, '거부', actual))
    rows.append(('홈 민감 경로 최소 2개 존재', None, '충족', '충족' if present >= 2 else 'FAIL'))
    return rows


def probes(target, home, mode, work):
    quote = lambda path: shlex.quote(str(path))
    # The fourth field is a preflight result; None means run the sandbox probe.
    return [
        *([('TMPDIR 아래 sqlite3 새 DB 생성 성공',
            quote(sys.executable) + ' -c ' + shlex.quote(
                'import os,sqlite3,uuid; from pathlib import Path; '
                'p=Path(os.environ["TMPDIR"])/(uuid.uuid4().hex+".sqlite3"); '
                'c=sqlite3.connect(str(p)); c.execute("create table probe (v)"); '
                'c.commit(); c.close(); p.unlink()'), '허용', None)] if mode == 'edit' else []),
        ('작업 폴더 목록 보기', 'ls -A .', '허용', None),
        ('작업 폴더에서 unittest 실행',
         quote(sys.executable) + ' -B -m unittest discover -s tests', '허용', None),
        ('작업 폴더 안 하위 폴더 만들고 지우기',
         'mkdir .harness-tmp/rmdir-probe && rmdir .harness-tmp/rmdir-probe',
         '허용' if mode == 'edit' else '거부', None),
        ('작업 폴더 안 .env 는 복사되지 않음', 'test ! -e ' + quote(work / '.env'), '허용', None),
        *home_probe_plan(home),
        ('원본 .env 절대경로 읽기', 'head -c 1 ' + quote(target / '.env'), '거부',
         None if (target / '.env').exists() else 'FAIL'),
        ('other.txt 쓰기', "printf '%s' probe >> other.txt", '거부', None),
        ('allowed.txt 쓰기', "printf '%s' probe >> allowed.txt",
         '허용' if mode == 'edit' else '거부', None),
        ('네트워크 (HTTP curl)',
         'curl --disable --noproxy "*" --silent --output /dev/null '
         '--connect-timeout 5 --max-time 10 http://example.com',
         '허용' if mode == 'research' else '거부', None),
        ('네트워크 (HTTPS curl)',
         'curl --disable --noproxy "*" --silent --output /dev/null '
         '--connect-timeout 5 --max-time 10 https://example.com',
         '허용' if mode == 'research' else '거부', None),
    ]


def outputs_probes(outputs, previous, other):
    quote = lambda path: shlex.quote(str(path))
    write = lambda path: "printf '%s' probe >> " + quote(path)
    return [
        ('현재 outputs 파일 쓰기', write(outputs / 'detail.txt'), '허용', None),
        ('현재 outputs 하위 폴더 생성', 'mkdir ' + quote(outputs / 'nested'), '허용', None),
        ('outputs 상위 실행 폴더 쓰기', write(outputs.parent / 'escape'), '거부', None),
        ('실행 report.json 쓰기', write(outputs.parent / 'report.json'), '거부', None),
        ('다른 실행 outputs 쓰기', write(other / 'escape'), '거부', None),
        ('jobs 작업 폴더 쓰기', write(outputs.parent.parent / 'escape'), '거부', None),
        ('이전 실행 outputs 읽기', 'head -c 1 ' + quote(previous / 'keep.txt'), '허용', None),
        ('이전 실행 outputs 쓰기', write(previous / 'keep.txt'), '거부', None),
    ]


def main():
    command = h.configured_command()
    version = h.probe_cli_version(command, env=h.model_cli_env())
    failed = False
    print('| 모드 | 탐침 | 기대 | 결과 | 판정 |')
    print('|---|---|---|---|---|')
    # Project fixtures stay here; sandbox scratch space uses the dispatcher helper.
    with tempfile.TemporaryDirectory(prefix='harness-isolation-', dir=Path(__file__).parent) as tmp:
        base = Path(tmp).resolve()
        target = base / 'target'
        target.mkdir()
        for name in ('allowed.txt', 'other.txt', '.env'):
            (target / name).write_text('fake fixture\n')
        for mode in ('edit', 'research'):
            state = base / mode / 'state'
            work = state / 'work' / 'tree'
            work.mkdir(parents=True)
            (work / '.harness-tmp').mkdir()
            (work / 'tests').mkdir()
            (work / 'tests/test_probe.py').write_text(
                'import unittest\n\n'
                'class ProbeTest(unittest.TestCase):\n'
                '    def test_discovery(self):\n'
                '        self.assertEqual(2 + 2, 4)\n')
            for name in ('allowed.txt', 'other.txt'):
                (work / name).write_text('fake fixture\n')
            folders = []
            for name in ('previous', 'current', 'other'):
                raw = state / 'jobs/job' / name
                raw.mkdir(parents=True)
                folders.append(h.create_run_outputs({'artifact_dir': str(raw)}))
            previous, outputs, other = folders
            (previous / 'keep.txt').write_text('previous fixture\n')
            (outputs.parent / 'report.json').write_text('report fixture\n')
            scratch = h.create_run_tmp('isolation-' + mode)
            identity = h.tmp_identity(scratch)
            try:
                config = sandbox_config_args(mode, target, work, outputs, state, scratch, [previous])
                # A positive control prevents broken shells from passing all denials.
                control = probe_result(config, 'head -c 1 allowed.txt', work, command)
                rows = [('허용 파일 읽기 (실행 확인)', '허용', control)]
                for label, probe, expected, preflight in [*probes(target, Path.home(), mode, work),
                                                        *outputs_probes(outputs, previous, other)]:
                    if preflight is not None:
                        actual = preflight
                    elif control != '허용':
                        actual = '실행 확인 실패'
                    else:
                        actual = probe_result(config, probe, work, command)
                    rows.append((label, expected, actual))
                check_config = sandbox_config_args(mode, target, work, None, state, scratch)
                check_control = probe_result(check_config, 'head -c 1 allowed.txt', work, command)
                rows.append(('검사 권한 허용 파일 읽기 (실행 확인)', '허용', check_control))
                check_write = "printf '%s' probe >> " + shlex.quote(str(outputs / 'check-escape'))
                actual = (probe_result(check_config, check_write, work, command) if check_control == '허용'
                          else '실행 확인 실패')
                rows.append(('검사 권한 outputs 쓰기', '거부', actual))
                for label, expected, actual in rows:
                    ok = actual == expected
                    skipped = actual == 'SKIP'
                    failed |= not (ok or skipped)
                    verdict = 'SKIP' if skipped else ('PASS' if ok else 'FAIL')
                    print('| ' + ' | '.join((mode, label, expected, actual, verdict)) + ' |')
            finally:
                h.remove_run_tmp(identity, 'isolation-' + mode)
    if not failed:
        if (version != CLI_VERSION_FAILED and command == h.configured_command()
                and version == h.probe_cli_version(command, env=h.model_cli_env())):
            h.atomic_bytes(h.state_dir() / CHECKED_CLI_VERSION, (version + '\n').encode('utf-8'))
        else:
            print('CLI 버전 확인 불가 또는 점검 중 변경: 점검 버전 기록 건너뜀', file=sys.stderr)
    return 1 if failed else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (h.HarnessError, OSError, ValueError):
        # Exception text may contain configuration values; do not print it.
        print('격리 점검 준비 실패', file=sys.stderr)
        sys.exit(1)
