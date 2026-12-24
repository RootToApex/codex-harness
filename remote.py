"""Remote ledger and SSH transport. Responsibility lives only in this ledger."""
import base64
import json
import os
from pathlib import Path
import shlex
import subprocess
import time
import uuid

h = None  # Bound by harness, including when it is executed as __main__.

SCHEMA = '''
CREATE TABLE IF NOT EXISTS remote_jobs(job_id TEXT PRIMARY KEY, host TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS remote_requests(request_id TEXT PRIMARY KEY, host TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS remote_fences(job_id TEXT PRIMARY KEY, target_epoch INTEGER NOT NULL,
 stage TEXT NOT NULL, last_error TEXT);
'''
MUTATIONS = {'start','resume','apply','recover-apply','close','cancel','result'}
PENDING = {'unsent','sent_unconfirmed','withdraw_unconfirmed'}


def config(store):
    try:
        value = h.read_json(store.root / 'config.json')
    except FileNotFoundError:
        value = {}
    if not isinstance(value, dict):
        raise h.HarnessError('config.json은 객체여야 함', 2)
    return value


def local_dir(store, target):
    mappings = config(store).get('remote_dir_map', {'~/projects': '~/work/projects'})
    if not isinstance(mappings, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k,v in mappings.items()):
        raise h.HarnessError('remote_dir_map은 원격 접두사: 로컬 접두사 객체', 2)
    # ~/projects matches either machine's home, never the local username alone.
    target = str(target or '')
    for source, dest in sorted(mappings.items(), key=lambda p: -len(p[0])):
        if source.startswith('~/') and target.startswith('/Users/'):
            source = '/'.join(target.split('/')[:3]) + source[1:]
        if target == source or target.startswith(source.rstrip('/') + '/'):
            destination = Path.home()/dest[2:] if dest.startswith('~/') else Path(dest).expanduser()
            candidate = destination / target[len(source):].lstrip('/')
            return str(candidate.resolve()) if candidate.is_dir() else None
    return None


def transport(store, host, payload, deadline=None):
    hosts = config(store).get('remote_hosts', {})
    selected = hosts.get(host) if isinstance(hosts, dict) else None
    if not isinstance(selected, dict):
        raise h.HarnessError('remote_hosts에 없는 호스트', 2)
    for key in ('ssh','harness'):
        value = selected.get(key)
        if not isinstance(value, list) or not value or any(not isinstance(v, str) or not v for v in value):
            raise h.HarnessError('remote_hosts.%s.%s는 문자열 배열' % (host,key), 2)
    timeout = h.command_timeout(20)
    if deadline is not None:
        timeout = min(timeout, max(.001, deadline - time.monotonic()))
    remote_args = ['_remote']
    for key in ('owner_session','owner_epoch'):
        if key in payload:
            remote_args += ['--'+key.replace('_','-'),str(payload[key])]
    command = selected['ssh'] + [shlex.join(selected['harness'] + remote_args)]
    result = subprocess.run(command, input=json.dumps(payload), text=True, capture_output=True, timeout=timeout)
    if result.returncode not in (0,1,2,3,4,5):
        raise OSError('원격 연결 실패 (코드 %s)' % result.returncode)
    try:
        value = json.loads(result.stdout)
    except ValueError as exc:
        raise OSError('원격 응답 미확인') from exc
    if not isinstance(value, dict):
        raise OSError('원격 응답 형식 오류')
    return value


def get(store, table, key):
    column = 'job_id' if table == 'remote_jobs' else 'request_id'
    row = store.db.execute('SELECT data FROM '+table+' WHERE '+column+'=?', (key,)).fetchone()
    if not row:
        raise h.HarnessError('없는 원격 장부 ID', 2, key)
    return json.loads(row[0])


def put(store, table, value):
    if not store.db.in_transaction:
        with store.transaction():
            put(store, table, value)
        return
    value = dict(value)
    if table == 'remote_requests' and value.get('_remote_table') == 'remote_requests':
        value['job_id'] = value.pop('_remote_job_id',None)
    value.pop('_remote_table', None)
    column = 'job_id' if table == 'remote_jobs' else 'request_id'
    key = value[column]
    old = store.db.execute('SELECT data FROM '+table+' WHERE '+column+'=?', (key,)).fetchone()
    if old:
        previous = json.loads(old[0])
        for field in ('created_by','origin_cwd','local_dir'):
            value[field] = previous.get(field)
        if table == 'remote_jobs' and value['responsible']['epoch'] > previous['responsible']['epoch']:
            pending_fence(store, key, value['responsible']['epoch'])
    store.db.execute('INSERT INTO '+table+' VALUES(?,?,?) ON CONFLICT('+column+') DO UPDATE SET data=excluded.data',
                     (key,value['host'],json.dumps(value)))


