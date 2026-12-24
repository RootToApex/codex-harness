"""Bounded, restartable reconciliation. Called only by harness.reconcile."""
import contextlib
import ctypes
import errno
import faulthandler
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import signal
import stat
import struct
import sys
import time
import uuid
import retention

# harness binds the functions below after its definitions; avoid a second __main__.
h = None
_deadline = None
_watchdog_active = False
# Preserve the 50-second cooperative budget, with room to commit and close
# before the next 60-second launchd interval.
RECONCILE_HARD_TIMEOUT = 55


@contextlib.contextmanager
def reconcile_watchdog(root):
    """A native watchdog can dump and exit even when the main thread holds the GIL."""
    global _watchdog_active
    if _watchdog_active:
        # The CLI covers Store initialization/close too; do not reset its timer.
        yield
        return
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    with (root/'reconcile-timeout.log').open('a') as trace:
        faulthandler.dump_traceback_later(RECONCILE_HARD_TIMEOUT, file=trace, exit=True)
        _watchdog_active = True
        try:
            yield
        finally:
            # Cancel before closing the fd retained by the native watchdog.
            faulthandler.cancel_dump_traceback_later()
            _watchdog_active = False


class ReconcileBudget(Exception):
    pass


def command_timeout(limit=4):
    if _deadline is None:
        return limit
    left = _deadline - time.monotonic()
    if left <= 0:
        raise ReconcileBudget('단계 시간 몫 소진')
    return min(left, limit)


@contextlib.contextmanager
def reconcile_budget(deadline):
    global _deadline
    old = _deadline
    _deadline = deadline
    previous = h.lc.probe_deadline
    h.lc.probe_deadline = deadline
    try:
        yield
    finally:
        _deadline = old
        h.lc.probe_deadline = previous


def plan_resource(store, job, run_id, kind, identity=None, *, details=None, resource_id=None):
    rid = resource_id or uuid.uuid4().hex
    with store.transaction():
        store.db.execute('INSERT INTO resources(id,job_id,kind,identity,owner_run,state,details) VALUES(?,?,?,?,?,?,?)',
                         (rid, job['job_id'], kind, json.dumps(identity) if identity else None,
                          run_id, 'planned', json.dumps(details or {})))
    return rid


def resource(store, rid):
    row = store.db.execute('SELECT id,job_id,kind,identity,owner_run,state,error,next_action,details FROM resources WHERE id=?', (rid,)).fetchone()
    result = dict(zip(('id','job_id','kind','identity','owner_run','state','error','next_action','details'), row))
    try:
        result['identity'] = json.loads(result['identity']) if result['identity'] else None
    except ValueError:
        result['identity'] = {'path': result['identity']}  # pre-phase-3 workspace
    result['details'] = json.loads(result['details'])
    return result


def activate_resource(store, rid, identity):
    if not identity:
        raise h.HarnessError('자원 식별 실패')
    with store.transaction():
        store.db.execute("UPDATE resources SET identity=?,state='live',error=NULL WHERE id=?",
                         (json.dumps(identity), rid))


def resource_state(store, rid, state, next_action=None):
    with store.transaction():
        store.db.execute('UPDATE resources SET state=?,error=NULL,next_action=? WHERE id=?', (state,next_action,rid))
        row = store.db.execute('SELECT job_id FROM resources WHERE id=?',(rid,)).fetchone()
        if row and state in ('released','retained_for_resume'):
            remaining = store.db.execute("SELECT 1 FROM resources WHERE job_id=? AND state NOT IN ('released','retained_for_resume')",row).fetchone()
            job = store.get(row[0])
            if not remaining and job['state'] not in ('queued','running'):
                status={'ok':True,'retained':job['state'] in h.RESUMABLE}
                if job.get('cleanup') != status:
                    store.patch(row[0],cleanup=status)


def resource_status(store, job):
    items = [resource(store, r[0]) for r in store.db.execute('SELECT id FROM resources WHERE job_id=?', (job['job_id'],))]
    for item in items:
        if item['state'] == 'retained_for_resume':
            item.update(reason='재개용 작업 폴더', release_when='처분되면 삭제')
            if not job.get('remote_managed'):
                item['responsible'] = job['responsible']
    return items


def cleanup_failure_status(store, job):
    failures = store.db.execute(
        'SELECT item,error FROM reconcile_failures WHERE failures>=3 ORDER BY stage,item').fetchall()
    ids = {r[0] for r in store.db.execute('SELECT id FROM resources WHERE job_id=?', (job['job_id'],))}
    errors = [e for i,e in failures if i in (job['job_id'], 'baseline:'+job['job_id']) or i in ids]
    if errors:
        return dict(ok=False, reason='정리 실패: ' + '; '.join(errors), retained=bool(job.get('work_dir')))


def cleanup_status(store, job):
    return cleanup_failure_status(store, job) or job.get('cleanup')


def wake_reconciler(store=None):
    try:
        h.coalition.launchctl('kickstart', 'gui/%d/com.codex-harness.reconcile' % os.getuid(), timeout=1)
    except (OSError, h.subprocess.SubprocessError):
        pass  # Periodic launchd run retries; waking is best effort.


def materialize_raw(store, job):
    # Paths were committed at admission; crashes here leave permanent evidence.
    run = store.run(job['latest_run_id'])
    raw = Path(run['artifact_dir'])
    raw.mkdir(parents=True, exist_ok=True)
    if job.get('instruction_path'):
        h.save_json(Path(job['instruction_path']), job['instruction'])
    if 'pending_input' in run:
        h.atomic_bytes(Path(run['input_path']), h.base64.b64decode(run['pending_input']))


def supervisor_failed(store, job, error):
    with store.transaction():
        current = store.get(job['job_id'])
        if current['latest_run_id'] != job['latest_run_id'] or current['state'] != 'queued':
            return
        state = 'awaiting_continue' if h.resumable(current) else 'failed'
        current.update(state=state, reason='supervisor_lost', supervisor_error=error,
                       cleanup={'ok':False, 'pending':True, 'retained':state=='awaiting_continue', 'reason':'정리 대기'})
        store.put(current)
        store.patch_run(job['latest_run_id'], ended=time.time(), stop_reason='supervisor_lost')
        store.db.execute("UPDATE resources SET state=? WHERE job_id=? AND kind='workspace'",
                         ('retained_for_resume' if state=='awaiting_continue' else 'live', job['job_id']))


