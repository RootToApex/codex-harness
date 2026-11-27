import contextlib
import io
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import unittest
from unittest import mock

import brain_search
import brain_search_client as client
import harness


ROOT = Path(__file__).resolve().parents[1]


class BrainClientRegressionTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)

        def patch(target, name, *args, **kwargs):
            return stack.enter_context(mock.patch.object(target, name, *args, **kwargs))

        patch(sys, 'argv', ['client.py', '.', 'search', '질문'])
        patch(client.uuid, 'uuid4', return_value=mock.Mock(hex='request-id'))
        patch(client, 'open', mock.mock_open(), create=True)
        patch(client.fcntl, 'flock')
        patch(client.os, 'open', side_effect=[10, 11])
        patch(client.os, 'close')
        self.write = patch(client.os, 'write', side_effect=lambda fd, data: len(data))
        self.read = patch(client.os, 'read', return_value=b'')
        self.select = patch(client.select, 'select',
                            side_effect=lambda reads, writes, errors, wait: (reads, writes, []))
        self.clock = patch(client.time, 'monotonic', return_value=0)

    def response(self, code, output):
        return json.dumps(dict(id='request-id', code=code, output=output)).encode() + b'\n'

    def run_client(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = client.main()
        return code, out.getvalue(), err.getvalue()

    def test_partial_response_read_races_with_relay_drain(self):
        timeout = 'brain 검색 중계 응답 쓰기 시간 초과\n'
        self.read.side_effect = [b'{"partial":"\xe3', BlockingIOError(), b'\n', self.response(1, timeout)]
        self.assertEqual(self.run_client(), (1, '', timeout))

    def test_request_write_would_block_then_continues_after_short_write(self):
        written = bytearray()

        def write(fd, data):
            if self.write.call_count == 1:
                raise BlockingIOError()
            count = min(len(data), 5) if self.write.call_count == 2 else len(data)
            written.extend(data[:count])
            return count

        self.write.side_effect = write
        self.read.side_effect = lambda fd, size: (self.response(0, '검색 결과\n') if
                                                 written.endswith(b'\n') else b'')
        self.assertEqual(self.run_client(), (0, '검색 결과\n', ''))
        self.assertEqual(json.loads(written), dict(id='request-id', argv=['search', '질문']))
        self.assertEqual(self.write.call_count, 3)

    def test_request_fifo_stays_full_until_deadline(self):
        self.clock.side_effect = [0] + [0.5] * 8 + [60] * 4
        self.write.side_effect = BlockingIOError()
        self.assertEqual(self.run_client(), (1, '', 'brain 검색 중계 응답 시간 초과\n'))
        self.write.assert_called()

    def test_slow_relay_wait_is_capped_by_remaining_budget(self):
        self.clock.side_effect = [0, 59.95, 59.95, 60, 60]
        self.select.return_value = ([], [], [])
        self.select.side_effect = None
        self.assertEqual(self.run_client(), (1, '', 'brain 검색 중계 응답 시간 초과\n'))
        self.assertLessEqual(self.select.call_args.args[3], 0.051)

    def test_parallel_client_lock_uses_same_deadline(self):
        self.clock.side_effect = [0, 59.99, 60, 60]
        with mock.patch.object(client.fcntl, 'flock', side_effect=BlockingIOError()) as flock, \
                mock.patch.object(client.time, 'sleep') as sleep:
            self.assertEqual(self.run_client(), (1, '', 'brain 검색 중계 응답 시간 초과\n'))
        self.assertEqual(flock.call_args.args[1], client.fcntl.LOCK_EX | client.fcntl.LOCK_NB)
        self.assertLessEqual(sleep.call_args.args[0], 0.011)
        client.os.open.assert_not_called()


class BrainRelayOutputTests(unittest.TestCase):
    def test_truncation_is_reported_within_output_limit(self):
        relay = brain_search.SearchRelay(ROOT, None)
        with mock.patch.object(relay, 'write_response', return_value=True) as write:
            for text, code in (('가' * 12000, 0), ('가' * 12001, 0), ('오류' * 7000, 1)):
                with self.subTest(size=len(text), code=code):
                    self.assertEqual(relay.respond('request-id', code, text), code)
                    frame = json.loads(write.call_args.args[0])
                    self.assertEqual(set(frame), {'id', 'code', 'output'})
                    self.assertEqual((frame['id'], frame['code']), ('request-id', code))
                    self.assertLessEqual(len(frame['output']), 12000)
                    if len(text) > 12000:
                        self.assertIn('출력 잘림', frame['output'])
                    else:
                        self.assertEqual(frame['output'], text)


class StatusLineBudgetTests(unittest.TestCase):
    def test_status_line_exits_on_budget_signal_when_input_stalls(self):
        code = """
import runpy, signal, sys
def announce_alarm(seconds):
    print(seconds, flush=True)
    return 0
signal.alarm = announce_alarm
runpy.run_path(sys.argv[1], run_name='__main__')
"""
        with subprocess.Popen([sys.executable, '-c', code, str(ROOT / 'tools/status_line.py')],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as status:
            try:
                readable, _, _ = select.select([status.stdout], [], [], 8)
                self.assertTrue(readable, 'status line did not arm its budget')
                self.assertEqual(status.stdout.readline(), b'1\n')
                status.send_signal(signal.SIGALRM)
                self.assertEqual(status.wait(timeout=2), -signal.SIGALRM)
            finally:
                if status.poll() is None:
                    status.kill()
                out, err = status.communicate()
        self.assertEqual((out, err), (b'', b''))


class SecretPathTests(unittest.TestCase):
    def test_new_secret_names_and_normal_source_paths(self):
        secret = ('id_ecdsa', 'id_ecdsa_sk', 'id_ecdsa-cert.pub', 'id_ecdsa.bak', 'id_dsa',
                  'id_dsa.pub', 'signing.P8', 'client.pfx', 'key.ppk', '.pgpass', '.pypirc',
                  '.vault-token', 'main.tfstate', 'main.tfstate.backup', 'prod.tfvars',
                  'prod.tfvars.json', 'kubeconfig', '.htpasswd', '.zsh_history', '.bash_history',
                  '.kube/config', '.azure/profile.json', '.terraform.d/credentials.tfrc.json')
        for name in secret:
            with self.subTest(name=name):
                self.assertTrue(harness.secret_path('repo/' + name))
        for name in ('id_ecdsa.py', 'id_ecdsa_utils.py', 'id_dsa.py', 'id_dsa_test.py',
                     'p8.py', 'kubeconfig.py', 'terraform.tf', 'tfstate.py', 'prod.tfvars.example',
                     'sessions/client.py', 'docs/terraform.md', 'gcloud/config.py'):
            with self.subTest(name=name):
                self.assertFalse(harness.secret_path('repo/' + name))

    def test_new_home_only_paths(self):
        home = Path('/synthetic/home')
        worker = home / '.codex-worker'
        with mock.patch.object(harness.Path, 'home', return_value=home), \
                mock.patch.object(harness, 'worker_home', return_value=worker):
            for root in (home, worker):
                for name in ('.config/gcloud/configurations/default', '.codex/sessions/trace.jsonl'):
                    with self.subTest(root=root, name=name):
                        self.assertTrue(harness.secret_path(root / name))
            self.assertTrue(harness.secret_path(worker / 'sessions/trace.jsonl'))
            self.assertFalse(harness.secret_path(home / 'sessions/client.py'))


class DocumentationTests(unittest.TestCase):
    def test_docs_describe_relay_limits_and_usage_labels(self):
        for name, phrases in (
            ('docs/brain-search.md', ('잠금 대기부터', '출력 잘림', '12,000자')),
            ('docs/status-line.md', ('종료훅 오류', '3일', '스레드 누적', '1초')),
            ('README.md', ('파일 간 중복', 'subagents/workflows/', 'UTF-8', '스레드 누적')),
        ):
            content = (ROOT / name).read_text(encoding='utf-8')
            for phrase in phrases:
                with self.subTest(name=name, phrase=phrase):
                    self.assertIn(phrase, content)