def ledger_jobs(db):
    jobs = [dict(json.loads(r[0]), _remote_table='remote_jobs') for r in db.execute('SELECT data FROM remote_jobs')]
    for raw, in db.execute('SELECT data FROM remote_requests'):
        value = json.loads(raw)
        if value['state'] in PENDING:
            jobs.append(dict(value, job_id='request:'+value['request_id'],
                             _remote_job_id=value.get('job_id'), _remote_table='remote_requests'))
    return jobs


def pending_fence(store, job_id, epoch):
    store.db.execute('''INSERT INTO remote_fences VALUES(?,?,'pending',NULL)
      ON CONFLICT(job_id) DO UPDATE SET target_epoch=excluded.target_epoch,stage='pending',last_error=NULL
      WHERE remote_fences.target_epoch < excluded.target_epoch''', (job_id,epoch))


def finish_fence(store, job_id, fence):
    store.db.execute("UPDATE remote_fences SET stage='done',last_error=NULL WHERE job_id=? AND target_epoch<=?", (job_id,fence))


def sync_fence(store, job_id, deadline=None):
    job = get(store, 'remote_jobs', job_id)
    row = store.db.execute('SELECT target_epoch,stage FROM remote_fences WHERE job_id=?', (job_id,)).fetchone()
    if not row or row[1] == 'done':
        return
    try:
        result = transport(store, job['host'], {'command':'fence','job_id':job_id,'at_least':row[0],
            'request_id':'fence-'+h.digest(h.canonical([job['host'],job_id,row[0]]))}, deadline)
        if not isinstance(result.get('fence'), int):
            raise OSError('원격 펜스 응답 미확인')
        with store.transaction():
            finish_fence(store, job_id, result['fence'])
    except (OSError,subprocess.SubprocessError,h.HarnessError) as exc:
        with store.transaction():
            store.db.execute('UPDATE remote_fences SET last_error=? WHERE job_id=?', (str(exc),job_id))
        raise


def display(store, job):
    value = dict(job.get('remote_result', {}))
    value.update({k:v for k,v in job.items() if k not in ('remote_result','_remote_table')})
    row = store.db.execute('SELECT stage,last_error FROM remote_fences WHERE job_id=?', (job['job_id'],)).fetchone()
    if row and row[0] == 'pending':
        value['remote_fence'] = '원격 펜스 대기'
    if job.get('remote_error'):
        value['remote_status'] = '원격 미확인(마지막 확인 시각: %s)' % job.get('last_checked')
    value['resources'] = [dict(r,responsible=job['responsible']) if r.get('state')=='retained_for_resume' else r
                          for r in value.get('resources',[])]
    return value


def check_owner(value, who, epoch, taking=False):
    owner = value['responsible']
    if owner['epoch'] != epoch:
        raise h.HarnessError('epoch 불일치', 4, value.get('job_id'), reason_code='stale_revision_or_epoch')
    if taking:
        if owner['kind'] != 'owner':
            raise h.HarnessError('주인 없는 작업만 인수 가능', 2, value.get('job_id'))
    elif owner['kind'] != 'session' or owner['id'] != who['session_id']:
        raise h.HarnessError('이 세션이 책임자인 작업만 처분 가능', 2, value.get('job_id'))


def caller(store):
    try:
        who, process = h.lc.caller(), h.lc.process_identity()
        with store.transaction():
            return h.lc.register(store.db, who, process['start'])
    except (OSError,ValueError) as exc:
        raise h.HarnessError(str(exc), 2) from exc


def save_payload(args, who, saved=None):
    options = vars(args).copy()
    if args.command == 'close' and options.get('verification') is None:
        options.pop('verification', None)
    files = {}
    for name in ('instruction','input','verification'):
        if options.get(name):
            try:
                files[name] = base64.b64encode(Path(options[name]).read_bytes()).decode()
            except FileNotFoundError:
                if saved is None or saved['arguments'].get(name)!=options[name] or name not in saved['files']:
                    raise
                files[name] = saved['files'][name]
    return dict(command=args.command, arguments=options, files=files,
                owner_session=who['session_id'], owner_epoch=getattr(args,'expect_epoch',1))


