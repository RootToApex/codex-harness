import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'tools/status_line.py'
spec = importlib.util.spec_from_file_location('status_line', SCRIPT)
status_line = importlib.util.module_from_spec(spec)
spec.loader.exec_module(status_line)


class StatusLineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='status-line-')
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.state = self.base / 'state'
        self.state.mkdir()
        self.worker = self.base / 'worker'
        self.artifacts = self.base / 'artifacts'
        self.artifacts.mkdir()
        self.env = dict(os.environ, HARNESS_STATE_DIR=str(self.state),
                        HARNESS_WORKER_HOME=str(self.worker), PYTHONDONTWRITEBYTECODE='1')
        self.db = sqlite3.connect(self.state / 'harness.sqlite3')
        self.addCleanup(self.db.close)
        self.db.executescript('''
            CREATE TABLE jobs (job_id TEXT PRIMARY KEY, state TEXT, created REAL,
                               updated REAL, instruction_hash TEXT, data TEXT);
            CREATE TABLE runs (run_id TEXT PRIMARY KEY, job_id TEXT, sequence INTEGER, data TEXT);
            CREATE TABLE resources (id TEXT PRIMARY KEY, job_id TEXT, state TEXT);
        ''').close()

    def job(self, job_id='j1', state='running', thread='thread-123', raw=None, started=None):
        data = {'latest_run_id': 'r-' + job_id, 'mode': 'edit', 'instruction': {'title': '시험'}, 'responsible': {'kind':'session', 'id':'test-session', 'epoch':1}}
        self.db.execute('INSERT INTO jobs VALUES (?,?,0,0,?,?)',
                        (job_id, state, 'hash', json.dumps(data) if raw is None else raw)).close()
        run = {'thread_id': thread, 'artifact_dir': str(self.artifacts),
               'started': time.time() - 240 if started is None else started}
        self.db.execute('INSERT INTO runs VALUES (?,?,1,?)', ('r-' + job_id, job_id, json.dumps(run))).close()
        self.db.commit()

    def stdout(self, thread='thread-123', tools=22):
        events = [{'type': 'thread.started', 'thread_id': thread}]
        events += [{'type': 'item.completed'} for _ in range(tools)]
        (self.artifacts / 'stdout.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events))

    def event(self, total=1107870):
        return json.dumps({'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {
            'total_token_usage': {'input_tokens': 1089938, 'cached_input_tokens': 1011200,
                                  'output_tokens': 17932, 'total_tokens': total}}}}) + '\n'

    def rollout(self, date='2026/10/15', total=1107870):
        folder = self.worker / 'sessions' / date
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / 'rollout-2026-thread-123.jsonl'
        path.write_text(self.event(total))
        return path

    def cli(self, *args):
        start = time.perf_counter()
        result = subprocess.run([sys.executable, str(SCRIPT), *args], env=self.env,
                                capture_output=True, text=True, input=json.dumps({'session_id':'test-session'}), timeout=3)
        elapsed = (time.perf_counter() - start) * 1000
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, '')
        return result.stdout, elapsed

    def test_empty(self):
        output, elapsed = self.cli()
        self.assertEqual(output, '')
        print('STATUS_LINE_EXAMPLE empty=' + repr(output) + ' elapsed_ms=%.2f' % elapsed)

    def test_cli_version_notice_uses_state_files_only(self):
        observed = self.state / 'codex-cli-version.txt'
        checked = self.state / 'codex-isolation-version.txt'
        observed.write_text('0.170.0\n')
        with mock.patch.dict(os.environ, self.env), mock.patch('subprocess.run') as run:
            missing = status_line.collect()
            self.assertIn('점검 기록 없음', status_line.render(missing))
            checked.write_text('0.162.1\n')
            mismatch = status_line.collect()
            self.assertIn('codex 0.170.0 (점검 0.162.1)', status_line.render(mismatch))
            self.assertEqual(mismatch['cli_version_warning'], '격리 점검 필요: codex 0.170.0 (점검 0.162.1)')
            checked.write_text('0.170.0\n')
            self.assertEqual(status_line.render(status_line.collect()), '')
            observed.write_text('확인 실패\n')
            self.assertIn('CLI 버전 확인 실패', status_line.render(status_line.collect()))
            run.assert_not_called()

    def test_recent_stop_hook_error_is_shown_only_for_its_session(self):
        folder = self.state / 'stop-hook-errors'
        folder.mkdir()
        record = {'type': 'TypeError', 'error': '오류 원문은 표시하지 않음', 'at': time.time()}
        (folder / 'other-session.json').write_text(json.dumps(record))
        self.assertEqual(self.cli()[0], '')
        marker = folder / 'test-session.json'
        marker.write_text(json.dumps(record))
        self.assertEqual(self.cli()[0], 'Codex · 종료훅 오류\n')
        debug = json.loads(self.cli('--json')[0])
        self.assertTrue(debug['stop_hook_error'])
        self.assertNotIn(record['error'], json.dumps(debug, ensure_ascii=False))
        self.job(state='queued')
        output, _ = self.cli()
        self.assertIn('⏸1', output)
        self.assertIn('종료훅 오류', output)

    def test_stop_hook_error_ignores_expired_malformed_and_unreadable_records(self):
        folder = self.state / 'stop-hook-errors'
        folder.mkdir()
        marker = folder / 'test-session.json'
        self.job(state='queued')
        record = {'type': 'TypeError', 'error': 'fixture', 'at': time.time() - 4 * 86400}
        for raw in (json.dumps(record).encode(), b'\xff', b'[' * 2000, b'x' * 5000):
            with self.subTest(raw=raw[:12]):
                marker.write_bytes(raw)
                output, _ = self.cli()
                self.assertIn('⏸1', output)
                self.assertNotIn('종료훅 오류', output)
        marker.unlink()
        os.mkfifo(marker)
        output, _ = self.cli()
        self.assertIn('⏸1', output)
        with mock.patch.dict(os.environ, self.env), mock.patch.object(status_line.os, 'open', side_effect=PermissionError):
            result = status_line.collect('test-session')
        self.assertIn('⏸1', status_line.render(result))
        self.assertFalse(result['stop_hook_error'])

    def test_running_and_queued(self):
        self.job()
        self.job('j2', 'queued')
        self.stdout()
        self.rollout()
        output, elapsed = self.cli()
        self.assertEqual(output, 'Codex 내 ▶1 ⏸1 · 사용자판단 0(고아 0) · 원격미확정 0 · 정리실패 0 · 4분 · 도구 22 · 스레드 누적 1.11M(새 78.74k·출력 17.93k)\n')
        self.assertLessEqual(len(output.rstrip()), 120)
        print('STATUS_LINE_EXAMPLE running=' + repr(output) + ' elapsed_ms=%.2f' % elapsed)
        debug, _ = self.cli('--json')
        info = json.loads(debug)
        self.assertEqual(info['counts']['running'], 1)
        self.assertEqual(info['jobs'][0]['tokens']['new_tokens'], 78738)

    def test_thread_from_stdout(self):
        self.job(thread=None)
        self.stdout()
        self.rollout()
        output, _ = self.cli('--json')
        job = json.loads(output)['jobs'][0]
        self.assertEqual(job['thread_id'], 'thread-123')
        self.assertEqual(job['tokens']['total_tokens'], 1107870)

    def test_resumed_run_labels_thread_cumulative_tokens(self):
        self.job()
        self.db.execute('UPDATE runs SET sequence=2').close()
        self.db.commit()
        self.stdout()
        self.rollout()
        output, _ = self.cli()
        self.assertIn('스레드 누적 1.11M(새 78.74k·출력 17.93k)', output)

    def test_bad_remote_rows_preserve_local_and_remote_counts(self):
        self.job(state='queued')
        self.db.executescript('CREATE TABLE remote_jobs (data TEXT); CREATE TABLE remote_requests (data TEXT);').close()
        remote = {'job_id': 'r1', 'state': 'queued', 'responsible': {'kind': 'session', 'id': 'test-session'}}
        bad_job = dict(remote, job_id='bad', cleanup=[])
        pending = {'state': 'unsent', 'responsible': {'kind': 'owner', 'reason': 'orphaned'}}
        for table, rows in (('remote_jobs', ('{broken', json.dumps(bad_job), json.dumps(remote))),
                            ('remote_requests', ('{}', json.dumps(dict(pending, responsible=[])), json.dumps(pending)))):
            self.db.executemany('INSERT INTO ' + table + ' VALUES (?)', ((row,) for row in rows)).close()
        self.db.commit()
        output, _ = self.cli()
        self.assertEqual(output, 'Codex 내 ⏸2 · 사용자판단 1(고아 1) · 원격미확정 1 · 정리실패 0 · ?\n')

    def test_legacy_database_without_resources_preserves_job_counts(self):
        self.job(state='queued')
        self.db.execute('DROP TABLE resources').close()
        self.db.commit()
        output, _ = self.cli()
        self.assertEqual(output, 'Codex 내 ⏸1 · 사용자판단 0(고아 0) · 원격미확정 0 · 정리실패 0 · ?\n')

    def test_missing_rollout(self):
        self.job()
        self.stdout()
        output, elapsed = self.cli()
        self.assertEqual(output, 'Codex 내 ▶1 · 사용자판단 0(고아 0) · 원격미확정 0 · 정리실패 0 · 4분 · 도구 22 · ?(새 ?·출력 ?)\n')
        print('STATUS_LINE_EXAMPLE missing_rollout=' + repr(output) + ' elapsed_ms=%.2f' % elapsed)

    def test_missing_database_and_bad_json(self):
        self.job(raw='{broken')
        self.stdout()
        output, _ = self.cli()
        self.assertEqual(output, 'Codex ?\n')
        self.env['HARNESS_STATE_DIR'] = str(self.base / 'missing')
        output, _ = self.cli()
        self.assertEqual(output, 'Codex ?\n')
        self.assertFalse((self.base / 'missing').exists())

    def state_snapshot(self):
        return {path.name: (path.stat().st_size, path.stat().st_mtime_ns)
                for path in self.state.iterdir()}

    def closed_wal_database(self):
        cursor = self.db.execute('PRAGMA journal_mode=WAL')
        cursor.fetchall()
        cursor.close()
        self.job(state='queued')
        cursor = self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        self.assertEqual(cursor.fetchall(), [(0, 0, 0)])
        cursor.close()
        self.db.close()
        # Some SQLite builds retain empty sidecars after close. The checkpoint
        # above guarantees that the fixture's committed data is all in the DB.
        for suffix in ('-wal', '-shm'):
            (self.state / ('harness.sqlite3' + suffix)).unlink(missing_ok=True)
        self.assertFalse((self.state / 'harness.sqlite3-wal').exists())

    def test_closed_wal_database(self):
        self.closed_wal_database()
        before = self.state_snapshot()
        # SQLite builds differ in whether mode=ro can bootstrap absent WAL
        # sidecars. Match that observed capability, without immutable fallback.
        expected = 'Codex 내 ⏸1 · 사용자판단 0(고아 0) · 원격미확정 0 · 정리실패 0\n'
        probe = None
        try:
            probe = sqlite3.connect((self.state/'harness.sqlite3').as_uri()+'?mode=ro',uri=True)
            probe.execute('SELECT state FROM jobs').fetchall()
        except sqlite3.OperationalError:
            expected = 'Codex ?\n'
        finally:
            if probe is not None:
                probe.close()
        output, _ = self.cli()
        self.assertEqual(self.state_snapshot()['harness.sqlite3'], before['harness.sqlite3'])
        self.assertEqual(output, expected)

    def test_closed_wal_database_in_readonly_directory(self):
        self.closed_wal_database()
        self.state.chmod(0o555)
        self.addCleanup(self.state.chmod, 0o755)
        before = self.state_snapshot()
        output, _ = self.cli()
        self.assertEqual(self.state_snapshot(), before)
        self.assertEqual(output, 'Codex ?\n')

    def test_live_wal_database_is_read_without_changes(self):
        cursor = self.db.execute('PRAGMA journal_mode=WAL')
        cursor.fetchall()
        cursor.close()
        self.job(state='queued')
        self.assertTrue((self.state / 'harness.sqlite3-wal').exists())
        before = self.state_snapshot()
        output, _ = self.cli()
        self.assertEqual(self.state_snapshot(), before)
        self.assertEqual(output, 'Codex 내 ⏸1 · 사용자판단 0(고아 0) · 원격미확정 0 · 정리실패 0\n')

    def test_large_rollout_bounded_tail_and_latest_event(self):
        self.job()
        self.stdout()
        path = self.rollout()
        with path.open('w') as stream:
            stream.write(self.event(1))
            stream.write('x' * (2 * 1024 * 1024) + '\n')
            stream.write(self.event(2))
            stream.write(self.event())
            stream.write('{broken\n')
        with path.open('rb') as stream:
            tracked = mock.Mock(wraps=stream)
            manager = mock.MagicMock()
            manager.__enter__.return_value = tracked
            proxy = mock.Mock()
            proxy.open.return_value = manager
            usage = status_line.token_usage(proxy)
            self.assertEqual(usage['total_tokens'], 1107870)
            tracked.read.assert_called_once_with(256 * 1024)
            self.assertGreater(tracked.seek.call_args_list[1].args[0], 0)
        output, _ = self.cli()
        self.assertIn('1.11M', output)

    def test_newest_date_and_multiple_jobs(self):
        self.job(started=time.time() - 600)
        self.job('j2')
        self.job('j3', 'awaiting_input')
        self.stdout()
        self.rollout('2025/12/31', 1)
        self.rollout()
        output, _ = self.cli()
        self.assertIn('▶2 ❓1 · 사용자판단 0(고아 0) · 원격미확정 0 · 정리실패 0 · 10분 · 도구 44 · 스레드 누적 2.22M', output)

    def test_rollback_lock_without_wal(self):
        self.db.execute('BEGIN EXCLUSIVE').close()
        self.addCleanup(self.db.rollback)
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(sys, 'stdin', io.StringIO('{"session_id":"test-session"}')), \
                mock.patch.object(sys, 'argv', [str(SCRIPT)]), contextlib.redirect_stdout(output):
            self.assertEqual(status_line.main(), 0)
        self.assertEqual(output.getvalue(), 'Codex ?\n')

    def test_operational_error_never_uses_immutable(self):
        for message in ('unable to open database file', 'attempt to write a readonly database', 'database is locked'):
            with mock.patch.dict(os.environ, self.env), mock.patch.object(status_line.sqlite3, 'connect',
                    side_effect=sqlite3.OperationalError(message)) as connect:
                self.assertEqual(status_line.render(status_line.collect()), 'Codex ?')
            self.assertEqual(connect.call_count, 1)
            self.assertTrue(connect.call_args.args[0].endswith('?mode=ro'))

    def test_no_retry_with_wal_or_after_second_failure(self):
        for has_wal in (False, True):
            for phase in ('connect', 'query'):
                with self.subTest(has_wal=has_wal, phase=phase):
                    wal = self.state / 'harness.sqlite3-wal'
                    if has_wal:
                        wal.touch()
                    before = self.state_snapshot()
                    failure = sqlite3.OperationalError('arbitrary error')
                    failed = mock.Mock()
                    failed.execute.side_effect = failure
                    with mock.patch.dict(os.environ, self.env), mock.patch.object(
                            status_line.sqlite3, 'connect',
                            side_effect=[failure if phase == 'connect' else failed,
                                         failure]) as connect:
                        self.assertEqual(status_line.render(status_line.collect()), 'Codex ?')
                    self.assertEqual(connect.call_count, 1)
                    if phase == 'query':
                        failed.close.assert_called_once_with()
                    self.assertEqual(self.state_snapshot(), before)
                    if has_wal:
                        wal.unlink()

    def test_corrupt_events_and_permission_failure(self):
        self.job()
        self.stdout()
        path = self.rollout()
        path.write_bytes(b'\xff\n{"type":"event_msg","payload":null}\n{broken\n')
        output, _ = self.cli()
        self.assertIn('?(새 ?·출력 ?)', output)
        with mock.patch.object(Path, 'open', side_effect=PermissionError):
            self.assertIsNone(status_line.token_usage(path))
            self.assertEqual(status_line.stdout_info(str(self.artifacts)), (None, None))

    def test_session_filter_and_global_owner_cleanup(self):
        self.job('mine','awaiting_continue')
        self.job('other','running')
        self.job('orphan','failed')
        for jid,owner in [('other',dict(kind='session',id='other-session')),
                           ('orphan',dict(kind='owner',id=None,reason='orphaned'))]:
            data=json.loads(self.db.execute('SELECT data FROM jobs WHERE job_id=?',(jid,)).fetchone()[0])
            data['responsible']=owner
            self.db.execute('UPDATE jobs SET data=? WHERE job_id=?',(json.dumps(data),jid))
        self.db.execute("INSERT INTO resources VALUES('r','other','error')")
        self.db.commit()
        output,_=self.cli()
        self.assertIn('내 🔁1',output)
        self.assertNotIn('▶',output)
        self.assertIn('사용자판단 1(고아 1) · 원격미확정 0 · 정리실패 1',output)
        with mock.patch.dict(os.environ,self.env):
            missing=status_line.collect()
        self.assertEqual(sum(missing['counts'].values()),0)
        self.assertEqual(missing['owner'],1)
        self.assertIn('내 0 · 사용자판단 1(고아 1)',status_line.render(missing))

    def test_all_disposition_states_and_failure_markers(self):
        import lifecycle as lc
        import uuid
        sid=uuid.uuid4().hex
        (self.state/'storage-errors.lock').touch()
        markers=lc.FailureMarkers(self.state,sid)
        self.addCleanup(markers.unlink)
        for index,state in enumerate(('review_ready','failed','apply_interrupted','awaiting_input','awaiting_continue')):
            jid='j'+str(index); self.job(jid,state)
            data=json.loads(self.db.execute('SELECT data FROM jobs WHERE job_id=?',(jid,)).fetchone()[0])
            data['responsible']['id']=sid
            self.db.execute('UPDATE jobs SET data=? WHERE job_id=?',(json.dumps(data),jid))
        self.db.commit()
        for _ in range(3): markers.update('j0')
        with mock.patch.dict(os.environ,self.env):
            text=status_line.render(status_line.collect(sid))
        self.assertIn('❓1 🔁1 📋3',text)
        self.assertIn('처분 기록 불가 1',text)



if __name__ == '__main__':
    unittest.main()

