"""Offline search relay, policy and instruction regressions; no real services."""
import json
from array import array
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import types
import unittest
from unittest import mock

import harness as h

ROOT = Path(__file__).resolve().parents[1]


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
    def test_cache_reuse_and_index_vector_invalidation(self):
        import brain_search as b
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR', '/private/tmp')) as directory:
            root = Path(directory)
            (root / 'data').mkdir()
            chunks = root / 'data/chunks.jsonl'
            chunks.write_text(json.dumps(dict(path='/tmp/doc.md', text='first')))
            meta = root / 'data/vectors_meta.json'
            meta.write_text(json.dumps(dict(model='bge-m3', dim=1, hashes=['a'], ids=['a'], file='vectors.f32.a')))
            vector = root / 'data/vectors.f32.a'
            vector.write_bytes(array('f', [1]).tobytes())
            index = b.SearchIndex(root, lambda p: True)
            index.embed = types.SimpleNamespace(query_vector=mock.Mock(return_value=[1]))
            def search(*args, **kwargs):
                index.embed.query_vector(args[0])
                return []
            index.search = types.SimpleNamespace(search=mock.Mock(side_effect=search))
            with mock.patch.object(index, 'read_data', wraps=index.read_data) as read:
                index(['search', 'private query'])
                first = index.search.search.call_args.kwargs
                read.reset_mock()
                started = time.monotonic()
                index(['search', 'private query'])
                self.assertLess(time.monotonic() - started, 2)
                read.assert_not_called()
                second = index.search.search.call_args.kwargs
                self.assertIs(first['chunks'], second['chunks'])
                self.assertIs(first['store'], second['store'])
                chunks.write_text(json.dumps(dict(path='/tmp/doc.md', text='updated content')))
                vector.write_bytes(array('f', [2]).tobytes())
                # Explicit nanosecond changes also cover equal-size vector writes.
                for path in (chunks, vector):
                    stamp = path.stat().st_mtime_ns + 1000000
                    os.utime(path, ns=(stamp, stamp))
                index(['search', 'private query'])
                updated = index.search.search.call_args.kwargs
                self.assertEqual(updated['chunks'][0]['text'], 'updated content')
                self.assertEqual(list(updated['store']['vecs']), [2])
                meta.write_text(json.dumps(dict(model='bge-m3', dim=1, hashes=['a'], ids=['a'], file='vectors.f32.b')))
                (root / 'data/vectors.f32.b').write_bytes(array('f', [3]).tobytes())
                index(['search', 'private query'])
                self.assertEqual(list(index.search.search.call_args.kwargs['store']['vecs']), [3])
                vector = root / 'data/vectors.f32.b'
                vector.unlink()
                index(['search', 'private query'])
                self.assertIsNone(index.search.search.call_args.kwargs['store'])
                vector.write_bytes(array('f', [4]).tobytes())
                index(['search', 'private query'])
                self.assertEqual(list(index.search.search.call_args.kwargs['store']['vecs']), [4])
            self.assertEqual(set(index.timings), {'index_load', 'embedding', 'search'})
            self.assertTrue(all(value > 0 for value in index.timings.values()))
            with b.SearchRelay(root, index):
                result = subprocess.run([str(root / 'brain-bin/brain'), 'search', 'private query'],
                                        text=True, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
            log = json.loads((root / 'brain-bin/search.log').read_text())
            self.assertTrue(all(log[key] > 0 for key in ('index_load', 'embedding', 'search')))
            self.assertNotIn('private', json.dumps(log))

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

    def fixture_index(self, root):
        import brain_search as b
        (root / 'brain').mkdir()
        (root / 'data').mkdir()
        for name in ('__init__.py', 'text.py', 'embed.py', 'search.py'):
            shutil.copyfile(ROOT.parent / 'brain/brain' / name, root / 'brain' / name)
        chunks = [dict(path='/tmp/decision.md', heading='결정', text='질문 검색 결정', axis='engineering',
                       start=2, end=5, mtime=1),
                  dict(path=str(Path.home() / '.claude/projects/test/memory/secret.md'), heading='비밀',
                       text='질문 검색 비밀', axis='engineering', start=1, end=3, mtime=1)]
        (root / 'data/chunks.jsonl').write_text('\n'.join(map(json.dumps, chunks)))
        index = b.SearchIndex(root, lambda p: not h.secret_path(p))
        index.load_modules()
        hashes = [index.embed.text_hash(index.embed.embed_text(c)) for c in chunks]
        (root / 'data/vectors_meta.json').write_text(json.dumps(dict(model='bge-m3', dim=2,
            hashes=hashes, ids=['one', 'two'], file='vectors.f32.test')))
        (root / 'data/vectors.f32.test').write_bytes(array('f', [1, 0, 1, 0]).tobytes())
        return index

    def test_real_search_library_hybrid_read_only_and_secret_filter(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR', '/private/tmp')) as directory:
            root = Path(directory)
            index = self.fixture_index(root)
            before = {str(p): p.read_bytes() for p in root.rglob('*') if p.is_file()}
            with mock.patch.object(index.embed, 'query_vector', return_value=[1, 0]):
                result = index(['search', '질문'])
            self.assertIn('/tmp/decision.md:2-5', result)
            self.assertIn('[via=hybrid]', result)
            self.assertNotIn('secret.md', result)
            self.assertEqual(before, {str(p): p.read_bytes() for p in root.rglob('*') if p.is_file()})

    def test_missing_vectors_and_embedding_failure_are_reported_as_bm25(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR', '/private/tmp')) as directory:
            root = Path(directory)
            index = self.fixture_index(root)
            with mock.patch.object(index.embed, 'query_vector', return_value=None):
                self.assertIn('[via=bm25]', index(['search', '질문']))
            (root / 'data/vectors_meta.json').write_text(json.dumps(dict(model='bge-m3', dim=2,
                hashes=['one'], ids=['one'], file='../record.db')))
            self.assertIsNone(index.vectors())
            self.assertIn('[via=bm25]', index(['search', '질문']))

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

    def test_index_path_and_vector_metadata_cannot_escape(self):
        import brain_search as b
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR', '/private/tmp')) as directory:
            root = Path(directory)
            (root / 'data').mkdir()
            index = b.SearchIndex(root, lambda p: not h.secret_path(Path(p).expanduser()))
            for name in ('../record.db', '/etc/passwd', 'record.db'):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    index.read_data(name)
            outside = root / 'outside'
            outside.write_text('private fixture')
            (root / 'data/chunks.jsonl').symlink_to(outside)
            with self.assertRaises(OSError):
                index.read_data('chunks.jsonl')
            for path in ('~/.claude/projects/test/memory/x.md', '/tmp/.env', 'relative.md'):
                self.assertFalse(index.visible_chunk({'path': path}))
            self.assertTrue(index.visible_chunk({'path': '/tmp/doc.md'}))

    def test_embedding_uses_fixed_local_model_without_proxy_or_redirect(self):
        import brain_search as b
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"embeddings":[[3,4]]}'
        with mock.patch.object(b.urllib.request, 'build_opener') as opener:
            opener.return_value.open.return_value = response
            self.assertEqual(b.query_vector('질문'), [0.6, 0.8])
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, 'http://127.0.0.1:11434/api/embed')
        self.assertEqual(json.loads(request.data)['model'], 'bge-m3')
        handlers = opener.call_args.args
        self.assertEqual(handlers[0].proxies, {})
        self.assertIsNone(handlers[1].redirect_request(None, None, 302, '', {}, 'http://example.com'))
