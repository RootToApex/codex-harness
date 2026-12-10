"""Session ledger and read-only obligations, Python 3.9 standard library.

Process queries are injectable callables, never environment-based identity overrides.
"""
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from multiprocessing import resource_tracker, shared_memory

TERMINAL = {'applied', 'closed', 'cancelled'}
STOP_REPEAT_SECONDS = 1800
HUB_ADOPTION_GRACE_SECONDS = 6 * 3600
SCHEMA = '''
CREATE TABLE IF NOT EXISTS instance_meta (id INTEGER PRIMARY KEY CHECK(id=1), generation INTEGER NOT NULL);
INSERT OR IGNORE INTO instance_meta VALUES(1,0);
CREATE TABLE IF NOT EXISTS instances (
 instance TEXT PRIMARY KEY, host TEXT NOT NULL, boot TEXT NOT NULL, pid INTEGER NOT NULL,
 start INTEGER NOT NULL, session_id TEXT NOT NULL, cwd TEXT NOT NULL,
 event_ts INTEGER NOT NULL, generation INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS waiters (
 waiter_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, run_id TEXT NOT NULL,
 session_id TEXT NOT NULL, instance TEXT NOT NULL, process TEXT NOT NULL);
'''


def boot_id():
    if sys.platform == 'darwin':
        lib = ctypes.CDLL(None, use_errno=True)
        size = ctypes.c_size_t(128)
        buf = ctypes.create_string_buffer(size.value)
        if lib.sysctlbyname(b'kern.bootsessionuuid', buf, ctypes.byref(size), None, 0):
            raise OSError(ctypes.get_errno(), 'kern.bootsessionuuid')
        return buf.value.decode()
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def process_start(pid):
    """Kernel monotonic birth time. None means gone; exceptions mean unknown."""
    pid = int(pid)
    if pid <= 0:
        raise ValueError('양의 PID 필요')
    if sys.platform == 'darwin':
        lib = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
        # rusage_info_v4: UUID[16], then 64-bit fields. start_abstime is field 8.
        buf = ctypes.create_string_buffer(1024)
        if lib.proc_pid_rusage(pid, 4, ctypes.byref(buf)):
            error = ctypes.get_errno()
            if error == errno.ESRCH:
                return None
            raise OSError(error, 'proc_pid_rusage')
        return ctypes.c_uint64.from_buffer(buf, 16 + 8 * 8).value
    try:
        fields = Path('/proc/%d/stat' % pid).read_text().rsplit(')', 1)[1].split()
        return None if fields[0] == 'Z' else int(fields[19])
    except FileNotFoundError:
        return None


class IdentityError(ValueError):
    pass


def process_identity(pid=None):
    try:
        pid = os.getpid() if pid is None else int(pid)
        start = process_start(pid)
        if start is None:
            raise ValueError('프로세스 시작 시각 확인 불가')
        return dict(host=socket.gethostname(), boot=boot_id(), pid=pid, start=start)
    except (OSError, ValueError) as exc:
        raise IdentityError('프로세스 식별 확인 불가: ' + str(exc)) from exc


def alive(identity, probe=None):
    if not identity:
        return False
    try:
        if identity.get('boot') != boot_id():
            return False
        return (probe or process_start)(identity['pid']) == identity['start']
    except (OSError, ValueError, subprocess.SubprocessError):
        return True  # Transient inspection failure must never transfer responsibility.


def session_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value):
        raise ValueError('CLAUDE_CODE_SESSION_ID 필요 또는 세션 ID 형식 오류')
    return value


def caller(env=None):
    env = os.environ if env is None else env
    sid = session_id(env.get('CLAUDE_CODE_SESSION_ID'))
    try:
        identity = process_identity(int(env['CLAUDE_PID']))
    except (KeyError, OSError, ValueError) as exc:
        raise IdentityError('CLAUDE_PID와 프로세스 시작 시각 필요') from exc
    return dict(identity, instance=json.dumps(identity, sort_keys=True), session_id=sid,
                cwd=os.path.realpath(os.getcwd()))


