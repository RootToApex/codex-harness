"""Offline v1 migration and cooperative two-phase admission barrier (stdlib)."""
import contextlib
import fcntl
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time
import tempfile
import uuid

h = None


@contextlib.contextmanager
def lock(path, exclusive=False, wait=False, deadline=None):
    with Path(path).open('a') as stream:
        while True:
            try:
                fcntl.flock(stream, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) |
                            (0 if wait else fcntl.LOCK_NB))
                break
            except BlockingIOError:
                if deadline is None or time.monotonic() >= deadline:
                    raise h.HarnessError('이행 잠금 중: 잠시 뒤 다시 시도', 3)
                time.sleep(min(.05,max(0,deadline-time.monotonic())))
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


@contextlib.contextmanager
def admission(root, command):
    if command in ('start', 'resume', 'apply'):
        with lock(Path(root)/'migration-admission.lock'):
            yield
    else:
        yield


@contextlib.contextmanager
def writing(store):
    if getattr(store, 'migrating', False) or store.db.in_transaction:
        yield
    else:
        with lock(store.root/'migration-write.lock'):
            yield


def read_db(root):
    # Used only after actual migration has acquired admission. Some SQLite
    # builds cannot initialize missing WAL/SHM from a mode=ro connection.
    # Permit journal housekeeping here, while SQL itself remains read-only.
    db=sqlite3.connect((Path(root)/'harness.sqlite3').resolve().as_uri()+'?mode=rw', uri=True)
    db.execute('PRAGMA query_only=ON')
    return db


class PreviewConnection(sqlite3.Connection):
    def close(self):
        try:super().close()
        finally:self.scratch.cleanup()


def preview_db(root):
    # SQLite mode=ro may create WAL/SHM. Never open the source with SQLite for
    # previews/no-op detection. Copy the DB plus committed WAL, then let SQLite
    # establish its read view only in disposable scratch space.
    source=Path(root)/'harness.sqlite3'
    paths=[source,Path(str(source)+'-wal')]
    def versions():
        result=[]
        for path in paths:
            try:
                st=path.stat();result.append((st.st_ino,st.st_size,st.st_mtime_ns))
            except FileNotFoundError:result.append(None)
        return result
    for _ in range(3):
        scratch=tempfile.TemporaryDirectory(prefix='harness-migrate-preview-')
        try:
            before=versions()
            for path,version in zip(paths,before):
                if version is not None:shutil.copyfile(path,Path(scratch.name)/path.name)
            if versions()!=before:
                scratch.cleanup();continue
            db=sqlite3.connect(str(Path(scratch.name)/source.name),factory=PreviewConnection)
            db.scratch=scratch
            db.execute('PRAGMA query_only=ON')
            return db
        except BaseException:
            scratch.cleanup();raise
    raise h.HarnessError('이행 조회 중 DB/WAL 변경됨: 다시 시도',3)


def read_backup(path):
    path=Path(path).resolve()
    if not path.is_file():raise h.HarnessError('복원 백업 파일 없음',2)
    wal=Path(str(path)+'-wal')
    if wal.exists() and wal.stat().st_size:
        raise h.HarnessError('복원은 WAL 없는 SQLite .backup 단독 파일 필요',4)
    # .backup is self-contained even when it retains a WAL-mode header. Opening
    # immutable avoids creating WAL/SHM beside the read-only backup artifact.
    db=sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1',uri=True)
    db.execute('PRAGMA temp_store=MEMORY')
    return db


def tables(db):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def done(db):
    return ('migration_v2' in tables(db) and
            db.execute('SELECT 1 FROM migration_v2 WHERE version=2').fetchone() is not None)