def reconcile_items(store, stage, items, attempt, deadline, *, cursor_stage=None):
    items = sorted(set(items))
    cursor_stage = stage if cursor_stage is None else cursor_stage
    old = store.db.execute('SELECT item FROM reconcile_cursor WHERE stage=?', (cursor_stage,)).fetchone()
    cursor = old[0] if old else ''
    items = [i for i in items if i > cursor] + [i for i in items if i <= cursor]
    done = []
    for item in items:
        if time.monotonic() >= deadline:
            break
        # Record the attempt before potentially blocking work. A killed collector
        # still advances and counts that interrupted attempt as a failure.
        with store.transaction():
            store.db.execute('INSERT OR REPLACE INTO reconcile_cursor(stage,item) VALUES(?,?)', (cursor_stage,item))
            store.db.execute('''INSERT INTO reconcile_failures(stage,item,failures,error) VALUES(?,?,1,?)
                ON CONFLICT(stage,item) DO UPDATE SET failures=failures+1,error=excluded.error''',
                (stage,item,'정리 시도 중단'))
        try:
            with reconcile_budget(deadline):
                attempt(item, deadline)
        except Exception as exc:
            if getattr(store, 'reconciling', False):
                store.reconcile_item_failures.add((stage, item))
            # The alarm has fired; leave time for the failure/cursor commit.
            h.signal.setitimer(h.signal.ITIMER_REAL, 0)
            with store.transaction():
                store.db.execute('UPDATE reconcile_failures SET error=? WHERE stage=? AND item=?', (str(exc) or type(exc).__name__,stage,item))
                if store.db.execute('SELECT 1 FROM resources WHERE id=?', (item,)).fetchone():
                    store.db.execute("UPDATE resources SET state=CASE WHEN state='planned' OR (SELECT failures FROM reconcile_failures WHERE stage=? AND item=?)<3 THEN state ELSE 'error' END,error=? WHERE id=?", (stage,item,str(exc),item))
                job_id = item if store.db.execute('SELECT 1 FROM jobs WHERE job_id=?',(item,)).fetchone() else None
                if item.startswith('baseline:'):
                    job_id = item[len('baseline:'):]
                if not job_id:
                    row = store.db.execute('SELECT job_id FROM resources WHERE id=?',(item,)).fetchone()
                    job_id = row[0] if row else None
                if job_id:
                    job = store.get(job_id)
                    status = cleanup_status(store,job)
                    if status != job.get('cleanup'):
                        store.patch(job_id,cleanup=status)
            if isinstance(exc, ReconcileBudget):
                break
            if getattr(store,'reconciling',False) and deadline > time.monotonic():
                signal.setitimer(signal.ITIMER_REAL,deadline-time.monotonic())
        else:
            with store.transaction():
                store.db.execute('DELETE FROM reconcile_failures WHERE stage=? AND item=?',(stage,item))
                if item.startswith('baseline:'):
                    job = store.get(item[len('baseline:'):])
                    if (job.get('baseline_pruned') and
                            (job.get('cleanup') or {}).get('reason','').startswith('정리 실패: ')):
                        status = cleanup_failure_status(store, job) or dict(ok=True,retained=False)
                        if status != job.get('cleanup'):
                            store.patch(job['job_id'],cleanup=status)
            done.append(item)
    return done


def remove_tree_incremental(path, deadline, *, expected=None, remove_last=None):
    """Depth-first unlink with pinned dir fds; interruption leaves less work."""
    path = Path(path)
    if time.monotonic() >= deadline:
        raise ReconcileBudget('폴더 삭제 시간 몫 소진')
    if not path.exists() and not path.is_symlink():
        return
    def empty(fd, keep=None):
        for name in os.listdir(fd):
            if name == keep:
                continue
            if time.monotonic() >= deadline:
                raise ReconcileBudget('폴더 삭제 시간 몫 소진')
            try:
                entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(entry.st_mode):
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    try:
                        observed=os.fstat(child)
                        if (observed.st_dev,observed.st_ino)!=(entry.st_dev,entry.st_ino):
                            raise OSError('삭제 중 폴더 교체')
                        empty(child)
                    finally:
                        os.close(child)
                    os.rmdir(name,dir_fd=fd)
                else:
                    os.unlink(name,dir_fd=fd)
            except FileNotFoundError:
                pass
    parent = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            before=os.fstat(fd)
            if expected is not None and not os.path.samestat(before, expected):
                raise OSError('삭제 전 루트 교체')
            empty(fd, remove_last)
            after=os.stat(path.name,dir_fd=parent,follow_symlinks=False)
            if (before.st_dev,before.st_ino)!=(after.st_dev,after.st_ino):
                raise OSError('삭제 중 루트 교체')
            if remove_last is not None:
                os.unlink(remove_last, dir_fd=fd)
        finally:
            os.close(fd)
        os.rmdir(path.name,dir_fd=parent)
    finally:
        os.close(parent)


class _DarwinStatfs(ctypes.Structure):
    # Darwin statfs with 64-bit inodes (sys/mount.h).
    _fields_ = [
        ('block_size', ctypes.c_uint32),
        ('io_size', ctypes.c_int32),
        ('counts', ctypes.c_uint64 * 5),
        ('fsid', ctypes.c_int32 * 2),
        ('owner', ctypes.c_uint32),
        ('fs_type', ctypes.c_uint32),
        ('flags', ctypes.c_uint32),
        ('subtype', ctypes.c_uint32),
        ('fs_name', ctypes.c_char * 16),
        ('mountpoint', ctypes.c_char * 1024),
        ('source', ctypes.c_char * 1024),
        ('extended_flags_and_reserved', ctypes.c_uint32 * 8),
    ]


