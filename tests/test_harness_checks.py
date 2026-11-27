"""Exercise the dispatcher check runner with an offline CLI and private fixtures."""
import json
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
import time
from unittest import mock

import harness as h
from tests import launchctl_fixture  # Guard standalone runs of this module too.
from tests.phase3_fixture import CHECK_READY, await_ready, expire_check_on_ready

ROOT = Path(__file__).resolve().parents[1]


class ModelValidationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = AbsoluteInterpreterTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.doc = self.fixture.doc
        self.doc['model_reason'] = '가짜 CLI로 입력 검증과 실행 기록을 확인하는 회귀 시험이다.'

    def test_empty_model_has_selection_guidance(self):
        self.doc['model'] = ''
        code, result = self.fixture.start('/usr/bin/python3')
        self.assertEqual(code, 2, result)
        self.assertIn('모델을 명시하라. 고를 수 있는 모델은 codex debug models 로 확인', result['reason'])
        for text in ('gpt-6-luna', 'gpt-6.1-sol', 'gpt-6-astra', '기준표를 보라'):
            self.assertNotIn(text, result['reason'])

    def test_model_reason_required_and_nonblank(self):
        self.doc.pop('model_reason')
        code, result = self.fixture.start('/usr/bin/python3')
        self.assertEqual(code, 2, result)
        self.assertIn('model_reason', result['reason'])
        for value in ('', '   ', '\t\n', None, 1):
            with self.subTest(value=value):
                self.doc['model_reason'] = value
                code, result = self.fixture.start('/usr/bin/python3')
                self.assertEqual(code, 2, result)
                self.assertIn('model_reason', result['reason'])

    def test_schema_rejects_missing_and_blank_reason(self):
        schema = h.read_json(ROOT / 'schemas/instruction.schema.json')
        self.doc.pop('model_reason')
        with self.assertRaises(h.HarnessError):
            h.validate_schema(self.doc, schema)
        for value in ('', '   ', '\t\n'):
            with self.subTest(value=value), self.assertRaises(h.HarnessError):
                self.doc['model_reason'] = value
                h.validate_schema(self.doc, schema)

    def test_effort_required_and_enum(self):
        self.doc.pop('reasoning_effort', None)
        code, result = self.fixture.start('/usr/bin/python3')
        self.assertEqual(code, 2, result)
        self.assertIn('reasoning_effort', result['reason'])
        for value in ('', 'extreme', None, 1):
            with self.subTest(value=value):
                self.doc['reasoning_effort'] = value
                code, result = self.fixture.start('/usr/bin/python3')
                self.assertEqual(code, 2, result)

    def test_future_model_and_all_efforts_accepted(self):
        self.doc['model'] = 'future-model-not-in-a-list'
        for value in ('low', 'medium', 'high', 'xhigh', 'max'):
            with self.subTest(value=value):
                self.doc['reasoning_effort'] = value
                code, result = self.fixture.start('/usr/bin/python3')
                self.assertEqual(code, 0, result)


class ModelExecutionTests(unittest.TestCase):
    from tests.test_harness import HarnessTests as _fixture
    setUp = _fixture.setUp
    tearDown = _fixture.tearDown
    cli = _fixture.cli
    start = _fixture.start
    wait = _fixture.wait
    db_job = _fixture.db_job
    db_run = _fixture.db_run
    harness_check = _fixture.harness_check

    def test_high_effort_initial_resume_records_and_sandbox(self):
        self.doc.update(model='future-model', reasoning_effort='high')
        self.doc['checks'] = [self.harness_check()]
        job = self.start('question')
        self.assertEqual(self.wait(job)['state'], 'awaiting_input')
        answer = self.base / 'answer.txt'
        answer.write_text('continue')
        self.cli('resume', job, '--input', str(answer))
        self.assertEqual(self.wait(job)['state'], 'review_ready')
        traces = [json.loads(line) for line in self.trace.read_text().splitlines()]
        workers = [row['args'] for row in traces if row['args'][0] == 'exec']
        self.assertEqual(len(workers), 2)
        self.assertIn('resume', workers[1])
        for args in workers:
            self.assertIn('model_reasoning_effort="high"',
                          [args[i + 1] for i, arg in enumerate(args) if arg == '-c'])
            self.assertEqual(args[args.index('-m') + 1], 'future-model')
        sandboxes = [row['args'] for row in traces if row['args'][0] == 'sandbox']
        self.assertTrue(sandboxes)
        for args in sandboxes:
            self.assertFalse(any(v.startswith('model_reasoning_effort=') for v in args))
        for result in (self.db_run(job), self.cli('result', job), self.cli('status', job)):
            self.assertEqual(result['model'], 'future-model')
            self.assertEqual(result['reasoning_effort'], 'high')
            self.assertEqual(result['model_reason'], self.doc['model_reason'])
        execution = h.read_json(Path(self.db_run(job)['artifact_dir']) / 'execution.json')
        self.assertEqual(execution['model_reason'], self.doc['model_reason'])

    def test_reason_change_does_not_reject_resume_or_change_policy(self):
        job = self.start('question')
        self.wait(job)
        record = self.db_job(job)
        path = Path(record['instruction_path'])
        doc = h.read_json(path)
        doc['model_reason'] = '문구만 보완했으며 실행 범위와 검사 방법은 같다.'
        h.save_json(path, doc)
        with mock.patch.dict(os.environ, self.env, clear=True):
            store = h.Store()
            try:
                record = store.get(job)
                before = h.policy_fingerprint(store, record)
                record['instruction']['model_reason'] = doc['model_reason']
                self.assertEqual(before, h.policy_fingerprint(store, record))
            finally:
                store.db.close()
        answer = self.base / 'answer.txt'
        answer.write_text('continue')
        self.cli('resume', job, '--input', str(answer))
        self.assertEqual(self.wait(job)['state'], 'review_ready')

    def test_changed_instruction_effort_rejected_on_resume(self):
        job = self.start('question')
        self.wait(job)
        record = self.db_job(job)
        path = Path(record['instruction_path'])
        doc = h.read_json(path)
        doc['reasoning_effort'] = 'high'
        h.save_json(path, doc)
        answer = self.base / 'answer.txt'
        answer.write_text('continue')
        result = self.cli('resume', job, '--input', str(answer), expect=4)
        self.assertIn('지시서 계약 변경', result['reason'])

    def test_stored_effort_change_alters_policy_and_rejects_resume(self):
        job = self.start('question')
        self.wait(job)
        with mock.patch.dict(os.environ, self.env, clear=True):
            store = h.Store()
            try:
                record = store.get(job)
                before = h.policy_fingerprint(store, record)
                record['instruction']['reasoning_effort'] = 'high'
                self.assertNotEqual(before, h.policy_fingerprint(store, record))
                store.put(record)
            finally:
                store.db.close()
        answer = self.base / 'answer.txt'
        answer.write_text('continue')
        result = self.cli('resume', job, '--input', str(answer), expect=4)
        self.assertIn('재개 권한/설정 계약 변경', result['reason'])


