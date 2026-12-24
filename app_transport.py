"""Local app-server stdio and the durable steer delivery ledger."""
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import time

h = None  # Bound by harness, including when the CLI is __main__.

NAME = 'app-server'
PROTOCOL = 'stdio-turn-steer-v1'
INPUT_LIMIT = 16 * 1024
FRAME_LIMIT = 16 * 1024 * 1024
ACK_TIMEOUT = 5
REMOTE_HINT = '원격 실행은 steer를 지원하지 않습니다. 원격 status 또는 wait를 사용하세요.'
START_FAILED = '앱 서버 시작 실패'
STARTUP_EVIDENCE = 'startup-config.json'

CONFIG_ROOTS = {
    'default_permissions', 'permissions', 'sandbox_permissions', 'sandbox_mode',
    'sandbox_workspace_write', 'approval_policy', 'approvals_reviewer', 'web_search',
    'network', 'shell_environment_policy', 'mcp_servers', 'forced_login_method', 'analytics',
}
TOML_KEY = r"""(?:[A-Za-z0-9_-]+|"(?:[^"\\]|\\.)*"|'[^']*')"""
TOML_PATH = TOML_KEY + r'(?:\s*\.\s*' + TOML_KEY + ')*'
TOML_TABLE = re.compile(r'\[(' + TOML_PATH + r')\]\s*(?:#.*)?')
TOML_ASSIGNMENT = re.compile(r'(' + TOML_PATH + r')\s*=\s*(.+)')
TOML_SCALAR = re.compile(r"""("(?:[^"\\]|\\.)*"|'[^']*'|true|false)\s*(?:#.*)?""")


def scalar(text):
    if text.startswith("'"):
        return text[1:-1]
    if text.startswith('"') or text in ('true', 'false'):
        return json.loads(text)
    return text


def config_entries(document):
    try:
        import tomllib
    except ImportError:
        tomllib = None
    if tomllib:
        def leaves(table, parent=()):
            for key, value in table.items():
                path = (*parent, key)
                if isinstance(value, dict) and value:
                    yield from leaves(value, path)
                else:
                    yield path, value
        yield from leaves(tomllib.loads(document))
        return
    # Python 3.9/3.10 can validate the shipped scalar settings and simple
    # dotted keys/tables. Anything ambiguous must fail before spawning Codex.
    parent = ()
    for line in document.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        table = TOML_TABLE.fullmatch(line)
        if table:
            parent = tuple(scalar(key) for key in re.findall(TOML_KEY, table[1]))
            continue
        assignment = TOML_ASSIGNMENT.fullmatch(line)
        if not assignment or assignment[2].startswith(('"""', "'''")):
            raise ValueError('TOML syntax requires full parser')
        path = (*parent, *(scalar(key) for key in re.findall(TOML_KEY, assignment[1])))
        value = TOML_SCALAR.fullmatch(assignment[2])
        yield path, scalar(value[1]) if value else None


def home_config_fingerprints(job):
    home = h.worker_home()
    expected = {tuple(key.split('.')): value for key, value in h.TRIAL_SETTINGS.items()
                if value is not None}
    research = job['instruction']['mode'] == 'research'
    expected.update({
        ('permissions', 'harness', 'extends'): ':read-only',
        ('permissions', 'harness', 'network', 'enabled'): research,
        ('web_search',): 'live' if research else 'disabled',
        ('analytics', 'enabled'): False,
    })
    expected.update({('features', feature): False for feature in h.DISABLED_FEATURES})
    fingerprints = {}
    for path in sorted({home / 'config.toml', *home.glob('*.config.toml')}):
        try:
            if h.secret_path(path):
                raise h.HarnessError('앱 서버 일꾼 홈 설정 경로 거부', 4)
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(path, flags), 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise h.HarnessError('앱 서버 일꾼 홈 설정은 일반 파일이어야 합니다.', 4)
                data = stream.read()
        except FileNotFoundError:
            continue
        except OSError:
            raise h.HarnessError('앱 서버 일꾼 홈 설정 읽기 실패 (' + path.name + ')', 4) from None
        try:
            for key, value in config_entries(data.decode('utf-8')):
                protected = key[0] in CONFIG_ROOTS or (key[0] == 'features' and
                            (len(key) == 1 or key[1] in h.DISABLED_FEATURES))
                if not protected:
                    continue
                if key not in expected or type(value) is not type(expected[key]) or value != expected[key]:
                    raise h.HarnessError('앱 서버 일꾼 홈 설정 충돌 (' + '.'.join(key) + ')', 4)
        except (ValueError, RecursionError):
            raise h.HarnessError('앱 서버 일꾼 홈 TOML 검증 실패 (' + path.name + ')', 4) from None
        fingerprints[path.name] = h.digest(data)
    return fingerprints