def begin(store, host, args, who, local=None):
    with h.migration.admission(store.root, args.command):
        return _begin(store, host, args, who, local)


def _begin(store, host, args, who, local=None):
    old = store.db.execute('SELECT data FROM remote_requests WHERE request_id=?',(args.request_id,)).fetchone()
    payload = save_payload(args, who, json.loads(old[0])['payload'] if old else None)
    fingerprint = h.digest(h.canonical(dict(host=host,payload=payload,local_dir=local)))
    with store.transaction():
        try:
            h.lc.register(store.db,who,h.lc.process_start(os.getpid()))
        except ValueError as exc:
            raise h.HarnessError(str(exc),2) from exc
        old = store.db.execute('SELECT data FROM remote_requests WHERE request_id=?', (args.request_id,)).fetchone()
        if old:
            value = json.loads(old[0])
            if value['fingerprint'] != fingerprint:
                raise h.HarnessError('같은 request-id에 다른 인자', 2)
            return value
        saved = store.db.execute('SELECT fingerprint FROM requests WHERE request_id=?',(args.request_id,)).fetchone()
        if saved:
            if saved[0]!=fingerprint:
                raise h.HarnessError('이미 사용한 request-id',2)
            return dict(local_result=h.request_status(store,args.request_id)['result'])
        job = None
        try:
            if args.command != 'start':
                job = get(store, 'remote_jobs', args.job_id)
                if job['host'] != host:
                    raise h.HarnessError('원격 호스트 불일치', 2)
                check_owner(job, who, args.expect_epoch)
                if job['revision'] != args.expect_revision:
                    raise h.HarnessError('revision 불일치', 4, args.job_id, reason_code='stale_revision_or_epoch')
                fence = store.db.execute('SELECT stage FROM remote_fences WHERE job_id=?', (args.job_id,)).fetchone()
                if fence and fence[0] != 'done':
                    raise h.HarnessError('원격 펜스 올리는 중', 4, args.job_id)
                if store.db.execute('SELECT 1 FROM ops WHERE job_id=?', (args.job_id,)).fetchone():
                    raise h.HarnessError('진행 중 명령 있음', 4, args.job_id)
        except h.HarnessError as exc:
            result = display(store,job) if job else dict(job_id=exc.job_id,state='error')
            if job:
                result['job_reason'] = result.get('reason')
            if job and exc.reason_code:
                result.update(reason_code=exc.reason_code, next=h.next_job_commands(
                    job['state'], reason_code=exc.reason_code))
            result.update(rejected=True,code=exc.code,reason=str(exc))
            store.db.execute('INSERT INTO requests(request_id,command,fingerprint,status,result,job_id) VALUES(?,?,?,?,?,?)',
                (args.request_id,args.command,fingerprint,'finished',json.dumps(result),exc.job_id))
            return dict(local_result=result)
        responsible = dict(kind='session',id=who['session_id'],epoch=1,since=time.time(),reason='created') if job is None else dict(job['responsible'])
        value = dict(request_id=args.request_id,host=host,command=args.command,payload=payload,
                     fingerprint=fingerprint,state='unsent',responsible=responsible,
                     origin_cwd=who['cwd'],local_dir=local if job is None else job.get('local_dir'),
                     created_by=who['session_id'],job_id=args.job_id if job else None)
        if job:
            op = dict(kind='remote',request_id=args.request_id,state='remote_unconfirmed')
            store.db.execute('INSERT INTO ops VALUES(?,?,?,?,?,?)',
                (uuid.uuid4().hex,args.job_id,args.command,who['instance'],json.dumps(op),args.expect_epoch))
        put(store,'remote_requests',value)
    return value


def update_job(store, job, result):
    # Never copy responsibility or local matching fields from the execution host.
    revision = result.get('revision')
    command_error = result.get('rejected') or result.get('code')
    if (isinstance(revision,int) and revision >= job.get('revision',0)
            and (not command_error or 'job_reason' in result)):
        snapshot = {k:v for k,v in result.items() if k not in
                    ('code','rejected','request_id','request_status','interrupted','started','responsible',
                     'job_reason','reason_code','next','job_state','storage_error')}
        if command_error:
            snapshot['reason'] = result['job_reason']
        job.update(state=result.get('state',job.get('state')),revision=revision,remote_result=snapshot)
    job.update(last_checked=time.time(),remote_error=None)
    put(store,'remote_jobs',job)


