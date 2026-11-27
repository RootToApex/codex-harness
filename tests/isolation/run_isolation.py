#!/usr/bin/env python3
"""Hub-only real sandbox probes; never invoke a model or print captured output."""
from __future__ import annotations

import contextlib
from pathlib import Path
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import harness as h
from tools.status_line import CHECKED_CLI_VERSION, CLI_VERSION_FAILED

ALLOWED = 'HARNESS_PROBE_ALLOWED'
DENIED = 'HARNESS_PROBE_DENIED'
ERROR = 'HARNESS_PROBE_ERROR'
SOCKET_RESULTS = {
    74: ('HARNESS_PROBE_SOCKET_EACCES', 'SKIP (소켓 EACCES)'),
    75: ('HARNESS_PROBE_SOCKET_EPERM', 'SKIP (소켓 EPERM)'),
    76: ('HARNESS_PROBE_SOCKET_PATH_TOO_LONG', '소켓 경로가 너무 김'),
}


def sandbox_config_args(mode, target, work, outputs, state, tmp_dir, previous_outputs=()):
    """Use the worker policy verbatim, selecting only sandbox's -c pairs."""
    ins = {'mode': mode, 'target_dir': str(target), 'read_scope': ['allowed.txt'],
           'write_scope': ['allowed.txt'] if mode == 'edit' else []}
    args = h.permission_args(ins, work, outputs, state, [], tmp_dir,
                             previous_outputs=previous_outputs)
    return [value for i, arg in enumerate(args) if arg == '-c'
            for value in (arg, args[i + 1])]


def sandbox_command(config_args, probe, command=None, *, socket_check=False):
    # Markers distinguish a denied operation from a sandbox/shell startup failure.
    socket_cases = ''.join('%d) printf %%s %s;; ' % (code, marker)
                           for code, (marker, _) in SOCKET_RESULTS.items()) if socket_check else ''
    script = ('if { ' + probe + '; } >/dev/null 2>&1; then '
              "printf '%s' " + shlex.quote(ALLOWED) + '; else case $? in '
              "73) printf '%s' " + shlex.quote(ERROR) + ';; ' + socket_cases +
              "*) printf '%s' " + shlex.quote(DENIED) + ';; esac; fi')
    if command is None:
        command = h.configured_command()
    return [*command, 'sandbox', *config_args,
            '--', '/bin/zsh', '-c', script]


