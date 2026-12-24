"""Durable inode-preserving local apply on macOS.

Only renameatx_np SWAP/EXCL mutate original paths, through parent directory
descriptors that stay open across the call. Journals and held inodes are
permanent evidence, never registered as disposable workspace resources.
"""
import base64
import contextlib
import ctypes
import json
import os
from pathlib import Path
import stat
import uuid

h = None  # Bound by harness, including when it is executed as __main__.
RENAME_SWAP = 0x2
RENAME_EXCL = 0x4


def checkpoint(event, journal=None, file=None, step=None):
    """Explicit race/crash injection seam; production has no test-env switch."""


def renamex_np(a, b, op):
    lib = ctypes.CDLL(None, use_errno=True)
    rename = lib.renamex_np
    rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(os.fsencode(a), os.fsencode(b), RENAME_SWAP if op == 'SWAP' else RENAME_EXCL):
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), str(a), None, str(b))


def renameatx_np(fromfd, a, tofd, b, op):
    rename = ctypes.CDLL(None, use_errno=True).renameatx_np
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(fromfd, os.fsencode(a), tofd, os.fsencode(b), RENAME_SWAP if op == 'SWAP' else RENAME_EXCL):
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), str(a), None, str(b))


def inode(path):
    try:
        return Path(path).lstat().st_ino
    except (FileNotFoundError, NotADirectoryError):
        return None


def metadata(entry):
    return dict(exists=True, sha256=entry['sha256'], mode=entry['mode']) if entry else None


def current(path):
    try:
        return metadata(h.read_entry(Path(path).parent, Path(path).name))
    except FileNotFoundError:
        return None


def same_volume(a, b):
    def device(p):
        p = Path(p)
        while not p.exists():
            p = p.parent
        return p.stat().st_dev
    return device(a) == device(b)


def preflight(root, entries):
    paths = {e['path'] for e in entries}
    for e in entries:
        rel = h.relative_path(e['path'])
        if '.harness-held' in Path(rel).parts:
            raise h.HarnessError('적용 보존 경로 변경 거부: ' + rel, 4)
        if any(str(p) in paths for p in Path(rel).parents if str(p) != '.'):
            raise h.HarnessError('구조 변경 미지원: ' + rel, 2)
        for value in (e['before'], e['after']):
            if value is not None:
                if value.get('kind') != 'file':
                    raise h.HarnessError('구조 변경 미지원: ' + rel, 2)
                if h.digest(base64.b64decode(value['content'], validate=True)) != value['sha256']:
                    raise h.HarnessError('보존 내용 지문 불일치: ' + rel, 4)
        p = Path(root)
        for index, part in enumerate(Path(rel).parts):
            p = p / part
            try:
                mode = p.lstat().st_mode
            except FileNotFoundError:
                continue
            good = stat.S_ISREG(mode) if index == len(Path(rel).parts)-1 else stat.S_ISDIR(mode)
            if not good:
                raise h.HarnessError('구조 변경 미지원: ' + rel, 2)


def latest(store, job_id, excluding=''):
    rows = store.db.execute('SELECT journal_path FROM apply_attempts WHERE job_id=? AND attempt_id!=? '
                            'AND journal_path IS NOT NULL ORDER BY rowid DESC', (job_id, excluding))
    for row in rows:
        if Path(row[0]).exists():
            return h.read_json(row[0])
    return None


def admission(store, job, command, options, attempt):
    start = dict(state=job['state'], reason=job.get('reason', ''))
    old = latest(store, job['job_id']) if command == 'recover-apply' else None
    if command == 'recover-apply' and not old:
        raise h.HarnessError('복구할 적용 기록 없음', 4, job['job_id'])
    return (old['lineage_id'] if old else attempt,
            json.dumps(old['origin_state'] if old else start), json.dumps(start),
            options.get('direction', 'forward'),
            str(store.root/'raw'/job['job_id']/'apply'/(attempt+'.json')))


def save(j):
    h.save_json(j['journal_path'], j)