class WorkerCapTests(unittest.TestCase):
    # Share the offline integration fixture without inheriting its test methods.
    from tests.test_harness import HarnessTests as _fixture
    setUp = _fixture.setUp
    tearDown = _fixture.tearDown
    cli = _fixture.cli
    start = _fixture.start
    wait = _fixture.wait
    db_job = _fixture.db_job
    db_run = _fixture.db_run
    await_worker = _fixture.await_worker
    harness_check = _fixture.harness_check
    review = _fixture.review
    test_harness_check_timeout_reaps_group = _fixture.test_harness_check_timeout_reaps_group

    def test_four_workers_without_cap(self):
        self.env.update(HARNESS_IDLE_TIMEOUT='30', HARNESS_TOTAL_TIMEOUT='60')
        for index in range(4):
            self.doc['title'] = 'uncapped ' + str(index)
            job = self.start('idle')
            self.await_worker(job)
            record = self.db_job(job)
            self.assertEqual(record['state'], 'running')
            self.assertIsNone(record['max_workers'])
            self.assertNotIn('자리 대기', record['reason'])

    def test_awaiting_resume_does_not_hold_uncapped_slot(self):
        first = self.start('question')
        self.assertEqual(self.wait(first)['state'], 'awaiting_input')
        self.doc['title'] = 'next uncapped'
        second = self.start('idle')
        self.await_worker(second)
        self.assertEqual(self.db_job(second)['state'], 'running')

    def test_explicit_one_queues_second(self):
        self.env['HARNESS_MAX_WORKERS'] = '1'
        first = self.start('question')
        self.wait(first)
        self.doc['title'] = 'capped second'
        second = self.start()
        self.assertEqual(self.db_job(second)['state'], 'queued')
        self.assertEqual(self.db_job(second)['max_workers'], 1)

    def test_five_is_valid(self):
        self.env['HARNESS_MAX_WORKERS'] = '5'
        job = self.start()
        self.assertEqual(self.db_job(job)['max_workers'], 5)
        self.assertEqual(self.wait(job)['state'], 'review_ready')

    def test_invalid_limit_code_two(self):
        path = self.base / 'invalid.json'
        h.save_json(path, self.doc)
        for value in ('0', '-1', 'text', '17'):
            with self.subTest(value=value):
                self.env['HARNESS_MAX_WORKERS'] = value
                result = self.cli('start', '--instruction', str(path), expect=2)
                if value == '17':
                    self.assertIn('임시 슬롯 수(16)', result['reason'])

    def test_wait_before_supervisor_publication(self):
        self.env['FAKE_CODEX_SCENARIO'] = 'question'
        spawn = h.spawn_supervisor
        observed = []
        def paused(store, job):
            # start/resume holds dispatch.lock here, but has not published the PID.
            self.assertIsNone(store.get(job['job_id']).get('supervisor'))
            observed.append(h.wait_job(store, job['job_id'], timeout=0))
            spawn(store, job)
        path = self.base / 'race.json'
        h.save_json(path, self.doc)
        with mock.patch.dict(os.environ, self.env, clear=True):
            store = h.Store()
            try:
                with mock.patch.object(h, 'spawn_supervisor', side_effect=paused):
                    result, code = h.start(store, path)
                self.jobs.append(result['job_id'])
                self.assertEqual(code, 0)
                self.assertEqual(observed[0][1], 3, observed)
                self.assertEqual(self.wait(result['job_id'])['state'], 'awaiting_input')
                # Numeric records made before the default changed still resume.
                store.patch(result['job_id'], max_workers=2)
                answer = self.base / 'answer.txt'
                answer.write_text('continue')
                with mock.patch.object(h, 'spawn_supervisor', side_effect=paused):
                    h.resume_job(store, result['job_id'], answer)
                self.assertEqual(observed[1][1], 3, observed)
                self.assertEqual(self.wait(result['job_id'])['state'], 'review_ready')
                self.assertEqual(store.get(result['job_id'])['max_workers'], 2)
                store.patch(result['job_id'], state='running', supervisor=None)
                self.assertEqual(h.wait_job(store, result['job_id'], timeout=0)[1], 1)
            finally:
                store.db.close()


