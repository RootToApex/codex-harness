"""Steer admission, app-server integration and deterministic races."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import app_transport as app
import harness as h
from tests import fake_app_server
from tools import status_line


class AppTransportTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.stack = stack
        self.base = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='harness-app-'))).resolve()
        self.work = self.base / 'tree'
        self.work.mkdir()
        self.worker_home = self.base / 'worker'
        self.worker_home.mkdir()
        self.session_id = 'app-test'
        stack.enter_context(mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.base / 'state'),
                                            HARNESS_WORKER_HOME=str(self.base / 'worker'),
                                            HARNESS_TMP_BASE=str(self.base),
                                            CLAUDE_CODE_SESSION_ID=self.session_id))
        stack.enter_context(mock.patch.object(h.lc, 'caller', return_value={
            'session_id': self.session_id, 'instance': 'fixture', 'cwd': str(self.base),
            'boot': 'fixture', 'host': 'fixture', 'pid': os.getpid(), 'start': 1}))
        stack.enter_context(mock.patch.object(h.lc, 'process_identity',
                                              return_value=dict(pid=os.getpid(), start=1, boot='fixture')))
        stack.enter_context(mock.patch.object(h.lc, 'write_snapshots'))
        stack.enter_context(mock.patch.object(h, 'same_process', side_effect=bool))
        stack.enter_context(mock.patch.object(h, 'wake_reconciler'))
        self.store = h.Store()
        self.addCleanup(self.store.db.close)
        self.path = self.base / 'input.json'
        self.payload = dict(criterion_ids=['C1'], paths=['doc.txt'], note='범위 안을 확인해 주세요.')
        h.save_json(self.path, self.payload)
        self.instruction = dict(mode='edit', transport='app-server', model='fixture',
                                reasoning_effort='low', model_reason='가짜 서버 시험',
                                target_dir=str(self.base / 'target'), checks=[], prohibitions=[],
                                acceptance_criteria=['파일 확인'], read_scope=['doc.txt'], write_scope=[])
        self.job_id = 'a' * 32
        self.job = dict(job_id=self.job_id, created=1, instruction_hash='instruction',
                        target_dir=str(self.base / 'target'), work_dir=str(self.work),
                        state='running', mcp_names=[], instruction=self.instruction,
                        responsible=dict(kind='session', id=self.session_id, epoch=1),
                        policy_hash='policy', supervisor={'pid': 1})
        with self.store.transaction():
            self.store.put(self.job)
            self.run = self.store.add_run(self.job, self.path)
            self.store.put(self.job)
        self.run_id = self.run['run_id']
        self.raw = Path(self.run['artifact_dir'])
        h.materialize_raw(self.store, self.job)

    def cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = h.main(list(args))
        return json.loads(output.getvalue()), code

    def options(self, rid, **options):
        job = self.store.get(self.job_id)
        return dict(dict(request_id=rid, expect_revision=job['revision'],
                         expect_epoch=job['responsible']['epoch']), **options)

    def steer(self, rid, **options):
        return app.steer(self.store, self.job_id, self.path, self.run_id, **self.options(rid, **options))

    def delivery(self, rid):
        return h.request_status(self.store, rid)['steer_delivery']['state']

    def activate(self):
        self.store.patch_run(self.run_id, thread_id='fake-thread', active_turn='fake-turn')

    def execute(self, scenario, on_active=None, *, expiry=None, launches=2, popen=subprocess.Popen):
        launch = mock.Mock(side_effect=popen)
        clock = [0]
        self.store.patch(self.job_id, codex_command=[sys.executable, str(h.ROOT / 'tests/fake_app_server.py'), scenario])
        send_pending = app.Session.send_pending

        def pending(session, now):
            if expiry and session.turn:
                clock[0] = 3
            if on_active and session.turn and not pending.called:
                pending.called = True
                on_active()
            return send_pending(session, now)

        pending.called = False
        with contextlib.ExitStack() as stack:
            for obj, name, value in (
                    (h, 'check_worker_home', None), (h, 'prepare', None),
                    (h, 'policy_fingerprint', 'policy'), (h, 'allocate_run_tmp', self.base),
                    (h.brain_search, 'SearchIndex', None),
                    (h.brain_search, 'SearchRelay', contextlib.nullcontext())):
                stack.enter_context(mock.patch.object(obj, name, return_value=value))
            stack.enter_context(mock.patch.object(app, 'time', SimpleNamespace(
                monotonic=lambda: clock[0], time=lambda: 1)))
            if expiry:
                stack.enter_context(mock.patch.object(h, 'timeout_value',
                                                      side_effect=lambda _mode, which: 3 if which == expiry else 10))
            stack.enter_context(mock.patch.object(app.Session, 'send_pending', pending))
            stack.enter_context(mock.patch.object(h, 'guarded_popen',
                                                  side_effect=lambda _s, _j, _r, _k, cmd, _t, **kw: launch(cmd, **kw)))
            h.execute(self.store, self.store.get(self.job_id))
        self.assertEqual(launch.call_count, launches)
        probe = launch.call_args_list[0].args[0]
        self.assertIn('--print-startup-config', probe)
        self.assertTrue(set(probe).isdisjoint(('--listen', '--stdio')))
        if launches == 2:
            command = launch.call_args_list[1].args[0]
            transport = command.index('--listen')
            self.assertEqual(command[transport + 1], 'stdio://')
            self.assertEqual(probe, [*command[:transport], '--print-startup-config', *command[transport + 2:]])
        for call in launch.call_args_list:
            self.assertEqual(call.kwargs['env']['CODEX_HOME'], str(self.worker_home))
            self.assertEqual(call.kwargs['cwd'], str(self.work))
        return self.store.get(self.job_id)

    def test_server_that_exits_before_identification_keeps_its_own_failure(self):
        def finished(cmd, **kwargs):
            proc = subprocess.Popen(cmd, **kwargs)
            if '--listen' in cmd:
                proc.wait(timeout=10)
            return proc
        job = self.execute('startup-error', popen=finished)
        self.assertEqual((job['state'], job['reason']), ('failed', app.START_FAILED))

    def test_complete_report_and_manifest(self):
        self.worker_home.joinpath('config.toml').write_text('approval_policy = "never"\n')
        job = self.execute('complete')
        self.assertEqual(job['state'], 'review_ready', job)
        self.assertEqual(h.read_json(self.raw / 'report.json')['summary'], '가짜 앱 서버 완료')
        facts = h.read_json(self.raw / 'execution.json')
        self.assertEqual(facts['events'], ['thread.started', 'item.started', 'item.completed',
                                          'item.completed', 'turn.completed'])
        self.assertEqual(facts['transport'], app.NAME)
        evidence = h.read_json(self.raw / facts['startup_config'])
        self.assertEqual(evidence['exit_code'], 0)
        self.assertEqual(evidence['appServerVersion'], '0.170.0')
        self.assertEqual(evidence['effective_overrides'], 'not_reported')
        self.assertIn('permissions.harness.filesystem', evidence['override_keys'])
        self.assertIn('config.toml', evidence['home_config_fingerprints'])
        command = h.read_json(self.raw / 'command.json')
        self.assertIn('--strict-config', command)
        self.assertTrue(set(command).isdisjoint(fake_app_server.EXEC_ONLY))
        self.assertFalse(any(arg.startswith('cwd=') for arg in command))
        self.assertEqual((self.raw / 'report.json').stat().st_mode & 0o777, 0o600)
        started, completed, message = self.events()[1:4]
        self.assertEqual(started, dict(type='item.started', item=dict(
            id='exec-fixture', type='command_execution', command='/bin/sleep 1', status='in_progress',
            aggregated_output='', exit_code=None)))
        self.assertEqual(completed, dict(type='item.completed', item=dict(
            started['item'], status='completed', aggregated_output='fixture output', exit_code=0)))
        self.assertEqual(message, dict(type='item.completed', item=dict(
            id='msg-fixture', type='agent_message', text='가짜 메시지')))
        self.assertEqual(status_line.stdout_info(str(self.raw)), ('fake-thread', 2))
        progress, code = self.cli('progress', self.job_id)
        self.assertEqual((code, progress['phase'], progress['completed_tools']), (0, 'finished', 1))
        h.verify_manifest(self.raw)

    def events(self):
        return [json.loads(line) for line in (self.raw / 'stdout.jsonl').read_text().splitlines()]

    def test_fake_startup_rejects_transport_flags_and_diagnostic_survives(self):
        for options, label in ((['--listen', 'stdio://'], '--listen <URL>'),
                               (['--listen=stdio://'], '--listen <URL>'),
                               (['--stdio'], '--stdio')):
            with self.subTest(options=options):
                result = subprocess.run([sys.executable, str(h.ROOT / 'tests/fake_app_server.py'),
                                         'complete', 'app-server', *options, '--print-startup-config'],
                                        capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, '')
                diagnostic = f"error: the argument '{label}' cannot be used with '--print-startup-config'"
                self.assertEqual(result.stderr.splitlines(), [diagnostic, fake_app_server.APP_USAGE])
                mixed = (result.stderr + 'Usage: codex app-server --config fixture-private-value\n'
                         'Usage: codex app-server --config <api_key=fixturevalue>\n')
                tail = app.stderr_tail(mixed)
                self.assertIn(diagnostic, tail)
                self.assertIn(fake_app_server.APP_USAGE, tail)
                self.assertNotIn('fixture-private-value', tail)
                self.assertNotIn('fixturevalue', tail)

    def test_fake_cli_rejects_exec_options_with_code_two(self):
        for option in fake_app_server.EXEC_ONLY:
            with self.subTest(option=option):
                result = subprocess.run([sys.executable, str(h.ROOT / 'tests/fake_app_server.py'),
                                         'complete', 'app-server', option],
                                        capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, 2)
                self.assertIn(f"error: unexpected argument '{option}' found", result.stderr)
                self.assertEqual(result.stdout, '')

    def test_home_config_fingerprints_and_conflicts(self):
        profile = self.worker_home / 'extra.config.toml'
        config = self.worker_home / 'config.toml'
        config.write_text((h.ROOT / 'worker_home/config.toml').read_text())
        before = h.policy_fingerprint(self.store, self.job)
        profile.write_text('model = "fixture-other"\n')
        added = h.policy_fingerprint(self.store, self.job)
        self.assertNotEqual(before, added)
        profile.write_text('model = "fixture-next"\n')
        changed = h.policy_fingerprint(self.store, self.job)
        self.assertNotEqual(added, changed)
        self.assertFalse(h.accepted_policy(self.store, dict(self.job, policy_hash=added), changed))
        profile.unlink()
        self.assertEqual(h.policy_fingerprint(self.store, self.job), before)
        for content, key in (
                ('approval_policy = "on-request"\n', 'approval_policy'),
                ('sandbox_mode = "danger-full-access"\n', 'sandbox_mode'),
                ('web_search = "live"\n', 'web_search'),
                ('["permissions"."harness".network]\n"enabled" = true\n', 'permissions.harness.network.enabled')):
            with self.subTest(key=key):
                profile.write_text(content)
                with self.assertRaises(h.HarnessError) as conflict:
                    h.policy_fingerprint(self.store, self.job)
                self.assertEqual(conflict.exception.code, 4)
                self.assertIn(key, str(conflict.exception))

    def test_start_rejects_conflicting_home_config_before_launch(self):
        (self.worker_home / 'config.toml').write_text('approval_policy = "on-request"\n')
        instruction = h.read_json(h.ROOT / 'examples/instruction-edit.json')
        instruction.update(transport=app.NAME, target_dir=str(self.work), inputs=[],
                           read_scope=['doc.txt'], write_scope=['doc.txt'], checks=[])
        instruction['empty_reasons'].update(inputs='시험용', checks='시험용')
        h.save_json(self.path, instruction)
        with mock.patch.object(h, 'check_worker_home'), mock.patch.object(h, 'spawn_supervisor') as spawn, \
                mock.patch.object(h, 'observe_cli_version') as observe:
            result, code = self.cli('start', '--instruction', str(self.path), '--request-id', 'conflict')
        self.assertEqual(code, 4, result)
        self.assertIn('approval_policy', result['reason'])
        spawn.assert_not_called()
        observe.assert_not_called()

    def test_server_start_failure_keeps_stderr_and_steer_rejection(self):
        job = self.execute('startup-error')
        self.assertEqual(job['reason'], app.START_FAILED)
        facts = h.read_json(self.raw / 'execution.json')
        self.assertEqual(facts['exit_code'], 2)
        self.assertIn("unexpected argument '--ignore-user-config'", facts['stderr_tail'])
        self.assertNotIn('private value', facts['stderr_tail'])
        opts = self.options('failed')
        value, code = self.cli('steer', self.job_id, '--input', str(self.path),
                               '--expect-run', self.run_id, '--request-id', 'failed',
                               '--expect-revision', str(opts['expect_revision']), '--expect-epoch', '1')
        self.assertEqual(code, 4)
        self.assertEqual(value['state'], 'failed')
        self.assertTrue(value['rejected'])
        self.assertEqual(value['job_reason'], app.START_FAILED)
        self.assertEqual(value['reason'], '추가 지시를 전달할 수 있는 현재 턴이 없습니다.')
        self.assertIn('close --outcome', value['next'])
        lookup, code = self.cli('status', '--request-id', 'failed')
        self.assertEqual(code, 0)
        self.assertTrue(lookup['rejected'])
        self.assertEqual(lookup['result'], value)
        self.assertEqual(lookup['job_reason'], app.START_FAILED)
        self.assertEqual(lookup['next'], value['next'])
        self.assertEqual(lookup['code'], 4)

    def test_failed_startup_probe_prevents_server_launch(self):
        job = self.execute('probe-error', launches=1)
        self.assertEqual(job['reason'], app.START_FAILED)
        facts = h.read_json(self.raw / 'execution.json')
        self.assertEqual(facts['exit_code'], 2)
        self.assertIn("unexpected argument '--ignore-user-config'", facts['stderr_tail'])
        self.assertFalse((self.raw / 'report.json').exists())

    def test_completion_before_start_reply(self):
        self.assertEqual(self.execute('early-complete')['state'], 'review_ready')
        self.assertEqual(status_line.stdout_info(str(self.raw)), ('fake-thread', 2))
        self.assertEqual(self.events()[-2]['item']['id'], 'msg-fixture')

    def test_resume_same_thread(self):
        self.job = self.store.patch(self.job_id, thread_id='fake-thread')
        with self.store.transaction():
            self.run = self.store.add_run(self.job, self.path)
            self.store.put(self.job)
        self.run_id = self.run['run_id']
        self.raw = Path(self.run['artifact_dir'])
        h.materialize_raw(self.store, self.job)
        self.assertEqual(self.execute('resume')['state'], 'review_ready')

    def test_accept_and_query_delivery(self):
        def send():
            opts = self.options('accepted')
            result, code = self.cli('steer', self.job_id, '--input', str(self.path),
                                    '--expect-run', self.run_id, '--request-id', 'accepted',
                                    '--expect-revision', str(opts['expect_revision']), '--expect-epoch', '1')
            self.assertEqual(code, 0, result)
            self.assertEqual(result['delivery'], 'pending')
            self.assertEqual(result['request_status'], 'finished')
            self.assertEqual(result['revision'], opts['expect_revision'] + 1)
            self.assertEqual(result['run_id'], self.run_id)

        job = self.execute('accept', send)
        self.assertEqual(job['state'], 'review_ready', job)
        value, code = self.cli('status', '--request-id', 'accepted')
        self.assertEqual(code, 0)
        self.assertEqual(value['result']['delivery'], 'pending')
        self.assertEqual(value['steer_delivery']['state'], 'server_accepted')
        self.assertNotIn(self.payload['note'], json.dumps(value, ensure_ascii=False))
        progress, code = self.cli('progress', self.job_id)
        self.assertEqual((code, progress['phase'], progress['completed_tools']), (0, 'finished', 0))
        self.assertEqual(progress['steer_delivery'], h.summary(self.store, job)['steer_delivery'])
        self.assertNotIn(self.payload['note'], json.dumps(progress, ensure_ascii=False))
        receipt = h.read_json(self.raw / 'steer.jsonl')
        self.assertEqual(receipt['body'], self.payload)
        self.assertEqual(receipt['state'], 'server_accepted')
        self.assertEqual((self.raw / 'steer.jsonl').stat().st_mode & 0o777, 0o600)
        h.verify_manifest(self.raw)
        rejection, code = self.steer('late')
        self.assertEqual(code, 4)
        self.assertEqual(rejection['reason'], '추가 지시를 전달할 수 있는 현재 턴이 없습니다.')
        self.assertEqual(rejection['next'], h.next_job_commands('review_ready'))
        self.assertEqual(h.request_status(self.store, 'late')['next'], rejection['next'])

    def test_wrong_turn_rejection(self):
        self.assertEqual(self.execute('reject', lambda: self.assertEqual(self.steer('wrong')[1], 0))['state'],
                         'review_ready')
        self.assertEqual(self.delivery('wrong'), 'rejected')

    def test_lost_ack_stays_unknown(self):
        self.assertEqual(self.execute('drop', lambda: self.assertEqual(self.steer('lost')[1], 0))['state'],
                         'review_ready')
        self.assertEqual(self.delivery('lost'), 'unknown')
        self.assertIsNone(app.claim(self.store, self.job_id, self.run_id, 'fake-thread', 'fake-turn'))

    def test_cancel_serializes_against_claim(self):
        def cancel_before_claim():
            self.assertEqual(self.steer('pending')[1], 0)
            self.cancel()

        self.assertEqual(self.execute('cancel', cancel_before_claim)['state'], 'cancelled')
        self.assertEqual(self.delivery('pending'), 'not_delivered')
        self.assertEqual(self.steer('after')[1], 4)

    def cancel(self):
        self.assertEqual(h.cancel_job(self.store, self.job_id, 'fixture 취소', **self.options('cancel'))[1], 0)

    def test_sending_survives_ambiguous_cancel_and_supervisor_loss(self):
        self.activate()
        self.assertEqual(self.steer('sending')[1], 0)
        self.assertEqual(app.claim(self.store, self.job_id, self.run_id, 'fake-thread', 'fake-turn')['request_id'],
                         'sending')
        self.assertEqual(self.delivery('sending'), 'sending')
        self.cancel()
        self.store.patch(self.job_id, supervisor=None)
        self.assertEqual(self.delivery('sending'), 'unknown')
        with mock.patch.object(h._reconciler, 'reap_run', return_value=True):
            h.reconcile_running(self.store, self.job_id, 0)
        self.assertEqual(self.delivery('sending'), 'unknown')
        self.assertEqual(h.read_json(self.raw / 'steer.jsonl')['state'], 'unknown')
        self.assertEqual(self.store.get(self.job_id)['state'], 'cancelled')

    def test_broken_line(self):
        self.assertEqual(self.execute('broken')['reason'], 'jsonl_format_error')

    def test_early_clean_exit(self):
        job = self.execute('eof')
        self.assertEqual(job['reason'], 'missing_completion_evidence')
        self.assertEqual(h.read_json(self.raw / 'execution.json')['exit_code'], 0)
        self.assertFalse((self.raw / 'report.json').exists())

    def test_other_turn_completion_is_ignored(self):
        self.assertEqual(self.execute('other-turn')['reason'], 'missing_completion_evidence')
        self.assertFalse((self.raw / 'report.json').exists())

    def test_matching_completion_requires_final_answer(self):
        self.assertEqual(self.execute('no-final')['reason'], 'missing_final_answer')
        self.assertFalse((self.raw / 'report.json').exists())

    def test_idle_limit_with_fake_server(self):
        self.assertEqual(self.execute('limit', expiry='IDLE')['reason'], 'idle_timeout')

    def test_total_limit_with_fake_server(self):
        self.assertEqual(self.execute('limit', expiry='TOTAL')['reason'], 'total_timeout')

    def test_final_answer_still_uses_report_contract(self):
        self.assertEqual(self.execute('bad-report')['reason'], 'report_contract')

    def test_input_contract_and_request_replay(self):
        self.activate()
        opts = self.options('replay')
        first, code = app.steer(self.store, self.job_id, self.path, self.run_id, **opts)
        self.assertEqual(code, 0)
        self.assertEqual(app.steer(self.store, self.job_id, self.path, self.run_id, **opts), (first, 0))
        h.save_json(self.path, dict(self.payload, note='다른 본문'))
        with self.assertRaises(h.HarnessError) as mismatch:
            app.steer(self.store, self.job_id, self.path, self.run_id, **opts)
        self.assertEqual(mismatch.exception.code, 2)
        h.save_json(self.path, self.payload)
        for n, (override, expected) in enumerate((
                (dict(criterion_ids=['C2']), 4), (dict(paths=['../outside']), 4),
                (dict(paths=['outside']), 4), (dict(paths=['.env']), 4),
                (dict(write_scope=['.']), 4), (dict(extra=True), 2),
                (dict(note='가' * 1366), 2))):
            with self.subTest(override=list(override)):
                h.save_json(self.path, dict(self.payload, **override))
                self.assertEqual(self.steer('bad-%d' % n)[1], expected)
        (self.work / 'doc.txt').symlink_to(self.path)
        h.save_json(self.path, self.payload)
        self.assertEqual(self.steer('symlink')[1], 4)

    def test_session_run_revision_epoch_and_inactive_states(self):
        self.activate()
        self.assertEqual(app.steer(self.store, self.job_id, self.path, 'old-run', **self.options('run'))[1], 4)
        self.assertEqual(self.steer('revision', expect_revision=0)[1], 4)
        self.assertEqual(self.steer('epoch', expect_epoch=2)[1], 4)
        with mock.patch.dict(os.environ, CLAUDE_CODE_SESSION_ID='other'), \
                mock.patch.object(h.lc, 'caller', return_value=dict(
                    h.lc.caller(), session_id='other', instance='other', pid=os.getpid() + 1)):
            self.assertEqual(self.steer('session')[1], 2)
        for state in ('queued', 'awaiting_input', 'awaiting_continue', 'review_ready', 'failed',
                      'apply_interrupted', 'closed', 'cancelled', 'applied'):
            with self.subTest(state=state):
                self.store.patch(self.job_id, state=state)
                self.assertEqual(self.steer(state)[1], 4)
        self.store.patch(self.job_id, state='running')
        self.store.patch_run(self.run_id, report_repair_errors=['보고 형식'])
        self.assertEqual(self.steer('repair')[1], 4)
        self.store.patch_run(self.run_id, report_repair_errors=[], active_turn=None)
        self.assertEqual(self.steer('preparation')[1], 4)

    def test_legacy_exec_and_transport_fingerprint(self):
        self.activate()
        old = dict(self.instruction)
        del old['transport']
        job = self.store.patch(self.job_id, instruction=old)
        self.store.db.execute('DROP TABLE steer_deliveries')
        self.assertEqual(app.transport(job), 'exec')
        rejected = self.steer('legacy-exec')
        self.assertEqual(rejected[1], 4)
        self.assertEqual(self.steer('legacy-exec'), rejected)
        self.assertIsNone(h.request_status(self.store, 'legacy-exec')['steer_delivery'])
        self.assertNotIn('transport', h.summary(self.store, job))
        exec_policy = h.policy_fingerprint(self.store, job)
        self.assertEqual(exec_policy, h.policy_fingerprint(self.store, dict(job, instruction=dict(old, transport='exec'))))
        app_job = dict(job, instruction=self.instruction)
        app_policy = h.policy_fingerprint(self.store, app_job)
        self.assertNotEqual(app_policy, exec_policy)
        self.assertFalse(h.accepted_policy(self.store, dict(app_job, policy_hash=exec_policy), app_policy))
        self.assertFalse(h.accepted_policy(self.store, dict(job, policy_hash=app_policy), exec_policy))

    def test_remote_cli_does_not_call_ssh(self):
        with mock.patch.object(h.remote, 'execute') as execute:
            result, code = self.cli('remote', 'fixture', 'steer', self.job_id)
        self.assertEqual(code, 4)
        self.assertIn('원격 실행', result['reason'])
        execute.assert_not_called()


class AppDeadlineTests(unittest.TestCase):
    def test_item_events_reset_idle_but_running_tool_polls_do_not(self):
        for complete in (False, True):
            with self.subTest(complete=complete):
                clock = [0]
                events = io.BytesIO()
                session = app.Session(None, None, None, None, '', [], events)
                session.thread, session.turn, session.waiting = 'thread', 'turn', None
                session.send_pending = mock.Mock()
                item = dict(type='commandExecution', id='command', command='sleep', status='inProgress')
                poll = 'item/commandExecution/terminalInteraction'
                timeline = [(2, 'item/started'), (4, 'item/completed' if complete else poll),
                            (6 if complete else 5, poll)]
                if complete:
                    timeline.append((7, poll))
                frames = iter(timeline)

                def exchange(*_):
                    clock[0], method = next(frames)
                    params = dict(threadId='thread', turnId='turn')
                    if method.startswith(('item/started', 'item/completed')):
                        params['item'] = item
                    else:
                        params['itemId'] = item['id']
                        params['stdin'] = ''
                    return session.receive(h.canonical(dict(method=method, params=params))), False

                with mock.patch.object(session, 'exchange', side_effect=exchange), \
                        mock.patch.object(app, 'time', SimpleNamespace(monotonic=lambda: clock[0])), \
                        mock.patch.object(app.os, 'set_blocking'):
                    result, _ = app.drive(session, mock.Mock(), 20, 3, lambda: False)
                self.assertEqual(result, 'idle_timeout')
                self.assertEqual(clock[0], 7 if complete else 5)
                self.assertEqual([json.loads(line)['type'] for line in events.getvalue().splitlines()],
                                 ['item.started', 'item.completed'] if complete else ['item.started'])

    def test_item_evidence_bounds_text_and_omits_user_echo(self):
        session = app.Session(None, None, None, None, '', [], io.BytesIO())
        session.thread, session.turn, session.waiting = 'thread', 'turn', None
        params = dict(threadId='thread', turnId='turn')
        for item in (dict(type='userMessage', id='user', text='fixture-private-input'),
                     dict(type='agentMessage', id='msg', text='가' * 5000)):
            params['item'] = item
            self.assertEqual(session.receive(h.canonical(dict(method='item/completed', params=params))),
                             item['type'] == 'agentMessage')
        self.assertEqual(json.loads(session.events.getvalue())['item']['text'], '가' * 4096)

    def test_idle_ignores_ack_heartbeat_and_steer_echo(self):
        session = app.Session(None, None, None, None, '', [], io.BytesIO())
        session.thread, session.turn, session.waiting = 'thread', 'turn', None
        session.inflight = (4, 'request', 5)
        session.acknowledge = mock.Mock()
        self.assertFalse(session.receive(b'{"id":4,"result":{"turnId":"turn"}}'))
        session.acknowledge.assert_called_once_with('server_accepted')
        self.assertFalse(session.receive(b'{"method":"thread/status/changed","params":{"threadId":"thread"}}'))
        self.assertFalse(session.receive(b'{"method":"item/started","params":'
                                         b'{"threadId":"thread","turnId":"turn","item":{"type":"userMessage"}}}'))
        self.deadline('idle_timeout', progress=False, timeout=20, idle=3)

    def test_total_expires_with_worker_progress(self):
        self.deadline('total_timeout', progress=True, timeout=3, idle=20)

    def deadline(self, expected, *, progress, timeout, idle):
        ticks = [0]
        session = mock.Mock(done=False)
        session.exchange.side_effect = lambda *_: (progress, False)
        session.send_pending.side_effect = lambda _: ticks.__setitem__(0, ticks[0] + 1)
        proc = mock.Mock()
        with mock.patch.object(app, 'time', SimpleNamespace(monotonic=lambda: ticks[0])), \
                mock.patch.object(app.os, 'set_blocking'):
            result, _ = app.drive(session, proc, timeout, idle, lambda: False)
        self.assertEqual(result, expected)
        self.assertEqual(session.exchange.call_count, 3)