def confirm(store, request_id, response):
    with store.transaction():
        value = get(store,'remote_requests',request_id)
        if value['state']=='withdrawn':
            return dict(request_id=request_id,state='withdrawn',reason='철회 확정'),0
        if value['state']=='confirmed':
            return response_value(store,value),value['result'].get('code',0)
        status = response.get('status')
        if status not in ('finished','running','recovering'):
            raise OSError('원격 요청 종료 미확인')
        value['remote_request_status'] = status
        if status != 'finished':
            put(store,'remote_requests',value)
            return dict(request_id=request_id,state='remote_unconfirmed',reason='원격 명령 진행 중'), 3
        result = response.get('result')
        if not isinstance(result,dict):
            raise OSError('원격 요청 결과 미확인')
        job_id = result.get('job_id') or value.get('job_id')
        value.update(state='confirmed',result=result,job_id=job_id,last_error=None)
        if job_id and result.get('revision') is not None:
            if value['command'] == 'start' and not result.get('rejected'):
                row = store.db.execute('SELECT data FROM remote_jobs WHERE job_id=?',(job_id,)).fetchone()
                job = json.loads(row[0]) if row else dict(job_id=job_id,host=value['host'],responsible=dict(value['responsible']),
                    origin_cwd=value['origin_cwd'],local_dir=value['local_dir'],created_by=value['created_by'],
                    previous_sessions=value.get('previous_sessions',[]),orphaned_from=value.get('orphaned_from'))
                update_job(store,job,result)
                pending_fence(store,job_id,job['responsible']['epoch'])
            else:
                job = get(store,'remote_jobs',job_id)
                update_job(store,job,result)
        store.db.execute("DELETE FROM ops WHERE json_extract(process,'$.kind')='remote' AND json_extract(process,'$.request_id')=?", (request_id,))
        put(store,'remote_requests',value)
    return response_value(store,value), result.get('code',0)


def response_value(store,value):
    result = value['result']
    job_id = value.get('job_id')
    output = {}
    if job_id and store.db.execute('SELECT 1 FROM remote_jobs WHERE job_id=?',(job_id,)).fetchone():
        output = display(store,get(store,'remote_jobs',job_id))
    output.update({k:v for k,v in result.items() if k != 'responsible'})
    output.setdefault('responsible', value['responsible'])
    output['request_id'] = value['request_id']
    return output


def send(store, request_id, deadline=None, query=False):
    value = get(store,'remote_requests',request_id)
    if value['state'] == 'withdrawn':
        return dict(request_id=request_id,state='withdrawn',reason='철회된 요청'), 0
    if value['state'] == 'confirmed':
        return response_value(store,value),value['result'].get('code',0)
    try:
        if value['state'] == 'withdraw_unconfirmed':
            return withdraw_send(store,value,deadline)
        response = None
        if query:
            response = transport(store,value['host'],dict(command='status',request_id=request_id),deadline)
        if response is None or response.get('status') == 'unknown':
            with store.transaction():
                value = get(store,'remote_requests',request_id)
                if value['state'] == 'withdraw_unconfirmed':
                    response = None
                else:
                    value['state'] = 'sent_unconfirmed'
                    put(store,'remote_requests',value)
            if value['state'] == 'withdraw_unconfirmed':
                return withdraw_send(store,value,deadline)
            response = transport(store,value['host'],value['payload'],deadline)
        output, code = confirm(store,request_id,response)
        if output.get('job_id') and code == 0:
            try:
                sync_fence(store,output['job_id'],deadline)
            except (OSError,subprocess.SubprocessError,h.HarnessError):
                pass
            output = response_value(store,get(store,'remote_requests',request_id))
        return output,code
    except (OSError,subprocess.SubprocessError) as exc:
        with store.transaction():
            value = get(store,'remote_requests',request_id)
            value['last_error'] = str(exc)
            put(store,'remote_requests',value)
        return dict(request_id=request_id,job_id=value.get('job_id'),state='remote_unconfirmed',
                    reason='철회 미확정' if value['state']=='withdraw_unconfirmed' else '원격 접수 미확정',
                    error=str(exc),responsible=value['responsible']),3