def held_root(store, job, attempt, entries):
    root = Path(job['target_dir'])
    held = store.root/'raw'/job['job_id']/'held'/attempt
    if any(not same_volume(held, root/e['path']) for e in entries):
        held = root/'.harness-held'/attempt
    return held


def exclude_held(j):
    root = Path(j['target_dir'])
    if Path(j['held_root']).parent != root/'.harness-held':
        return
    proc = h.git(root, 'rev-parse', '--git-path', 'info/exclude', check=False)
    if proc.returncode == 0:
        exclude = Path(os.fsdecode(proc.stdout).strip())
        if not exclude.is_absolute():
            exclude = root/exclude
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with open(exclude, 'a+', encoding='utf-8') as out:
            out.seek(0)
            if '.harness-held/' not in out.read().splitlines():
                out.write('\n.harness-held/\n')


def create_journal(store, job, token, records, options):
    bundle = h.checked_bundle(job)
    content_check = (h.check_content(job, bundle) if options.get('direction') != 'rollback' else None)
    root = Path(job['target_dir'])
    target_identity = h.check_directory_identity(root, job['target_identity'],
                                                 job_id=job['job_id'], record_current=True)
    preflight(root, bundle['entries'])
    row = store.db.execute('SELECT lineage_id,origin_state,attempt_start_state,direction,journal_path '
                           'FROM apply_attempts WHERE attempt_id=?', (token['attempt_id'],)).fetchone()
    old = latest(store, job['job_id'], token['attempt_id']) if options.get('direction') else None
    held = held_root(store, job, token['attempt_id'], bundle['entries'])
    j = dict(attempt=token['attempt_id'], request_id=token['request_id'], op_id=token['op_id'],
             job_id=job['job_id'], lineage_id=row[0], origin_state=json.loads(row[1]),
             attempt_start_state=json.loads(row[2]), direction=row[3], journal_path=row[4],
             approved=not options.get('direction'), legacy_suspect=False,
             bundle_hash=job['change_hash'], file_count=len(bundle['entries']), target_dir=str(root),
             target_identity=target_identity, held_root=str(held), created_parents=[],
             verification=records, disposition=options, files=[], content_check=content_check,
             legacy_readonly=bool(job.get('legacy_suspect') and job['state']=='apply_interrupted' and not options.get('direction')))
    if old:
        j.update(approved=old['approved'], legacy_suspect=old['legacy_suspect'],
                 verification=old['verification'], disposition=old['disposition'])
    for e in bundle['entries']:
        kind = ('create' if e['before'] is None else 'delete' if e['after'] is None else
                'mode' if e['before']['sha256'] == e['after']['sha256'] else 'modify')
        j['files'].append(dict(path=e['path'], kind=kind, before=metadata(e['before']), after=metadata(e['after']),
                               steps=[], displaced_inode=None, decision=None, conflict_paths=[], checked=False,
                               phase='start', held=str(held/e['path'])))
    save(j)
    checkpoint('journal_written', j)
    with store.transaction():
        store.db.execute("UPDATE apply_attempts SET stage='journaled' WHERE attempt_id=? AND op_id=?",
                         (j['attempt'], j['op_id']))
    checkpoint('journaled', j)
    return j, bundle


def conflict(j, f, decision='conflict', error=None):
    f['decision'] = decision
    f['checked'] = True
    f['conflict_paths'] = locations(j, f)
    if error:
        f['error'] = str(error)
    save(j)


def locations(j, f):
    paths = {str(Path(j['target_dir'])/f['path']), f['held']}
    if f.get('source'):
        paths.add(f['source'])
    for s in f['steps']:
        paths.update((s['a'], s['b']))
    return [dict(path=p, inode=inode(p)) for p in sorted(paths)]