def create_ledger(store):
    # The first app-server admission creates the ledger in its transaction.
    store.db.execute("""CREATE TABLE IF NOT EXISTS steer_deliveries (
        sequence INTEGER PRIMARY KEY,
        request_id TEXT NOT NULL UNIQUE REFERENCES requests(request_id) DEFERRABLE INITIALLY DEFERRED,
        run_id TEXT NOT NULL, data TEXT NOT NULL, state TEXT NOT NULL, updated REAL NOT NULL
    )""")
    store.db.execute('CREATE INDEX IF NOT EXISTS steer_run_state ON steer_deliveries(run_id, state, sequence)')


def transport(job):
    return job.get('instruction', {}).get('transport', 'exec')


def input_bytes(path):
    path = Path(os.path.abspath(Path(path).expanduser()))
    if h.secret_path(path):
        raise h.HarnessError('비밀 경로의 --input 거부', 4)
    try:
        h.safe_path(Path(path.anchor), path.relative_to(path.anchor).as_posix())
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise h.HarnessError('--input은 일반 파일이어야 합니다.', 2)
            data = stream.read(INPUT_LIMIT + 1)
    except OSError as exc:
        raise h.HarnessError('--input 파일을 읽을 수 없습니다.', 2) from exc
    if len(data) > INPUT_LIMIT:
        raise h.HarnessError('--input은 최대 16 KiB입니다.', 2)
    return data


def unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('duplicate fields')
    return obj


def steer_input(data, job):
    try:
        obj = json.loads(data.decode('utf-8'), object_pairs_hook=unique_fields)
        h.canonical(obj)  # Reject isolated Unicode surrogates before storage.
    except (ValueError, RecursionError) as exc:
        raise h.HarnessError('--input에는 UTF-8 JSON 객체가 필요합니다.', 2) from exc
    if not isinstance(obj, dict):
        raise h.HarnessError('--input에는 JSON 객체가 필요합니다.', 2)
    ins = job['instruction']
    extra = obj.keys() - {'criterion_ids', 'paths', 'note'}
    if extra:
        if extra & (ins.keys() | {'timeout', 'deadline', 'idle_timeout', 'total_timeout', 'transport'}):
            raise h.HarnessError('계약 변경은 parent_job_id를 붙인 새 지시서로 접수하세요.', 4)
        raise h.HarnessError('허용 필드는 criterion_ids, paths, note입니다.', 2)
    ids, paths, note = obj.get('criterion_ids'), obj.get('paths', []), obj.get('note')
    if (not isinstance(ids, list) or not ids or not all(isinstance(x, str) for x in ids)
            or not isinstance(paths, list) or not all(isinstance(x, str) for x in paths)
            or not isinstance(note, str) or not note.strip() or len(note.encode()) > 4096):
        raise h.HarnessError('criterion_ids·paths 목록과 비공백 note(최대 4,096바이트)를 확인하세요.', 2)
    if not {'C%d' % i for i in range(1, len(ins['acceptance_criteria']) + 1)}.issuperset(ids):
        raise h.HarnessError('현재 지시서의 완료 기준 ID를 사용하세요.', 4)
    work = Path(job['work_dir'])
    scopes = ins['read_scope'] + ins['write_scope']
    for path in paths:
        try:
            rel = h.relative_path(path)
        except h.HarnessError:
            raise h.HarnessError('작업 사본의 상대 경로를 사용하세요.', 4) from None
        if not h.in_scope(rel, scopes) or h.secret_path(work / rel) or rel.split('/')[0] == '.harness-tmp':
            raise h.HarnessError('허용된 작업 사본 경로를 사용하세요.', 4)
        try:
            h.safe_path(work, rel)
        except h.HarnessError:
            raise h.HarnessError('작업 사본의 링크·특별 경로를 사용할 수 없습니다.', 4) from None
    return obj