def busy(db):
    reasons=[]
    names=tables(db)
    for state,count in db.execute("SELECT state,count(*) FROM jobs WHERE state IN ('running','queued') GROUP BY state"):
        reasons.append('%s=%d'%(state,count))
    identities=[]
    for table in ('jobs','runs'):
        for (raw,) in db.execute('SELECT data FROM '+table):
            value=json.loads(raw)
            for key in ('supervisor','watcher','process','worker','check','diagnostic'):
                if isinstance(value.get(key),dict):identities.append(value[key])
    if 'resources' in names:
        for kind,raw in db.execute("SELECT kind,identity FROM resources WHERE state!='released'"):
            if not raw:continue
            ident=json.loads(raw)
            if kind=='coalition':
                if not h.coalition.foreign(ident) and h.coalition.members(ident):
                    reasons.append('coalition')
            elif kind in ('supervisor','watcher','worker','check','diagnostic'):
                identities.append(ident)
    for ident in identities:
        if ident.get('pid'):
            live=h.lc.alive(ident) if 'boot' in ident else h.same_process(ident)
            if live:reasons.append('process:%s'%ident['pid'])
    if 'ops' in names and db.execute('SELECT 1 FROM ops LIMIT 1').fetchone():reasons.append('op')
    if 'requests' in names and db.execute("SELECT 1 FROM requests WHERE command IN ('apply','recover-apply') AND status!='finished' LIMIT 1").fetchone():
        reasons.append('apply')
    if 'remote_requests' in names:
        for (raw,) in db.execute('SELECT data FROM remote_requests'):
            value=json.loads(raw)
            if value.get('state') in h.remote.PENDING:
                reasons.append('remote_unconfirmed')
    return sorted(set(reasons))


def bundle_for(job):
    if not job.get('bundle_path'):
        if job.get('actual_changes') or job.get('change_hash'):
            raise h.HarnessError('이행 변경 묶음 경로 없음',4,job['job_id'])
        return dict(entries=[])
    bundle=h.read_json(job['bundle_path'])
    if bundle.get('job_id')!=job['job_id'] or h.digest(h.canonical(bundle))!=job.get('change_hash'):
        raise h.HarnessError('이행 변경 묶음 지문 불일치',4,job['job_id'])
    for e in bundle['entries']:
        h.relative_path(e['path'])
    return bundle


def current_metadata(job, path):
    try:
        value=h.current_entry(Path(job['target_dir']),path)
        return h.apply_v2.metadata(value) if not value or value.get('kind')=='file' else value
    except (OSError,h.HarnessError) as exc:
        return {'unreadable':str(exc)}


def comparison(job, bundle):
    values=[]
    for e in bundle['entries']:
        current=current_metadata(job,e['path'])
        values.append((current==h.apply_v2.metadata(e['before']),current==h.apply_v2.metadata(e['after'])))
    if all(v[0] for v in values):return 'before'
    if all(v[1] for v in values):return 'after'
    return 'mixed' if any(v[1] for v in values) else 'stale'


def plan(db):
    rows=[]
    for (raw,) in db.execute('SELECT data FROM jobs ORDER BY created,job_id'):
        job=json.loads(raw)
        if job['state'] in h.TERMINAL or job.get('lifecycle_version')==2 or 'created_by' in job or job.get('remote_managed'):
            continue
        new=job['state']
        if new=='awaiting_resume':
            new=('awaiting_input' if job.get('reason')=='questions' else 'awaiting_continue') if h.resumable(job) else 'failed'
        bundle=bundle_for(job)
        match=comparison(job,bundle) if bundle['entries'] else 'empty'
        rows.append(dict(job=job,bundle=bundle,origin=dict(state=new,reason=job.get('reason','')),
                         after='apply_interrupted' if match=='mixed' else new,match=match))
    return rows


def work_baseline_cleanup(db, remove=False):
    count=size=0
    for jid,raw in db.execute('SELECT job_id,data FROM jobs'):
        job=json.loads(raw)
        if 'work_baseline' not in job:continue
        value=job.pop('work_baseline')
        count+=1;size+=len(json.dumps(value).encode('utf-8'))
        if remove:
            db.execute('UPDATE jobs SET data=? WHERE job_id=?',(json.dumps(job),jid))
    return count,size