def step(j, f, role, op, a, b, known):
    s = next((v for v in f['steps'] if v['role'] == role), None)
    if s is None:
        s = dict(n=len(f['steps'])+1, role=role, direction=j['direction'], op=op,
                 a=str(a), b=str(b), expect_inode_at_dest=known,
                 expect_inode_at_a=inode(b) if op == 'SWAP' else None, done=False)
        f['steps'].append(s)
        save(j)  # Intent always precedes the syscall, including compensation.
        checkpoint('intent', j, f, s)
    if s['done']:
        return True
    known = s['expect_inode_at_dest']
    if known is not None and inode(s['b']) == known:
        s['done'] = True
    elif known is not None and inode(s['a']) == known:
        checkpoint('before_rename', j, f, s)
        try:
            # Both parents are opened without following links and stay open, so a
            # parent swapped for a link after the open cannot redirect the exchange.
            with contextlib.ExitStack() as stack:
                (from_fd, from_name), (to_fd, to_name) = (
                    stack.enter_context(h.secure_parent(Path(p).parent, Path(p).name)) for p in (s['a'], s['b']))
                renameatx_np(from_fd, from_name, to_fd, to_name, s['op'])
        except OSError as exc:
            conflict(j, f, error=exc)
            return False
        checkpoint('after_rename', j, f, s)
        if role == 'primary' and f['operation'] == 'remove':
            # The syscall succeeded in this process: record the inode actually
            # moved, including an editor's rename-save immediately before it.
            # A crash before this record still uses the pre-call inode rule.
            f['displaced_inode'] = inode(s['b'])
            s['observed_inode_at_dest'] = f['displaced_inode']
            known = f['displaced_inode']
        if known is None or inode(s['b']) != known:
            conflict(j, f, 'unidentifiable')
            return False
        s['done'] = True
    else:
        conflict(j, f, 'unidentifiable')
        return False
    save(j)
    return True


def parents(j, path):
    missing = []
    p = Path(path).parent
    while not p.exists():
        missing.append(str(p)); p = p.parent
    if missing:
        j['created_parents'] = sorted(set(j['created_parents'] + missing))
        save(j)
        for p in map(Path, reversed(missing)):
            with h.secure_parent(p.parent, p.name) as (fd, name), contextlib.suppress(FileExistsError):
                os.mkdir(name, dir_fd=fd)


def write_source(path, value):
    data = base64.b64decode(value['content'], validate=True)
    if h.digest(data) != value['sha256']:
        raise h.HarnessError('복구용 파일 지문 불일치', 4)
    with h.secure_parent(Path(path).parent, Path(path).name) as (fd, name):
        out = os.open(name, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o600, dir_fd=fd)
        with os.fdopen(out, 'wb') as stream:
            stream.write(data); stream.flush()
            os.fchmod(stream.fileno(), value['mode']); os.fsync(stream.fileno())
    return inode(path)


def old_before(store, j, f):
    rows = store.db.execute('SELECT journal_path FROM apply_attempts WHERE job_id=? AND lineage_id=? '
                            'AND attempt_id!=? ORDER BY rowid DESC',
                            (j['job_id'], j['lineage_id'], j['attempt'])).fetchall()
    for row in rows:
        if not row[0] or not Path(row[0]).exists():
            continue
        old = h.read_json(row[0])
        for item in old['files']:
            if item['path'] != f['path']:
                continue
            for p in (item['held'], item.get('source')):
                if p and p != str(Path(j['target_dir'])/f['path']):
                    try:
                        if current(p) == f['before']:
                            return p
                    except (OSError, h.HarnessError):
                        pass
    return None