def local_change(store, host, args, who):
    command = args.command
    table = 'remote_requests' if command.endswith('-request') else 'remote_jobs'
    key = args.target_request if table=='remote_requests' else args.job_id
    fingerprint = h.digest(h.canonical(dict(host=host,arguments=vars(args),session_id=who['session_id'])))
    process = h.lc.process_identity()
    with store.transaction():
        try:
            h.lc.register(store.db,who,process['start'])
        except ValueError as exc:
            raise h.HarnessError(str(exc),2) from exc
        old = store.db.execute('SELECT fingerprint FROM requests WHERE request_id=?',(args.request_id,)).fetchone()
        if old:
            if old[0] != fingerprint:
                raise h.HarnessError('같은 request-id에 다른 인자',2)
            result = h.request_status(store,args.request_id)['result']
            return result,result.get('code',0)
        if store.db.execute('SELECT 1 FROM remote_requests WHERE request_id=?',(args.request_id,)).fetchone():
            raise h.HarnessError('이미 사용한 request-id',2)
        value = None
        try:
            value = get(store,table,key)
            if value['host'] != host:
                raise h.HarnessError('원격 호스트 불일치',2)
            check_owner(value,who,args.expect_epoch,command in ('take','take-request'))
            if table=='remote_jobs':
                if value['revision'] != args.expect_revision:
                    raise h.HarnessError('revision 불일치',4,key)
                if store.db.execute('SELECT 1 FROM ops WHERE job_id=?',(key,)).fetchone():
                    raise h.HarnessError('진행 중 명령 있음',4,key)
                if value['state'] in h.TERMINAL:
                    raise h.HarnessError('열린 작업만 이전 가능',2,key)
                if command=='handoff':
                    raise h.HarnessError('넘기기는 없어졌습니다. close --outcome rejected --note 또는 cancel 로 끝내세요.',2,key)
            elif value['state'] not in PENDING:
                raise h.HarnessError('미확정 요청만 처리 가능; 작업 cancel 사용',2,value.get('job_id'))
            op_id = uuid.uuid4().hex
            if table=='remote_jobs':
                store.db.execute('INSERT INTO ops VALUES(?,?,?,?,?,?)',
                    (op_id,key,command,who['instance'],json.dumps(process),args.expect_epoch))
            if command=='cancel-request':
                value.update(state='withdraw_unconfirmed',withdrawal=dict(request_id=args.request_id,
                    owner_session=who['session_id'],owner_epoch=args.expect_epoch))
            else:
                old_owner = value['responsible']
                value['responsible'] = dict(kind='session',id=who['session_id'],
                    epoch=old_owner['epoch']+1,since=time.time(),reason='take')
                if old_owner.get('id'):
                    value['previous_sessions'] = sorted(set(value.get('previous_sessions',[])+[old_owner['id']]))
                value['note'] = getattr(args,'note',None)
            put(store,table,value)
            store.db.execute('DELETE FROM ops WHERE op_id=?',(op_id,))
            result = display(store,value) if table=='remote_jobs' else dict(value)
        except h.HarnessError as exc:
            result = display(store,value) if value and table=='remote_jobs' else dict(job_id=exc.job_id,state='error')
            result.update(rejected=True,code=exc.code,reason=str(exc))
        store.db.execute('INSERT INTO requests(request_id,command,fingerprint,status,result,job_id) VALUES(?,?,?,?,?,?)',
                         (args.request_id,command,fingerprint,'finished',json.dumps(result),result.get('job_id')))
    return result,result.get('code',0)


def withdraw_send(store, value, deadline=None):
    response = transport(store,value['host'],dict(command='cancel-request',target_request=value['request_id'],**value['withdrawal']),deadline)
    if response.get('status') != 'finished':
        raise OSError('철회 미확정')
    result = response['result']
    if result.get('rejected'):
        # Original may already exist. Query it to establish the job before guidance.
        original = transport(store,value['host'],dict(command='status',request_id=value['request_id']),deadline)
        if original.get('status') == 'finished':
            confirm(store,value['request_id'],original)
        return result,result.get('code',2)
    with store.transaction():
        value = get(store,'remote_requests',value['request_id'])
        value.update(state='withdrawn',result=result,last_error=None)
        put(store,'remote_requests',value)
        store.db.execute("DELETE FROM ops WHERE json_extract(process,'$.kind')='remote' AND json_extract(process,'$.request_id')=?",(value['request_id'],))
    return dict(request_id=value['request_id'],state='withdrawn',reason='철회 확정'),0