def show(rows, title, cleanup):
    print('| 항목 | 계획/결과 |')
    print('|---|---|')
    print('| 실행 | '+title+' |')
    print('| work_baseline | %d행 · %d바이트 (값 JSON UTF-8) |'%cleanup)
    print('| DB | 백업 후 v2 칸·instances/waiters/resources/requests/ops/apply_attempts/remote_jobs 및 보조 표 |')
    print('| 책임·원문 | 열린 작업 owner/orphaned, created_by/origin_cwd=null; 원문 보존 |')
    print('| 파일 | mixed는 legacy_suspect·before 복구 파일; after는 legacy_after_match; stale은 상태 유지·legacy_stale; v1 임시 파일 보존 |')
    print('| 작업 | 이전 | 이후 | 파일 비교 | 폴더 자원 |')
    print('|---|---|---|---|---|')
    for row in rows:
        folder='retained_for_resume' if row['job'].get('work_dir') and Path(row['job']['work_dir']).is_dir() else '없음'
        print('| %s | %s | %s | %s | %s |'%(row['job']['job_id'],row['job']['state'],row['after'],row['match'],folder))


def backup_db(root, source=None):
    folder=Path(root)/'backups';folder.mkdir(exist_ok=True)
    path=folder/(time.strftime('%Y%m%dT%H%M%S')+'-'+uuid.uuid4().hex+'.sqlite3')
    # SQLite CLI .backup uses the online backup API, including committed WAL.
    # The exclusive phase permits source WAL/SHM housekeeping (not -readonly).
    result=subprocess.run(['/usr/bin/sqlite3',str(source or Path(root)/'harness.sqlite3'),
                           ".backup '"+str(path).replace("'","''")+"'"],capture_output=True,text=True)
    if result.returncode:raise h.HarnessError('DB 백업 실패: '+result.stderr,5)
    os.chmod(path,0o600)
    return path


def legacy_journal(store, job, row):
    attempt='legacy-'+uuid.uuid4().hex
    held=h.apply_v2.held_root(store,job,attempt,row['bundle']['entries'])
    path=store.root/'raw'/job['job_id']/'apply'/(attempt+'.json')
    j=dict(attempt=attempt,request_id=attempt,op_id=attempt,job_id=job['job_id'],lineage_id=attempt,
           origin_state=row['origin'],attempt_start_state=row['origin'],direction='forward',journal_path=str(path),
           approved=False,legacy_suspect=True,bundle_hash=job['change_hash'],file_count=len(row['bundle']['entries']),
           target_dir=job['target_dir'],target_identity=job.get('target_identity'),held_root=str(held),
           created_parents=[],verification=[],disposition={},files=[],legacy_temps=[])
    for e in row['bundle']['entries']:
        location=held/e['path'];before=h.apply_v2.metadata(e['before']);after=h.apply_v2.metadata(e['after'])
        now=current_metadata(job,e['path'])
        item=dict(path=e['path'],kind='create' if before is None else 'delete' if after is None else 'modify',
                  before=before,after=after,steps=[],displaced_inode=None,decision=None,conflict_paths=[],
                  checked=False,phase='start',held=str(location))
        if now==after and e['before'] is not None:
            location.parent.mkdir(parents=True,exist_ok=True)
            item['displaced_inode']=h.apply_v2.write_source(location,e['before'])
            if h.apply_v2.current(location)!=before:raise h.HarnessError('이행 복구 파일 확인 실패',4)
        j['files'].append(item)
    h.apply_v2.exclude_held(j)
    h.apply_v2.save(j)
    store.db.execute('INSERT INTO apply_attempts VALUES(?,?,?,?,?,?,?,?,?,?)',
        (attempt,job['job_id'],attempt,attempt,attempt,json.dumps(row['origin']),json.dumps(row['origin']),
         'forward',str(path),'finished'))
    return j


