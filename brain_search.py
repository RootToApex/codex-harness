"""Search-only host relay. Workers receive FIFO access, never host DB/network access."""
import argparse
from array import array
import json
import math
import os
from pathlib import Path
import re
import select
import shlex
import sys
import threading
import time
import types
import urllib.request
import uuid

LIMIT = 65536
WRITE_TIMEOUT = 1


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


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def query_vector(query, cfg=None):
    """The only network operation: fixed loopback IP/model, no proxy or redirect."""
    request = urllib.request.Request('http://127.0.0.1:11434/api/embed',
        json.dumps({'model': 'bge-m3', 'input': [query], 'keep_alive': '30m'}).encode(),
        {'Content-Type': 'application/json'})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=8) as response:
            values = json.loads(response.read(LIMIT))['embeddings'][0]
        norm = math.sqrt(sum(v * v for v in values)) or 1.0
        return [v / norm for v in values]
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None


class SearchIndex:
    def __init__(self, root, visible):
        self.root, self.visible = Path(root), visible
        self.search = None
        self._chunks_key = self._vectors_key = None
        self._chunks = self._store = None
        self._vector_name = 'vectors.f32'
        self.timings = {}

    def open_data(self, name):
        if not re.fullmatch(r'chunks\.jsonl|vectors_meta\.json|vectors\.f32(?:\.[A-Za-z0-9-]+)?', name):
            raise ValueError('허용된 색인 파일만 읽음')
        directory = os.open(self.root / 'data', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            return os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        finally:
            os.close(directory)

    def read_data(self, name):
        with os.fdopen(self.open_data(name), 'rb') as source:
            return source.read()

    def data_key(self, name):
        try:
            with os.fdopen(self.open_data(name), 'rb') as source:
                stat = os.fstat(source.fileno())
                return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        except (OSError, ValueError):
            return None

    def visible_chunk(self, chunk):
        path = chunk['path']
        if path.startswith('rec:'):
            return True  # Search the indexed record text; never open record.db.
        expanded = Path(path).expanduser()
        return expanded.is_absolute() and '..' not in expanded.parts and self.visible(str(expanded))

    def load_modules(self):
        # Load only these trusted, read-only source files. exec avoids creating
        # __pycache__ in brain; the CLI/indexer/record/LLM modules are never loaded.
        name = '_harness_brain_' + uuid.uuid4().hex
        for suffix in ('', '.text', '.embed', '.search'):
            path = self.root / 'brain' / (suffix[1:] + '.py' if suffix else '__init__.py')
            module = types.ModuleType(name + suffix)
            module.__file__ = str(path)
            module.__package__ = name
            if not suffix:
                module.__path__ = []
            sys.modules[module.__name__] = module
            try:
                exec(compile(path.read_bytes(), str(path), 'exec'), module.__dict__)
            except BaseException:
                for key in list(sys.modules):
                    if key == name or key.startswith(name + '.'):
                        del sys.modules[key]
                raise
        self.search = sys.modules[name + '.search']
        self.embed = sys.modules[name + '.embed']
        self.embed.query_vector = query_vector
        # Prevent the library's default loader from following metadata paths.
        self.embed.load_store = lambda: None

    def vectors(self):
        try:
            meta = json.loads(self.read_data('vectors_meta.json'))
            if meta['model'] != 'bge-m3':
                return None
            self._vector_name = meta.get('file') or 'vectors.f32'
            values = array('f')
            values.frombytes(self.read_data(self._vector_name))
            if len(values) != len(meta['hashes']) * meta['dim'] or len(meta['ids']) != len(meta['hashes']):
                return None
            return dict(meta, vecs=values)
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def __call__(self, argv):
        args = parse_search(argv)
        started = time.monotonic()
        self.timings = dict(index_load=0.0, embedding=0.0, search=0.0)
        if self.search is None:
            self.load_modules()
        chunks_key = self.data_key('chunks.jsonl')
        if self._chunks is None or chunks_key != self._chunks_key:
            chunks = [json.loads(line) for line in self.read_data('chunks.jsonl').splitlines() if line.strip()]
            self._chunks = [chunk for chunk in chunks if self.visible_chunk(chunk)]
            self._chunks_key = chunks_key
        vectors_key = (self.data_key('vectors_meta.json'), self.data_key(self._vector_name))
        if self._vectors_key != vectors_key:
            self._store = self.vectors()
            self._vectors_key = (vectors_key[0], self.data_key(self._vector_name))
        self.timings['index_load'] = time.monotonic() - started
        cfg = {'recency_days': 30, 'recency_boost': 0.1,
               'embed': {'model': 'bge-m3', 'topn': 100, 'weights': [0.5, 1], 'rrf_k': 60}}
        embed = self.embed.query_vector
        def timed_embed(*args, **kwargs):
            started = time.monotonic()
            try:
                return embed(*args, **kwargs)
            finally:
                self.timings['embedding'] += time.monotonic() - started
        self.embed.query_vector = timed_embed
        started = time.monotonic()
        try:
            results = self.search.search(args.query, args.k, args.axis, chunks=self._chunks,
                                         cfg=cfg, mode=args.mode, store=self._store)
        finally:
            self.embed.query_vector = embed
            self.timings['search'] = max(0.0, time.monotonic() - started - self.timings['embedding'])
        output = ['(읽기 전용 문서·기록 색인 검색; via=bm25이면 임베딩 미사용)']
        output.extend(self.search.fmt(r) + ' [via=' + r['via'] + ']' for r in results)
        if not results:
            output.append('(결과 없음)')
        return '\n'.join(output) + '\n'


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
        if hasattr(self, 'thread'):
            self.thread.join(timeout=10)
        for fd in self.fds:
            os.close(fd)
        if hasattr(self, 'log') and (not hasattr(self, 'thread') or not self.thread.is_alive()):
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
        response = json.dumps(dict(id=identity, code=code, output=output[:12000]), ensure_ascii=False).encode() + b'\n'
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
        error = json.dumps(dict(id=identity, code=1, output='brain 검색 중계 응답 쓰기 시간 초과\n'), ensure_ascii=False).encode()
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
            while b'\n' in pending:
                line, pending = pending.split(b'\n', 1)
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