def active(job, run):
    return (job['state'] == 'running' and job['latest_run_id'] == run['run_id'] and
            transport(job) == NAME and not job.get('remote_managed') and
            not job.get('cancel_requested') and not job.get('cancel_reason') and
            bool(run.get('active_turn') and run.get('thread_id')) and not run.get('report_repair_errors'))


def steer(store, job_id, path, expect_run, *, request_id, **request):
    if getattr(store, 'remote_context', None) or store.db.execute("""
            SELECT 1 FROM remote_jobs WHERE job_id=? UNION ALL
            SELECT 1 FROM jobs WHERE job_id=? AND json_extract(data,'$.remote_managed')
            """, (job_id, job_id)).fetchone():
        return h.rejection(store, job_id, h.HarnessError(REMOTE_HINT, 4, job_id), steer=True), 4
    # One bounded read supplies both the payload and its request fingerprint.
    data = input_bytes(path)
    body_hash = h.digest(data)

    def admit():
        job = store.get(job_id)
        run = store.run(job['latest_run_id'])
        if run['run_id'] != expect_run:
            raise h.HarnessError('현재 실행 ID가 요청과 일치하지 않습니다.', 4, job_id,
                                 next_action='status에서 현재 실행 ID를 확인하세요.')
        if not active(job, run) or not h.same_process(job.get('supervisor')):
            raise h.HarnessError('추가 지시를 전달할 수 있는 현재 턴이 없습니다.', 4, job_id,
                                 next_action=h.next_job_commands(job['state']))
        body = steer_input(data, job)
        job['steer_sequence'] = job.get('steer_sequence', 0) + 1
        store.put(job)
        record = dict(request_id=request_id, run_id=expect_run, thread_id=run['thread_id'],
                      turn_id=run['active_turn'], policy_hash=job['policy_hash'], body=body,
                      body_hash=body_hash, responsible=job['responsible'], revision=job['revision'],
                      client_user_message_id=h.digest(request_id.encode()), accepted_at=time.time())
        store.db.execute('INSERT INTO steer_deliveries(request_id,run_id,data,state,updated) VALUES(?,?,?,?,?)',
                         (request_id, expect_run, json.dumps(record), 'pending', record['accepted_at']))
        return dict(job_id=job_id, run_id=expect_run, state='running', request_id=request_id,
                    request_status='finished', revision=job['revision'], responsible=job['responsible'],
                    delivery='pending')

    result, code, _ = h.accept_request(store, 'steer', job_id, dict(run_id=expect_run, body_hash=body_hash),
                                       admit, request_id=request_id, **request)
    return result, code


def update(store, request_id, state, previous):
    store.db.execute('UPDATE steer_deliveries SET state=?,updated=? WHERE request_id=? AND state=?',
                     (state, time.time(), request_id, previous))


def claim(store, job_id, run_id, thread_id, turn_id):
    sql = ("SELECT data FROM steer_deliveries WHERE run_id=? AND state='pending' "
           "ORDER BY sequence LIMIT 1")
    if not store.db.execute(sql, (run_id,)).fetchone():
        return None
    with store.transaction():
        job, run = store.get(job_id), store.run(run_id)
        if not active(job, run) or run['active_turn'] != turn_id or run['thread_id'] != thread_id:
            return None
        while True:
            row = store.db.execute(sql, (run_id,)).fetchone()
            if not row:
                return None
            record = json.loads(row[0])
            owner = job['responsible']
            if (record['policy_hash'] == job['policy_hash'] and record['thread_id'] == thread_id and
                    record['turn_id'] == turn_id and
                    all(record['responsible'][key] == owner[key] for key in ('kind', 'id', 'epoch'))):
                update(store, record['request_id'], 'sending', 'pending')
                return record
            update(store, record['request_id'], 'not_delivered', 'pending')


def close_delivery(store, run_id):
    with store.transaction():
        if store.run(run_id).get('active_turn'):
            store.patch_run(run_id, active_turn=None)
        store.db.execute("""UPDATE steer_deliveries
            SET state=CASE state WHEN 'sending' THEN 'unknown' ELSE 'not_delivered' END, updated=?
            WHERE run_id=? AND state IN ('sending','pending')""", (time.time(), run_id))


