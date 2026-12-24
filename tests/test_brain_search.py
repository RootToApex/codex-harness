"""Offline search relay, policy and instruction regressions; no real services."""
import json
import errno
import os
from pathlib import Path
import select
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import harness as h

ROOT = Path(__file__).resolve().parents[1]

FAKE_BRAIN = '''\
import json
import os
from pathlib import Path
import sys
import time

args = sys.argv[1:]
with Path('calls.jsonl').open('a', encoding='utf-8') as calls:
    print(json.dumps(dict(args=args, cwd=os.getcwd(), env=dict(os.environ),
                          no_bytecode=sys.dont_write_bytecode)), file=calls)
query = args[-1]
mode = args[args.index('--mode') + 1]
if query == 'slow' and mode != 'bm25':
    time.sleep(10)
if query == 'always exit' or (query == 'exit' and mode != 'bm25'):
    print('private stderr', file=sys.stderr)
    sys.exit(7)
if query == 'broken' and mode != 'bm25':
    print('private non-JSON stdout')
    sys.exit(0)
if query == 'wrong shape':
    print('{}')
    sys.exit(0)
if query == 'empty':
    print('[]')
    sys.exit(0)

def row(path, text):
    return dict(path=path, heading='결정', start=2, end=5, text=text, via='bm25')

print(json.dumps([
    row('/tmp/.claude/private.md', 'hidden body'),
    row('~/.claude/another.md', 'hidden tilde'),
    row('/tmp/.env', 'hidden name'),
    row('relative.md', 'hidden relative'),
    row('/tmp/../escape.md', 'hidden traversal'),
    row('/tmp/decision.md', '검색 결과 ' + query),
    row('rec:결정/DEC-1', '기록 결과'),
    row('/tmp/after-limit.md', '결과 제한'),
]))
'''


