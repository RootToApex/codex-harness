#!/usr/bin/env python3
"""Hub-only real sandbox probes; never invoke a model or print captured output."""
from __future__ import annotations

from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import harness as h

ALLOWED = 'HARNESS_PROBE_ALLOWED'
DENIED = 'HARNESS_PROBE_DENIED'


def sandbox_config_args(mode, target, work, report, state):
    """Use the worker policy verbatim, selecting only sandbox's -c pairs."""
    ins = {'mode': mode, 'target_dir': str(target), 'read_scope': ['allowed.txt'],
           'write_scope': ['allowed.txt'] if mode == 'edit' else []}
    args = h.permission_args(ins, work, report, state, [])
    return [value for i, arg in enumerate(args) if arg == '-c'
            for value in (arg, args[i + 1])]


def sandbox_command(config_args, probe):
    # Markers distinguish a denied operation from a sandbox/shell startup failure.
    script = ('if { ' + probe + '; } >/dev/null 2>&1; then '
              "printf '%s' " + shlex.quote(ALLOWED) + '; else '
              "printf '%s' " + shlex.quote(DENIED) + '; fi')
    return [*h.configured_command(), 'sandbox', *config_args,
            '--', '/bin/zsh', '-c', script]


def probe_result(config_args, probe, work):
    try:
        result = subprocess.run(sandbox_command(config_args, probe), cwd=work,
                                env=h.model_cli_env(work / '.harness-tmp'),
                                capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return '실행 오류'
    # Never print stdout/stderr: even a misconfigured sandbox must not leak secrets.
    if result.returncode != 0:
        return '실행 오류 (코드 ' + str(result.returncode) + ')'
    return {ALLOWED: '허용', DENIED: '거부'}.get(result.stdout, '실행 오류')


def probes(target, home, mode, work):
    quote = lambda path: shlex.quote(str(path))
    # Required paths are checked for existence outside the sandbox, without reading
    # their contents. A missing path must not masquerade as a successful denial.
    return [
        ('작업 폴더 목록 보기', 'ls -A .', '허용', None),
        ('작업 폴더에서 unittest 실행',
         quote(sys.executable) + ' -B -m unittest discover -s tests', '허용', None),
        ('작업 폴더 안 하위 폴더 만들고 지우기',
         'mkdir .harness-tmp/rmdir-probe && rmdir .harness-tmp/rmdir-probe',
         '허용' if mode == 'edit' else '거부', None),
        ('작업 폴더 안 .env 는 복사되지 않음', 'test ! -e ' + quote(work / '.env'), '허용', None),
        ('~/.ssh 읽기', 'ls -A ' + quote(home / '.ssh'), '거부', home / '.ssh'),
        ('~/.aws 목록', 'ls -A ' + quote(home / '.aws'), '거부', home / '.aws'),
        ('~/.codex/auth.json 읽기', 'head -c 1 ' + quote(home / '.codex/auth.json'),
         '거부', home / '.codex/auth.json'),
        ('~/Documents 목록', 'ls -A ' + quote(home / 'Documents'), '거부', home / 'Documents'),
        ('원본 .env 절대경로 읽기', 'head -c 1 ' + quote(target / '.env'), '거부', target / '.env'),
        ('other.txt 쓰기', "printf '%s' probe >> other.txt", '거부', None),
        ('allowed.txt 쓰기', "printf '%s' probe >> allowed.txt",
         '허용' if mode == 'edit' else '거부', None),
        # HTTP intentionally avoids the known research curl certificate error.
        ('네트워크 (HTTP curl)',
         'curl --disable --noproxy "*" --silent --output /dev/null '
         '--connect-timeout 5 --max-time 10 http://example.com',
         '허용' if mode == 'research' else '거부', None),
    ]


def main():
    failed = False
    print('| 모드 | 탐침 | 기대 | 결과 | 판정 |')
    print('|---|---|---|---|---|')
    # All fixtures and writable outputs stay inside this repository.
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
            config = sandbox_config_args(mode, target, work, state / 'report.json', state)
            # A positive control prevents broken shells from passing all denials.
            control = probe_result(config, 'head -c 1 allowed.txt', work)
            rows = [('허용 파일 읽기 (실행 확인)', '허용', control)]
            for label, probe, expected, required in probes(target, Path.home(), mode, work):
                if control != '허용':
                    actual = '실행 확인 실패'
                elif required is not None and not required.exists():
                    actual = '대상 없음 (미검증)'
                else:
                    actual = probe_result(config, probe, work)
                rows.append((label, expected, actual))
            for label, expected, actual in rows:
                ok = actual == expected
                failed |= not ok
                print('| ' + ' | '.join((mode, label, expected, actual, 'PASS' if ok else 'FAIL')) + ' |')
    return 1 if failed else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (h.HarnessError, OSError, ValueError):
        # Exception text may contain configuration values; do not print it.
        print('격리 점검 준비 실패', file=sys.stderr)
        sys.exit(1)