def status(store, request_id, job_id):
    row = store.db.execute('SELECT run_id,state,updated FROM steer_deliveries WHERE request_id=?',
                           (request_id,)).fetchone()
    if not row:
        return None
    run_id, state, updated = row
    if state in ('sending', 'pending'):
        job = store.get(job_id)
        if (job['latest_run_id'] != run_id or job['state'] != 'running'
                or not h.same_process(job.get('supervisor'))):
            # The reconciler records the time of terminal observation.
            state, updated = ('unknown' if state == 'sending' else 'not_delivered'), None
    return dict(state=state, updated=updated)


def delivery_evidence(store, run):
    """Project settled ledger rows before preserve hashes the raw directory."""
    rows = store.db.execute('SELECT sequence,data,state,updated FROM steer_deliveries '
                            'WHERE run_id=? ORDER BY sequence', (run['run_id'],)).fetchall()
    if rows:
        receipts = [dict(json.loads(data), sequence=seq, state=state, updated=updated)
                    for seq, data, state, updated in rows]
        h.atomic_bytes(Path(run['artifact_dir']) / 'steer.jsonl',
                       b''.join(h.canonical(receipt) + b'\n' for receipt in receipts))


def job_status(store, run):
    return [dict(request_id=rid, state=state) for rid, state in
            store.db.execute('SELECT request_id,state FROM steer_deliveries WHERE run_id=? ORDER BY sequence',
                             (run['run_id'],))]


def command_for(job, run, permissions, *, startup=False):
    options = ['--print-startup-config'] if startup else ['--listen', 'stdio://']
    return [*h.job_codex_command(job), NAME, '--strict-config', *options, '-c',
            'model_reasoning_effort=' + h.toml(run['reasoning_effort']),
            *permissions]


def object_value(value):
    return value if isinstance(value, dict) else {}


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]+', value)


def text_input(text):
    return [{'type': 'text', 'text': text}]


def exec_item(item):
    kind, identity = item.get('type'), item.get('id')
    if (kind in ('userMessage', 'hookPrompt') or not isinstance(kind, str)
            or not re.fullmatch(r'[a-z][A-Za-z0-9]*', kind)
            or not isinstance(identity, str) or not identity):
        return None
    result = {'id': identity, 'type': re.sub(r'(?<!^)(?=[A-Z])', '_', kind).lower()}
    if isinstance(item.get('status'), str):
        status = item['status']
        result['status'] = 'in_progress' if status == 'inProgress' else status
    if kind == 'commandExecution':
        for source, key in (('command', 'command'), ('aggregatedOutput', 'aggregated_output')):
            value = item.get(source)
            result[key] = value[:4096] if isinstance(value, str) else ''
        code = item.get('exitCode')
        result['exit_code'] = code if type(code) is int else None
    elif kind in ('agentMessage', 'plan') and isinstance(item.get('text'), str):
        result['text'] = item['text'][:4096]
    return result


class ProtocolError(Exception):
    pass


