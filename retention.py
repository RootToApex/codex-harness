"""Terminal baseline cleanup, within the reconciler's existing deadline."""
import contextlib
import fcntl
import os
from pathlib import Path
import signal
import stat
import time

h = None  # Bound by harness, also when it is executed as __main__.
BASELINE_LIMIT = 50
BASELINE_CURSOR_STAGE = -4


def check_deadline(deadline):
    if time.monotonic() >= deadline:
        raise h.ReconcileBudget('baseline 정리 시간 몫 소진')


def resume_timer(expires):
    remaining = expires - time.monotonic()
    if remaining > 0:
        signal.setitimer(signal.ITIMER_REAL, remaining)


def candidates(store, deadline):
    check_deadline(deadline)
    cursor = store.db.execute('SELECT item FROM reconcile_cursor WHERE stage=?',
                              (BASELINE_CURSOR_STAGE,)).fetchone()
    cursor = cursor[0] if cursor else ''
    states = sorted(h.TERMINAL)
    return ['baseline:'+row[0] for row in store.db.execute(
        "SELECT job_id FROM jobs WHERE state IN ("+','.join('?' for _ in states)+") "
        "AND json_extract(data,'$.baseline_path') IS NOT NULL "
        "AND json_extract(data,'$.baseline_pruned') IS NULL "
        "ORDER BY CASE WHEN ('baseline:' || job_id)>? THEN 0 ELSE 1 END,job_id LIMIT ?",
        (*states, cursor, BASELINE_LIMIT))]


@contextlib.contextmanager
def job_directory(store, job_id):
    # Pin every parent under the store and reject symlinks before taking a lock.
    if not job_id or job_id in ('.', '..') or Path(job_id).name != job_id:
        raise h.HarnessError('baseline 작업 경로 불일치')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with contextlib.ExitStack() as stack:
        fd = os.open(store.root, flags)
        stack.callback(os.close, fd)
        for part in ('jobs', job_id):
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


def prune_baseline(store, job_id, deadline):
    """Return pruned/already_missing/deferred/error; budget exceptions propagate."""
    check_deadline(deadline)
    try:
        job = store.get(job_id)
        if (job['state'] not in h.TERMINAL or not job.get('baseline_path') or
                job.get('baseline_pruned')):
            return dict(status='deferred', reason='대상 아님')
        expected = store.root / 'jobs' / job_id / 'baseline.json'
        if job['baseline_path'] != str(expected):
            raise h.HarnessError('baseline 경로 불일치')
        with job_directory(store, job_id) as folder:
            check_deadline(deadline)
            lock = os.open('supervisor.lock', os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW,
                           0o600, dir_fd=folder)
            try:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return dict(status='deferred', reason='실행 중')
                check_deadline(deadline)
                with contextlib.ExitStack() as after_commit, store.transaction():
                    job = store.get(job_id)
                    if (job['state'] not in h.TERMINAL or not job.get('baseline_path') or
                            job.get('baseline_pruned')):
                        return dict(status='deferred', reason='대상 아님')
                    if job['baseline_path'] != str(expected):
                        raise h.HarnessError('baseline 경로 불일치')
                    if store.db.execute("SELECT 1 FROM resources WHERE job_id=? AND state!='released' LIMIT 1",
                                        (job_id,)).fetchone():
                        return dict(status='deferred', reason='미회수 자원')
                    if store.db.execute("SELECT 1 FROM apply_attempts WHERE job_id=? AND stage!='finished' LIMIT 1",
                                        (job_id,)).fetchone():
                        return dict(status='deferred', reason='미완료 적용')
                    if store.db.execute('SELECT 1 FROM ops WHERE job_id=? LIMIT 1', (job_id,)).fetchone():
                        return dict(status='deferred', reason='진행 중 작업')
                    if store.db.execute("SELECT 1 FROM requests WHERE job_id=? AND status!='finished' LIMIT 1",
                                        (job_id,)).fetchone():
                        return dict(status='deferred', reason='열린 요청')
                    if not store.db.execute('SELECT 1 FROM resources WHERE job_id=? LIMIT 1', (job_id,)).fetchone():
                        if not job.get('work_dir'):
                            return dict(status='deferred', reason='구형 작업 폴더 경로 없음')
                        try:
                            os.lstat(job['work_dir'])
                        except FileNotFoundError:
                            pass
                        else:
                            return dict(status='deferred', reason='구형 작업 폴더 남음')
                    check_deadline(deadline)
                    try:
                        info = os.stat('baseline.json', dir_fd=folder, follow_symlinks=False)
                    except FileNotFoundError:
                        result = dict(status='already_missing', bytes=None)
                    else:
                        if not stat.S_ISREG(info.st_mode):
                            raise h.HarnessError('baseline 일반 파일 아님')
                        check_deadline(deadline)
                        # Commit the byte count before accepting another budget interrupt.
                        if getattr(store, 'reconciling', False):
                            remaining, _ = signal.setitimer(signal.ITIMER_REAL, 0)
                            if remaining:
                                after_commit.callback(resume_timer, time.monotonic() + remaining)
                        try:
                            os.unlink('baseline.json', dir_fd=folder)
                        except FileNotFoundError:
                            result = dict(status='already_missing', bytes=None)
                        else:
                            result = dict(status='pruned', bytes=info.st_size)
                    store.patch(job_id, baseline_pruned=dict(at=time.time(), **result))
                return result
            finally:
                os.close(lock)
    except (OSError, h.HarnessError) as exc:
        return dict(status='error', reason=str(exc))
