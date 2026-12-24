"""Search-only host relay. Workers receive FIFO access, never host DB/network access."""
import argparse
import json
import os
from pathlib import Path
import select
import shlex
import subprocess
import sys
import threading
import time

LIMIT = 65536
OUTPUT_LIMIT = 12000
TRUNCATION_NOTICE = '\n(중계 출력 잘림 · 최대 12,000자)\n'
WRITE_TIMEOUT = 1
BRAIN_PYTHON = '/usr/bin/python3'
SEARCH_TIMEOUT = 30
SEARCH_TOTAL_TIMEOUT = 45
OVERFETCH = 5


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError('brain search 만 허용: ' + message)


def parse_search(argv):
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        raise ValueError('문자열 인자 목록 필요')
    if not argv or argv[0] != 'search' or len(json.dumps(argv).encode()) > 16000:
        raise ValueError('brain search 만 허용')
    parser = Parser(prog='brain search', add_help=False, allow_abbrev=False)
    parser.add_argument('query')
    parser.add_argument('-k', type=int, default=8)
    parser.add_argument('--axis')
    parser.add_argument('--mode', choices=('bm25', 'vec', 'hybrid'), default='hybrid')
    parser.add_argument('--source', choices=('docs',), default='docs')
    args = parser.parse_args(argv[1:])
    if not args.query.strip() or len(args.query) > 4000 or not 1 <= args.k <= 50:
        raise ValueError('질문은 1~4000자, k는 1~50 필요')
    return args


class SearchFailure(Exception):
    """A safe diagnostic to return to the worker."""


class SearchAttemptFailure(SearchFailure):
    """A timeout, nonzero exit or invalid result that allows a BM25 retry."""


def format_result(row):
    path = row['path']
    record = path.startswith('rec:')
    location = path if record else f"{path}:{row['start']:d}-{row['end']:d}"
    heading, via = row['heading'], row['via']
    if not isinstance(heading, str) or via not in ('bm25', 'vec', 'hybrid'):
        raise ValueError('잘못된 검색 결과 필드')
    text = row['text'].strip().splitlines()
    excerpt = next((line.strip() for line in text if line.strip()), '')
    return f"{location}  [{heading}]  {excerpt[:80 if record else 60]} [via={via}]"


class SearchIndex:
    def __init__(self, root, visible):
        self.root, self.visible = Path(root), visible
        self.timings = {}

    def visible_chunk(self, chunk):
        path = chunk['path']
        if path.startswith('rec:'):
            return True
        expanded = Path(os.path.expanduser(path))
        return expanded.is_absolute() and '..' not in expanded.parts and self.visible(str(expanded))

    def __call__(self, argv):
        args = parse_search(argv)
        started = time.monotonic()
        try:
            try:
                return self.search(args, args.mode, SEARCH_TIMEOUT, started)
            except SearchAttemptFailure:
                now = time.monotonic()
                remaining = started + SEARCH_TOTAL_TIMEOUT - now
                if args.mode == 'bm25' or remaining <= 0:
                    raise
                notice = '(뜻 검색 실패로 낱말 검색을 대신 시도함)\n'
                try:
                    timeout = min(SEARCH_TOTAL_TIMEOUT - SEARCH_TIMEOUT, remaining)
                    return notice + self.search(args, 'bm25', timeout, now)
                except SearchFailure as error:
                    raise SearchFailure(notice + str(error)) from None
        finally:
            self.timings = {'search': time.monotonic() - started}

    def search(self, args, mode, timeout, started):
        count = args.k * OVERFETCH
        rows, visible, rendered = self.query(args, mode, count, timeout)
        if rows == count and visible < args.k:
            remaining = started + timeout - time.monotonic()
            if remaining > 0:
                try:
                    _, _, rendered = self.query(args, mode, min(args.k * 40, 400), remaining)
                except SearchFailure:
                    pass  # Keep the result of the first successful query.
        return rendered

    def query(self, args, mode, count, timeout):
        command = [BRAIN_PYTHON, '-E', '-S', '-B', '-X', 'utf8', '-m', 'brain',
                   'search', '--json', '--no-related', '--source', 'docs',
                   '--mode', mode, '-k', str(count)]
        if args.axis is not None:
            command.append('--axis=' + args.axis)
        command.extend(('--', args.query))

        try:
            result = subprocess.run(command, cwd=self.root, env={'PATH': '/usr/bin:/bin'},
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=timeout)
        except FileNotFoundError:
            raise SearchFailure('brain 검색 명령 또는 작업 폴더를 찾을 수 없음') from None
        except subprocess.TimeoutExpired:
            raise SearchAttemptFailure(f'brain 검색 시간 제한({timeout:g}초) 초과') from None
        except OSError:
            raise SearchFailure('brain 검색 명령을 시작할 수 없음') from None
        if result.returncode:
            raise SearchAttemptFailure(f'brain 검색 명령 종료 코드 {result.returncode}')

        output = []
        try:
            rows = json.loads(result.stdout.decode('utf-8'))
            if not isinstance(rows, list):
                raise ValueError('검색 결과 배열 필요')
            for row in rows:
                if self.visible_chunk(row):
                    output.append(format_result(row))
                    if len(output) == args.k:
                        break
            visible = len(output)
            if not output:
                output.append('(결과 없음)')
            output.insert(0, '(읽기 전용 문서·기록 색인 검색; via=bm25이면 임베딩 미사용)')
            rendered = '\n'.join(output) + '\n'
            rendered.encode('utf-8')
            return len(rows), visible, rendered
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            raise SearchAttemptFailure('brain 검색 결과 JSON 형식 오류') from None