class Session:
    def __init__(self, store, job, run, report, prompt, repair_errors, events):
        self.store, self.job, self.run = store, job, run
        self.report, self.prompt, self.events = report, prompt, events
        self.repair_errors = repair_errors
        self.thread = self.turn = self.early_completion = self.usage = None
        self.early_items = []
        self.outgoing = self.incoming = b''
        self.waiting = 1
        self.steer_rpc = 3
        self.inflight = None
        self.done = False
        self.stop = None
        self.send('initialize', {'clientInfo': {'name': 'codex-harness', 'version': '1'}}, 1)

    def send(self, method, params=None, rid=None):
        frame = {'method': method}
        if params is not None:
            frame['params'] = params
        if rid is not None:
            frame['id'] = rid
        self.outgoing += h.canonical(frame) + b'\n'

    def event(self, kind, **data):
        self.events.write(h.canonical(dict(type=kind, **data)) + b'\n')

    def response(self, frame):
        rid = frame['id']
        if type(rid) is not int:
            raise ProtocolError()
        result = object_value(frame.get('result'))
        if self.inflight and rid == self.inflight[0]:
            error = frame.get('error')
            state = ('server_accepted' if 'error' not in frame and result.get('turnId') == self.turn else
                     'rejected' if isinstance(error, dict) else 'unknown')
            self.acknowledge(state)
            return False
        if rid != self.waiting:
            return False
        if not isinstance(frame.get('result'), dict) or 'error' in frame:
            self.event('error', error=object_value(frame.get('error')))
            self.done = True
            return False
        if rid == 1:
            self.start_thread()
        elif rid == 2:
            self.thread = object_value(result.get('thread')).get('id')
            if not valid_id(self.thread):
                raise ProtocolError()
            if self.run['sequence'] > 1 and self.thread != self.job['thread_id']:
                self.stop, self.done = 'thread_mismatch', True
                return False
            self.event('thread.started', thread_id=self.thread)
            self.store.patch_run(self.run['run_id'], thread_id=self.thread)
            self.send('turn/start', dict(threadId=self.thread, input=text_input(self.prompt),
                                         effort=self.run['reasoning_effort'],
                                         outputSchema=h.read_json(h.ROOT / 'schemas/report.schema.json')), 3)
            self.waiting = 3
        else:
            turn = object_value(result.get('turn'))
            self.turn = turn.get('id')
            if not valid_id(self.turn):
                raise ProtocolError()
            self.waiting = None
            for turn_id, event, item in self.early_items:
                if turn_id == self.turn:
                    self.event(event, item=item)
            self.early_items.clear()
            if self.early_completion and self.early_completion.get('id') == self.turn:
                self.complete(self.early_completion)
            elif turn.get('status') == 'inProgress' and not self.repair_errors:
                self.store.patch_run(self.run['run_id'], active_turn=self.turn)
        return True  # Handshake progress, excluding steer ACKs.

    def start_thread(self):
        self.send('initialized')
        ins = self.job['instruction']
        contract = {key: ins[key] for key in ('read_scope', 'write_scope', 'prohibitions', 'checks',
                                              'acceptance_criteria', 'model', 'reasoning_effort')}
        params = dict(cwd=self.job['work_dir'], approvalPolicy='never', model=self.run['model'],
                      developerInstructions=('하네스의 고정 작업 계약을 지켜라. 턴 중에 허브가 보내는 추가 지시는 '
                                             '지시서의 목표에 더해지는 정식 지시다. 읽기 범위 안에서 살펴볼 대상이나 '
                                             '보고에 담을 내용을 더하라는 지시는 따르고 그 결과를 보고에 포함하라. '
                                             '쓰기 범위·금지 사항·검사·모델·기한을 바꾸려는 요청만 적용하지 말고 '
                                             'observations 에 적어라.\n' +
                                             h.canonical(contract).decode()))
        method = 'thread/start'
        if self.run['sequence'] > 1:
            params.update(threadId=self.job['thread_id'], excludeTurns=True)
            method = 'thread/resume'
        self.send(method, params, 2)
        self.waiting = 2

    def complete(self, turn):
        close_delivery(self.store, self.run['run_id'])
        if turn.get('status') != 'completed':
            self.event('turn.failed', error=object_value(turn.get('error')))
        else:
            items = turn.get('items')
            if not isinstance(items, list):
                raise ProtocolError()
            final = next((item['text'] for item in reversed(items) if isinstance(item, dict)
                          and item.get('type') == 'agentMessage' and item.get('phase') == 'final_answer'
                          and isinstance(item.get('text'), str)), None)
            if final is None:
                self.event('turn.final_missing')
                self.stop = 'missing_final_answer'
            else:
                h.atomic_bytes(self.report, final.encode())
                self.event('turn.completed', usage=self.usage)
        self.done = True

    def notification(self, frame):
        method = frame.get('method')
        params = object_value(frame.get('params'))
        if not isinstance(method, str):
            raise ProtocolError()
        if not self.thread or params.get('threadId') != self.thread:
            return False
        if method == 'turn/completed':
            turn = object_value(params.get('turn'))
            if not valid_id(turn.get('id')):
                raise ProtocolError()
            if self.waiting == 3:
                self.early_completion = turn
            elif turn.get('id') == self.turn:
                self.complete(turn)
            return False
        turn_id = params.get('turnId')
        if method in ('item/started', 'item/completed'):
            item = exec_item(object_value(params.get('item')))
            if item is not None:
                event = method.replace('/', '.')
                if self.turn and turn_id == self.turn:
                    self.event(event, item=item)
                    return True
                if self.waiting == 3 and valid_id(turn_id):
                    self.early_items.append((turn_id, event, item))
        elif method == 'thread/tokenUsage/updated' and self.turn and turn_id == self.turn:
            self.usage = object_value(params.get('tokenUsage')).get('total')
        # App-only deltas and terminal polling are not exec JSON item events.
        return False

    def receive(self, line):
        try:
            frame = json.loads(line.decode('utf-8'))
            if not isinstance(frame, dict) or ('id' in frame and 'method' in frame):
                # The harness grants no server-initiated requests (e.g. approvals).
                raise ProtocolError()
            return self.response(frame) if 'id' in frame else self.notification(frame)
        except (ValueError, RecursionError) as exc:
            raise ProtocolError() from exc

    def acknowledge(self, state):
        with self.store.transaction():
            update(self.store, self.inflight[1], state, 'sending')
        self.inflight = None

    def send_pending(self, now):
        if self.inflight and not self.outgoing and now >= self.inflight[2]:
            self.acknowledge('unknown')
        if self.inflight or self.outgoing or not self.turn or self.repair_errors:
            return
        row = claim(self.store, self.job['job_id'], self.run['run_id'], self.thread, self.turn)
        if row:
            self.steer_rpc += 1
            self.inflight = (self.steer_rpc, row['request_id'], now + ACK_TIMEOUT)
            note = ('허브의 추가 지시입니다. 지금 하던 일에 더해 아래 내용을 수행하고 결과를 보고에 포함하세요. '
                    '쓰기 범위·금지 사항·검사는 그대로입니다.\n' +
                    h.canonical(row['body']).decode())
            self.send('turn/steer', dict(threadId=self.thread, expectedTurnId=self.turn,
                                         clientUserMessageId=row['client_user_message_id'],
                                         input=text_input(note)), self.steer_rpc)

    def exchange(self, reader, writer):
        readable, writable, _ = select.select([reader], [writer] if self.outgoing else [], [], .05)
        if writable:
            try:
                self.outgoing = self.outgoing[os.write(writer, self.outgoing[:65536]):]
            except BlockingIOError:
                pass
            except BrokenPipeError:
                self.outgoing = b''
        if not readable:
            return False, False
        try:
            chunk = os.read(reader, 65536)
        except BlockingIOError:
            return False, False
        if not chunk:
            if self.incoming:
                raise ProtocolError()
            return False, True
        lines = (self.incoming + chunk).split(b'\n')
        self.incoming = lines.pop()
        if max(map(len, lines), default=0) > FRAME_LIMIT or len(self.incoming) > FRAME_LIMIT:
            raise ProtocolError()
        progress = False
        for line in lines:
            if self.receive(line):
                progress = True
            if self.done:
                break
        return progress, False