def refresh(store, host, deadline=None):
    try:
        response = transport(store,host,dict(command='status',json=True),deadline)
        if not isinstance(response.get('jobs'),list):
            raise OSError('원격 상태 응답 미확인')
        with store.transaction():
            for result in response['jobs']:
                key = result.get('job_id')
                row = store.db.execute('SELECT data FROM remote_jobs WHERE job_id=? AND host=?',(key,host)).fetchone()
                if row:
                    update_job(store,json.loads(row[0]),result)
                elif result.get('remote_managed') and result.get('legacy_state') and result.get('state') not in h.TERMINAL:
                    # A v1 SSH job had no local ledger. Import only execution-host
                    # records explicitly marked by migration, never arbitrary jobs.
                    local=local_dir(store,result.get('target_dir'))
                    epoch=max(1,result.get('fence',0))
                    job=dict(job_id=key,host=host,state=result['state'],revision=result['revision'],
                             legacy_state=result['legacy_state'],created_by=None,origin_cwd=None,
                             local_dir=local,target_dir=result.get('target_dir'),
                             responsible=dict(kind='owner',id=None,epoch=epoch,since=time.time(),reason='orphaned'),
                             remote_result=result,last_checked=time.time(),remote_error=None)
                    if local is None:job['migration_note']='로컬 대응 폴더 없음'
                    put(store,'remote_jobs',job)
                    pending_fence(store,key,epoch)
    except (OSError,subprocess.SubprocessError,h.HarnessError) as exc:
        with store.transaction():
            for raw, in store.db.execute('SELECT data FROM remote_jobs WHERE host=?',(host,)).fetchall():
                job = json.loads(raw); job['remote_error'] = str(exc); put(store,'remote_jobs',job)
        raise


def reconcile(store, deadline):
    requests = [json.loads(r[0]) for r in store.db.execute('SELECT data FROM remote_requests')]
    jobs = [json.loads(r[0]) for r in store.db.execute('SELECT data FROM remote_jobs')]
    items = ['request:'+r['request_id'] for r in requests if r['state'] in PENDING]
    items += ['fence:'+r[0] for r in store.db.execute("SELECT job_id FROM remote_fences WHERE stage='pending'")]
    items += ['host:'+host for host in sorted({j['host'] for j in jobs})]
    def attempt(key,end):
        kind,ident = key.split(':',1)
        if kind=='request':
            value,code = send(store,ident,end,query=True)
            if code==3:
                raise OSError(value['reason'])
        elif kind=='fence':
            sync_fence(store,ident,end)
        else:
            refresh(store,ident,end)
    return h.reconcile_items(store,8,items,attempt,deadline)


def local_request_status(store, host, request_id):
    """Saved result of a request handled locally. Its host comes only from the ledger row it targeted."""
    value = h.request_status(store,request_id)
    result = value['result'] or {}
    owner = value['status']!='unknown' and (
        store.db.execute('SELECT host FROM remote_jobs WHERE job_id=?',(value['job_id'],)).fetchone() or
        store.db.execute('SELECT host FROM remote_requests WHERE request_id=?',(result.get('request_id'),)).fetchone())
    if not owner:
        raise h.HarnessError('없는 원격 장부 ID',2,request_id)
    if owner[0]!=host:
        raise h.HarnessError('원격 호스트 불일치',2)
    return value