def run_file(store, j, f, e):
    if f['checked']:
        return
    target = str(Path(j['target_dir'])/f['path'])
    forward = j['direction'] == 'forward'
    src, dest = (f['before'], f['after']) if forward else (f['after'], f['before'])
    value = e['after'] if forward else e['before']
    if f['phase'] == 'start':
        try:
            now = current(target)
        except (OSError, h.HarnessError) as exc:
            conflict(j, f, error=exc); return
        if now == dest:
            f.update(checked=True, decision='match'); save(j); return
        if now != src:
            conflict(j, f); return
        f['operation'] = 'insert' if src is None else 'remove' if dest is None else 'replace'
        f['phase'] = 'prepare'
        save(j)
    if f['phase'] == 'prepare':
        parents(j, target); parents(j, f['held'])
        if dest is not None and not f.get('source'):
            source = (str(Path(f['held']).with_name('.harness-apply-'+uuid.uuid4().hex)) if forward else f['held'])
            f['source'] = source
            f['candidate'] = old_before(store, j, f) if not forward else None
            save(j)
        if dest is not None and not f.get('source_inode'):
            if f['candidate']:
                s = next((s for s in f['steps'] if s['role']=='prepare'), None)
                known = s['expect_inode_at_dest'] if s else inode(f['candidate'])
                if not step(j, f, 'prepare', 'EXCL', f['candidate'], f['source'], known):
                    return
                f['source_inode'] = inode(f['source'])
            else:
                # A crash after creating a private file but before recording its
                # inode leaves evidence. Do not infer ownership from its contents.
                if os.path.lexists(f['source']):
                    f['source'] = str(Path(f['held']).with_name('.harness-apply-'+uuid.uuid4().hex))
                    save(j)
                f['source_inode'] = write_source(f['source'], value)
            save(j)
        if dest is None and f['displaced_inode'] is None:
            f['displaced_inode'] = inode(target)
        f['phase'] = 'primary'; save(j)
    if f['phase'] == 'primary':
        if dest is None:
            ok = step(j, f, 'primary', 'EXCL', target, f['held'], f['displaced_inode'])
        else:
            ok = step(j, f, 'primary', 'EXCL' if src is None else 'SWAP',
                      f['source'], target, f['source_inode'])
        if not ok:
            # Only a never-installed, freshly created forward insertion temp is
            # disposable. Every displaced/original inode remains permanent.
            if (forward and src is None and f['decision'] == 'conflict' and
                    inode(f['source']) == f['source_inode']):
                with h.secure_parent(Path(f['source']).parent, Path(f['source']).name) as (fd, name):
                    os.unlink(name, dir_fd=fd)
            return
        f['phase'] = 'displaced'; save(j)
    if f['phase'] == 'displaced':
        if src is None:
            f.update(decision='match', checked=True); save(j); return
        if dest is not None:
            if f['displaced_inode'] is None:
                f['displaced_inode'] = inode(f['source'])
                save(j)
                checkpoint('displaced', j, f)
            if forward:
                if not step(j, f, 'hold', 'EXCL', f['source'], f['held'], f['displaced_inode']):
                    return
            else:
                f['held'] = f['source']
        f['phase'] = 'compare'; save(j)
    if f['phase'] == 'compare':
        if f['decision'] is None:
            checkpoint('before_compare', j, f)
            try:
                matches = current(f['held']) == src
            except (OSError, h.HarnessError):
                matches = False
            f['decision'] = 'match' if matches else 'conflict'
            f['decision_locations'] = locations(j, f)
            save(j)
            checkpoint('decision', j, f)
        if f['decision'] == 'conflict':
            if not step(j, f, 'compensate', 'EXCL' if dest is None else 'SWAP',
                        f['held'], target, f['displaced_inode']):
                return
            f['conflict_paths'] = locations(j, f)
        f['checked'] = True; save(j)
        checkpoint('checked', j, f)