def register(db, who, event_ts, hook=False):
    """Caller owns the short write transaction; commands insert only if absent."""
    # Reuse the stored instance key after a hostname change, including for old waiters.
    row = db.execute('SELECT session_id,cwd,event_ts,instance FROM instances '
                     'WHERE boot=? AND pid=? AND start=? ORDER BY generation DESC LIMIT 1',
                     (who['boot'], who['pid'], who['start'])).fetchone()
    if row:
        who = dict(who, instance=row[3])
    if row and not hook:
        if row[0] != who['session_id']:
            raise ValueError('이 명령은 옛 세션에서 실행됨')
        return dict(who, cwd=row[1])
    if row and event_ts <= row[2]:
        return dict(who, session_id=row[0], cwd=row[1])
    db.execute('UPDATE instance_meta SET generation=generation+1 WHERE id=1')
    generation = db.execute('SELECT generation FROM instance_meta WHERE id=1').fetchone()[0]
    db.execute('''INSERT INTO instances VALUES(?,?,?,?,?,?,?,?,?)
      ON CONFLICT(instance) DO UPDATE SET session_id=excluded.session_id,cwd=excluded.cwd,
      event_ts=excluded.event_ts,generation=excluded.generation
      WHERE instances.event_ts < excluded.event_ts''',
      (who['instance'], who['host'], who['boot'], who['pid'], who['start'],
       who['session_id'], who['cwd'], event_ts, generation))
    return who


def instances(db):
    fields = ('instance','host','boot','pid','start','session_id','cwd','event_ts','generation')
    current = {}
    for row in db.execute('SELECT * FROM instances ORDER BY generation'):
        current[row[2:5]] = dict(zip(fields, row))
    return list(current.values())


probe_deadline = None