def _volume_uuid(path):
    if sys.platform != 'darwin':
        raise OSError('폴더 볼륨 UUID 확인 미지원: ' + str(path))
    lib = ctypes.CDLL(None, use_errno=True)
    statfs = getattr(lib, 'statfs$INODE64', lib.statfs)
    mount = _DarwinStatfs()
    if statfs(os.fsencode(path), ctypes.byref(mount)):
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), str(path))

    # sys/attr.h requires ATTR_VOL_INFO alongside ATTR_VOL_UUID at the volume root.
    attrs = struct.pack('=HH5I', 5, 0, 0, 0x80000000 | 0x00040000, 0, 0, 0)
    layout = struct.Struct('=I16s')
    result = ctypes.create_string_buffer(layout.size)
    nofollow = ctypes.c_ulong(1)  # FSOPT_NOFOLLOW
    if lib.getattrlist(mount.mountpoint, attrs, result, ctypes.c_size_t(layout.size), nofollow):
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), str(path))
    length, value = layout.unpack(result.raw)
    if length != layout.size or not any(value):
        raise OSError('폴더 볼륨 UUID 확인 실패: ' + str(path))
    return value.hex()


def folder_identity_record(path, info):
    volume = _volume_uuid(path)
    # The stat and the volume lookup must describe the same folder in this run.
    current = path.lstat()
    if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
        raise OSError('식별 중 폴더 교체: ' + str(path))
    return dict(path=str(path), inode=info.st_ino, volume_uuid=volume)


def folder_identity_matches(path, info, record):
    if not isinstance(record, dict) or record.get('path') != str(path) or record.get('inode') != info.st_ino:
        return False
    if 'volume_uuid' in record:
        return record['volume_uuid'] == folder_identity_record(path, info)['volume_uuid']
    return 'device' in record  # Old records have no stable volume identifier.