class GroupCleanupTests(unittest.TestCase):
    def test_successful_group_kill_is_not_repeated_after_reaping(self):
        proc = type('Process', (), {'pid': 12345})()
        with mock.patch.object(h.os, 'killpg', side_effect=[None, PermissionError('reaped group')]) as kill:
            h._kill_group(proc)
            h._kill_group(proc)
        kill.assert_called_once_with(proc.pid, h.signal.SIGKILL)

    def test_missing_group_is_already_cleaned(self):
        proc = type('Process', (), {'pid': 12345})()
        with mock.patch.object(h.os, 'killpg', side_effect=ProcessLookupError) as kill:
            h._kill_group(proc)
            h._kill_group(proc)
        self.assertEqual(kill.call_count, 1)

    def test_permission_denial_is_not_suppressed(self):
        proc = type('Process', (), {'pid': 12345})()
        with mock.patch.object(h.os, 'killpg', side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                h._kill_group(proc)


class WorkerSupportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='check-support-', dir=os.environ.get('TMPDIR', tempfile.gettempdir()))
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.state = self.base / 'state'
        self.state.mkdir()
        env = mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.state))
        env.start()
        self.addCleanup(env.stop)
        worker = self.base / 'worker'
        worker.mkdir(exist_ok=True)
        (worker / 'AGENTS.md').write_text((ROOT / 'worker_home/AGENTS.md').read_text())
        command = os.environ.pop('HARNESS_CODEX_CMD', None)
        if command is not None:
            self.addCleanup(os.environ.__setitem__, 'HARNESS_CODEX_CMD', command)

    def test_command_precedence_and_home_default(self):
        with mock.patch.object(Path, 'home', return_value=self.base):
            self.assertEqual(h.configured_command(), [str(self.base / '.local/bin/codex')])
            (self.state / 'codex_cmd.json').write_text('["/fixture/small-codex"]')
            self.assertEqual(h.configured_command(), ['/fixture/small-codex'])
            with mock.patch.dict(os.environ, HARNESS_CODEX_CMD='["/fixture/env-codex"]'):
                self.assertEqual(h.configured_command(), ['/fixture/env-codex'])
            with mock.patch.dict(os.environ):
                os.environ.pop('HARNESS_STATE_DIR', None)
                default_state = self.base / '.local/state/codex-harness'
                default_state.mkdir(parents=True)
                (default_state / 'codex_cmd.json').write_text('["/fixture/default-state"]')
                self.assertEqual(h.configured_command(), ['/fixture/default-state'])

    def test_invalid_command_is_code_two(self):
        for value in ('{', 'null', '{}', '[]', '[1]', '[""]', '"codex"'):
            for source in ('file', 'env'):
                with self.subTest(value=value, source=source):
                    (self.state / 'codex_cmd.json').write_text(value)
                    with mock.patch.dict(os.environ):
                        if source == 'env':
                            os.environ['HARNESS_CODEX_CMD'] = value
                        with self.assertRaises(h.HarnessError) as caught:
                            h.configured_command()
                        self.assertEqual(caught.exception.code, 2)
        with mock.patch.dict(os.environ, HARNESS_CODEX_CMD='["/fixture/valid"]'):
            self.assertEqual(h.configured_command(), ['/fixture/valid'])

    def test_file_selected_fake_cli_environment(self):
        command = [sys.executable, str(ROOT / 'tests/fake_codex.py')]
        (self.state / 'codex_cmd.json').write_text(json.dumps(command))
        with mock.patch.dict(os.environ, FAKE_CODEX_SCENARIO='small-fixture'):
            self.assertEqual(h.model_cli_env()['FAKE_CODEX_SCENARIO'], 'small-fixture')
            with mock.patch.dict(os.environ, HARNESS_CODEX_CMD='["/fixture/real-codex"]'):
                self.assertNotIn('FAKE_CODEX_SCENARIO', h.model_cli_env())

    def test_home_probe_plan_without_real_sandbox(self):
        from tests.isolation import run_isolation as isolation
        home = self.base / 'home'
        (home / '.codex').mkdir(parents=True)
        (home / '.codex/auth.json').write_text('synthetic fixture')
        rows = isolation.home_probe_plan(home)
        self.assertEqual(sum(actual == 'SKIP' for _, _, _, actual in rows), 5)
        self.assertEqual(rows[-1][3], 'FAIL')
        (home / '.kube').mkdir()
        (home / 'Downloads').mkdir()
        rows = isolation.home_probe_plan(home)
        self.assertEqual(rows[-1][3], rows[-1][2])
        pending = [label for label, _, expected, actual in rows if actual is None and expected == '거부']
        self.assertEqual(len(pending), 3)
        self.assertTrue(any('.kube' in label for label in pending))
        self.assertTrue(any('Downloads' in label for label in pending))
        (home / '.codex/auth.json').unlink()
        rows = isolation.home_probe_plan(home)
        auth = next(row for row in rows if 'auth.json' in row[0])
        self.assertEqual(auth[3], 'FAIL')
        self.assertEqual(rows[-1][3], rows[-1][2])
        (home / '.codex/auth.json').write_text('synthetic fixture')
        for rel in ('.ssh', '.aws', 'Documents'):
            (home / rel).mkdir()
        rows = isolation.home_probe_plan(home)
        self.assertEqual(len(rows[:-1]), 6)
        self.assertTrue(all(expected == '거부' and actual is None
                            for _, _, expected, actual in rows[:-1]))