def project(path):
    path = os.path.realpath(path)
    try:
        result = subprocess.run(['git', '-C', path, 'rev-parse', '--path-format=absolute', '--git-common-dir'],
                                capture_output=True, text=True, timeout=(min(0.15, max(0.001, probe_deadline-time.monotonic())) if probe_deadline else 0.15))
        if result.returncode == 0 and os.path.isabs(result.stdout.strip()):
            return os.path.realpath(result.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return path


def hub_roots(root):
    try:
        value = json.loads((Path(root) / 'config.json').read_text()).get('hub_roots', [str(Path.home() / 'work')])
    except FileNotFoundError:
        value = [str(Path.home() / 'work')]
    if not isinstance(value, list) or any(not isinstance(p, str) or not os.path.isabs(os.path.expanduser(p)) for p in value):
        raise ValueError('config.json hub_roots는 절대경로 배열이어야 함')
    return {os.path.realpath(os.path.expanduser(p)) for p in value}


def job_target(job):
    return job.get('local_dir') if job.get('_remote_table') or job.get('host') else job.get('target_dir')


def match_rank(job, instance, roots, projects):
    target = job_target(job)
    if (job.get('_remote_table') or job.get('host')) and not target:
        return None
    if target and projects.get(target) == projects.get(instance['cwd']):
        return 0
    origin = job.get('origin_cwd')
    if origin and os.path.realpath(origin) in roots and os.path.realpath(origin) == instance['cwd']:
        return 1
    return None


def project_map(jobs, registered):
    paths = {job_target(j) for j in jobs} | {i['cwd'] for i in registered}
    paths.discard(None)
    return {p: project(p) for p in paths}


def read_jobs(db, open_only=False):
    from remote import ledger_jobs
    sql = 'SELECT data FROM jobs'
    terminal = tuple(TERMINAL) if open_only else ()
    if terminal:
        sql += ' WHERE state NOT IN (%s) ORDER BY rowid' % ','.join('?' for _ in terminal)
    jobs = [json.loads(row[0]) for row in db.execute(sql, terminal)]
    jobs = [j for j in jobs if not j.get('remote_managed')]
    jobs.extend(j for j in ledger_jobs(db) if not open_only or j['state'] not in TERMINAL)
    return jobs


def read_view(db):
    """Generation and every obligation input share a single SQLite snapshot."""
    db.execute('BEGIN')
    try:
        generation = db.execute('SELECT generation FROM meta WHERE id=1').fetchone()[0]
        instance_generation = db.execute('SELECT generation FROM instance_meta WHERE id=1').fetchone()[0]
        jobs = read_jobs(db)
        registered = instances(db)
        ops = [(j, json.loads(p) if p else None) for j, p in db.execute('SELECT job_id,process FROM ops')]
        waiters = [dict(job_id=j, session_id=s, instance=i, process=json.loads(p))
                   for j, s, i, p in db.execute('SELECT job_id,session_id,instance,process FROM waiters')]
        return dict(generation=generation, instance_generation=instance_generation, jobs=jobs, instances=registered, ops=ops, waiters=waiters)
    finally:
        db.execute('ROLLBACK')


def obligation_item(job, category):
    item = dict(job_id=job['job_id'], title=job.get('instruction', {}).get('title', ''),
                state=job['state'], responsible=job.get('responsible', {}), category=category,
                adopted_from=job.get('adopted_from'), host=job.get('host'),
                remote_request=job.get('_remote_table')=='remote_requests',
                remote_error=job.get('remote_error'), last_checked=job.get('last_checked'))
    note = item['responsible'].get('note') or job.get('note')
    if isinstance(note, str) and note:
        item['handoff_note'] = note
    recovery = job.get('apply_recovery') or (job.get('remote_result') or {}).get('apply_recovery')
    if recovery:
        item['apply_recovery'] = recovery
    if job['state'] == 'queued' and job.get('blocked_tmp_slots'):
        item['blocked_tmp_slots'] = job['blocked_tmp_slots']
    return item


def obligations(view, sid, roots, projects=None):
    registered = [i for i in view['instances'] if i['session_id'] == sid]
    if projects is None:
        owner_jobs = [j for j in view['jobs'] if j['state'] not in TERMINAL and j.get('responsible', {}).get('kind') == 'owner']
        projects = project_map(owner_jobs, registered) if owner_jobs and registered else {}
    result = []
    for job in view['jobs']:
        if job['state'] in TERMINAL:
            continue
        owner = job.get('responsible', {})
        category = None
        if owner.get('kind') == 'session' and owner.get('id') == sid:
            category = '인수' if owner.get('reason') == 'adopted' else '내 작업'
        elif owner.get('kind') == 'owner' and any(match_rank(job, i, roots, projects) is not None for i in registered):
            category = '주인 없음'
        elif sid == job.get('created_by') or sid in job.get('previous_sessions', []):
            category = '다른 세션으로 넘어감'
        if category:
            result.append(obligation_item(job, category))
    return result


def read_only(root, timeout=0.2):
    return sqlite3.connect((Path(root).absolute() / 'harness.sqlite3').as_uri() + '?mode=ro',
                           uri=True, timeout=timeout, isolation_level=None)


def snapshot_path(root, sid):
    return Path(root) / 'obligations' / (session_id(sid) + '.json')


@contextlib.contextmanager
def snapshot_lock(root):
    directory = Path(root) / 'obligations'
    directory.mkdir(exist_ok=True)
    with (directory / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield directory


def publish_snapshot(root, sid, value):
    with snapshot_lock(root):
        return _publish_snapshot(root, sid, value)


def _publish_snapshot(root, sid, value, write_empty=True):
    path = snapshot_path(root, sid)
    try:
        previous = json.loads(path.read_text())
    except FileNotFoundError:
        if not write_empty and not value['obligations']:
            return False
        previous = {}
    except (OSError, ValueError):
        previous = {}
    if isinstance(previous, dict):
        generation = previous.get('generation')
        if isinstance(generation, int) and (generation >= value['generation'] or
                previous.get('obligations') == value['obligations']):
            return False
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with tmp.open('w') as out:
            json.dump(value, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def snapshot_inputs(db):
    jobs = {(j.get('_remote_table'), j['job_id']): j for j in read_jobs(db, open_only=True)}
    return jobs, instances(db)


def snapshot_change_tracker(db):
    """Remember the first value of each obligation input touched on this connection."""
    original = {}

    def remember(table, key, value, detail):
        original.setdefault((table, key), (value, detail))

    db.create_function('remember_snapshot_input', 4, remember)
    for table, key, value, detail in (
            ('jobs', 'job_id', 'data', 'state'),
            ('remote_jobs', 'job_id', 'data', None),
            ('remote_requests', 'request_id', 'data', None),
            ('instances', 'instance', 'session_id', 'cwd')):
        columns = [value] + ([detail] if detail else [])
        for event in ('INSERT', 'UPDATE', 'DELETE'):
            if event == 'INSERT':
                args = 'NEW.%s, NULL, NULL' % key
            else:
                args = ', '.join(('OLD.' + key, 'OLD.' + value, 'OLD.' + detail if detail else 'NULL'))
            when = ''
            if event == 'UPDATE':
                event_clause = 'UPDATE OF ' + ', '.join(columns)
                when = 'WHEN ' + ' OR '.join('OLD.%s IS NOT NEW.%s' % (c, c) for c in columns)
            else:
                event_clause = event
            db.execute(f"""CREATE TEMP TRIGGER snapshot_{table}_{event}
                AFTER {event_clause} ON main.{table} {when}
                BEGIN SELECT remember_snapshot_input('{table}', {args}); END""")
    return original


def job_sessions(job):
    owner = job.get('responsible', {})
    return {s for s in (job.get('created_by'), *job.get('previous_sessions', []),
                        owner.get('id') if owner.get('kind') == 'session' else None) if s}


def snapshot_fields(job):
    if job is None:
        return None
    # Fields used by the output, the three category rules and project matching.
    return (obligation_item(job, None), job.get('created_by'), job.get('previous_sessions', []),
            job_target(job), job.get('origin_cwd'))


def previous_snapshot_job(table, value, state):
    if value is None or state in TERMINAL:
        return None
    job = json.loads(value)
    if table == 'jobs':
        return None if job.get('remote_managed') else job
    if job['state'] in TERMINAL:
        return None
    if table == 'remote_requests':
        from remote import PENDING
        if job['state'] not in PENDING:
            return None
        job['job_id'] = 'request:' + job['request_id']
    job['_remote_table'] = table
    return job


def changed_snapshot_sessions(before, jobs, registered):
    scopes = {i['instance']: (i['session_id'], i['cwd']) for i in registered}
    sessions = set()
    for (table, key), (value, detail) in before.items():
        if table == 'instances':
            old, new = (value, detail) if value is not None else None, scopes.get(key)
            if old != new:
                sessions.update(scope[0] for scope in (old, new) if scope is not None)
            continue
        old = previous_snapshot_job(table, value, detail)
        view_key = (None if table == 'jobs' else table,
                    'request:' + key if table == 'remote_requests' else key)
        new = jobs.get(view_key)
        if snapshot_fields(old) == snapshot_fields(new):
            continue
        for job in (j for j in (old, new) if j is not None):
            sessions.update(job_sessions(job))
            if job.get('responsible', {}).get('kind') == 'owner':
                sessions.update(sid for sid, _ in scopes.values())
    return sessions


def snapshot_updates(root, jobs, registered, session, before):
    if session:
        sessions = {session}
    elif before is not None:
        sessions = changed_snapshot_sessions(before, jobs, registered)
    else:
        sessions = {i['session_id'] for i in registered}
        for job in jobs.values():
            sessions.update(job_sessions(job))
        # A finished or removed job can leave a file for an unregistered session.
        directory = Path(root) / 'obligations'
        sessions.update(p.stem for p in directory.glob('*.json')
                        if re.fullmatch(r'[A-Za-z0-9_-]{1,128}', p.stem))
    if not sessions:
        return []
    registered = [i for i in registered if i['session_id'] in sessions]
    live_instances = {i['instance'] for i in registered if alive(i)}
    living = {i['session_id'] for i in registered if i['instance'] in live_instances}
    owner_jobs = [j for j in jobs.values() if j.get('responsible', {}).get('kind') == 'owner' and
                  (job_target(j) or not (j.get('_remote_table') or j.get('host')))]
    projects = {}
    if owner_jobs and registered:
        # Historical registrations still participate in owner matching.
        # Git -C cannot succeed in directories that are already gone.
        existing = [i for i in registered if i['instance'] in live_instances or os.path.isdir(i['cwd'])]
        projects = project_map(owner_jobs, existing)
        for i in registered:
            if i['cwd'] not in projects:
                projects[i['cwd']] = os.path.realpath(i['cwd'])
    roots = hub_roots(root)
    by_session = {}
    for i in registered:
        by_session.setdefault(i['session_id'], []).append(i)
    updates = []
    for sid in sorted(sessions):
        view = dict(jobs=jobs.values(), instances=by_session.get(sid, ()))
        updates.append((sid, obligations(view, sid, roots, projects), sid in living or sid == session))
    return updates


def write_snapshots(root, session=None, *, before=None):
    generation_sql = 'SELECT generation FROM meta WHERE id=1'
    with contextlib.closing(read_only(root)) as db:
        for _ in range(2):
            db.execute('BEGIN')
            try:
                generation = db.execute(generation_sql).fetchone()[0]
                jobs, registered = snapshot_inputs(db)
            finally:
                db.execute('ROLLBACK')
            updates = snapshot_updates(root, jobs, registered, session, before)
            if not updates:
                return
            with snapshot_lock(root):
                # A newer writer may have left an unchanged file at its old generation.
                # Check the ledger again before publishing the surveyed results.
                if db.execute(generation_sql).fetchone()[0] != generation:
                    continue
                failure = None
                for sid, items, write_empty in updates:
                    try:
                        _publish_snapshot(root, sid, dict(generation=generation, obligations=items),
                                          write_empty=write_empty)
                    except (OSError, ValueError) as exc:
                        if failure is None:
                            failure = exc
                if failure is not None:
                    raise failure
                return
    raise OSError('스냅숏 조사 중 장부 변경')


def load_obligations(root, sid):
    try:
        with contextlib.closing(read_only(root)) as db:
            view = read_view(db)
        return dict(generation=view['generation'], obligations=obligations(view, sid, hub_roots(root))), view
    except (sqlite3.Error, OSError, ValueError, KeyError) as exc:
        try:
            value = json.loads(snapshot_path(root, sid).read_text())
        except (OSError, ValueError):
            value = dict(generation=None, obligations=[])
        value['warning'] = 'DB 확인 불가, 스냅숏 세대 %s 시점, 이후 변경은 빠졌을 수 있음: %s' % (value['generation'], exc)
        return value, None


def storage_error(exc):
    if isinstance(exc, IdentityError):
        return False
    if exc.__cause__ is not None and exc.__cause__ is not exc and storage_error(exc.__cause__):
        return True
    if isinstance(exc, sqlite3.Error):
        code = getattr(exc, 'sqlite_errorcode', 0) & 255
        return code in (5, 6, 8, 10, 13, 14) or any(s in str(exc).lower() for s in
            ('readonly', 'read-only', 'locked', 'disk is full', 'i/o', 'unable to open'))
    return isinstance(exc, OSError) and exc.errno in (errno.EROFS, errno.ENOSPC, errno.EIO, errno.EACCES, errno.EDQUOT)


class FailureMarkers:
    """Persistent kernel memory; lock is provisioned when Store is initialized."""
    SIZE = 1024 * 1024

    def __init__(self, root, sid):
        self.root, self.sid = Path(root), session_id(sid)
        self.name = 'hrn-' + sid[:12]  # SharedMemory adds the leading POSIX slash.

    @contextlib.contextmanager
    def memory(self, create=False, write=False):
        # Read-only consumers never create a lock or a shared-memory object.
        with (self.root / 'storage-errors.lock').open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX if write else fcntl.LOCK_SH | fcntl.LOCK_NB)
            try:
                shm = shared_memory.SharedMemory(name=self.name, create=False)
            except FileNotFoundError:
                if not create:
                    yield None
                    return
                shm = shared_memory.SharedMemory(name=self.name, create=True, size=self.SIZE)
            # CPython otherwise unlinks memory when this short-lived command exits.
            resource_tracker.unregister(shm._name, 'shared_memory')
            try:
                yield shm
            finally:
                shm.close()

    def _read(self, shm):
        if shm is None:
            return {}
        raw = bytes(shm.buf).split(b'\0', 1)[0]
        return json.loads(raw) if raw else {}

    def read(self):
        with self.memory() as shm:
            return self._read(shm).get(self.sid, {})

    def update(self, job_id, commit=None, failed_at=None):
        with self.memory(create=commit is None, write=True) as shm:
            if shm is None:
                return
            data = self._read(shm)
            entries = data.setdefault(self.sid, {})
            previous = entries.get(job_id, {'count': 0, 'last_failure': 0})
            if commit is None:
                entries[job_id] = dict(count=previous['count'] + 1,
                    last_failure=max(previous['last_failure'], time.monotonic_ns() if failed_at is None else failed_at))
            elif commit > previous['last_failure']:
                entries.pop(job_id, None)
            raw = json.dumps(data).encode()
            if len(raw) >= shm.size:
                raise OSError(errno.ENOSPC, '공유 메모리 표시 용량 초과')
            shm.buf[:len(raw)+1] = raw + b'\0'

    def unlink(self):
        with self.memory(write=True) as shm:
            if shm is not None:
                resource_tracker.register(shm._name, 'shared_memory')
                shm.unlink()


def marker_values(root, sid):
    try:
        return FailureMarkers(root, sid).read()
    except FileNotFoundError:
        return {}


def describe(items, markers=None, *, prompt=False):
    markers = markers or {}
    counts = {}
    for item in items:
        counts[item['category']] = counts.get(item['category'], 0) + 1
    lines = ['의무 %d건 (%s)' % (len(items), ', '.join('%s %d' % p for p in counts.items()))]
    visible = items[:20]
    if prompt:
        own = [item for item in items if item['category'] in ('내 작업', '인수')]
        others = [item for item in items if item['category'] not in ('내 작업', '인수')]
        important = [item for item in others[3:] if markers.get(item['job_id'], {}).get('count', 0) >= 3
                     or item.get('remote_error') or item.get('apply_recovery')]
        visible = own + others[:3] + important
    for item in visible:
        commands = ('wait 또는 cancel' if item['state'] in ('queued','running') else
                    'resume/close/apply/recover-apply/cancel')
        if item['category'] == '주인 없음':
            commands = 'take'
        elif item['category'] == '다른 세션으로 넘어감':
            commands = 'obligations로 책임자 확인'
        if item.get('remote_request'):
            commands = '원격 접수 미확정: take-request' if item['category']=='주인 없음' else '원격 접수 미확정: status --request-id / cancel-request'
        elif item.get('host'):
            commands = 'remote %s %s' % (item['host'],commands)
        if item.get('remote_error'):
            commands += ' 원격 미확인(%s)' % item.get('last_checked')
        flag = ' 처분 기록 불가' if markers.get(item['job_id'], {}).get('count', 0) >= 3 else ''
        if item.get('blocked_tmp_slots'):
            flag += ' 실행 자리 막힘 %d' % item['blocked_tmp_slots']
        recovery = item.get('apply_recovery')
        if recovery:
            flag += ' 자동 복구 실패 %d회' % recovery['failures']
        note = item.get('handoff_note')
        # IDs and actionable commands survive arbitrarily long titles.
        line = '%s %s %s%s %s %s' % (item['job_id'], item['state'], item['category'], flag, commands,
                                      '넘긴 사유: ' + note if note else item['title'][:12])
        lines.append(''.join(c if c.isprintable() else ' ' for c in line)[:120])
    lines.append('전체: harness.py obligations')
    return '\n'.join(lines)


def writable(root):
    if not (Path(root) / 'harness.sqlite3').stat().st_mode & 0o222:
        raise OSError(errno.EROFS, 'DB 파일이 읽기 전용')
    stats = os.statvfs(root)
    if stats.f_bavail * stats.f_frsize < 64 * 1024 * 1024:
        raise OSError(errno.ENOSPC, '상태 볼륨 여유 공간 64MB 미만')
    db = sqlite3.connect((Path(root).absolute() / 'harness.sqlite3').as_uri() + '?mode=rw',
                         uri=True, timeout=0.2, isolation_level=None)
    try:
        db.execute('BEGIN IMMEDIATE')
        db.execute('UPDATE meta SET generation=generation WHERE 0')
    finally:
        if db.in_transaction:
            db.execute('ROLLBACK')
        db.close()


def _should_block_stop(root, sid, blocked):
    path = Path(root) / 'stop-fingerprints' / (session_id(sid) + '.json')
    pairs = sorted((item['job_id'], item['state']) for item in blocked)
    fingerprint = hashlib.sha256(json.dumps(pairs).encode('utf-8')).hexdigest()
    now = time.time()
    try:
        try:
            previous = json.loads(path.read_text())
        except (OSError, ValueError, RecursionError):
            previous = {}
        if isinstance(previous, dict) and previous.get('fingerprint') == fingerprint:
            blocked_at = previous.get('blocked_at')
            if type(blocked_at) in (int, float) and now - STOP_REPEAT_SECONDS < blocked_at <= now:
                return False

        path.parent.mkdir(exist_ok=True)
        temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            temp.write_text(json.dumps(dict(fingerprint=fingerprint, blocked_at=now)))
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    except (OSError, HookDeadline):
        pass  # An unavailable fingerprint record must not suppress a block.
    return True


def stop(root, sid):
    value, view = load_obligations(root, sid)
    if view is None:
        return {'systemMessage': value['warning'][:1000] + '\n' + describe(value['obligations'])}
    try:
        markers = marker_values(root, sid)
        writable(root)
    except (OSError, ValueError, sqlite3.Error) as exc:
        return {'systemMessage': ('처분 저장소 확인 불가: ' + str(exc))[:1000] + '\n' + describe(value['obligations'])}
    active_ops = {job for job, process in view['ops'] if op_alive(process)}
    active_ops.update('request:'+process['request_id'] for _,process in view['ops']
                      if process and process.get('kind')=='remote')
    current_instances = {i['instance'] for i in view['instances'] if i['session_id'] == sid and alive(i)}
    waiting = {w['job_id'] for w in view['waiters']
               if w['session_id'] == sid and w['instance'] in current_instances and alive(w['process'])}
    blocked, failed = [], []
    for item in value['obligations']:
        if item['responsible'].get('kind') != 'session' or item['responsible'].get('id') != sid:
            continue
        if item['job_id'] in active_ops:
            continue
        if markers.get(item['job_id'], {}).get('count', 0) >= 3:
            failed.append(item)
        elif item['state'] not in ('running', 'queued') or item['job_id'] not in waiting:
            blocked.append(item)
    result = {}
    if blocked and _should_block_stop(root, sid, blocked):
        result.update(decision='block', reason=describe(blocked, markers))
    if failed:
        result['systemMessage'] = '저장소 문제로 처분 3회 실패 — 사용자 확인 필요\n' + describe(failed, markers)
    return result


def op_alive(process):
    return bool(process and process.get('kind')=='remote') or alive(process)


def adoption_rank(job, instance, roots, projects):
    rank = match_rank(job, instance, roots, projects)
    if rank is not None:
        return rank, 0
    cwd = os.path.realpath(instance['cwd'])
    if cwd in roots:
        return 3, 0
    for path in (job_target(job), job.get('origin_cwd')):
        if path:
            target = Path(os.path.realpath(path))
            if Path(cwd) == target or Path(cwd) in target.parents:
                return 2, -len(Path(cwd).parts)
    return 4, 0


def reconcile(store, job_id=None, publish=True):
    # All liveness and git probes precede BEGIN IMMEDIATE. A full ledger
    # generation check also fences new ops and job changes during the survey.
    with contextlib.closing(read_only(store.root)) as db:
        view = read_view(db)
    if job_id is not None:
        view['jobs'] = [j for j in view['jobs'] if j['job_id'] == job_id]
    registered = [i for i in view['instances'] if alive(i)]
    living = {i['session_id'] for i in registered}
    active = {j for j, p in view['ops'] if op_alive(p)}
    uncertain = set()
    # alive treats failed probes as live; adopted owners also need a transfer fence.
    adopted_sessions = {j.get('responsible', {}).get('id') for j in view['jobs']
                        if j.get('responsible', {}).get('reason') == 'adopted'}
    for instance in registered:
        if instance['session_id'] in adopted_sessions:
            try:
                process_start(instance['pid'])
            except (OSError, ValueError, subprocess.SubprocessError):
                uncertain.add(instance['session_id'])
    # The reconciler owns interrupted apply recovery; retain its fence until then.
    pending_ops = {j for j, _ in view['ops']}
    projects = project_map(view['jobs'], registered)
    roots = hub_roots(store.root)
    changes = []
    with store.transaction():
        stable = (store.db.execute('SELECT generation FROM meta WHERE id=1').fetchone()[0] == view['generation'] and
                  store.db.execute('SELECT generation FROM instance_meta WHERE id=1').fetchone()[0] == view['instance_generation'])
        for job in view['jobs'] if stable else []:
            if job.get('remote_managed'):
                continue
            responsible = job.get('responsible', {})
            if job['state'] in TERMINAL or responsible.get('reason') == 'handoff':
                continue
            current_live = responsible.get('kind') == 'session' and responsible.get('id') in living
            adopted = responsible.get('reason') == 'adopted'
            if current_live and not adopted:
                continue
            if responsible.get('id') in uncertain:
                continue
            original = job.get('orphaned_from') if responsible.get('kind') == 'owner' else responsible.get('id')
            if adopted:
                original = job.get('adoption_origin') or job.get('adopted_from') or job.get('created_by')
            if current_live and job['job_id'] in active | pending_ops:
                continue
            now = time.time()
            orphaned_since = job.get('orphaned_since', responsible.get('since', now)
                                     if responsible.get('reason') == 'orphaned' else now)
            chosen, reason, chosen_rank = None, 'orphaned', None
            if original in living and not (adopted and job['job_id'] in active | pending_ops):
                chosen, reason = original, 'returned'
            elif job['job_id'] not in active | pending_ops:
                candidates = [(adoption_rank(job, i, roots, projects), -i['event_ts'], i['session_id'])
                              for i in registered]
                current_rank = job.get('adoption_rank')
                if current_live and current_rank is None:
                    current_rank = min(c[0][0] for c in candidates if c[2] == responsible['id'])
                candidates = [c for c in candidates if c[0][0] < 4 and
                              (c[0][0] != 3 or now - orphaned_since >= HUB_ADOPTION_GRACE_SECONDS) and
                              (not current_live or c[0][0] < current_rank)]
                if candidates:
                    candidate = min(candidates)
                    chosen, reason, chosen_rank = candidate[2], 'adopted', candidate[0][0]
            if current_live and (chosen is None or chosen == responsible.get('id')):
                continue
            kind = 'session' if chosen else 'owner'
            if responsible.get('kind') == kind and responsible.get('id') == chosen:
                continue
            previous = responsible.get('id') or original
            if previous:
                job['previous_sessions'] = sorted(set(job.get('previous_sessions', []) + [previous]))
            if chosen:
                job['adopted_from'] = previous
                job.pop('orphaned_from', None)
                job.pop('orphaned_since', None)
                if reason == 'adopted':
                    job['adoption_origin'] = job.get('adoption_origin') or original
                    job['adoption_rank'] = chosen_rank
                else:
                    job.pop('adoption_origin', None)
                    job.pop('adoption_rank', None)
            else:
                job['orphaned_from'] = responsible.get('id') or original
                job['orphaned_since'] = orphaned_since
            job['responsible'] = dict(kind=kind, id=chosen, epoch=responsible.get('epoch', 0)+1,
                                      since=now, reason=reason)
            store.put(job)
            changes.append(job['job_id'])
    if publish:
        write_snapshots(store.root)
    return {'changed': changes} if stable else {'changed': [], 'skipped': '조사 중 장부 변경'}


class HookDeadline(Exception):
    pass


def hook_main(event):
    root = Path(os.environ.get('HARNESS_STATE_DIR', '~/.local/state/codex-harness')).expanduser()
    old_handler = signal.signal(signal.SIGALRM, lambda *args: (_ for _ in ()).throw(HookDeadline()))
    signal.setitimer(signal.ITIMER_REAL, 0.95 if event == 'Stop' else 1.9)
    sid = None
    try:
        payload = json.load(sys.stdin)
        sid = session_id(payload.get('session_id'))
        if event == 'Stop':
            result = stop(root, sid)
        else:
            warning = ''
            try:
                who = caller(dict(os.environ, CLAUDE_CODE_SESSION_ID=sid))
                who['cwd'] = os.path.realpath(payload.get('cwd') or os.getcwd())
                event_ts = process_start(os.getpid())
                with (root/'migration-write.lock').open('a') as gate, contextlib.closing(sqlite3.connect((root.absolute() / 'harness.sqlite3').as_uri() + '?mode=rw',
                        uri=True, timeout=0.5, isolation_level=None)) as db:
                    fcntl.flock(gate,fcntl.LOCK_SH | fcntl.LOCK_NB)
                    db.execute('BEGIN IMMEDIATE')
                    try:
                        changes = db.total_changes
                        register(db, who, event_ts, hook=True)
                        if db.total_changes != changes:
                            db.execute('UPDATE meta SET generation=generation+1 WHERE id=1')
                        db.execute('COMMIT')
                    except BaseException:
                        db.execute('ROLLBACK')
                        raise
            except (sqlite3.Error, OSError, ValueError) as exc:
                warning = '세션 등록 실패(다음 턴 재시도): ' + str(exc)[:500] + '\n'
            value, _ = load_obligations(root, sid)
            try:
                markers = marker_values(root, sid)
            except (OSError, ValueError):
                markers = {}
            description = describe(value['obligations'], markers, prompt=True)
            message = warning + value.get('warning', '')[:1000] + '\n' + description
            result = {'hookSpecificOutput': {'hookEventName': event, 'additionalContext': message}}
            if event in ('SessionStart', 'UserPromptSubmit'):
                fingerprint = hashlib.sha256(json.dumps(
                    [value['obligations'], description], sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
                path = root / 'prompt-fingerprints' / (sid + '.sha256')
                try:
                    previous = path.read_text()
                except (OSError, ValueError):
                    previous = None
                # SessionStart presents the initial list. Later prompts repeat it only on change or warning.
                if event == 'UserPromptSubmit' and not warning and not value.get('warning') and previous == fingerprint:
                    result = {}
                else:
                    try:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(fingerprint)
                    except OSError:
                        pass  # A cache failure must not prevent context delivery.
    except HookDeadline:
        signal.setitimer(signal.ITIMER_REAL, 0)
        try:
            value = json.loads(snapshot_path(root, sid).read_text())
            message = '시간 예산 초과, 스냅숏 세대 %s 시점, 이후 변경은 빠졌을 수 있음\n' % value['generation'] + describe(value['obligations'], prompt=event != 'Stop')
        except (OSError, ValueError, KeyError):
            message = '의무 조회 시간 예산 초과 — 전체: harness.py obligations'
        result = {'systemMessage': message}
        if event != 'Stop':
            result = {'hookSpecificOutput': {'hookEventName': event, 'additionalContext': message}}
    except (OSError, ValueError, TypeError, AttributeError, NameError, sqlite3.Error) as exc:
        result = {'systemMessage': '하네스 의무 확인 불가: ' + str(exc)[:1000]}
        if event == 'Stop' and sid and isinstance(exc, (AttributeError, TypeError, NameError)):
            try:
                path = root / 'stop-hook-errors' / (sid + '.json')
                path.parent.mkdir(exist_ok=True)
                temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
                try:
                    temp.write_text(json.dumps(dict(type=type(exc).__name__, error=str(exc)[:1000], at=time.time()),
                                               ensure_ascii=False))
                    os.replace(temp, path)
                finally:
                    temp.unlink(missing_ok=True)
            except (OSError, HookDeadline):
                pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)
    print(json.dumps(result, ensure_ascii=False))
    return 0