def _folder_stat(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise OSError('자원 폴더 링크 거부')
    if not stat.S_ISDIR(info.st_mode):
        raise OSError('자원 폴더 형식 불일치')
    return info


def folder_identity(path):
    path = Path(path)
    return folder_identity_record(path, _folder_stat(path))


def evidence_first(store, res):
    """Copy only output/receipts, verify content before any resource deletion."""
    purpose = res['details'].get('purpose', '')
    is_check_copy = res['kind'] == 'check_copy'
    if not is_check_copy and not re.fullmatch(r'check-[0-9]+', purpose):
        return
    source = Path(res['identity']['path'])
    raw = Path(store.run(res['owner_run'])['artifact_dir'])
    pairs=[]
    if source.exists():
        if is_check_copy:
            receipt_root=source/'.harness-tmp'
            if receipt_root.is_dir() and not receipt_root.is_symlink():
                for f in receipt_root.iterdir():
                    if f.is_file() and not f.is_symlink():
                        pairs.append((f,raw/('receipt-'+res['id']+'-'+f.name)))
        else:
            for suffix in ('.stdout', '.stderr', '.diagnostic.stdout', '.diagnostic.stderr'):
                f = source / (purpose + suffix)
                if f.is_file() and not f.is_symlink():
                    pairs.append((f,raw/f.name))
    preserved = {}
    for src,dest in pairs:
        command_timeout()
        data = src.read_bytes()
        expected = h.digest(data)
        if os.path.lexists(dest):
            if dest.is_file() and not dest.is_symlink() and h.digest(dest.read_bytes()) == expected:
                preserved[dest.name] = expected
                continue
            dest = raw / ('evidence-' + res['id']) / dest.name
            dest.parent.mkdir(exist_ok=True)
        h.atomic_bytes(dest, data)
        if h.digest(dest.read_bytes()) != expected:
            raise OSError('검사 출력 보존 지문 불일치')
        preserved[dest.relative_to(raw).as_posix()] = expected
    manifest = raw / ('evidence-'+res['id']+'.json')
    h.save_json(manifest, preserved)


def run_finished(store, res):
    job=store.get(res['job_id'])
    return job['latest_run_id']!=res['owner_run'] or job['state'] not in ('queued','running')


def foreign_run(store, run_id):
    if not run_id:
        return False
    row = store.db.execute("SELECT json_extract(data,'$.coalition') FROM runs WHERE run_id=?",
                           (run_id,)).fetchone()
    identity = json.loads(row[0]) if row and row[0] else {}
    known = bool(identity.get('host') and identity.get('boot'))
    if known and not h.coalition.foreign(identity):
        return False
    for rid, in store.db.execute(
            "SELECT id FROM resources WHERE owner_run=? AND kind='coalition'", (run_id,)):
        identity = resource(store, rid)['identity'] or {}
        if identity.get('host') and identity.get('boot'):
            if not h.coalition.foreign(identity):
                return False
            known = True
    return known


def retire_foreign_resources(store, res):
    job_id, run_id = res['job_id'], res['owner_run']
    if not foreign_run(store, run_id):
        return False
    reason = dict(run_id=run_id, reason='다른 호스트 기록이라 이 기기에서 정리하지 않음')
    with store.transaction():
        store.db.execute("""DELETE FROM reconcile_failures WHERE stage IN (3,4) AND item IN
                         (SELECT id FROM resources WHERE job_id=? AND owner_run=?)""",
                         (job_id, run_id))
        store.db.execute("""UPDATE resources SET state='released',error=NULL,next_action=NULL,
                         details=json_set(details,'$.foreign_host_cleanup',json(?))
                         WHERE job_id=? AND owner_run=? AND state!='released'""",
                         (json.dumps(reason), job_id, run_id))
        job = store.get(job_id)
        previous = job.get('cleanup') or {}
        remaining = store.db.execute("""SELECT 1 FROM resources WHERE job_id=?
                         AND state NOT IN ('released','retained_for_resume') LIMIT 1""", (job_id,)).fetchone()
        complete = not remaining and job['state'] not in ('queued','running')
        if complete or 'foreign-host coalition' in (previous.get('reason') or ''):
            retained = job['state'] in h.RESUMABLE
            status = cleanup_failure_status(store, job)
            if status is None:
                status = (dict(ok=True, retained=retained) if complete else
                          dict(ok=False, pending=True, retained=retained, reason='정리 대기'))
            if status != previous:
                store.patch(job_id, cleanup=status)
    return True


def reconcile_planned(store, rid, deadline):
    res=resource(store,rid)
    if res['state']!='planned' or retire_foreign_resources(store, res):
        return
    if execution_pending(store, 'run_id', res['owner_run']):
        return
    ident=res['identity'] or {}
    if res['kind'] in ('temporary','workspace','check_copy'):
        path=Path(ident['path'])
        observed = resource_folder_stat(store, res, path)
        if observed is not None:
            activate_resource(store,rid,folder_identity_record(path, observed))
        elif run_finished(store,res):
            resource_state(store,rid,'released')
        return
    if res['kind']=='worktree':
        activate_resource(store,rid,ident)
        return
    if res['kind']=='coalition':
        job=store.get(res['job_id'])
        if run_finished(store,res):
            reap_run(store,res['owner_run'],deadline)
        elif h.same_process(job.get('supervisor')):
            activate_resource(store,rid,h.coalition.identity(job['supervisor']['pid'],ident['label']))
        return
    # Exact argv tokens identify a supervisor/watchdog lost after Popen.
    result=h.subprocess.run(['/bin/ps','-axo','pid=,ppid=,command='],capture_output=True,text=True,timeout=command_timeout())
    if result.returncode:
        raise OSError('ps 자원 대조 실패')
    watcher_id=res['details'].get('watcher')
    watcher=resource(store,watcher_id) if watcher_id else None
    parent_pid=(watcher['identity'] or {}).get('pid') if watcher else None
    for line in result.stdout.splitlines():
        fields=line.strip().split(None,2)
        if len(fields)!=3: continue
        try: argv=shlex.split(fields[2])
        except ValueError: continue
        match=(res['job_id'] in argv and res['owner_run'] in argv and
               (rid in argv or (res['kind']=='supervisor' and '_supervise' in argv)))
        if not match and parent_pid and int(fields[1])==parent_pid:
            run=store.run(res['owner_run'])
            record=run.get('coalition')
            match=bool(record and h.coalition.current(record) and h.coalition.coalition_id(int(fields[0]))==record['coalition'])
        if match:
            activate_resource(store,rid,h.proc_identity(int(fields[0])))
            return
    if run_finished(store,res):
        resource_state(store,rid,'released')


def _coalitions(store, run_id):
    return [resource(store,r[0]) for r in store.db.execute("SELECT id FROM resources WHERE owner_run=? AND kind='coalition' AND state!='released'",(run_id,))]


def reap_run(store, run_id, deadline):
    cache = getattr(store,'reaped_cycle',{}) if getattr(store,'reconciling',False) else {}
    if run_id in cache:
        return cache[run_id]
    pending=False
    for res in _coalitions(store,run_id):
        ident=res['identity'] or {}
        if 'coalition' not in ident:
            # A planned record has no kernel ID yet. Recover from exact launchd PID.
            pid=h.launched_pid(ident['label'])
            if pid:
                ident=h.coalition.identity(pid,ident['label'])
                activate_resource(store,res['id'],ident)
            else:
                result=h.coalition.launchctl('remove',ident['label'],timeout=command_timeout())
                if result.returncode not in (0,3,113):
                    raise OSError('launchctl remove: '+result.stderr)
                resource_state(store,res['id'],'released')
                continue
        phase=res['next_action'] or 'term'
        done=h.coalition.reap(ident,phase,timeout=command_timeout())
        resource_state(store,res['id'],'released' if done else 'live',None if done else 'kill')
        pending |= not done
    cache[run_id] = not pending
    return not pending


def reconcile_running(store, job_id, deadline):
    job=store.get(job_id)
    if job['state']!='running' or h.same_process(job.get('supervisor')):
        return
    if foreign_run(store, job['latest_run_id']):
        return
    if not reap_run(store,job['latest_run_id'],deadline):
        return
    run=store.run(job['latest_run_id'])
    app = h.app_transport.transport(job) == h.app_transport.NAME
    if app:
        h.app_transport.close_delivery(store, run['run_id'])
    for res in resource_status(store,job):
        if res['owner_run']==run['run_id'] and res['kind'] in ('temporary','check_copy') and res['identity'] and 'inode' in res['identity']:
            if run.get('tmp_slot'):
                path = Path(res['identity']['path'])
                observed = resource_folder_stat(store, res, path)
                if observed is None:
                    continue
                if not folder_identity_matches(path, observed, res['identity']):
                    raise OSError('자원 폴더 식별 불일치')
            evidence_first(store,res)
    raw=Path(run['artifact_dir'])
    stdout=(raw/'stdout.jsonl').read_text(errors='replace') if (raw/'stdout.jsonl').exists() else ''
    parsed=h._parse_result(stdout)
    mismatch=h.recover_run_record(store,job,run,'supervisor_lost')
    if 'outputs' not in run and h.run_outputs(run).exists():
        run=store.patch_run(run['run_id'],outputs=h.collect_outputs(run))
    violations=h.preserve(store,store.get(job_id),run)
    job=store.get(job_id)
    report=None; errors=[]
    try:
        report=h.read_json(raw/'report.json')
        h.validate_schema(report,h.read_json(h.ROOT/'schemas/report.schema.json'))
        errors=h.validate_report_semantics(report,job['instruction']['acceptance_criteria'])
    except (OSError,ValueError,h.HarnessError) as exc:
        errors=[str(exc)]
    errors.extend(run.get('outputs',{}).get('violations',[]))
    stop='thread_mismatch' if mismatch else run.get('stop_reason')
    # No report and no other observed fault: supervisor loss is recoverable only
    # with the same checkpoint/thread/workspace conditions as ordinary execution.
    if not (raw/'report.json').exists() and not stop and not parsed['errors'] and run.get('exit_code') in (None,0):
        reason='supervisor_lost'
    else:
        stderr=(raw/'stderr.txt').read_text(errors='replace') if (raw/'stderr.txt').exists() else ''
        exit_code = 0 if app and parsed['completed'] else run.get('exit_code')
        reason=h.execution_reason(parsed,exit_code if exit_code is not None else 0,
                                  stop,errors,report,stderr)
    state=('cancelled' if reason=='cancelled' else
           'review_ready' if reason=='completed' else
           'awaiting_input' if reason=='blocking_questions' else
           'awaiting_continue' if reason in {'supervisor_lost','partial','blockers','report_contract',
               'idle_timeout','total_timeout','usage_limit','transient_error'} else 'failed')
    if state=='review_ready':
        verification=job.get('verification',[])
        if h.missing_harness_checks(job,run,verification,legacy_phase='recovery'):
            state,reason='awaiting_continue','checks_failed'
    store.patch(job_id,summary=(report.get('summary','')[:600] if isinstance(report,dict) else ''),
                blocking_questions=(report.get('blocking_questions',[]) if isinstance(report,dict) else []),
                report_errors=errors)
    if violations:
        state,reason='failed','scope_violation'
    h.finish(store,job_id,state,reason,run['run_id'])


def reconcile_queued(store, job_id, deadline):
    with h.file_lock(store.root/'dispatch.lock',blocking=False) as locked:
        if locked:
            restart_queued(store, job_id, deadline)


def restart_queued(store, job_id, deadline):
    job=store.get(job_id)
    if job['state']!='queued' or h.same_process(job.get('supervisor')):
        return
    if foreign_run(store, job['latest_run_id']):
        return
    if h.launched_pid(h.supervisor_label(job)):
        return  # submit succeeded but self-publication has not finished
    # A former queued supervisor may have left descendants as it died.
    if not reap_run(store,job['latest_run_id'],deadline):
        return
    try:
        h.spawn_supervisor(store,job)
    except (OSError,h.HarnessError,h.subprocess.SubprocessError) as exc:
        supervisor_failed(store,job,str(exc))


PROCESS_RESOURCES = ('coalition', 'supervisor', 'watcher', 'worker', 'check', 'diagnostic')
TEMPORARY_RESOURCES = ('temporary', 'check_copy')


def pending_resources(store, run_id, kinds):
    placeholders = ','.join('?' for _ in kinds)
    return store.db.execute("SELECT 1 FROM resources WHERE owner_run=? AND state!='released' AND kind IN ("
                            + placeholders + ') LIMIT 1', (run_id, *kinds)).fetchone()


def resource_folder_stat(store, res, path):
    try:
        if res['kind'] in TEMPORARY_RESOURCES:
            lease = store.run(res['owner_run']).get('tmp_slot')
            if lease:
                slot = h.checked_run_slot(lease, cleanup=True)
                if slot is None:
                    return None
                h.verify_slot_lease(slot, res['owner_run'])
                temporary = path.parent if res['kind'] == 'check_copy' else path
                prefix = 'codex-harness-' + res['job_id'][:8] + '-'
                if temporary.parent != slot or not (
                        h.SHORT_RUN_TMP_NAME.fullmatch(temporary.name) or
                        re.fullmatch(re.escape(prefix) + '[0-9a-f]{32}', temporary.name)):
                    raise OSError('임시 자원 경로 불일치')
                if res['kind'] == 'check_copy':
                    if path.name != 'tree' or res['details'].get('parent') != str(temporary):
                        raise OSError('검사 사본 경로 불일치')
                    info = h._tmp_stat(temporary)
                    row = store.db.execute("""SELECT identity FROM resources WHERE owner_run=?
                                            AND kind='temporary' AND state!='released'
                                            AND json_extract(identity,'$.path')=?""",
                                           (res['owner_run'], str(temporary))).fetchone()
                    if not row or not folder_identity_matches(temporary, info, json.loads(row[0])):
                        raise OSError('검사 사본 상위 폴더 식별 불일치')
                else:
                    return h._tmp_stat(path)
        return _folder_stat(path)
    except FileNotFoundError:
        return None


def release_run_slot(store, res):
    run_id = res['owner_run']
    if pending_resources(store, run_id, PROCESS_RESOURCES + TEMPORARY_RESOURCES):
        return
    slot = h.checked_run_slot(res['identity'], cleanup=True)
    if slot is not None:
        contents = os.listdir(slot)
        if contents:
            if contents != [h.RUN_SLOT_LEASE]:
                raise OSError('임시 슬롯에 미회수 항목 남음: ' + str(slot))
            h.verify_slot_lease(slot, run_id)
            (slot / h.RUN_SLOT_LEASE).unlink()
    resource_state(store, res['id'], 'released')


def old_orphan_tree(path, cutoff, deadline, interrupted=None):
    """Inspect ages through directory descriptors without following child links."""
    def recent(info):
        if info.st_mtime <= cutoff:
            return False
        # A killed collector's own unlinks touch only directories, within its hard timeout.
        return not (interrupted is not None and stat.S_ISDIR(info.st_mode) and info.st_birthtime <= cutoff and
                    interrupted <= info.st_mtime <= interrupted + RECONCILE_HARD_TIMEOUT)
    def old(fd):
        retention.check_deadline(deadline)
        if recent(os.fstat(fd)):
            return False
        for name in os.listdir(fd):
            retention.check_deadline(deadline)
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if recent(info) or stat.S_ISLNK(info.st_mode):
                return False
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    if not os.path.samestat(info, os.fstat(child)) or not old(child):
                        return False
                finally:
                    os.close(child)
        return True
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return old(fd)
    finally:
        os.close(fd)


RECONCILE_LEASE = 'reconcile-'
LEASE_MAX_BYTES = 4096


def dead_lease(content, info):
    """Whether the collector that wrote this lease is certainly gone."""
    if not content.startswith(RECONCILE_LEASE):
        return False
    owner = content[len(RECONCILE_LEASE):]
    if re.fullmatch('[0-9a-f]{32}', owner):
        return info.st_mtime < time.time() - 86400  # Old leases name no process.
    try:
        identity = json.loads(owner)
        boot = identity.pop('boot')
    except (ValueError, RecursionError, AttributeError, KeyError, TypeError):
        return False
    if (not isinstance(boot, str) or not boot or set(identity) != {'pid', 'pgid', 'birth'} or
            type(identity['pid']) is not int or identity['pid'] <= 0):
        return False
    return boot != h.lc.boot_id() or not h.same_process(identity)


def reclaim_dead_lease(slot, observed):
    """Remove a killed collector's lease and return its time; None preserves the slot."""
    fd = os.open(slot, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not os.path.samestat(os.fstat(fd), observed):
            raise OSError('임시 슬롯 교체')
        try:
            # Only holders of this lock remove a lease they did not create.
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            marker = os.open(h.RUN_SLOT_LEASE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except OSError:
            return None
        with os.fdopen(marker, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                    stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or info.st_size > LEASE_MAX_BYTES):
                return None
            content = stream.read(LEASE_MAX_BYTES).decode(errors='replace')
        if not dead_lease(content, info):
            return None
        if not os.path.samestat(os.stat(h.RUN_SLOT_LEASE, dir_fd=fd, follow_symlinks=False), info):
            return None
        os.unlink(h.RUN_SLOT_LEASE, dir_fd=fd)
        return info.st_mtime
    finally:
        os.close(fd)


def publish_lease(store, slot, fd):
    """Put a complete lease in the slot in one step; None means another lease won.

    The caller's store transaction serializes use of the per-store draft.
    """
    draft = slot.parent / (h.RUN_SLOT_LEASE + '-' + h.digest(os.fsencode(store.root))[:16])
    with contextlib.suppress(FileNotFoundError):
        draft.unlink()  # A killed collector may have left it; it never blocks a slot.
    owner = dict(h.proc_identity(os.getpid()), boot=h.lc.boot_id())
    marker = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(marker, 'wb') as stream:
        info = os.fstat(stream.fileno())
        stream.write((RECONCILE_LEASE + json.dumps(owner)).encode())
        stream.flush()
        os.fsync(stream.fileno())
    # link+unlink would leave a two-link lease if interrupted; plain rename could replace a live one.
    lib = ctypes.CDLL(None, use_errno=True)
    if lib.renameatx_np(fd, os.fsencode(draft), fd, os.fsencode(h.RUN_SLOT_LEASE), 4):  # RENAME_EXCL
        number = ctypes.get_errno()
        draft.unlink()
        if number == errno.EEXIST:
            return None
        raise OSError(number, os.strerror(number), str(slot))
    return info


def reconcile_orphan_slot(store, slot, deadline):
    """Fence an unrecorded slot before deleting old contents; uncertainty preserves it."""
    try:
        if slot.parent.parent.resolve(strict=True) != slot.parent.parent:
            raise OSError('임시 상위 경로 교체')
        h._tmp_parent_stat(slot.parent)
        observed = h._tmp_stat(slot)
        names = os.listdir(slot)
    except FileNotFoundError:
        return
    interrupted = None
    if h.RUN_SLOT_LEASE in names:
        interrupted = reclaim_dead_lease(slot, observed)
        if interrupted is None:
            return
        names.remove(h.RUN_SLOT_LEASE)
    if not names:
        return
    if any(not h.SHORT_RUN_TMP_NAME.fullmatch(name) for name in names):
        return
    cutoff = time.time() - 86400
    candidates = []
    for name in names:
        path = slot / name
        info = h._tmp_stat(path)
        if not old_orphan_tree(path, cutoff, deadline, interrupted):
            return
        candidates.append((path, info))
    generation = store.db.execute('SELECT generation FROM meta WHERE id=1').fetchone()[0]
    # Released records also protect paths; another store's live use is fenced by .lease.
    for raw, in store.db.execute('SELECT identity FROM resources UNION ALL SELECT details FROM resources '
                                 'UNION ALL SELECT data FROM runs'):
        retention.check_deadline(deadline)
        try:
            values = [json.loads(raw)] if raw else []
        except ValueError:
            if not raw.startswith('/'):
                raise OSError('자원·실행 경로 참조 해석 불가') from None
            values = [raw]
        while values:
            value = values.pop()
            if isinstance(value, dict):
                values.extend(value.values())
            elif isinstance(value, list):
                values.extend(value)
            elif isinstance(value, str) and value.startswith('/'):
                path = Path(os.path.normpath(value))
                # Every slot loan names the shared pool folder; that is not a use of this slot.
                if path != slot.parent and (path == slot or slot in path.parents or path in slot.parents):
                    return
    for path, _ in candidates:
        result = h.subprocess.run(['/usr/sbin/lsof', '-nP', '-F', 'p', '+D', str(path)],
                                  capture_output=True, text=True,
                                  timeout=min(command_timeout(), max(.001, deadline - time.monotonic())))
        if result.returncode != 1 or result.stdout or result.stderr:
            raise OSError('미기록 임시 폴더의 열린 프로세스 없음 확인 불가: ' + str(path))
    fd = os.open(slot, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    lease = None
    try:
        if not os.path.samestat(os.fstat(fd), observed):
            raise OSError('임시 슬롯 교체')
        with store.transaction():
            if store.db.execute('SELECT generation FROM meta WHERE id=1').fetchone()[0] != generation:
                return
            lease = publish_lease(store, slot, fd)
            if lease is None:
                return
        for path, info in candidates:
            retention.check_deadline(deadline)
            if not os.path.samestat(slot.lstat(), observed):
                raise OSError('임시 슬롯 교체')
            if store.db.execute('SELECT generation FROM meta WHERE id=1').fetchone()[0] != generation:
                return
            if not old_orphan_tree(path, cutoff, deadline, interrupted):
                return
            remove_tree_incremental(path, deadline, expected=info)
    finally:
        try:
            if lease is not None:
                current = os.stat(h.RUN_SLOT_LEASE, dir_fd=fd, follow_symlinks=False)
                if not os.path.samestat(current, lease):
                    raise OSError('회수 대여 표시 교체')
                os.unlink(h.RUN_SLOT_LEASE, dir_fd=fd)
        finally:
            os.close(fd)


def reconcile_resource(store, rid, deadline):
    res=resource(store,rid)
    if res['state']=='released' or retire_foreign_resources(store, res) or not run_finished(store,res):
        return
    job=store.get(res['job_id'])
    workspace = res['kind'] in ('workspace', 'worktree')
    if execution_pending(store, 'job_id' if workspace else 'run_id',
                         res['job_id'] if workspace else res['owner_run']):
        return
    ident=res['identity'] or {}
    if res['kind'] in ('workspace','worktree') and job['state'] in h.RESUMABLE and h.resumable(job):
        resource_state(store,rid,'retained_for_resume')
        return
    if not reap_run(store,res['owner_run'],deadline):
        return
    if res['kind']=='coalition':
        return
    if res['kind']=='tmp_slot':
        release_run_slot(store, res)
        return
    if res['kind'] in PROCESS_RESOURCES:
        boot_records=[resource(store,r[0]) for r in store.db.execute("SELECT id FROM resources WHERE owner_run=? AND kind='coalition'",(res['owner_run'],))]
        if any(r['identity'] and 'boot' in r['identity'] and not h.coalition.current(r['identity']) for r in boot_records):
            resource_state(store,rid,'released')
            return
        if ident.get('pid') and h.same_process(ident):
            # Old records without a coalition: signal only the exact process.
            os.kill(ident['pid'], signal.SIGKILL if res['next_action']=='kill' else signal.SIGTERM)
            resource_state(store,rid,'live','kill')
            return
        resource_state(store,rid,'released')
        return
    if res['kind']=='worktree':
        release_worktree(job,ident,verify_existing=True)
    else:
        path=Path(ident['path'])
        slotted = res['kind'] in TEMPORARY_RESOURCES and store.run(res['owner_run']).get('tmp_slot')
        if slotted and pending_resources(store, res['owner_run'], PROCESS_RESOURCES):
            return
        observed = resource_folder_stat(store, res, path)
        if observed is not None:
            if not folder_identity_matches(path,observed,ident):
                raise OSError('자원 폴더 식별 불일치')
            if res['kind']=='workspace':
                verify_workspace_evidence(job)
                # worktree registration is independent of folder existence.
                release_worktree(job,dict(path=job['work_dir'],git_root=job.get('git_root')))
            elif res['kind']=='temporary':
                # Copy receipts before deleting the parent containing a check copy.
                children=[resource(store,r[0]) for r in store.db.execute("SELECT id FROM resources WHERE owner_run=? AND kind='check_copy' AND state!='released'",(res['owner_run'],))]
                for child in children:
                    if child['details'].get('parent')==str(path):
                        reconcile_resource(store,child['id'],deadline)
                evidence_first(store,res)
            elif res['kind']=='check_copy':
                evidence_first(store,res)
            if slotted:
                remove_tree_incremental(path,deadline,expected=observed)
            else:
                remove_tree_incremental(path,deadline)
        elif res['kind']=='workspace':
            release_worktree(job,dict(path=job['work_dir'],git_root=job.get('git_root')))
    resource_state(store,rid,'released')
    remaining=store.db.execute("SELECT 1 FROM resources WHERE job_id=? AND state NOT IN ('released','retained_for_resume')",(job['job_id'],)).fetchone()
    if not remaining:
        status={'ok':True,'retained':job['state'] in h.RESUMABLE}
        if job.get('cleanup') != status:
            store.patch(job['job_id'],cleanup=status)


def verify_workspace_evidence(job):
    if not job.get('preservation',{}).get('ok'):
        raise OSError('보존 미완료; 작업 폴더 유지')
    raw=Path(job['bundle_path']).parent
    if h.digest(h.canonical(h.read_json(Path(job['bundle_path']))))!=job['change_hash']:
        raise OSError('보존 지문 불일치')
    try:
        h.verify_manifest(raw)
    except h.HarnessError as exc:
        raise OSError(str(exc)) from exc


def release_worktree(job, ident, *, verify_existing=False):
    root=ident.get('git_root') or job.get('git_root')
    if root:
        root=Path(root)
        try:
            root.stat()
        except FileNotFoundError:
            return  # No repository remains to hold this registration.
    if verify_existing and Path(ident['path']).exists():
        verify_workspace_evidence(job)
    if not root:
        return
    try:
        (root / '.git').lstat()
    except FileNotFoundError:
        # git_root is the recorded --show-toplevel; do not discover a parent repo.
        return
    path=ident['path']
    result=h.git(root,'worktree','list','--porcelain','-z')
    if b'worktree '+os.fsencode(path) not in result.stdout.split(b'\0'):
        return
    marker=Path(path)/'.git'
    try:
        marker.lstat()
    except FileNotFoundError:
        remove_stale_worktree_registration(root, marker)
    else:
        # Explicit path removes only this job's registration; never global prune.
        h.git(root,'worktree','remove','--force','--force',path)


def remove_stale_worktree_registration(root, marker):
    result = h.git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    common_dir = Path(os.fsdecode(result.stdout.removesuffix(b'\n')))
    if not common_dir.is_absolute():
        raise OSError('Git 공통 디렉터리 경로 불일치')
    worktrees = common_dir.resolve(strict=True) / 'worktrees'
    target = os.fsencode(marker)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    matches = []
    parent = os.open(worktrees, directory_flags)
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                try:
                    fd = os.open(entry.name, directory_flags, dir_fd=parent)
                    try:
                        info = os.stat('gitdir', dir_fd=fd, follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode):
                            continue
                        marker_fd = os.open('gitdir', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                        with os.fdopen(marker_fd, 'rb') as gitdir:
                            if not os.path.samestat(info, os.fstat(gitdir.fileno())):
                                raise OSError('확인 중 Git 등록 파일 교체')
                            if gitdir.read(len(target)+2).removesuffix(b'\n') == target:
                                matches.append((entry.name, os.fstat(fd)))
                    finally:
                        os.close(fd)
                except FileNotFoundError:
                    continue
    finally:
        os.close(parent)
    if len(matches) != 1:
        raise OSError('작업 경로와 일치하는 Git 등록을 하나로 식별할 수 없음')
    name, identity = matches[0]
    # Keep the registration discoverable if cleanup is interrupted.
    remove_tree_incremental(worktrees / name, time.monotonic() + command_timeout(),
                            expected=identity, remove_last='gitdir')


def registered_runs(store):
    result=h.coalition.launchctl('list',timeout=command_timeout())
    if result.returncode:
        raise OSError('launchctl list: '+result.stderr)
    labels={fields[2] for fields in (line.split() for line in result.stdout.splitlines()) if len(fields)==3}
    # Only this state's exact job/run pairs are ours, including released resources.
    found={}
    for run_id,job_id in store.db.execute('SELECT run_id,job_id FROM runs'):
        label='harness.'+job_id+'.'+run_id
        if label in labels:
            found[label]=(job_id,run_id)
    return found


def reconcile_registration(store, label, owner):
    job_id,run_id=owner
    job=store.get(job_id)
    if job.get('remote_managed') or (job['latest_run_id']==run_id and job['state'] in ('queued','running')):
        return
    if foreign_run(store, run_id):
        return
    run = store.run(run_id)
    if run.get('execution_published') is False or h.same_process(run.get('supervisor')):
        return
    result=h.coalition.launchctl('remove',label,timeout=command_timeout())
    if result.returncode not in (0,3,113) and 'Could not find' not in result.stderr:
        raise OSError('launchctl remove: '+result.stderr)


EXECUTION_PENDING = "json_extract(data,'$.execution_published')=0"
EXECUTION_STAGE = -1


def execution_pending(store, key, value):
    return store.db.execute(
        'SELECT 1 FROM runs WHERE ' + EXECUTION_PENDING + (' AND job_id=?' if key == 'job_id' else ' AND run_id=?')
        + ' LIMIT 1', (value,)).fetchone() is not None


def reconcile_stage(store, stage, deadline):
    if stage == 4:
        retention.check_deadline(deadline)
    if stage == 1:
        items = [r[0] for r in store.db.execute("SELECT job_id FROM jobs WHERE state='running'")]
        return reconcile_items(store, stage, items, lambda key, end: reconcile_running(store, key, end), deadline)
    if stage == 2:
        with h.file_lock(store.root / 'dispatch.lock', blocking=False) as locked:
            if not locked:
                return []
            items = [r[0] for r in store.db.execute("SELECT job_id FROM jobs WHERE state='queued'")]
            return reconcile_items(store, stage, items, lambda key, end: restart_queued(store, key, end), deadline)
    if stage in (3,4):
        query="state='planned'" if stage==3 else "state IN ('live','error','retained_for_resume')"
        items=[r[0] for r in store.db.execute('SELECT id FROM resources WHERE '+query)]
        fn=reconcile_planned if stage==3 else reconcile_resource
        if stage==4:
            runs = [row[0] for row in store.db.execute('SELECT run_id FROM runs WHERE ' + EXECUTION_PENDING)]
            def publish(run_id, end):
                if not foreign_run(store, run_id):
                    h.publish_execution(store, run_id)
            published = reconcile_items(store, EXECUTION_STAGE, runs, publish,
                                        min(deadline, time.monotonic() + 1))
            # Keep baseline progress independent of resource and launchd IDs.
            baseline_deadline=min(deadline,time.monotonic()+1)
            baselines=retention.candidates(store,deadline)
            def prune(key,end):
                job_id = key[len('baseline:'):]
                if execution_pending(store, 'job_id', job_id):
                    return
                result=retention.prune_baseline(store,job_id,end)
                if result['status']=='error':
                    raise h.HarnessError(result['reason'])
            pruned=reconcile_items(store,stage,baselines,prune,baseline_deadline,
                                   cursor_stage=retention.BASELINE_CURSOR_STAGE)
            if time.monotonic()>=deadline:
                return published + pruned
            if getattr(store,'reconciling',False):
                signal.setitimer(signal.ITIMER_REAL,max(.001,deadline-time.monotonic()))
            registrations=registered_runs(store)
            items+=list(registrations)
            slots = {'orphan-slot:' + slot.name: slot for slot in h.run_tmp_slots(h.run_tmp_parent())}
            items += list(slots)
            items.append('slot-status')
            def attempt(key,end):
                if key == 'slot-status':
                    blocked = h.unavailable_tmp_slots(store)
                    count = sum(1 if 'slot' in row else h.RUN_SLOT_COUNT for row in blocked)
                    queued = [row[0] for row in store.db.execute("SELECT job_id FROM jobs WHERE state='queued'")]
                    for job_id in queued:
                        retention.check_deadline(end)
                        job = store.get(job_id)
                        if job.get('blocked_tmp_slots', 0) != count:
                            with store.transaction():
                                job = store.get(job_id)
                                if job['state'] == 'queued':
                                    store.patch(job_id, blocked_tmp_slots=count)
                elif key in slots:
                    reconcile_orphan_slot(store, slots[key], end)
                elif key in registrations:
                    reconcile_registration(store,key,registrations[key])
                else:
                    fn(store,key,end)
            return published+pruned+reconcile_items(store,stage,items,attempt,deadline)
        return reconcile_items(store,stage,items,lambda key,end:fn(store,key,end),deadline)
    if stage==5:
        items=[j['job_id'] for j in store.jobs() if j['state'] not in h.TERMINAL and not j.get('remote_managed')]
        items += [j['job_id'] for j in h.remote.ledger_jobs(store.db) if j['state'] not in h.TERMINAL]
        return reconcile_items(store,stage,items,lambda key,end:h.lc.reconcile(store,job_id=key,publish=False),deadline)
    if stage==6:
        items=[r[0] for r in store.db.execute("SELECT DISTINCT job_id FROM apply_attempts WHERE stage!='finished'")]
        return reconcile_items(store,stage,items,lambda key,end:h.apply_v2.reconcile_job(store,key),deadline)
    if stage==7:
        with store.transaction():
            store.db.execute("DELETE FROM reconcile_failures WHERE stage=7 AND item!='snapshots'")
        return reconcile_items(store,stage,['snapshots'],lambda key,end:h.lc.write_snapshots(store.root),deadline)
    return h.remote.reconcile(store,deadline)


def reconcile(store):
    with reconcile_watchdog(store.root):
        return _reconcile(store)


def _reconcile(store):
    with h.file_lock(store.root/'reconcile.lock',blocking=False) as locked:
        if not locked:
            return {'busy':True,'visited':[]}
        old_handler=signal.getsignal(signal.SIGALRM)
        def timeout(*_): raise ReconcileBudget('정리기 시간 상한')
        signal.signal(signal.SIGALRM,timeout)
        overall=time.monotonic()+50
        retry_at = time.time() + 60  # launchd StartInterval
        store.reconciling=True
        store.reaped_cycle={}
        store.reconcile_item_failures=set()
        previous_timeout=store.db.execute('PRAGMA busy_timeout').fetchone()[0]
        store.db.execute('PRAGMA busy_timeout=100')
        visited=[]; errors={}
        try:
            for stage in range(1,9):
                visited.append(stage)
                deadline=min(overall,time.monotonic()+(20 if stage==8 else 4))
                if deadline<=time.monotonic():
                    errors[stage]='전체 시간 상한'; continue
                signal.setitimer(signal.ITIMER_REAL,max(.001,deadline-time.monotonic()))
                try:
                    with reconcile_budget(deadline):
                        h.reconcile_stage(store,stage,deadline)
                except Exception as exc:
                    errors[stage]=str(exc)
                finally:
                    signal.setitimer(signal.ITIMER_REAL,0)
        finally:
            signal.signal(signal.SIGALRM,old_handler)
            store.reconciling=False
            store.db.execute('PRAGMA busy_timeout=%d'%previous_timeout)
        pending, repeated = store.db.execute(
            'SELECT count(*),count(CASE WHEN failures>=3 THEN 1 END) FROM reconcile_failures').fetchone()
        return dict(visited=visited,errors=errors,item_failures=dict(
            current=len(store.reconcile_item_failures), pending=pending, consecutive_at_least_three=repeated,
            next_retry_at=retry_at if pending else None))
