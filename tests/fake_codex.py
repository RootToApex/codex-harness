"""Offline Codex double. Always invoke with sys.executable, never its script path alone."""
import errno
import json
import os
import re
from pathlib import Path
import signal
import subprocess
import sys
import time


def output_under_prefix(fd, prefix):
    """Resolve inherited output fds, with an inode fallback (never skip)."""
    try:
        import fcntl
        path = os.fsdecode(fcntl.fcntl(fd, getattr(fcntl, 'F_GETPATH', 50), bytes(1024))).rstrip('\0')
    except (OSError, ValueError):
        try:
            path = os.readlink('/dev/fd/' + str(fd))
        except OSError:
            info = os.fstat(fd)
            for candidate in Path(prefix).rglob('*'):
                other = candidate.stat()
                if (info.st_dev, info.st_ino) == (other.st_dev, other.st_ino):
                    return True
            return False
    return path == prefix or path.startswith(prefix.rstrip('/') + '/')


def emit(event):
    print(json.dumps(event), flush=True)


def main():
    args = sys.argv[1:]
    scenario = os.environ.get('FAKE_CODEX_SCENARIO', 'normal')
    if args and args[0] == 'sandbox':
        separator = args.index('--')
        cwd = None
        for key, value in zip(args[1:separator], args[2:separator]):
            if key == '-c' and value.startswith('cwd='):
                cwd = json.loads(value.split('=', 1)[1])
        if os.environ.get('FAKE_CODEX_TRACE'):
            with open(os.environ['FAKE_CODEX_TRACE'], 'a') as f:
                f.write(json.dumps({'args': args, 'cwd': os.getcwd(), 'pid': os.getpid(),
                                    'environment': {k: os.environ.get(k) for k in ('PATH', 'HOME', 'TMPDIR')}}) + '\n')
        if scenario == 'sandbox_error':
            print('fake sandbox startup failed', file=sys.stderr)
            return 125
        if scenario == 'diagnostic_error' and args[-1].startswith('import sys,sqlite3;'):
            print('x' * 4096)
            return 9
        denied = os.environ.get('FAKE_CODEX_DENIED_OUTPUT_PREFIX')
        redirects = {}
        if denied:
            for fd, name in ((1, 'stdout'), (2, 'stderr')):
                if output_under_prefix(fd, denied):
                    redirects[name] = subprocess.DEVNULL
        command = args[separator + 1:]
        if scenario == 'diagnostic_timeout' and args[-1].startswith('import sys,sqlite3;'):
            command = [sys.executable, '-c',
                       "import os,signal,sys; from pathlib import Path; "
                       "print('diagnostic partial',flush=True); "
                       "print('diagnostic error',file=sys.stderr,flush=True); "
                       "Path(os.environ['TMPDIR'], 'check-ready').touch(); signal.pause()"]
        return subprocess.run(command, cwd=cwd, **redirects).returncode
    prompt = sys.stdin.read()
    resumed = 'resume' in args
    thread = args[args.index('resume') + 1] if resumed else '11111111-2222-3333-4444-555555555555'
    output = Path(args[args.index('-o') + 1])
    if os.environ.get('FAKE_CODEX_TRACE'):
        with open(os.environ['FAKE_CODEX_TRACE'], 'a') as f:
            f.write(json.dumps({'args': args, 'cwd': os.getcwd(), 'env': dict(os.environ), 'prompt': prompt, 'pid': os.getpid()}) + '\n')
    if scenario != 'no_thread':
        emit({'type': 'thread.started', 'thread_id': thread})
    emit({'type': 'turn.started'})
    if scenario == 'exit_124':
        return 124
    if scenario == 'signal_term':
        os.kill(os.getpid(), signal.SIGTERM)
    # Both modes deny direct network; use the explicit filesystem write policy.
    fs_arg = next(a for a in args if a.startswith('permissions.harness.filesystem='))
    fs = json.loads(re.sub(r'("(?:[^"\\]|\\.)*")=', r'\1:', fs_arg.split('=', 1)[1]))
    mode = 'edit' if fs.get(str(Path.cwd() / '.harness-tmp')) == 'write' else 'research'
    if mode == 'edit' and scenario.startswith('write_eperm:'):
        path = Path(scenario.split(':', 1)[1])
        error = PermissionError(errno.EPERM, os.strerror(errno.EPERM), str(path))
        print('PermissionError: ' + str(error), file=sys.stderr)
        return 1
    if mode == 'edit' and scenario not in ('no_changes',):
        Path('doc.txt').write_text('resumed\n' if resumed else 'changed\n')
    if scenario == 'nested' or (scenario == 'nested_question' and resumed):
        # Deliberately do not mkdir: the dispatcher must prepare file-scope parents.
        Path('new-area/deep/report.txt').write_text('new file\n')
    if scenario == 'binary':
        Path('data.bin').write_bytes(bytes(range(256)))
        Path('remove.txt').unlink()
        Path('new.txt').write_bytes(b'\x00\xff\x01')
        os.chmod('doc.txt', 0o755)
    if scenario in ('scope', 'scope_partial'):
        Path('outside.txt').write_text('outside\n')
    if scenario == 'secrets':
        for name in ('.env', '.env.local', 'nested/server.key', 'nested/server.pem',
                     'nested/id_ed25519', 'nested/.aws/credentials'):
            path = Path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('FAKE_SECRET_WORKER_SENTINEL')
    if scenario == 'symlink':
        Path('escape').symlink_to('/etc/passwd')
    if scenario in ('idle', 'idle_ready', 'total', 'child', 'killed_usage'):
        if scenario == 'child':
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
            Path('.harness-tmp/child.pid').write_text(str(child.pid))
        if scenario == 'killed_usage':
            path = Path(os.environ['CODEX_HOME']) / 'sessions/2026/10/15' / ('rollout-test-' + thread + '.jsonl')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({'payload': {'type': 'token_count', 'info': {'total_token_usage': {'input_tokens': 42}}}}) + '\n')
        if scenario in ('idle_ready', 'killed_usage'):
            Path(os.environ['TMPDIR'], 'worker-ready').touch()
            signal.pause()
        for i in range(1200):
            if scenario == 'total':
                emit({'type': 'heartbeat', 'n': i})
            time.sleep(0.1)
        return 0
    if scenario in ('limit', '503', 'permission', 'no_thread'):
        code = {'limit': 'usage_limit_reached', '503': 503, 'permission': 'permission_denied', 'no_thread': 503}[scenario]
        emit({'type': 'turn.failed', 'error': {'code': code, 'message': 'quota mentioned in service unavailable' if scenario == '503' else str(code)}})
        return 1
    criteria = re.findall(r'^C([1-9][0-9]*): ', prompt, re.M)
    report = {'schema_version': 2, 'status': 'completed', 'summary': '가짜 일꾼 보고',
              'criteria_results': [dict(criterion='C' + n, met=True, evidence='가짜 실행 출력') for n in criteria],
              'findings': [], 'files_read': [], 'files_changed': ['invented.txt'], 'checks': [],
              'blockers': [], 'blocking_questions': [], 'observations': [], 'remaining_work': [],
              'extension_request': None, 'sources': [], 'uncertainties': []}
    if scenario in ('question', 'nested_question') and not resumed:
        report['status'] = 'blocked'
        report['blocking_questions'] = [dict(id='Q1', question='진행 방식?', blocks=['C1'], why='기준에 필요')]
    if scenario.startswith('partial') or scenario == 'scope_partial':
        report['status'] = 'partial'
        report['remaining_work'] = [dict(id='W1', what='남은 일', criteria=['C1'])]
        if scenario == 'partial_blocked':
            report['blockers'] = [dict(id='B1', what='작업 막힘', needs='조치')]
        elif scenario == 'partial_extension':
            report['extension_request'] = dict(id='E1', what='추가 범위', why='필요')
        elif scenario == 'partial_question':
            report['blocking_questions'] = [dict(id='Q1', question='진행 방식?', blocks=['C1'], why='기준에 필요')]
    elif scenario == 'blocked':
        report['status'] = 'blocked'
        report['blockers'] = [dict(id='B1', what='작업 막힘', needs='조치')]
    elif scenario == 'extension':
        report['status'] = 'partial'
        report['remaining_work'] = [dict(id='W1', what='남은 일', criteria=['C1'])]
        report['extension_request'] = dict(id='E1', what='추가 범위', why='필요')
    elif scenario == 'observation':
        report['observations'] = [dict(id='O1', text='확인 권고')]
    elif scenario == 'failed_report':
        report['status'] = 'failed'
        report['summary'] = '가짜 실패 원인'
    elif scenario == 'unmet':
        report['criteria_results'][0]['met'] = False
    if scenario == 'error_completed':
        emit({'type': 'turn.failed', 'error': {'code': 'permission_denied', 'message': 'permission denied'}})
    if scenario == 'pipes':
        sys.stderr.write('x' * 200000)
        sys.stderr.flush()
        emit({'type': 'unknown', 'data': 'y' * 200000})
    if scenario == 'detail_output':
        # Attempt direct report writing first. The double has no real sandbox;
        # only the hub's isolation probes establish that real workers are denied.
        detail = {'findings': ['상세'] * 100}
        try:
            output.write_text(json.dumps(detail, ensure_ascii=False))
        except PermissionError:
            pass
        marker = re.search(r'상세 산출물 폴더: ("(?:[^"\\]|\\.)*")', prompt)
        if not marker:
            print('detail folder missing from prompt', file=sys.stderr)
            return 3
        folder = json.loads(marker.group(1))
        (Path(folder) / 'detail.json').write_text(json.dumps(detail, ensure_ascii=False))
        report['findings'] = [str(Path(folder) / 'detail.json')]
    if scenario.startswith('outputs_'):
        marker = re.search(r'상세 산출물 폴더: ("(?:[^"\\]|\\.)*")', prompt)
        folder = Path(json.loads(marker.group(1)))
        if scenario == 'outputs_bytes':
            with (folder / 'large').open('wb') as stream:
                stream.truncate(100 * 1024 * 1024 + 1)
        elif scenario == 'outputs_files':
            for index in range(1001):
                (folder / str(index)).write_bytes(b'')
        elif scenario == 'outputs_link':
            (folder / 'link').symlink_to(folder.parent, target_is_directory=True)
        elif scenario == 'outputs_special':
            os.mkfifo(folder / 'fifo')
    if scenario != 'no_report':
        output.write_text('{broken' if scenario == 'bad_report' else json.dumps(report, ensure_ascii=False))
    if scenario == 'bad_jsonl':
        print('not json', flush=True)
    if scenario != 'no_completed':
        emit({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'cached_input_tokens': 3, 'output_tokens': 2}})
    return 0


if __name__ == '__main__':
    sys.exit(main())