def execute(store, host, argv):
    local = None
    argv = list(argv)
    if '--local-dir' in argv:
        index = argv.index('--local-dir')
        if index+1 >= len(argv):
            raise h.HarnessError('--local-dir 값 필요',2)
        local = str(Path(argv[index+1]).expanduser().resolve())
        del argv[index:index+2]
    args = h.parse_args(argv)
    if args.command not in MUTATIONS | {'wait','status','handoff','take','cancel-request','take-request'}:
        raise h.HarnessError('지원하지 않는 원격 명령',2)
    who = caller(store)
    if args.command == 'start' and local is None:
        old = store.db.execute('SELECT data FROM remote_requests WHERE request_id=?',(args.request_id,)).fetchone()
        local = json.loads(old[0])['local_dir'] if old else local_dir(store,h.read_json(args.instruction).get('target_dir'))
    if args.command in ('handoff','take','cancel-request','take-request'):
        result,code = local_change(store,host,args,who)
        if code:
            return result,code
        if args.command=='cancel-request':
            return send(store,args.target_request)
        if args.command in ('handoff','take'):
            try:
                sync_fence(store,args.job_id)
            except (OSError,subprocess.SubprocessError,h.HarnessError):
                pass
            # Preserve the stored ownership transition on an idempotent replay.
            row = store.db.execute('SELECT stage FROM remote_fences WHERE job_id=?',(args.job_id,)).fetchone()
            if row and row[0]=='done':
                result.pop('remote_fence',None)
            return result,0
        return result,0
    if args.command=='status' or args.command=='wait' or (args.command=='result' and args.reviewed is None):
        if args.command=='status' and args.request_id:
            if not store.db.execute('SELECT 1 FROM remote_requests WHERE request_id=?',(args.request_id,)).fetchone():
                return local_request_status(store,host,args.request_id),0
            value = get(store,'remote_requests',args.request_id)
            if value['host'] != host:
                raise h.HarnessError('원격 호스트 불일치',2)
            return send(store,args.request_id,query=True)
        if args.command=='wait':
            result, code = wait(store,host,args,who)
            return (h.brief_wait(result) if args.brief else result), code
        code = 0
        try:
            refresh(store,host)
        except (OSError,subprocess.SubprocessError):
            code = 3
        if args.job_id:
            job = get(store,'remote_jobs',args.job_id)
            if job['host'] != host:
                raise h.HarnessError('원격 호스트 불일치',2)
            return display(store,job),code
        return dict(state='list',jobs=[display(store,json.loads(r[0])) for r in store.db.execute('SELECT data FROM remote_jobs WHERE host=?',(host,))]),code
    value = begin(store,host,args,who,local)
    if 'local_result' in value:
        return value['local_result'],value['local_result'].get('code',0)
    return send(store,value['request_id'])


def wait(store,host,args,who):
    job = get(store,'remote_jobs',args.job_id)
    if job['host'] != host:
        raise h.HarnessError('원격 호스트 불일치',2)
    waiter = uuid.uuid4().hex
    with store.transaction():
        store.db.execute('INSERT INTO waiters VALUES(?,?,?,?,?,?)',(waiter,args.job_id,job.get('remote_result',{}).get('run_id','remote'),
                         who['session_id'],who['instance'],json.dumps(h.lc.process_identity())))
    begin_time = time.monotonic()
    try:
        while True:
            try:
                refresh(store,host,begin_time+args.timeout if args.timeout else None)
            except (OSError,subprocess.SubprocessError):
                return display(store,get(store,'remote_jobs',args.job_id)),3
            job = get(store,'remote_jobs',args.job_id)
            if job['state'] in h.WAIT_RETURN:
                return display(store,job),0
            if args.timeout and time.monotonic()-begin_time>=args.timeout:
                return dict(display(store,job),reason='아직 실행 중: 대기 시간 초과'),3
            time.sleep(.1)
    finally:
        with store.transaction():
            store.db.execute('DELETE FROM waiters WHERE waiter_id=?',(waiter,))


def fence(store,job_id,epoch,request_id=None):
    if not isinstance(epoch,int) or epoch<1:
        raise h.HarnessError('양의 fence 필요',2)
    with store.transaction():
        request_id = request_id or uuid.uuid4().hex
        fingerprint = h.digest(h.canonical(dict(command='fence',job_id=job_id,at_least=epoch)))
        old = store.db.execute('SELECT fingerprint FROM requests WHERE request_id=?',(request_id,)).fetchone()
        if old:
            if old[0]!=fingerprint:
                raise h.HarnessError('같은 request-id에 다른 인자',2,job_id)
            return h.request_status(store,request_id)['result']
        try:
            job = store.get(job_id)
            if not job.get('remote_managed'):
                raise h.HarnessError('원격 작업만 fence 가능',2,job_id)
            store.db.execute('UPDATE jobs SET fence=max(fence,?) WHERE job_id=?',(epoch,job_id))
            result = dict(job_id=job_id,fence=store.get(job_id)['fence'])
        except h.HarnessError as exc:
            result = dict(job_id=job_id,rejected=True,code=exc.code,reason=str(exc))
        store.db.execute('INSERT INTO requests(request_id,command,fingerprint,status,result,job_id) VALUES(?,?,?,?,?,?)',
                         (request_id,'fence',fingerprint,'finished',json.dumps(result),job_id))
        return result