def collect_temps(store, job, bundle):
    # Preserve v1-owned apply/atomic-write temps. Arbitrary editor .tmp files
    # are not evidence of a harness apply and must remain in place.
    candidates=set()
    targets=[h.safe_path(Path(job['target_dir']),e['path']) for e in bundle['entries']]
    for target in targets:
        candidates.update(target.parent.glob('.harness-apply-*'))
    artifacts=[Path(job[key]) for key in ('bundle_path','baseline_path') if job.get(key)]
    for target in targets+artifacts:
        for path in target.parent.glob(target.name+'.*.tmp'):
            token=path.name[len(target.name)+1:-4]
            if len(token)==32 and all(c in '0123456789abcdef' for c in token):candidates.add(path)
    folder=store.root/'raw'/job['job_id']/'legacy-temps'
    manifest=folder/'manifest.json'
    found=[]
    if manifest.exists():
        # A run interrupted after moving some files rolled back its transaction but not these files.
        try:
            # Keep every record except one whose file is still at its source and will be collected again.
            found=[r for r in json.loads(manifest.read_text())
                   if Path(r['preserved']).exists() or not Path(r['source']).exists()]
        except (OSError,ValueError,TypeError,KeyError) as exc:
            raise h.HarnessError('이행 임시 파일 목록 손상: '+str(manifest),4,job['job_id']) from exc
    for path in sorted(candidates):
        if not path.is_file() or path.is_symlink():continue
        destination=folder/(uuid.uuid4().hex+'-'+path.name)
        destination.parent.mkdir(parents=True,exist_ok=True)
        record=dict(source=str(path),preserved=str(destination),sha256=h.digest(path.read_bytes()))
        found.append(record);h.save_json(manifest,found)
        shutil.move(str(path),str(destination))
    return found


def convert(store, rows, remote_execution=False):
    with store.transaction():
        for row in rows:
            job=row['job'];job['legacy_state']=job['state'];job['lifecycle_version']=2
            job['state']=row['after'];job['legacy_bundle']=bool(row['bundle']['entries'])
            job['legacy_observation']=row['match']
            if row['match']=='after':job['legacy_after_match']=True
            if row['match']=='stale':job['legacy_stale']=True
            if row['match']=='mixed':
                job['legacy_suspect']=True;legacy_journal(store,job,row)
            job['legacy_temps']=collect_temps(store,job,row['bundle'])
            job['created_by']=None;job['origin_cwd']=None
            epoch=job.get('responsible',{}).get('epoch',1)
            job['responsible']=dict(kind='owner',id=None,epoch=epoch,since=time.time(),reason='orphaned')
            if remote_execution:
                job['remote_managed']=True
            if job.get('remote_managed'):job['fence']=epoch
            if job.get('host'):job['local_dir']=h.remote.local_dir(store,job.get('target_dir'))
            if job.get('work_dir') and Path(job['work_dir']).is_dir():
                identity=h.folder_identity(Path(job['work_dir']))
                store.db.execute('INSERT OR IGNORE INTO resources(id,job_id,kind,identity,owner_run,state,details) VALUES(?,?,?,?,?,?,?)',
                    ('legacy-work-'+job['job_id'],job['job_id'],'workspace',json.dumps(identity),job.get('latest_run_id'),
                     'retained_for_resume','{}'))
            # Set immutable provenance on the original row before Store.put.
            store.db.execute('UPDATE jobs SET data=? WHERE job_id=?',(json.dumps(job),job['job_id']))
            if job.get('remote_managed'):
                job.pop('responsible',None)
            store.put(job)
            if job.get('remote_managed'):
                store.db.execute('UPDATE jobs SET fence=? WHERE job_id=?',(epoch,job['job_id']))
        store.db.execute('CREATE TABLE IF NOT EXISTS migration_v2(version INTEGER PRIMARY KEY, completed REAL NOT NULL)')
        store.db.execute('INSERT INTO migration_v2 VALUES(2,?)',(time.time(),))


