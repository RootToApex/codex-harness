#!/usr/bin/env python3
"""Read-only Codex worker summary; Python 3.9 standard library only."""
import json
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import sys
import time

TAIL_BYTES = 256 * 1024
STATE_READ_ERROR = '상태 읽기 실패'
STOP_HOOK_ERROR_TTL = 3 * 86400
STOP_HOOK_ERROR_BYTES = 8192
OBSERVED_CLI_VERSION = 'codex-cli-version.txt'
CHECKED_CLI_VERSION = 'codex-isolation-version.txt'
CLI_VERSION_FAILED = '확인 실패'
CLI_VERSION_NUMBER = r'[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]+)?'


def read_cli_version(path):
    try:
        if path.is_file():
            with path.open(encoding='utf-8') as stream:
                version = stream.read(129).strip()
            if version == CLI_VERSION_FAILED or re.fullmatch(CLI_VERSION_NUMBER, version):
                return version
    except (OSError, ValueError):
        pass
    return None


def cli_version_warning(state, current):
    if current is None:
        return None
    if current == CLI_VERSION_FAILED:
        return '격리 점검 필요: Codex CLI 버전 확인 실패'
    checked = read_cli_version(state / CHECKED_CLI_VERSION)
    if checked == current:
        return None
    detail = '점검 ' + checked if checked and checked != CLI_VERSION_FAILED else '점검 기록 없음'
    return '격리 점검 필요: codex %s (%s)' % (current, detail)