class BrainPolicyTests(unittest.TestCase):
    def test_related_decisions_empty_without_reason_and_legacy(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR', '/private/tmp')) as directory:
            path = Path(directory) / 'instruction.json'
            doc = h.read_json(ROOT / 'examples/instruction-edit.json')
            doc['target_dir'] = str(Path(directory).resolve())
            doc.update(read_scope=['.'], write_scope=['.'], inputs=['.'])
            path.write_text(json.dumps(doc))
            self.assertEqual(h.instruction(path)['related_decisions'], doc['related_decisions'])
            doc['related_decisions'] = []
            doc['empty_reasons'].pop('related_decisions', None)
            path.write_text(json.dumps(doc))
            self.assertEqual(h.instruction(path)['related_decisions'], [])
            doc['inputs'] = []
            doc['empty_reasons'].pop('inputs', None)
            path.write_text(json.dumps(doc))
            with self.assertRaisesRegex(h.HarnessError, 'inputs'):
                h.instruction(path)

    def test_mode_network_and_web_search_without_brain_database_grants(self):
        for mode in ('edit', 'research'):
            with self.subTest(mode=mode):
                ins = dict(mode=mode, target_dir='/unused', read_scope=['.'], write_scope=[])
                args = h.permission_args(ins, ROOT, None, ROOT / 'state', [], Path('/private/tmp/fixture'))
                network = 'true' if mode == 'research' else 'false'
                web_search = 'live' if mode == 'research' else 'disabled'
                self.assertIn('permissions.harness.network.enabled=' + network, args)
                self.assertIn('web_search=' + json.dumps(web_search), args)
                fs = next(a for a in args if a.startswith('permissions.harness.filesystem='))
                self.assertNotIn('record.db', fs)
                self.assertIn('"/Users"="deny"', fs)
                self.assertIn('"deny"', fs)

    def test_worker_template_and_generation(self):
        import setup_worker_home as setup
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR', '/private/tmp')) as directory:
            actions = setup.plan(Path(directory), Path('/unused/auth.json'))
        agents = next(a['content'] for a in actions if a['path'].endswith('/AGENTS.md'))
        self.assertIn('결정·문서·지난 기록을 찾을 땐 brain search 를 먼저, 결과의 경로:줄 범위만 읽는다', agents)


class BrainRelayTests(unittest.TestCase):
    def test_search_widens_once_if_filtering_fills_fewer_than_k(self):
        import brain_search as b
        hidden = dict(path='/tmp/.claude/private.md', heading='숨김', start=2, end=5, text='숨김', via='bm25')
        allowed = dict(hidden, path='/tmp/decision.md', heading='결정', text='검색 결과')
        index = b.SearchIndex(ROOT, lambda path: not h.secret_path(path))
        for k, rows, times, limits, timeouts, visible in (
                (1, [hidden] * 5 + [allowed], (100, 109, 110), [5, 40], [30, 21], True),
                (1, [allowed] + [hidden] * 5, (100, 110), [5], [30], True),
                (1, [hidden] * 5 + [allowed], (100, 130, 130), [5], [30], False),
                (1, [hidden] * 4, (100, 110), [5], [30], False),
                (50, [hidden] * 399 + [allowed], (100, 109, 110), [250, 400], [30, 21], True)):
            with self.subTest(k=k, limits=limits, times=times):
                def query(command, **kwargs):
                    size = int(command[command.index('-k') + 1])
                    return subprocess.CompletedProcess(command, 0, json.dumps(rows[:size]).encode())

                with mock.patch.object(b.time, 'monotonic', side_effect=times), \
                        mock.patch.object(b.subprocess, 'run', side_effect=query) as run:
                    result = index(['search', '질문', '-k', str(k)])
                expected = '/tmp/decision.md:2-5  [결정]  검색 결과 [via=bm25]' if visible else '(결과 없음)'
                self.assertEqual(result.splitlines(), [
                    '(읽기 전용 문서·기록 색인 검색; via=bm25이면 임베딩 미사용)', expected])
                self.assertEqual([int(call.args[0][call.args[0].index('-k') + 1]) for call in run.call_args_list], limits)
                self.assertEqual([call.kwargs['timeout'] for call in run.call_args_list], timeouts)

    def fixture_index(self, tmp):
        import brain_search as b
        root = tmp / 'brain-root'
        root.mkdir()
        (root / 'brain.py').write_text(FAKE_BRAIN, encoding='utf-8')
        return b.SearchIndex(root, lambda path: not h.secret_path(path))

    def worker_search(self, tmp, *args):
        return subprocess.run([str(tmp / 'brain-bin/brain'), *args], text=True,
                              capture_output=True, timeout=15)

    def test_search_command_filters_before_limit_and_keeps_records(self):
        import brain_search as b
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR', '/private/tmp')) as directory:
            tmp = Path(directory)
            index = self.fixture_index(tmp)
            with mock.patch.dict(os.environ, {'TEST_BRAIN_DO_NOT_FORWARD': 'fixture'}), \
                    mock.patch.object(b.subprocess, 'run', wraps=subprocess.run) as run:
                with b.SearchRelay(tmp, index):
                    result = self.worker_search(tmp, 'search', '질문', '-k', '2', '--axis', '기록', '--source', 'docs')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, '')
            self.assertIn('/tmp/decision.md:2-5', result.stdout)
            self.assertIn('rec:결정/DEC-1', result.stdout)
            self.assertEqual(len(result.stdout.splitlines()), 3)
            self.assertEqual(result.stdout.count('[via=bm25]'), 2)
            for excluded in ('hidden', '.claude', '.env', 'relative.md', 'escape.md', 'after-limit.md'):
                self.assertNotIn(excluded, result.stdout)
            call = json.loads((index.root / 'calls.jsonl').read_text())
            self.assertEqual(call['args'], ['search', '--json', '--no-related', '--source', 'docs',
                                            '--mode', 'hybrid', '-k', '10', '--axis=기록', '--', '질문'])
            self.assertEqual(call['cwd'], str(index.root.resolve()))
            child = run.call_args_list[1]
            self.assertEqual(child.args[0][:8],
                             ['/usr/bin/python3', '-E', '-S', '-B', '-X', 'utf8', '-m', 'brain'])
            self.assertTrue(call['no_bytecode'])
            self.assertNotIn('TEST_BRAIN_DO_NOT_FORWARD', call['env'])
            log = json.loads((tmp / 'brain-bin/search.log').read_text())
            self.assertGreater(log['search'], 0)
            self.assertNotIn('질문', json.dumps(log, ensure_ascii=False))

    def test_injected_options_cannot_change_command_or_enable_models(self):
        import brain_search as b
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR', '/private/tmp')) as directory:
            tmp = Path(directory)
            index = self.fixture_index(tmp)
            calls = index.root / 'calls.jsonl'
            with b.SearchRelay(tmp, index):
                for argv in (('index',), ('rec',), ('embed',), ('search', '문서', '--ce'),
                             ('search', '문서', '--source', 'conv'), ('search', '문서', '--include-closed')):
                    with self.subTest(argv=argv):
                        rejected = self.worker_search(tmp, *argv)
                        self.assertEqual(rejected.returncode, 1)
                        self.assertEqual(rejected.stdout, '')
                self.assertFalse(calls.exists())
                for mode in ('bm25', 'vec', 'hybrid'):
                    result = self.worker_search(tmp, 'search', '--axis=--ce', '--mode', mode, '--', '--ce')
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('검색 결과 --ce', result.stdout)
            invocations = [json.loads(line)['args'] for line in calls.read_text().splitlines()]
            self.assertEqual(len(invocations), 3)
            for args, mode in zip(invocations, ('bm25', 'vec', 'hybrid')):
                self.assertEqual(args, ['search', '--json', '--no-related', '--source', 'docs',
                                        '--mode', mode, '-k', '40', '--axis=--ce', '--', '--ce'])

    def test_semantic_search_failures_retry_bm25_with_first_line_notice(self):
        import brain_search as b
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR', '/private/tmp')) as directory:
            tmp = Path(directory)
            index = self.fixture_index(tmp)
            cases = (('slow', 'hybrid'), ('exit', 'vec'), ('broken', 'hybrid'))
            with b.SearchRelay(tmp, index), mock.patch.object(b, 'SEARCH_TIMEOUT', 2):
                for query, mode in cases:
                    with self.subTest(query=query, mode=mode):
                        result = self.worker_search(tmp, 'search', query, '--mode', mode)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stderr, '')
                        self.assertIn('뜻 검색 실패로 낱말 검색을 대신 시도함', result.stdout.splitlines()[0])
                        self.assertIn('검색 결과 ' + query, result.stdout)
            calls = [json.loads(line)['args'] for line in (index.root / 'calls.jsonl').read_text().splitlines()]
            self.assertEqual([(args[-1], args[args.index('--mode') + 1]) for args in calls],
                             [(query, attempt) for query, mode in cases for attempt in (mode, 'bm25')])

    def test_retry_passes_only_the_remaining_search_budget(self):
        import brain_search as b
        index = b.SearchIndex(ROOT, lambda path: True)
        attempts = (subprocess.TimeoutExpired('brain', 30), subprocess.CompletedProcess([], 0, b'[]'))
        with mock.patch.object(b.time, 'monotonic', side_effect=(100, 131, 132)), \
                mock.patch.object(b.subprocess, 'run', side_effect=attempts) as run:
            result = index(['search', '질문'])
        self.assertIn('결과 없음', result)
        self.assertEqual([call.kwargs['timeout'] for call in run.call_args_list], [30, 14])

    def test_subprocess_failures_return_safe_errors_and_next_request_works(self):
        import brain_search as b
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR', '/private/tmp')) as directory:
            tmp = Path(directory)
            index = self.fixture_index(tmp)
            with b.SearchRelay(tmp, index) as relay:
                for query, mode, message in (('always exit', 'bm25', '종료 코드 7'),
                                             ('always exit', 'hybrid', '종료 코드 7'),
                                             ('wrong shape', 'hybrid', 'JSON')):
                    with self.subTest(query=query, mode=mode):
                        calls = index.root / 'calls.jsonl'
                        previous = len(calls.read_text().splitlines()) if calls.exists() else 0
                        failed = self.worker_search(tmp, 'search', query, '--mode', mode)
                        self.assertEqual(failed.returncode, 1)
                        self.assertEqual(failed.stdout, '')
                        self.assertIn(message, failed.stderr)
                        self.assertNotIn('private', failed.stderr)
                        attempts = [json.loads(line)['args'] for line in calls.read_text().splitlines()[previous:]]
                        self.assertEqual([args[args.index('--mode') + 1] for args in attempts],
                                         ['bm25'] if mode == 'bm25' else [mode, 'bm25'])
                        self.assertEqual('뜻 검색 실패로 낱말 검색을 대신 시도함' in failed.stderr.splitlines()[0],
                                         mode != 'bm25')
                        self.assertTrue(relay.thread.is_alive())
                        recovered = self.worker_search(tmp, 'search', '다음 요청')
                        self.assertEqual(recovered.returncode, 0, recovered.stderr)
                        self.assertIn('다음 요청', recovered.stdout)

                with mock.patch.object(b, 'BRAIN_PYTHON', str(tmp / 'missing-python')):
                    missing = self.worker_search(tmp, 'search', '질문')
                self.assertEqual(missing.returncode, 1)
                self.assertIn('찾을 수 없', missing.stderr)
                empty = self.worker_search(tmp, 'search', 'empty')
                self.assertEqual(empty.returncode, 0, empty.stderr)
                self.assertIn('결과 없음', empty.stdout)

    def test_response_write_timeout_returns_error(self):
        import brain_search as b
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR', '/private/tmp')) as directory:
            relay = b.SearchRelay(Path(directory), lambda argv: 'private result')
            with relay:
                fd = relay.fds[1]
                while True:
                    try:
                        os.write(fd, b'x' * 4096)
                    except BlockingIOError:
                        break
                with mock.patch.object(b, 'WRITE_TIMEOUT', 0.01):
                    relay.respond('request-id', 0, 'private result')
                response = json.loads(os.read(fd, b.LIMIT).strip())
                self.assertEqual(response['id'], 'request-id')
                self.assertEqual(response['code'], 1)
                self.assertIn('시간 초과', response['output'])

    def test_lone_surrogate_request_id_is_echoed_and_relay_keeps_serving(self):
        import brain_search as b
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR', '/private/tmp')) as directory:
            relay = b.SearchRelay(Path(directory), lambda argv: '검색 결과\n')
            with relay:
                os.write(relay.fds[0], b'{"id":"\\ud800","argv":["search","q"]}\n')
                deadline = time.monotonic() + 5
                frame = b''
                while b'\n' not in frame and time.monotonic() < deadline:
                    if select.select([relay.fds[1]], [], [], 0.1)[0]:
                        frame += os.read(relay.fds[1], b.LIMIT)
                self.assertTrue(relay.thread.is_alive())
                self.assertEqual(json.loads(frame)['id'], '\ud800')
                recovered = subprocess.run([str(Path(directory) / 'brain-bin/brain'), 'search', 'next'],
                                           text=True, capture_output=True, timeout=15)
                self.assertEqual(recovered.returncode, 0, recovered.stderr)
                self.assertIn('검색 결과', recovered.stdout)

    def test_client_receives_timeout_after_partial_response_and_recovers(self):
        import brain_search as b
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR', '/private/tmp')) as directory:
            root = Path(directory)
            relay = b.SearchRelay(root, lambda argv: '검색 결과\n')
            with relay:
                write = relay.write_response
                def partial(response):
                    os.write(relay.fds[1], b'{"partial":"\xe3')
                    return False
                callbacks = iter((partial, write))
                with mock.patch.object(relay, 'write_response', side_effect=lambda frame: next(callbacks)(frame)):
                    result = subprocess.run([str(root / 'brain-bin/brain'), 'search', 'private query'],
                                            text=True, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('응답 쓰기 시간 초과', result.stderr)
                self.assertNotIn('Traceback', result.stderr)
                recovered = subprocess.run([str(root / 'brain-bin/brain'), 'search', 'private query'],
                                           text=True, capture_output=True, timeout=15)
                self.assertEqual(recovered.returncode, 0, recovered.stderr)
                self.assertIn('검색 결과', recovered.stdout)

    def test_only_search_arguments_are_accepted(self):
        import brain_search as b
        self.assertEqual(b.parse_search(['search', '질문', '-k', '3']).k, 3)
        for argv in (['index'], ['rec', '결정'], ['embed'], ['search', '질문', '--source', 'conv'],
                     ['search', '질문', '--ce'], ['search', '질문', '-k', '0'], ['search', '질문', '-k', '51']):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                b.parse_search(argv)

    def test_fifo_roundtrip_rejection_cleanup_and_client_environment(self):
        import brain_search as b
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR', '/private/tmp')) as directory:
            tmp = Path(directory)
            calls = []
            def search(argv):
                args = b.parse_search(argv)
                calls.append(args.query)
                return '문서.md:2-5 [hybrid] 질문 결과\n'
            relay = b.SearchRelay(tmp, search)
            with relay:
                env = h.model_cli_env(tmp)
                self.assertEqual(Path(env['PATH'].split(os.pathsep)[0]), tmp / 'brain-bin')
                result = subprocess.run(['brain', 'search', '질문'], env=env, text=True,
                                        capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('문서.md:2-5', result.stdout)
                rejected = subprocess.run(['brain', 'index'], env=env, text=True,
                                          capture_output=True, timeout=15)
                self.assertNotEqual(rejected.returncode, 0)
                self.assertEqual(calls, ['질문'])
                logs = [json.loads(line) for line in (tmp / 'brain-bin/search.log').read_text().splitlines()]
                self.assertEqual(len(logs), 2)
                self.assertEqual(set(logs[0]), {'index_load', 'embedding', 'search', 'total', 'code'})
                self.assertNotIn('질문', json.dumps(logs, ensure_ascii=False))
            self.assertFalse(relay.thread.is_alive())

    def test_shutdown_waits_for_search_before_closing_descriptors(self):
        import brain_search as b
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR', '/private/tmp')) as directory:
            entered = threading.Event()
            release = threading.Event()
            calls = []

            def search(argv):
                calls.append(argv[-1])
                entered.set()
                release.wait(5)
                return '검색 결과\n'

            relay = b.SearchRelay(Path(directory), search)
            with relay:
                requests = b''.join(json.dumps(dict(id=query, argv=['search', query])).encode() + b'\n'
                                    for query in ('first', 'queued'))
                os.write(relay.fds[0], requests)
                self.assertTrue(entered.wait(5))
                join = relay.thread.join

                def finish_search(*args, **kwargs):
                    try:
                        self.assertTrue(relay.stop.is_set())
                        self.assertFalse(relay.log.closed)
                        for fd in relay.fds:
                            os.fstat(fd)
                    finally:
                        release.set()
                        join(*args, **kwargs)

                join_search = mock.Mock(side_effect=finish_search)
                relay.thread.join = join_search
                fds = tuple(relay.fds)
            join_search.assert_called_once_with()
            self.assertFalse(relay.thread.is_alive())
            self.assertEqual(calls, ['first'])
            self.assertTrue(relay.log.closed)
            for fd in fds:
                with self.assertRaises(OSError) as caught:
                    os.fstat(fd)
                self.assertEqual(caught.exception.errno, errno.EBADF)