def drop_snapshots(directory):
    for path in directory.glob('*.json'):path.unlink(missing_ok=True)


def migrate(root, dry_run=False, restore=None, wait_seconds=60, remote_execution=False):
    root=Path(root)
    if not math.isfinite(wait_seconds) or wait_seconds<0:raise h.HarnessError('--wait-seconds는 0 이상 초',2)
    with contextlib.closing(preview_db(root)) as db:
        if not restore and done(db):
            print('이행 완료: 변경 없음');return 0
        if dry_run:
            if restore:
                with contextlib.closing(read_backup(restore)) as backup:
                    backup.execute('PRAGMA temp_store=MEMORY')
                    if backup.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise h.HarnessError('복원 백업 손상',4)
                print('| 작업 | 대상 |\n|---|---|\n| DB 복원 | %s |'%restore)
            else:show(plan(db),'이행 dry-run: 변경 없음',work_baseline_cleanup(db))
            return 0
    deadline=time.monotonic()+wait_seconds
    with lock(root/'migration-admission.lock',exclusive=True,deadline=deadline):
        while True:
            with contextlib.closing(read_db(root)) as db:pending=busy(db)
            if not pending:
                try:
                    with lock(root/'reconcile.lock',exclusive=True), lock(root/'dispatch.lock',exclusive=True), lock(root/'migration-write.lock',exclusive=True):
                        with contextlib.closing(read_db(root)) as db:
                            pending=busy(db)
                            if not pending:
                                if not restore and done(db):print('이행 완료: 변경 없음');return 0
                                rows=[] if restore else plan(db)
                        if not pending:
                            if restore:
                                with contextlib.closing(read_backup(restore)) as source:
                                    source.execute('PRAGMA temp_store=MEMORY')
                                    if source.execute('PRAGMA integrity_check').fetchone()[0]!='ok' or not {'jobs','runs'}<=tables(source):
                                        raise h.HarnessError('복원 백업 형식/무결성 오류',4)
                                    backup=backup_db(root)
                                    # Snapshots are derived from the database and carry its generation, which a
                                    # restore lowers. Publishers are blocked meanwhile; clearing both before and
                                    # after leaves no stale list whichever side of the restore a crash falls on.
                                    with h.lc.snapshot_lock(root) as snapshots:
                                        drop_snapshots(snapshots)
                                        with contextlib.closing(sqlite3.connect(root/'harness.sqlite3')) as target:source.backup(target)
                                        drop_snapshots(snapshots)
                                print('복원 완료: %s (복원 전 백업: %s)'%(restore,backup));return 0
                            backup=backup_db(root)
                            store=h.Store(migrating=True)
                            try:
                                with store.transaction():
                                    convert(store,rows,remote_execution)
                                    cleanup=work_baseline_cleanup(store.db,remove=True)
                                # VACUUM owns its transaction; keep all migration
                                # locks until the compacted WAL reaches the DB.
                                store.db.execute('VACUUM')
                                if store.db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]:
                                    raise h.HarnessError('이행 DB 축소 체크포인트 대기 실패',5)
                            finally:store.db.close()
                            show(rows,'이행 완료: 백업 '+str(backup),cleanup);return 0
                except h.HarnessError as exc:
                    if exc.code!=3:raise
                    pending=['배타 잠금 대기']
            if time.monotonic()>=deadline:
                raise h.HarnessError('이행 대기 시간 초과: '+', '.join(pending),3)
            time.sleep(min(.1,max(0,deadline-time.monotonic())))


def acknowledge(job, options):
    if not job.get('legacy_bundle'):return
    paths=[e['path'] for e in bundle_for(job)['entries'] if
           current_metadata(job,e['path'])!=h.apply_v2.metadata(e['before'])]
    if paths and (not options.get('keep_current') or sorted(options.get('ack_files') or [])!=sorted(paths)):
        raise h.HarnessError('이행 작업 확인 필요: --keep-current --ack-files '+' '.join(paths),4,job['job_id'])