def run(store, job, j, bundle):
    if j['direction'] != 'rollback':
        j['content_check'] = h.content_gate.inspect(job, bundle)
        save(j)
        if not j['content_check']['ok']:
            return dict(state='apply_interrupted', reason=h.content_gate.rejection(j['content_check']),
                        apply_result=dict(ok=False, journal_path=j['journal_path'],
                                          content_check=j['content_check'])), 4
    try:
        h.check_directory_identity(j['target_dir'], j['target_identity'])
    except (OSError, h.HarnessError):
        same_target = False
    else:
        same_target = True
    if not same_target:
        for f in j['files']:
            conflict(j, f, error='대상 디렉터리 교체 감지')
    else:
        exclude_held(j)
        for f, e in zip(j['files'], bundle['entries']):
            try:
                if j.get('legacy_readonly'):
                    if current(Path(j['target_dir'])/f['path']) == f['after']:
                        f.update(checked=True,decision='match');save(j)
                    else:conflict(j,f)
                else:
                    run_file(store, j, f, e)
            except (OSError, h.HarnessError) as exc:
                if h.lc.storage_error(exc):
                    raise
                conflict(j, f, error=exc)
    assert all(f['checked'] for f in j['files'])
    checkpoint('before_verdict', j)
    all_before, all_after = True, True
    for f in j['files']:
        try:
            now = current(Path(j['target_dir'])/f['path'])
        except (OSError, h.HarnessError):
            now = {'unreadable': True}
        all_before &= now == f['before']
        all_after &= now == f['after']
        if now != f['before'] and now != f['after'] and f['decision'] == 'match':
            conflict(j, f)
    conflicts = [f['path'] for f in j['files'] if f['decision'] != 'match']
    if all_after and not conflicts and j['approved'] and not j['legacy_suspect']:
        state, reason, code = 'applied', '로컬 적용 완료', 0
    elif all_before and not conflicts and (not j['legacy_suspect'] or j['direction']=='rollback'):
        state, reason, code = j['origin_state']['state'], j['origin_state']['reason'], 0
    else:
        state, reason, code = 'apply_interrupted', '적용 충돌 또는 중단: recover-apply 필요', 4
    result = dict(ok=state=='applied', attempt=j['attempt'], lineage_id=j['lineage_id'],
                  content_check=j.get('content_check'),
                  journal_path=j['journal_path'], held_root=j['held_root'], conflicts=conflicts,
                  paths=[f['path'] for f in j['files']],
                  conflict_paths=[p for f in j['files'] for p in f['conflict_paths']])
    return dict(state=state, reason=reason, apply_result=result,
                verification=j['verification'], disposition=j['disposition']), code


def reconcile_job(store, job_id):
    row = store.db.execute("SELECT a.attempt_id,a.request_id,a.op_id,a.stage,a.journal_path,o.process "
        "FROM apply_attempts a JOIN ops o ON a.op_id=o.op_id WHERE a.job_id=? AND a.stage!='finished'",
        (job_id,)).fetchone()
    if not row or h.lc.alive(json.loads(row[5])):
        return
    token = dict(attempt_id=row[0], request_id=row[1], op_id=row[2])
    with store.transaction():
        store.db.execute("UPDATE requests SET status='recovering' WHERE request_id=? AND op_id=?", (row[1], row[2]))
    if row[3] == 'accepted':
        h.complete_apply(store, job_id, token, {}, 0,
                         extra=dict(interrupted=True, started=False, reason_code='apply_not_started'))
        return
    job = store.get(job_id)
    try:
        j = h.read_json(row[4]); bundle = h.checked_bundle(job)
        if j['bundle_hash'] != job['change_hash']:
            raise h.HarnessError('복구 변경 묶음 지문 불일치', 4, job_id)
        fields, code = run(store, job, j, bundle)
    except (OSError, ValueError, KeyError, TypeError, h.HarnessError) as exc:
        with store.transaction():
            if not store.db.execute('SELECT 1 FROM ops WHERE op_id=?', (token['op_id'],)).fetchone():
                return
            previous = store.get(job_id).get('apply_recovery') or {}
            failures = previous['failures'] + 1 if previous.get('attempt') == token['attempt_id'] else 1
            recovery = dict(attempt=token['attempt_id'], failures=failures,
                            error=str(exc)[:1000], journal_path=row[4])
            store.patch(job_id, apply_recovery=recovery)
        if failures < 3:
            raise
        # Keep the journal and held files. Only release the failed attempt's fence, outside
        # the transaction above: the reply previews the bundle and must not hold the write lock.
        h.complete_apply(store, job_id, token,
                         dict(state='apply_interrupted', reason='자동 복구 실패: ' + recovery['error'],
                              apply_recovery=recovery), 4,
                         extra=dict(interrupted=True, job_state='apply_interrupted'))
        return
    fields['apply_recovery'] = None
    h.complete_apply(store, job_id, token, fields, code,
                     extra=dict(interrupted=True, job_state=fields['state']))