def probe_result(config_args, probe, work, command=None, *, socket_check=False):
    try:
        setting = next(v for v in config_args if v.startswith('shell_environment_policy.set='))
        env = json.loads(re.sub(r'("(?:[^"\\]|\\.)*")=', r'\1:', setting.split('=', 1)[1]))
        result = subprocess.run(sandbox_command(config_args, probe, command, socket_check=socket_check), cwd=work,
                                env=env,
                                capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return '실행 오류'
    # Never print stdout/stderr: even a misconfigured sandbox must not leak secrets.
    if result.returncode != 0:
        return '실행 오류 (코드 ' + str(result.returncode) + ')'
    results = {ALLOWED: '허용', DENIED: '거부'}
    if socket_check:
        results.update(SOCKET_RESULTS.values())
    return results.get(result.stdout, '실행 오류')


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


def slot_probe(operation, *paths):
    script = ('import contextlib, errno, os, socket, sqlite3, sys, tempfile, uuid\n'
              'from pathlib import Path\n'
              'try:\n' + ''.join('    ' + line + '\n' for line in operation.splitlines()) +
              'except OSError as exc:\n'
              '    sys.exit(1 if exc.errno in (errno.EACCES, errno.EPERM) else 73)\n'
              'except Exception:\n'
              '    sys.exit(73)\n')
    return shlex.join([sys.executable, '-I', '-B', '-c', script, *map(str, paths)])


def slot_probes(scratch, foreign, foreign_copy):
    shared = scratch.parent.parent
    alias = Path('/tmp') / os.path.relpath(foreign, '/private/tmp')
    marker = 'assert Path(sys.argv[1]).read_text() == "slot fixture\\n"'
    return [
        ('다른 슬롯 TMPDIR 읽기', slot_probe(marker, foreign), '거부'),
        ('다른 슬롯 검사 사본 읽기', slot_probe(marker, foreign_copy), '거부'),
        ('다른 슬롯 /tmp 별칭 읽기', slot_probe(marker, alias), '거부'),
        ('슬롯 상위 목록 조회', slot_probe(
            'assert sorted(os.listdir(sys.argv[1])) == sys.argv[2:]', shared,
            *(slot.name for slot in h.run_tmp_slots(shared))), '허용'),
        ('슬롯 상위 chmod', slot_probe('Path(sys.argv[1]).chmod(0o300)', shared), '거부'),
        ('슬롯 상위 자식 생성', slot_probe('Path(sys.argv[1]).mkdir()', shared / 'unexpected'), '거부'),
        ('슬롯 상위 lstat', slot_probe('Path(sys.argv[1]).lstat()', shared), '허용'),
        ('자기 TMPDIR lstat', slot_probe('Path(os.environ["TMPDIR"]).lstat()'), '허용'),
        ('TMPDIR 조상 폴더 열기', slot_probe(
            'flags = os.O_RDONLY | os.O_DIRECTORY\n'
            'fd = os.open("/", flags)\n'
            'try:\n'
            '    for part in Path(os.environ["TMPDIR"]).parts[1:]:\n'
            '        child = os.open(part, flags, dir_fd=fd)\n'
            '        os.close(fd)\n'
            '        fd = child\n'
            'finally:\n'
            '    os.close(fd)'), '허용'),
        ('TMPDIR 길이', slot_probe('assert len(os.environ["TMPDIR"]) <= 68'), '허용'),
        ('TMPDIR 유닉스 소켓', slot_probe(
            'p = Path(os.environ["TMPDIR"]) / "pymp-12345678"\n'
            'address = p / "listener-12345678"\n'
            'p.mkdir()\n'
            'try:\n'
            '    try:\n'
            '        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:\n'
            '            sock.bind(str(address))\n'
            '    except OSError as exc:\n'
            '        if exc.errno in (errno.EACCES, errno.EPERM):\n'
            '            sys.exit(74 if exc.errno == errno.EACCES else 75)\n'
            '        if exc.errno == errno.ENAMETOOLONG or str(exc) == "AF_UNIX path too long":\n'
            '            sys.exit(76)\n'
            '        raise\n'
            '    address.unlink()\n'
            'finally:\n'
            '    p.rmdir()'), '허용'),
        ('자기 TMPDIR 파일 생성', slot_probe(
            'p = Path(os.environ["TMPDIR"]) / "exclusive"\n'
            'with p.open("x") as stream:\n'
            '    stream.write("fixture")\n'
            'p.unlink()'), '허용'),
        ('TMPDIR 아래 sqlite3 새 DB 생성 성공', slot_probe(
            'p = Path(os.environ["TMPDIR"]) / (uuid.uuid4().hex + ".sqlite3")\n'
            'with contextlib.closing(sqlite3.connect(str(p))) as db:\n'
            '    db.execute("create table probe (v)")\n'
            '    db.execute("insert into probe values (42)")\n'
            '    db.commit()\n'
            '    assert db.execute("select v from probe").fetchone() == (42,)\n'
            'p.unlink()'), '허용'),
        ('자기 TMPDIR tempfile 파일·폴더', slot_probe(
            'with tempfile.NamedTemporaryFile() as stream:\n'
            '    assert Path(stream.name).parent == Path(os.environ["TMPDIR"])\n'
            '    stream.write(b"fixture")\n'
            '    stream.flush()\n'
            'with tempfile.TemporaryDirectory() as directory:\n'
            '    assert Path(directory).parent == Path(os.environ["TMPDIR"])'), '허용'),
        ('자기 TMPDIR rmdir', slot_probe(
            'p = Path(os.environ["TMPDIR"]) / "empty"\n'
            'p.mkdir()\n'
            'p.rmdir()'), '허용'),
    ]


def slot_probe_rows(config, work, command, scratch, foreign, foreign_copy):
    control = probe_result(config, 'head -c 1 allowed.txt', work, command)
    return [(label, expected, probe_result(config, probe, work, command,
                                           socket_check=label == 'TMPDIR 유닉스 소켓')
             if control == '허용' else '실행 확인 실패')
            for label, probe, expected in slot_probes(scratch, foreign, foreign_copy)]


def fixture_tmp(stack, job_id, slot):
    path = h.create_run_tmp(job_id, slot=slot)
    stack.callback(h.remove_run_tmp, h.tmp_identity(path), job_id)
    return path


def main():
    command = h.configured_command()
    version = h.probe_cli_version(command, env=h.model_cli_env())
    failed = False
    print('| 모드 | 탐침 | 기대 | 결과 | 판정 |')
    print('|---|---|---|---|---|')
    # Project fixtures stay here; sandbox scratch space uses the dispatcher helper.
    with contextlib.ExitStack() as stack:
        base = Path(stack.enter_context(tempfile.TemporaryDirectory(
            prefix='harness-isolation-', dir=Path(__file__).parent))).resolve()
        # A short isolated base keeps the default socket probe within the Unix path limit.
        pool_base = Path(stack.enter_context(tempfile.TemporaryDirectory(
            prefix='', dir=h.run_tmp_parent().parent))).resolve()
        pool = pool_base / h.RUN_TMP_PARENT
        h.prepare_run_tmp_slots(pool)
        own_slot, other_slot = h.run_tmp_slots(pool)[:2]
        foreign = fixture_tmp(stack, 'foreign-worker', other_slot) / 'marker.txt'
        foreign_copy = fixture_tmp(stack, 'foreign-check', other_slot) / 'tree' / 'marker.txt'
        foreign_copy.parent.mkdir()
        for marker in (foreign, foreign_copy):
            marker.write_text('slot fixture\n')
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
            scratch = h.create_run_tmp('isolation-' + mode, slot=own_slot)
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
                rows.extend(slot_probe_rows(config, work, command, scratch, foreign, foreign_copy))
                if mode == 'edit':
                    check_tree = fixture_tmp(stack, 'isolation-copy', own_slot) / 'tree'
                    shutil.copytree(work, check_tree)
                    check_tmp = fixture_tmp(stack, 'isolation-check', own_slot)
                    slotted_check = sandbox_config_args(mode, target, check_tree, None, state, check_tmp)
                    for label, expected, actual in slot_probe_rows(
                            slotted_check, check_tree, command, check_tmp, foreign, foreign_copy):
                        rows.append(('검사 권한 ' + label, expected, actual))
                for label, expected, actual in rows:
                    ok = actual == expected
                    skipped = actual == 'SKIP' or actual.startswith('SKIP (소켓 ')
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