class SearchRelay:
    def __init__(self, tmp, search):
        self.tmp, self.search = Path(tmp), search
        self.stop = threading.Event()
        self.fds = []

    def __enter__(self):
        try:
            folder = self.tmp / 'brain-bin'
            folder.mkdir(mode=0o700)
            self.log = (folder / 'search.log').open('x', buffering=1)
            for name in ('request', 'response'):
                path = folder / name
                os.mkfifo(path, 0o600)
                self.fds.append(os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW))
            (folder / 'client.py').write_bytes((Path(__file__).parent / 'brain_search_client.py').read_bytes())
            command = [sys.executable, '-I', '-B', str(folder / 'client.py'), str(folder)]
            (folder / 'brain').write_text('#!/bin/sh\nexec ' + ' '.join(map(shlex.quote, command)) + ' "$@"\n')
            (folder / 'brain').chmod(0o700)
            self.thread = threading.Thread(target=self.serve, daemon=True)
            self.thread.start()
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *args):
        self.stop.set()
        if hasattr(self, 'thread') and self.thread.ident is not None:
            self.thread.join()
        for fd in self.fds:
            os.close(fd)
        if hasattr(self, 'log'):
            self.log.close()

    def write_response(self, response):
        deadline = time.monotonic() + WRITE_TIMEOUT
        while response and not self.stop.is_set() and time.monotonic() < deadline:
            if select.select([], [self.fds[1]], [], min(0.1, WRITE_TIMEOUT))[1]:
                try:
                    response = response[os.write(self.fds[1], response[:4096]):]
                except BlockingIOError:
                    pass
        return not response

    def respond(self, identity, code, output):
        if len(output) > OUTPUT_LIMIT:
            output = output[:OUTPUT_LIMIT - len(TRUNCATION_NOTICE)] + TRUNCATION_NOTICE
        response = json.dumps(dict(id=identity, code=code, output=output), ensure_ascii=False).encode('utf-8', 'backslashreplace') + b'\n'
        if self.write_response(response):
            return code
        if self.stop.is_set():
            return 1
        # Discard the incomplete/stale frame so the error can reach the client.
        while True:
            try:
                if not os.read(self.fds[1], LIMIT):
                    break
            except BlockingIOError:
                break
        error = json.dumps(dict(id=identity, code=1, output='brain 검색 중계 응답 쓰기 시간 초과\n'),
                           ensure_ascii=False).encode('utf-8', 'backslashreplace')
        if not self.write_response(b'\n' + error + b'\n'):
            self.log.write(json.dumps(dict(error='response_write_timeout')) + '\n')
        return 1

    def serve(self):
        pending = b''
        while not self.stop.is_set():
            if not select.select([self.fds[0]], [], [], 0.1)[0]:
                continue
            pending += os.read(self.fds[0], LIMIT)
            if len(pending) > LIMIT:
                pending = b''
                continue
            while b'\n' in pending and not self.stop.is_set():
                line, pending = pending.split(b'\n', 1)
                if not line:
                    continue
                request = {}
                started = time.monotonic()
                if hasattr(self.search, 'timings'):
                    self.search.timings = {}
                try:
                    request = json.loads(line)
                    if not isinstance(request, dict) or not isinstance(request.get('id'), str):
                        raise ValueError('요청 형식 오류')
                    parse_search(request.get('argv'))
                    output = self.search(request['argv'])
                    code = 0
                except SearchFailure as error:
                    output = str(error) + '\n'
                    code = 1
                except Exception as error:
                    output = 'brain 검색 거부/실패: ' + type(error).__name__ + '\n'
                    code = 1
                identity = request.get('id') if isinstance(request, dict) else None
                identity = identity[:64] if isinstance(identity, str) else ''
                code = self.respond(identity, code, output)
                timings = getattr(self.search, 'timings', {})
                metrics = {key: timings.get(key, 0.0) for key in ('index_load', 'embedding', 'search')}
                metrics.update(total=time.monotonic() - started, code=code)
                self.log.write(json.dumps(metrics) + '\n')