def stderr_tail(stderr):
    """Keep startup diagnostics without copying config lines or their values."""
    option = r'--[a-z][a-z-]{0,60}(?: <(?:[A-Z][A-Z0-9_]{0,30}|key=value)>)?'
    safe = []
    for line in stderr[-4096:].splitlines()[-8:]:
        line = line.strip()
        if not line:
            continue
        if (re.fullmatch(r"error: unexpected argument '(--[a-z][a-z-]{0,60}|-[A-Za-z])' found", line)
                or re.fullmatch(rf"error: the argument '{option}' cannot be used with '{option}'", line)
                or re.fullmatch(rf'Usage: codex app-server(?: {option})+', line)
                or line in ("tip: 'app-server --print-startup-config' exists",
                            'Usage: codex [OPTIONS] [PROMPT]',
                            'codex [OPTIONS] <COMMAND> [ARGS]',
                            'Usage: codex app-server [OPTIONS] [COMMAND]')):
            safe.append(line)
        else:
            safe.append('[설정 값이 포함될 수 있는 줄 생략]')
    return '\n'.join(safe)


def startup_probe(cmd, expected_home, *, cwd, env, timeout, idle_timeout, raw, cancelled, launcher, started):
    probe = launcher(cmd, guard_timeout=timeout, stdin=subprocess.DEVNULL,
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(cwd), env=env,
                     start_new_session=True)
    output, stderr = b'', b''
    try:
        while True:
            stop = h.worker_stop(cancelled, started, [started], timeout, idle_timeout, clock=time.monotonic)
            if stop:
                break
            try:
                output, stderr = probe.communicate(timeout=.05)
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        try:
            h._kill_group(probe)
            probe.wait(timeout=5)
        finally:
            probe.stdout.close()
            probe.stderr.close()
    rc, timed_out = h.guarded_result(probe)
    if timed_out and not stop:
        stop = 'total_timeout'
    evidence = {
        'command': '--print-startup-config',
        'exit_code': rc,
        'home_config_fingerprints': expected_home,
        'override_keys': [cmd[i + 1].split('=', 1)[0] for i, arg in enumerate(cmd) if arg == '-c'],
        # 0.170.0 prints startup requirements without resolved -c values.
        'effective_overrides': 'not_reported',
    }
    try:
        config = json.loads(output)
        version = object_value(config).get('appServerVersion')
        requirements = object_value(object_value(config).get('configRequirements'))
        if not isinstance(version, str) or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+(?:[-+][a-zA-Z0-9.-]+)?', version):
            raise ValueError('appServerVersion')
        evidence['appServerVersion'] = version
        reported = {}
        modes = requirements.get('supportsIndependentSpeedModes')
        if type(modes) is bool:
            reported['supportsIndependentSpeedModes'] = modes
        if 'requirements' in requirements:
            reported['requirements_present'] = requirements['requirements'] is not None
        evidence['configRequirements'] = reported
    except (ValueError, RecursionError):
        if not stop:
            stop = START_FAILED
    if rc != 0 and not stop:
        stop = START_FAILED
    if stop:
        evidence['stop_reason'] = stop
        evidence['stderr_tail'] = stderr_tail(stderr.decode(errors='replace'))
    h.save_json(raw / STARTUP_EVIDENCE, evidence)
    return rc, stop


