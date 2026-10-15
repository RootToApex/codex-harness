"""Offline Codex double. Always invoke with sys.executable, never its script path alone."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def emit(event):
    print(json.dumps(event), flush=True)


def main():
    args = sys.argv[1:]
    scenario = os.environ.get('FAKE_CODEX_SCENARIO', 'normal')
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
    # Both modes share the read-only base; their explicit network policy differs.
    mode = 'research' if 'permissions.harness.network.enabled=true' in args else 'edit'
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
    if scenario == 'scope':
        Path('outside.txt').write_text('outside\n')
    if scenario == 'secrets':
        for name in ('.env', '.env.local', 'nested/server.key', 'nested/server.pem',
                     'nested/id_ed25519', 'nested/.aws/credentials'):
            path = Path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('FAKE_SECRET_WORKER_SENTINEL')
    if scenario == 'symlink':
        Path('escape').symlink_to('/etc/passwd')
    if scenario in ('idle', 'total', 'child', 'killed_usage'):
        if scenario == 'child':
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
            Path('.harness-tmp/child.pid').write_text(str(child.pid))
        if scenario == 'killed_usage':
            path = Path(os.environ['CODEX_HOME']) / 'sessions/2026/10/15' / ('rollout-test-' + thread + '.jsonl')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({'payload': {'type': 'token_count', 'info': {'total_token_usage': {'input_tokens': 42}}}}) + '\n')
        for i in range(1200):
            if scenario == 'total':
                emit({'type': 'heartbeat', 'n': i})
            time.sleep(0.1)
        return 0
    if scenario in ('limit', '503', 'permission', 'no_thread'):
        code = {'limit': 'usage_limit_reached', '503': 503, 'permission': 'permission_denied', 'no_thread': 503}[scenario]
        emit({'type': 'turn.failed', 'error': {'code': code, 'message': 'quota mentioned in service unavailable' if scenario == '503' else str(code)}})
        return 1
    report = {'status': 'done', 'summary': '가짜 일꾼 보고', 'findings': [], 'files_read': [],
              'files_changed': ['invented.txt'], 'checks': [], 'blockers': [],
              'questions': ['진행할까요?'] if scenario in ('question', 'nested_question') and not resumed else [],
              'extension_request': None, 'sources': [], 'uncertainties': []}
    if scenario.startswith('partial'):
        report['status'] = 'partial'
        if scenario == 'partial_blocked':
            report['blockers'] = ['남은 작업 막힘']
        elif scenario == 'partial_extension':
            report['extension_request'] = '추가 범위 필요'
        elif scenario == 'partial_question':
            report['questions'] = ['남은 작업을 진행할까요?']
    elif scenario == 'blocked':
        report['blockers'] = ['작업 막힘']
    elif scenario == 'extension':
        report['extension_request'] = '추가 범위 필요'
    if scenario == 'pipes':
        sys.stderr.write('x' * 200000)
        sys.stderr.flush()
        emit({'type': 'unknown', 'data': 'y' * 200000})
    if scenario != 'no_report':
        output.write_text('{broken' if scenario == 'bad_report' else json.dumps(report, ensure_ascii=False))
    if scenario == 'bad_jsonl':
        print('not json', flush=True)
    if scenario != 'no_completed':
        emit({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'cached_input_tokens': 3, 'output_tokens': 2}})
    return 0


if __name__ == '__main__':
    sys.exit(main())