class SecretExclusionTests(unittest.TestCase):
    """Synthetic fixtures, without a model or real sandbox."""
    def setUp(self):
        identity_patch = mock.patch.object(h.lc, 'boot_id', return_value='offline-test-boot')
        identity_patch.start(); self.addCleanup(identity_patch.stop)
        tmp = tempfile.TemporaryDirectory(prefix='secret-exclude-', dir=os.environ.get('TMPDIR', tempfile.gettempdir()))
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.target = self.base / 'target'
        self.target.mkdir()
        self.names = ['.env', '.env.example', 'sub/credentials.json']
        for name in self.names + ['doc.txt', 'sub/normal.txt']:
            path = self.target / name
            path.parent.mkdir(exist_ok=True)
            path.write_text('synthetic fixture\n')
        self.doc = json.loads((ROOT / 'examples/instruction-edit.json').read_text())
        self.doc.update(target_dir=str(self.target), read_scope=['.'], write_scope=['.'], checks=[])
        self.doc['empty_reasons']['checks'] = '모의 적용 시험'
        self.job = dict(job_id='job', instruction=self.doc, target_dir=str(self.target),
                        target_identity=h.directory_identity(self.target), supervisor=None,
                        latest_run_id='run', state='review_ready', cleanup={'ok': True})
        self.run = dict(run_id='run', job_id='job', sequence=1,
                        artifact_dir=str(self.base / 'state/jobs/job'), usage={})
        env = mock.patch.dict(os.environ, CLAUDE_PID=str(os.getpid()), CLAUDE_CODE_SESSION_ID='fixture-session', HARNESS_WORKER_HOME=str(self.base / 'worker'),
                              HARNESS_STATE_DIR=str(self.base / 'state'),
                              HARNESS_CODEX_CMD=json.dumps([sys.executable, str(ROOT / 'tests/fake_codex.py')]))
        env.start()
        self.addCleanup(env.stop)
        worker = self.base / 'worker'
        worker.mkdir(exist_ok=True)
        (worker / 'AGENTS.md').write_text((ROOT / 'worker_home/AGENTS.md').read_text())
        self.store = h.Store()
        self.addCleanup(self.store.db.close)
        (self.store.root / 'jobs/job').mkdir()
        self.job.update(created=time.time(), instruction_hash='fixture',
                        responsible=dict(kind='session', id='fixture-session', epoch=1, since=time.time(), reason='created'))
        self.store.put(self.job)
        self.store.put_run(self.run)
        original_patch = self.store.patch
        def patch(job_id, **fields):
            value = original_patch(job_id, **fields)
            self.job.update(value)
            return value
        self.store.patch = patch


    def prepare(self):
        with mock.patch.object(h, 'git', return_value=mock.Mock(returncode=1)):
            h.prepare(self.store, self.job)
        return Path(self.job['work_dir'])

    def preserve(self):
        h.preserve(self.store, self.job, self.run)
        self.store.patch(self.job['job_id'], reviewed_hash=self.job['change_hash'])
        return h.read_json(self.job['bundle_path'])

    def test_folder_copy_summary_prompt_and_normal_apply(self):
        path = self.base / 'instruction.json'
        h.save_json(path, self.doc)
        self.assertEqual(h.instruction(path)['write_scope'], ['.'])
        work = self.prepare()
        self.assertEqual(self.job['excluded_secrets'], self.names)
        for name in self.names:
            self.assertFalse((work / name).exists())
            self.assertEqual(h.read_json(self.job['baseline_path'])[name], {'kind': 'forbidden'})
        self.assertEqual(h.summary(self.store, self.job)['excluded_secrets'], self.names)
        prompt = h.worker_prompt('{}', outputs=Path('/outputs'), excluded_secrets=self.names)
        self.assertIn('범위에서 뺀 비밀 파일 목록(경로만)', prompt)
        for name in self.names:
            self.assertIn(name, prompt)
        (work / 'doc.txt').write_text('updated\n')
        bundle = self.preserve()
        self.assertEqual(bundle['violations'], [])
        self.assertEqual([e['path'] for e in bundle['entries']], ['doc.txt'])
        before = {name: ((self.target / name).read_bytes(), (self.target / name).stat().st_mtime_ns)
                  for name in self.names}
        original = h.current_entry
        def current(root, rel):
            self.assertNotIn(rel, self.names)
            return original(root, rel)
        with mock.patch.object(h, 'current_entry', side_effect=current), \
             mock.patch.object(h, 'finish', side_effect=lambda *args: self.job.update(cleanup={'ok': True})), \
             mock.patch.object(h, 'verify_evidence', return_value=[]):
            _, code = h.apply_job(self.store, 'job', self.job['change_hash'], None)
        self.assertEqual(code, 0)
        self.assertEqual((self.target / 'doc.txt').read_text(), 'updated\n')
        for name, expected in before.items():
            self.assertEqual(((self.target / name).read_bytes(), (self.target / name).stat().st_mtime_ns), expected)

    def test_recreated_secret_is_violation_without_bundle_content(self):
        work = self.prepare()
        (work / '.env.example').write_text('synthetic recreated secret')
        bundle = self.preserve()
        self.assertEqual(bundle['violations'], ['.env.example'])
        self.assertEqual(bundle['entries'], [])
        self.assertEqual(Path(self.job['bundle_path']).with_name('changes.patch').read_text(), '')
        with self.assertRaisesRegex(h.HarnessError, '범위 위반 적용 거부'):
            h.apply_job(self.store, 'job', self.job['change_hash'], None)

    def test_secret_directory_is_not_created(self):
        (self.target / '.aws').mkdir()
        (self.target / '.aws/credentials').write_text('synthetic fixture')
        work = self.prepare()
        self.assertFalse((work / '.aws').exists())
        self.assertEqual(self.job['excluded_secrets'], sorted(self.names + ['.aws']))
        self.assertEqual(self.preserve()['violations'], [])

    def test_links_and_special_files_still_rejected(self):
        for name, create in [('link', lambda p: p.symlink_to('doc.txt')),
                             ('.env.link', lambda p: p.symlink_to('doc.txt')),
                             ('pipe', os.mkfifo), ('.env.pipe', os.mkfifo)]:
            with self.subTest(name=name):
                path = self.target / name
                create(path)
                try:
                    with self.assertRaises(h.HarnessError):
                        self.prepare()
                finally:
                    path.unlink()

    def test_direct_secret_scopes_rejected_at_start(self):
        for field in ('read_scope', 'write_scope'):
            for name in self.names:
                with self.subTest(field=field, name=name):
                    path = self.base / 'instruction.json'
                    h.save_json(path, dict(self.doc, **{field: [name]}))
                    with self.assertRaisesRegex(h.HarnessError, '비밀/메타데이터 범위 거부'):
                        h.start(self.store, path)

    def test_folder_start_accepts_and_prepares_without_supervisor(self):
        path = self.base / 'instruction.json'
        h.save_json(path, self.doc)
        def prepare(store, job):
            job['supervisor'] = None
            with mock.patch.object(h, 'git', return_value=mock.Mock(returncode=1)):
                h.prepare(store, job)
        with mock.patch.object(h, 'config_paths', return_value=[]), \
             mock.patch.object(h, 'policy_fingerprint', return_value='fixture'), \
             mock.patch.object(h, 'configured_command', return_value=[sys.executable, str(ROOT / 'tests/fake_codex.py')]), \
             mock.patch.object(h, 'spawn_supervisor', side_effect=prepare):
            result, code = h.start(self.store, path)
        self.assertEqual(code, 0)
        current = self.store.get(result['job_id'])
        self.assertEqual(current['excluded_secrets'], self.names)
        for name in self.names:
            self.assertFalse((Path(self.job['work_dir']) / name).exists())


class AbsoluteInterpreterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT / 'tests', prefix='absolute-interpreter-')
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.target = self.base / 'target'
        self.target.mkdir()
        self.doc = json.loads((ROOT / 'examples/instruction-edit.json').read_text())
        self.doc.update(target_dir=str(self.target), read_scope=['.'], write_scope=['.'])
        self.schema = h.read_json(ROOT / 'schemas/instruction.schema.json')
        identity_patch = mock.patch.object(h.lc, 'boot_id', return_value='offline-test-boot')
        identity_patch.start(); self.addCleanup(identity_patch.stop)
        patch = mock.patch.dict(os.environ, CLAUDE_PID=str(os.getpid()), CLAUDE_CODE_SESSION_ID='fixture-session', HARNESS_WORKER_HOME=str(self.base / 'worker'),
                                HARNESS_STATE_DIR=str(self.base / 'state'))
        patch.start()
        self.addCleanup(patch.stop)
        worker = self.base / 'worker'; worker.mkdir()
        (worker / 'AGENTS.md').write_text((ROOT / 'worker_home/AGENTS.md').read_text())

    def start(self, command):
        self.doc['checks'][0]['command'] = [command, '-c', 'pass']
        path = self.base / 'instruction.json'
        h.save_json(path, self.doc)
        output = io.StringIO()
        with mock.patch.object(h, 'spawn_supervisor'), contextlib.redirect_stdout(output):
            code = h.main(['start', '--instruction', str(path), '--request-id', uuid.uuid4().hex])
        return code, json.loads(output.getvalue())

    def assert_rejected(self, command):
        code, result = self.start(command)
        self.assertEqual(code, 2, result)
        self.assertIn('절대경로 해석기', result['reason'])
        with self.assertRaises(h.HarnessError) as error:
            h.validate_schema(self.doc, self.schema, instruction_schema=True)
        self.assertEqual(error.exception.code, 2)
        self.assertIn('절대경로 해석기', str(error.exception))

    def test_relative_command_rejected(self):
        self.assert_rejected('python3')

    def test_missing_absolute_command_rejected(self):
        self.assert_rejected(str(self.base / 'missing-python'))

    def test_non_executable_file_and_directory_rejected(self):
        file = self.base / 'not-executable'
        file.write_text('fixture')
        file.chmod(0o600)
        for command in (str(file), str(self.target)):
            with self.subTest(command=command):
                self.assert_rejected(command)

    def test_absolute_executable_accepted(self):
        code, result = self.start('/usr/bin/python3')
        self.assertEqual(code, 0, result)
        h.validate_schema(self.doc, self.schema, instruction_schema=True)
        self.assertEqual(self.doc['checks'][0]['command'][0], '/usr/bin/python3')

    def test_other_actors_keep_relative_commands(self):
        for actor in ('worker', 'hub', 'ci'):
            with self.subTest(actor=actor):
                self.doc['checks'][0]['actor'] = actor
                code, result = self.start('python3')
                self.assertEqual(code, 0, result)

    def test_prompt_and_agents_preserve_interpreter(self):
        rule = '검사 명령은 지시서에 적힌 그대로, 해석기 절대경로를 바꾸지 말고 실행하라'
        content = json.dumps(self.doc, ensure_ascii=False)
        prompt = h.worker_prompt(content, outputs=Path('/outputs'))
        self.assertIn(rule, prompt)
        self.assertTrue(prompt.endswith(content))
        self.assertIn('보고 v2', prompt)
        self.assertIn(rule, (ROOT / 'worker_home/AGENTS.md').read_text())


class DispatcherCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT / 'tests', prefix='check-runner-')
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.work = self.base / 'work'
        self.work.mkdir()
        (self.work / '.harness-tmp').mkdir()
        self.raw = self.base / 'jobs/job/run'
        self.raw.mkdir(parents=True)
        self.trace = self.base / 'trace'
        self.command = [sys.executable, str(ROOT / 'tests/fake_codex.py')]
        # strict resolution of a /Users-based TMP base hits its denied ancestor.
        # Use the worker's already permitted private TMPDIR, just as production does.
        check_base = tempfile.TemporaryDirectory(prefix='check-output-',
                                                 dir=os.environ.get('TMPDIR', tempfile.gettempdir()))
        self.addCleanup(check_base.cleanup)
        env = dict(HARNESS_STATE_DIR=str(self.base), HARNESS_TMP_BASE=check_base.name, HARNESS_CODEX_CMD=json.dumps(self.command),
                   HARNESS_WORKER_HOME=str(self.base / 'worker'),
                   FAKE_CODEX_TRACE=str(self.trace), FAKE_CODEX_SCENARIO='normal')
        self.patch = mock.patch.dict(os.environ, env)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.store = h.Store()
        self.addCleanup(self.store.db.close)
        self.run = {'run_id': 'run', 'artifact_dir': str(self.raw), 'job_id':'job', 'sequence':1, 'usage':{}}
        # These tests exercise check evidence; guardian/launchd is covered by the
        # integration and phase-3 suites. Inject only the process launcher here.
        launcher = mock.patch.object(h,'guarded_popen',side_effect=lambda store,job,run,kind,cmd,timeout,**kw: h.subprocess.Popen(cmd,**kw))
        launcher.start(); self.addCleanup(launcher.stop)
        self.check = dict(id='check', actor='harness', required=True, cwd='.',
                          command=[sys.executable, '-c', "import sys; print('ok'); print('err',file=sys.stderr)"],
                          expected='exit 0')
        self.ins = dict(mode='edit', target_dir=str(self.base / 'target'),
                        model_reason='가짜 sandbox로 지정 검사 명령과 출력 보존을 확인한다.',
                        read_scope=['.'], write_scope=['.'], checks=[self.check])
        self.job = dict(job_id='job', instruction=self.ins, work_dir=str(self.work),
                        codex_command=self.command, change_hash='fingerprint',
                        checkpoint_hash=h.digest(h.canonical({})))
        self.job.update(created=time.time(),instruction_hash='check',latest_run_id='run',state='running',target_dir=str(self.work),
                        responsible=dict(kind='owner',id=None,epoch=1,reason='handoff'))
        self.store.put(self.job)
        self.store.put_run(self.run)
        original_patch_run=self.store.patch_run
        def patch_run(run_id,**fields):
            result=original_patch_run(run_id,**fields); self.run.update(result); return result
        self.store.patch_run=patch_run
        self.permissions = h.permission_args(self.ins, self.work, self.raw / 'outputs', self.base, [], Path('/private/tmp/codex-harness-policy-fixture'))

    def run_checks(self):
        self.job['state']='running'
        self.store.put(self.job)
        records = h.run_harness_checks(self.store, self.job, self.run, self.permissions)
        self.store.patch('job',state='review_ready')
        h.reconcile(self.store)
        for temporary in self.run.get('temporary_dirs', []):
            self.assertFalse(Path(temporary['path']).exists())
        self.job['verification'] = records
        return records

    def denied_output(self):
        # Inject the fake-only knob without changing production policy/environment.
        original = h.model_cli_env
        def env(tmp=None):
            return dict(original(tmp), FAKE_CODEX_DENIED_OUTPUT_PREFIX=str(self.raw.parent))
        return mock.patch.object(h, 'model_cli_env', side_effect=env)

    def check_timeout_after_ready(self, selected_kind='check'):
        launcher = h.guarded_popen

        def launch(store, job, run, kind, command, timeout, **kwargs):
            proc = launcher(store, job, run, kind, command, timeout, **kwargs)
            if kind == selected_kind:
                expire_check_on_ready(proc, kwargs['env']['TMPDIR'], timeout)
            return proc

        return mock.patch.object(h, 'guarded_popen', side_effect=launch)

    def test_denied_output_prefix_preserves_check_and_diagnostic(self):
        with self.denied_output():
            record = self.run_checks()[0]
        self.assertTrue(record['passed'], record)
        self.assertEqual(Path(record['stdout_path']).read_text(), 'ok\n')
        self.assertEqual(Path(record['stderr_path']).read_text(), 'err\n')
        diagnostic = (self.raw / 'check-0.diagnostic.stdout').read_text()
        self.assertIn(sys.version.split()[0], diagnostic)
        self.assertEqual(record['interpreter_diagnostic']['stdout'], diagnostic)

    def test_denied_output_prefix_preserves_failure(self):
        self.check['command'] = [sys.executable, '-c',
            "import sys; print('failed'); print('error',file=sys.stderr); sys.exit(7)"]
        with self.denied_output():
            record = self.run_checks()[0]
        self.assertEqual(record['exit_code'], 7)
        self.assertFalse(record['passed'])
        self.assertFalse(record['silent_failure'])
        self.assertEqual(Path(record['stdout_path']).read_text(), 'failed\n')
        self.assertEqual(Path(record['stderr_path']).read_text(), 'error\n')

    def test_denied_output_prefix_preserves_timeout_output(self):
        self.check['command'] = [sys.executable, '-c',
            "import signal,sys; print('before timeout',flush=True); "
            "print('timeout error',file=sys.stderr,flush=True); " + CHECK_READY + "; signal.pause()"]
        with self.denied_output(), self.check_timeout_after_ready():
            record = self.run_checks()[0]
        self.assertEqual(record['error'], 'timeout')
        self.assertFalse(record['passed'])
        self.assertEqual(Path(record['stdout_path']).read_text(), 'before timeout\n')
        self.assertEqual(Path(record['stderr_path']).read_text(), 'timeout error\n')

    def test_denied_output_prefix_preserves_diagnostic_timeout_output(self):
        with self.denied_output(), self.check_timeout_after_ready('diagnostic'), \
                mock.patch.dict(os.environ, FAKE_CODEX_SCENARIO='diagnostic_timeout'):
            record = self.run_checks()[0]
        self.assertTrue(record['passed'], record)
        diagnostic = record['interpreter_diagnostic']
        self.assertEqual(diagnostic['error'], 'timeout')
        self.assertEqual(diagnostic['stdout'], 'diagnostic partial\n')
        self.assertEqual(diagnostic['stderr'], 'diagnostic error\n')
        self.assertEqual((self.raw / 'check-0.diagnostic.stdout').read_text(), diagnostic['stdout'])
        self.assertEqual((self.raw / 'check-0.diagnostic.stderr').read_text(), diagnostic['stderr'])

    def test_check_tmpdir_matches_policy_and_is_fresh_each_time(self):
        self.check['command'] = [sys.executable, '-c',
            "import os,stat; from pathlib import Path; p=Path(os.environ['TMPDIR']); "
            "assert stat.S_IMODE(p.stat().st_mode)==0o700; assert not p.is_symlink(); "
            "assert p.stat().st_uid==os.getuid(); print(p)"]
        paths = []
        for _ in range(2):
            record = self.run_checks()[0]
            self.assertTrue(record['passed'], record)
            tmp = record['temporary_dir']
            self.assertEqual(Path(record['stdout_path']).read_text().strip(), tmp)
            configs = record['sandbox_command']
            self.assertTrue(any(arg.startswith('permissions.harness.filesystem=') and tmp in arg for arg in configs))
            self.assertTrue(any(arg.startswith('shell_environment_policy.set=') and tmp in arg for arg in configs))
            paths.append(tmp)
        self.assertNotEqual(*paths)

    def test_success_raw_outputs_and_internal_evidence(self):
        record = self.run_checks()[0]
        self.assertTrue(record['passed'], record)
        self.assertFalse(record['silent_failure'])
        self.assertEqual(Path(record['stdout_path']).read_text(), 'ok\n')
        self.assertEqual(Path(record['stderr_path']).read_text(), 'err\n')
        self.assertEqual(h.verify_evidence(self.store, self.job, None), [record])
        trace = json.loads(self.trace.read_text().splitlines()[0])
        self.assertEqual(trace['args'][0], 'sandbox')
        self.assertEqual(trace['cwd'], record['cwd'])
        self.assertNotEqual(trace['cwd'], str(self.work))
        self.assertEqual(trace['args'][-len(self.check['command']):], self.check['command'])
        configs = [v for i, a in enumerate(self.permissions) if a == '-c'
                   for v in (a, self.permissions[i + 1])]
        self.assertNotEqual(trace['args'][1:trace['args'].index('--')], configs)
        tmp = Path(record['temporary_dir'])
        self.assertFalse(tmp.exists())
        self.assertTrue(any(str(tmp) in arg for arg in trace['args']))
        self.assertIn('permissions.harness.network.enabled=false', configs)
        self.assertIn('default_permissions="harness"', configs)

    def test_failure_and_sandbox_start_failure_are_distinct(self):
        self.check['command'] = [sys.executable, '-c', 'raise SystemExit(7)']
        quality = self.run_checks()[0]
        self.assertFalse(quality['passed'])
        self.assertEqual(quality['exit_code'], 7)
        self.assertNotIn('error', quality)
        with mock.patch.dict(os.environ, FAKE_CODEX_SCENARIO='sandbox_error'):
            startup = self.run_checks()[0]
        self.assertFalse(startup['passed'])
        self.assertIn('sandbox_execution_error', startup['error'])
        self.assertEqual(startup['exit_code'], 125)
        with self.assertRaises(h.HarnessError) as error:
            h.verify_evidence(self.store, self.job, None)
        self.assertEqual(error.exception.code, 4)

    def test_timeout_group_and_invalid_timeout(self):
        self.check['command'] = [sys.executable, '-c',
            "import signal,subprocess,sys; "
            "p=subprocess.Popen([sys.executable,'-c','import signal; signal.pause()']); "
            "print(p.pid,flush=True); " + CHECK_READY + "; signal.pause()"]
        with self.check_timeout_after_ready():
            result = self.run_checks()[0]
        self.assertEqual(result['error'], 'timeout')
        self.assertFalse(result['passed'])
        pid = int(Path(result['stdout_path']).read_text())
        await_ready(lambda: h.proc_identity(pid) is None, 'check descendant did not exit')
        for value in ('0', '-1', 'nan', 'bad'):
            with mock.patch.dict(os.environ, HARNESS_CHECK_TIMEOUT=value):
                self.assertFalse(self.run_checks()[0]['passed'])

    def test_internal_hash_and_external_boundary(self):
        record = self.run_checks()[0]
        for key, value in (('change_hash', 'wrong'), ('passed', False), ('error', 'timeout')):
            self.job['verification'] = [dict(record, **{key: value})]
            with self.assertRaises(h.HarnessError) as error:
                h.verify_evidence(self.store, self.job, None)
            self.assertEqual(error.exception.code, 4)
        self.job['verification'] = []
        external = self.base / 'evidence.json'
        h.save_json(external, dict(job_id='job', change_hash='fingerprint', checks=[
            dict(record, actor='hub', source='fake', environment='fixture')]))
        with self.assertRaises(h.HarnessError):
            h.verify_evidence(self.store, self.job, str(external))

    def test_order_subdirectory_and_outside_cwd(self):
        (self.work / 'sub').mkdir()
        self.check['cwd'] = 'sub'
        self.ins['checks'].append(dict(self.check, id='second'))
        records = self.run_checks()
        self.assertEqual([r['id'] for r in records], ['check', 'second'])
        self.assertTrue(all(r['passed'] for r in records))
        self.assertTrue(all(r['interpreter_diagnostic']['exit_code'] == 0 for r in records))
        self.assertTrue(records[0]['cwd'].endswith('/tree/sub'))
        self.assertNotEqual(records[0]['cwd'], str(self.work / 'sub'))
        self.check['cwd'] = '../escape'
        record = self.run_checks()[0]
        self.assertFalse(record['passed'])
        self.assertTrue(record['error'])

    def test_sandbox_check_uses_configured_cwd(self):
        (self.work / 'sub').mkdir()
        self.check['cwd'] = 'sub'
        self.check['command'] = [sys.executable, '-c', 'import os; print(os.getcwd())']
        launcher = h.guarded_popen

        def launch_from_parent(store, job, run, kind, command, timeout, **kwargs):
            return launcher(store, job, run, kind, command, timeout, **dict(kwargs, cwd=self.base))

        with mock.patch.object(h, 'guarded_popen', side_effect=launch_from_parent):
            result = self.run_checks()[0]
        self.assertTrue(result['passed'], result)
        self.assertEqual(Path(result['stdout_path']).read_text().strip(), result['cwd'])

    def test_missing_command_and_modified_tree(self):
        self.check['command'] = ['/nonexistent/harness-check-command']
        record = self.run_checks()[0]
        self.assertIn('command_start_error', record['error'])
        self.check['command'] = [sys.executable, '-c', "from pathlib import Path; Path('newdir').mkdir()"]
        # Empty directories are deliberately ignored by the bundle snapshot.
        self.job['checkpoint_hash'] = 'different-tree'
        record = self.run_checks()[0]
        self.assertEqual(record['error'], 'workspace_changed')
        self.assertFalse(record['passed'])

    def test_check_diagnostic_metadata_and_same_execution_context(self):
        before = h.digest(h.canonical(h.snapshot(self.work)))
        self.job['checkpoint_hash'] = before
        record = self.run_checks()[0]
        executable = Path(os.path.realpath(self.check['command'][0]))
        self.assertEqual(record['interpreter'], dict(
            realpath=str(executable), size=executable.stat().st_size,
            mtime=executable.stat().st_mtime, sha256=h.digest(executable.read_bytes())))
        self.assertEqual(record['workspace_snapshot_hash'], before)
        self.assertGreaterEqual(record['duration_seconds'], 0)
        traces = [json.loads(line) for line in self.trace.read_text().splitlines()]
        self.assertEqual(len(traces), 2)
        diagnostic = record['interpreter_diagnostic']
        command = [self.check['command'][0], '-c',
                   'import sys,sqlite3;print(sys.version);print(sys.executable);print(sqlite3.sqlite_version)']
        self.assertEqual(diagnostic['command'], command)
        self.assertEqual(diagnostic['exit_code'], 0)
        self.assertIn(sys.version.split()[0], diagnostic['stdout'])
        self.assertLessEqual(len((diagnostic['stdout'] + diagnostic['stderr']).encode()), 2048)
        self.assertEqual(traces[1]['args'][-3:], command)
        self.assertEqual(traces[0]['args'][:traces[0]['args'].index('--')],
                         traces[1]['args'][:traces[1]['args'].index('--')])
        for trace in traces:
            self.assertEqual(trace['cwd'], record['cwd'])
            self.assertNotEqual(trace['cwd'], str(self.work))
            for key in ('PATH', 'HOME', 'TMPDIR'):
                self.assertEqual(record['environment'][key], trace['environment'][key])
        self.assertEqual(h.read_json(self.raw / 'check-0.json'), record)

    def test_non_python_diagnostic_is_skipped(self):
        self.check['command'] = ['/usr/bin/true']
        record = self.run_checks()[0]
        self.assertTrue(record['passed'], record)
        self.assertEqual(record['interpreter_diagnostic']['status'], 'skipped')
        self.assertTrue(record['interpreter_diagnostic']['reason'])
        self.assertEqual(len(self.trace.read_text().splitlines()), 1)

    def test_silent_failure_visible_in_summary_without_retry(self):
        self.check['command'] = [sys.executable, '-c', 'raise SystemExit(1)']
        record = self.run_checks()[0]
        self.assertEqual(record['exit_code'], 1)
        self.assertFalse(record['passed'])
        self.assertTrue(record['silent_failure'])
        traces = [json.loads(line) for line in self.trace.read_text().splitlines()]
        self.assertEqual(sum(t['args'][-3:] == self.check['command'] for t in traces), 1)
        self.assertEqual(len(traces), 2)
        self.job.update(latest_run_id='run', state='review_ready')
        self.run['usage'] = {}
        self.assertTrue(h.summary(self.store, self.job)['verification'][0]['silent_failure'])

    def test_diagnostic_failure_is_bounded_and_does_not_change_verdict(self):
        with mock.patch.dict(os.environ, FAKE_CODEX_SCENARIO='diagnostic_error'):
            record = self.run_checks()[0]
        self.assertTrue(record['passed'], record)
        self.assertEqual(record['exit_code'], 0)
        self.assertNotIn('error', record)
        diagnostic = record['interpreter_diagnostic']
        self.assertEqual(diagnostic['exit_code'], 9)
        self.assertLessEqual(len((diagnostic['stdout'] + diagnostic['stderr']).encode()), 2048)
        self.assertTrue(diagnostic['truncated'])
        self.assertEqual(len(self.trace.read_text().splitlines()), 2)