def object_json(raw):
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def number(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if math.isfinite(value) and value >= 0:
            return value
    return None


def recent_stop_hook_error(state, session_id):
    if not isinstance(session_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', session_id):
        return False
    path = state / 'stop-hook-errors' / (session_id + '.json')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return False
            raw = stream.read(STOP_HOOK_ERROR_BYTES + 1)
        if len(raw) > STOP_HOOK_ERROR_BYTES:
            return False
        record = object_json(raw)
        at = record.get('at')
        now = time.time()
        return (record.get('type') in ('AttributeError', 'TypeError', 'NameError')
                and isinstance(record.get('error'), str)
                and type(at) in (int, float) and now - STOP_HOOK_ERROR_TTL <= at <= now)
    except (OSError, ValueError, RecursionError):
        return False


def stdout_info(artifact_dir):
    thread, tools = None, 0
    if not isinstance(artifact_dir, str) or not artifact_dir:
        return None, None
    try:
        with (Path(artifact_dir) / 'stdout.jsonl').open('rb') as stream:
            for line in stream:
                event = object_json(line)
                if event.get('type') == 'thread.started':
                    thread = event.get('thread_id') or thread
                if event.get('type') == 'item.completed':
                    tools += 1
        return thread, tools
    except (OSError, ValueError):
        return thread, None


def date_dirs(root, width):
    """Enumerate only one calendar level, never recurse through other folders."""
    try:
        return sorted((p for p in root.iterdir()
                       if re.fullmatch(r'\d{' + str(width) + '}', p.name)
                       and not p.is_symlink() and p.is_dir()), reverse=True)
    except OSError:
        return []


def find_rollout(worker_home, thread):
    if not isinstance(thread, str) or not re.fullmatch(r'[A-Za-z0-9-]+', thread):
        return None
    for year in date_dirs(worker_home / 'sessions', 4):
        for month in date_dirs(year, 2):
            for day in date_dirs(month, 2):
                try:
                    candidates = sorted((p for p in day.iterdir()
                                         if p.name.startswith('rollout-')
                                         and p.name.endswith('-' + thread + '.jsonl')
                                         and not p.is_symlink() and p.is_file()), reverse=True)
                    if candidates:
                        return candidates[0]
                except OSError:
                    continue
    return None


def token_usage(path):
    if path is None:
        return None
    try:
        with path.open('rb') as stream:
            stream.seek(0, 2)
            start = max(0, stream.tell() - TAIL_BYTES)
            stream.seek(start)
            lines = stream.read(TAIL_BYTES).splitlines()
        if start:
            lines = lines[1:]  # First line may start in the middle of UTF-8/JSON.
        for line in reversed(lines):
            event = object_json(line)
            payload = event.get('payload')
            if event.get('type') != 'event_msg' or not isinstance(payload, dict):
                continue
            if payload.get('type') == 'token_count':
                info = payload.get('info')
                usage = info.get('total_token_usage') if isinstance(info, dict) else None
                if not isinstance(usage, dict):
                    continue
                result = {key: number(usage.get(key)) for key in
                          ('total_tokens', 'input_tokens', 'cached_input_tokens', 'output_tokens')}
                inp, cached = result['input_tokens'], result['cached_input_tokens']
                result['new_tokens'] = max(0, inp - cached) if inp is not None and cached is not None else None
                return result
    except (OSError, ValueError):
        pass
    return None


def collect(session_id=None):
    state = Path(os.environ.get('HARNESS_STATE_DIR', '~/.local/state/codex-harness')).expanduser()
    worker = Path(os.environ.get('HARNESS_WORKER_HOME', '~/.codex-worker')).expanduser()
    result = {'counts': dict.fromkeys(('running', 'queued', 'awaiting_input', 'awaiting_continue', 'review_ready', 'failed', 'apply_interrupted'), 0), 'jobs': [],
              'owner': 0, 'orphaned': 0, 'cleanup_failed': 0, 'storage_failed': 0, 'remote_unconfirmed': 0}
    result['stop_hook_error'] = recent_stop_hook_error(state, session_id)
    version = read_cli_version(state / OBSERVED_CLI_VERSION)
    warning = cli_version_warning(state, version)
    if warning:
        result['cli_version_warning'] = warning
    db = None
    try:
        path = state.absolute() / 'harness.sqlite3'
        if not path.exists():
            result['error'] = '상태 DB 없음'
            return result
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.2)
        rows = db.execute('SELECT job_id,state,data FROM jobs').fetchall()
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'remote_jobs' in tables:
            for raw, in db.execute('SELECT data FROM remote_jobs'):
                job = object_json(raw)
                job_id, status = job.get('job_id'), job.get('state')
                if (not isinstance(job_id, str) or not job_id or not isinstance(status, str) or not status
                        or not isinstance(job.get('responsible', {}), dict)
                        or not isinstance(job.get('cleanup', {}), dict)):
                    result['error'] = STATE_READ_ERROR
                    continue
                rows.append((job_id, status, raw))
        if 'remote_requests' in tables:
            for raw, in db.execute('SELECT data FROM remote_requests'):
                request = object_json(raw)
                status = request.get('state')
                if not isinstance(status, str) or not status:
                    result['error'] = STATE_READ_ERROR
                    continue
                if status not in ('unsent', 'sent_unconfirmed', 'withdraw_unconfirmed'):
                    continue
                owner = request.get('responsible')
                if not isinstance(owner, dict) or owner.get('kind') not in ('owner', 'session'):
                    result['error'] = STATE_READ_ERROR
                    continue
                result['remote_unconfirmed'] += 1
                if owner['kind'] == 'owner':
                    result['owner'] += 1
                    result['orphaned'] += owner.get('reason') == 'orphaned'
        elif 'remote_jobs' in tables:
            result['error'] = STATE_READ_ERROR
        cleanup_jobs = set()
        if 'resources' in tables:
            cleanup_jobs = {row[0] for row in db.execute("SELECT DISTINCT job_id FROM resources WHERE state='error'")}
        else:
            result['error'] = STATE_READ_ERROR
        now = time.time()
        for job_id, status, raw in rows:
            job = object_json(raw)
            if not job:
                result['error'] = STATE_READ_ERROR
                continue
            if job.get('remote_managed'):
                continue
            if status == 'queued' and type(job.get('blocked_tmp_slots')) is int:
                result['blocked_tmp_slots'] = max(result.get('blocked_tmp_slots', 0), job['blocked_tmp_slots'])
            if job.get('remote_error'):
                result['remote_error'] = '원격 미확인(마지막 확인 시각: %s)' % job.get('last_checked')
            owner = job.get('responsible', {})
            if job.get('cleanup', {}).get('ok') is False and not job.get('cleanup', {}).get('pending'):
                cleanup_jobs.add(job_id)
            if status not in result['counts']:
                continue
            if owner.get('kind') == 'owner':
                result['owner'] += 1
                result['orphaned'] += owner.get('reason') == 'orphaned'
            if not session_id or owner.get('kind') != 'session' or owner.get('id') != session_id:
                continue
            result['counts'][status] += 1
            instruction = job.get('instruction')
            item = {'job_id': job_id, 'state': status, 'mode': job.get('mode'),
                    'title': instruction.get('title') if isinstance(instruction, dict) else None}
            result['jobs'].append(item)
            if status != 'running':
                continue
            run = {}
            run_id = job.get('latest_run_id')
            if isinstance(run_id, str):
                row = db.execute('SELECT data FROM runs WHERE run_id=? AND job_id=?', (run_id, job_id)).fetchone()
                run = object_json(row[0]) if row else {}
            thread, tools = stdout_info(run.get('artifact_dir'))
            thread = run.get('thread_id') or thread
            started = number(run.get('started'))
            item.update(thread_id=thread, tools=tools,
                        elapsed_seconds=max(0, now - started) if started is not None else None,
                        tokens=token_usage(find_rollout(worker, thread)))
        result['cleanup_failed'] = len(cleanup_jobs)
    except Exception:
        result['error'] = STATE_READ_ERROR
    finally:
        if db is not None:
            db.close()
    if session_id:
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            from lifecycle import marker_values
            markers = marker_values(state, session_id)
            result['storage_failed'] = sum(markers.get(j['job_id'], {}).get('count', 0) >= 3 for j in result['jobs'])
        except (OSError, ValueError):
            result['error'] = '저장소 실패 표시 확인 불가'
    return result


def compact(value):
    if value is None:
        return '?'
    for scale, suffix in ((1000000, 'M'), (1000, 'k')):
        if value >= scale:
            return ('%.2f' % (value / scale)).rstrip('0').rstrip('.') + suffix
    return str(int(value))


def render(result):
    counts = result['counts']
    notice = ' · 종료훅 오류' if result.get('stop_hook_error') else ''
    if result.get('cli_version_warning'):
        notice += ' · ' + result['cli_version_warning']
    if not any(counts.values()) and not any(result.get(k, 0) for k in ('owner', 'cleanup_failed', 'storage_failed','remote_unconfirmed','remote_error', 'blocked_tmp_slots')):
        if result.get('error'):
            return 'Codex ?' + notice
        return 'Codex' + notice if notice else ''
    text = 'Codex 내 ' + ' '.join(symbol + str(counts[key]) for key, symbol in
                             (('running', '▶'), ('queued', '⏸'), ('awaiting_input', '❓'), ('awaiting_continue', '🔁')) if counts[key])
    pending = sum(counts.get(k, 0) for k in ('review_ready', 'failed', 'apply_interrupted'))
    if pending:
        text += ' 📋' + str(pending)
    if not any(counts.values()):
        text += '0'
    text += ' · 주인 없음 %d(고아 %d) · 원격미확정 %d · 정리실패 %d' % (result.get('owner', 0), result.get('orphaned', 0), result.get('remote_unconfirmed',0), result.get('cleanup_failed', 0))
    if result.get('blocked_tmp_slots'):
        text += ' · 실행 자리 막힘 %d' % result['blocked_tmp_slots']
    if result.get('remote_error'):
        text += ' · ' + result['remote_error']
    if result.get('storage_failed'):
        text += ' · 처분 기록 불가 %d' % result['storage_failed']
    running = [job for job in result['jobs'] if job['state'] == 'running']
    if running:
        def total(key, tokens=False):
            values = [(job.get('tokens') or {}).get(key) if tokens else job.get(key) for job in running]
            return sum(values) if all(v is not None for v in values) else None
        times = [job.get('elapsed_seconds') for job in running]
        elapsed = max(times) if all(v is not None for v in times) else None
        duration = '?' if elapsed is None else (str(int(elapsed // 60)) + '분' if elapsed >= 60 else str(int(elapsed)) + '초')
        text += ' · ' + duration + ' · 도구 ' + compact(total('tools'))
        tokens = total('total_tokens', True)
        text += (' · 스레드 누적 ' if tokens is not None else ' · ') + compact(tokens)
        text += '(새 ' + compact(total('new_tokens', True)) + '·출력 ' + compact(total('output_tokens', True)) + ')'
    if result.get('error'):
        text += ' · ?'
    return text + notice


def main():
    try:
        payload = object_json(sys.stdin.read())
        result = collect(payload.get('session_id'))
        output = json.dumps(result, ensure_ascii=False) if '--json' in sys.argv[1:] else render(result)
        if output:
            print(output)
    except Exception:
        try:
            print('{"error":"상태 읽기 실패"}' if '--json' in sys.argv[1:] else 'Codex ?')
        except Exception:
            pass
    return 0


if __name__ == '__main__':
    if not signal.getitimer(signal.ITIMER_REAL)[0]:
        signal.alarm(1)
    sys.exit(main())