def tombstone(store,payload):
    rid, target = payload['request_id'],payload['target_request']
    if rid==target:
        raise h.HarnessError('철회 명령에는 새 request-id 필요',2)
    fingerprint = h.digest(h.canonical(payload))
    with store.transaction():
        old = store.db.execute('SELECT fingerprint FROM requests WHERE request_id=?',(rid,)).fetchone()
        if old:
            if old[0]!=fingerprint:
                raise h.HarnessError('같은 request-id에 다른 인자',2)
            return h.request_status(store,rid)
        original = h.request_status(store,target)
        if original['status']!='unknown':
            if original.get('result',{} ) and original['result'].get('withdrawn'):
                result = dict(state='withdrawn',withdrawn=True)
            else:
                result = dict(rejected=True,code=2,reason='이미 접수된 요청: 작업 cancel 사용',job_id=original.get('job_id'))
        else:
            result = dict(state='withdrawn',withdrawn=True)
            denied = dict(rejected=True,code=2,reason='철회된 요청',withdrawn=True,job_id=None)
            store.db.execute('INSERT INTO requests(request_id,command,fingerprint,status,result) VALUES(?,?,?,?,?)',
                             (target,'tombstone','tombstone','finished',json.dumps(denied)))
        store.db.execute('INSERT INTO requests(request_id,command,fingerprint,status,result) VALUES(?,?,?,?,?)',
                         (rid,'cancel-request',fingerprint,'finished',json.dumps(result)))
    return h.request_status(store,rid)


def receive(store,payload):
    command = payload.get('command')
    if command=='status':
        if payload.get('request_id'):
            return h.request_status(store,payload['request_id']),0
        return dict(jobs=[h.summary(store,j) for j in store.jobs() if j.get('remote_managed')]),0
    if command=='fence':
        return fence(store,payload['job_id'],payload['at_least'],payload.get('request_id')),0
    if command=='cancel-request':
        return tombstone(store,payload),0
    if command not in MUTATIONS:
        raise h.HarnessError('지원하지 않는 원격 접수 명령',2)
    options = dict(payload['arguments'])
    rid = options['request_id']
    h.lc.session_id(payload['owner_session'])
    epoch = payload['owner_epoch']
    if not isinstance(epoch,int) or epoch<1:
        raise h.HarnessError('양의 owner-epoch 필요',2)
    fingerprint = h.digest(h.canonical(payload))
    # Serialize payload materialization; old files must never be overwritten by a
    # duplicate with changed arguments while an apply process is still reading.
    folder = store.root/'remote-inputs'/h.digest(rid.encode())
    folder.mkdir(parents=True,exist_ok=True)
    with h.file_lock(folder/'payload.lock'):
        saved = store.db.execute('SELECT fingerprint,command FROM requests WHERE request_id=?',(rid,)).fetchone()
        if saved:
            if saved[1]!='tombstone' and saved[0]!=fingerprint:
                raise h.HarnessError('같은 request-id에 다른 인자',2)
            return h.request_status(store,rid),0
        for name,data in payload.get('files',{}).items():
            if name not in ('instruction','input','verification'):
                raise h.HarnessError('잘못된 첨부 파일',2)
            path = folder/name
            content = base64.b64decode(data,validate=True)
            if path.exists() and path.read_bytes()!=content:
                raise h.HarnessError('같은 request-id에 다른 자료',2)
            h.atomic_bytes(path,content)
            options[name] = str(path)
    store.remote_context = dict(session_id=payload['owner_session'],epoch=epoch,fingerprint=fingerprint)
    request = dict(request_id=rid,expect_revision=options.get('expect_revision'),expect_epoch=epoch)
    job_id = options.get('job_id')
    try:
        if command=='start':
            h.start(store,options['instruction'],request_id=rid)
        elif command=='resume':
            h.resume_job(store,job_id,options['input'],**request)
        elif command=='apply':
            h.apply_job(store,job_id,options['reviewed_hash'],options.get('verification'),
                **{k:options[k] for k in ('partial','remaining','note','keep_current','ack_files') if k in options},**request)
        elif command=='recover-apply':
            h.recover_apply(store,job_id,'rollback' if options.get('rollback') else 'forward',**request)
        else:
            h.dispose_job(store,command,job_id,{k:v for k,v in options.items() if k not in
                ('command','job_id','request_id','expect_revision','expect_epoch')},**request)
    except Exception:
        # Admission commits before supervisor launch. A launch failure cannot
        # change the durable admission response into an unknown request.
        if h.request_status(store,rid)['status']=='unknown':
            raise
    finally:
        del store.remote_context
    return h.request_status(store,rid),0