def run_session(store, job, run, report, repair_errors, cmd, *, input, cwd, env, timeout,
                idle_timeout, raw, on_spawn, cancelled, launcher, expected_home, startup_cmd):
    with (raw / 'stdout.jsonl').open('ab', buffering=0) as events, (raw / 'stderr.txt').open('ab') as stderr:
        started = time.monotonic()
        rc, stop = startup_probe(startup_cmd, expected_home, cwd=cwd, env=env, timeout=timeout, idle_timeout=idle_timeout,
                                 raw=raw, cancelled=cancelled, launcher=launcher, started=started)
        if stop:
            return rc, stop
        if expected_home != home_config_fingerprints(job):
            raise h.HarnessError('실행 전 앱 서버 일꾼 홈 설정 변경', 4)
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            return None, 'total_timeout'
        proc = launcher(cmd, guard_timeout=remaining, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                        cwd=str(cwd), env=env, start_new_session=True)
        try:
            identity = h.child_identity(proc)
            if identity:
                on_spawn(identity)
            session = Session(store, job, run, report, input, repair_errors, events)
            stop, eof = drive(session, proc, timeout, idle_timeout, cancelled, started=started)
            if eof:
                # Give a server that closed stdout while exiting a chance to
                # publish its observed exit code through the watchdog.
                try:
                    proc.wait(timeout=.1)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            try:
                close_delivery(store, run['run_id'])
            finally:
                try:
                    h._kill_group(proc)
                    proc.wait(timeout=5)
                finally:
                    proc.stdin.close()
                    proc.stdout.close()
        rc, timed_out = h.guarded_result(proc)
        if rc == 2 and session.waiting == 1 and not (stop or session.stop or timed_out):
            stop = START_FAILED
        return rc, stop or session.stop or ('total_timeout' if timed_out and not session.done else None)


def drive(session, proc, timeout, idle_timeout, cancelled, *, started=None):
    reader, writer = proc.stdout.fileno(), proc.stdin.fileno()
    os.set_blocking(reader, False)
    os.set_blocking(writer, False)
    now = time.monotonic()
    started = now if started is None else started
    last_out = [now]
    stop, eof = None, False
    try:
        while not session.done:
            stop = h.worker_stop(cancelled, started, last_out, timeout, idle_timeout, clock=time.monotonic)
            if stop:
                break
            progress, eof = session.exchange(reader, writer)
            if eof:
                break
            if progress:
                last_out[0] = time.monotonic()
            if not session.done:
                session.send_pending(time.monotonic())
    except ProtocolError:
        stop = 'jsonl_format_error'
    return stop, eof
