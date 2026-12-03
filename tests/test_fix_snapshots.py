"""Snapshot publication contracts and a synthetic stage 7 measurement."""
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

import harness as h
import lifecycle as lc
from tools import status_line

TESTS = Path(__file__).resolve().parent


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=TESTS, prefix='fix-snapshots-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        env = mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        self.store = h.Store()
        self.addCleanup(self.store.db.close)
        self.paths = []

        def project(path):
            self.paths.append(path)
            return path

        for name, fn in [('project', project), ('alive', lambda i: i['pid'] < 100)]:
            patch = mock.patch.object(lc, name, fn)
            patch.start()
            self.addCleanup(patch.stop)

    def register(self, sid, pid, cwd):
        lc.register(self.store.db, dict(instance=str(pid), host='synthetic', boot='boot',
                    pid=pid, start=pid, session_id=sid, cwd=cwd), 1, hook=True)

    def job(self, key, sid, state='review_ready', kind='session', **fields):
        value = dict(job_id=key, state=state, created=1, instruction_hash=key,
                     instruction={'title': key}, target_dir=str(self.root / key),
                     created_by=sid, responsible=dict(kind=kind, id=sid if kind == 'session' else None, epoch=1))
        self.store.put(dict(value, **fields))

    def snapshot(self, sid):
        return json.loads(lc.snapshot_path(self.root, sid).read_text())

    def test_commit_writes_only_changed_lists_and_clears_last_obligation(self):
        with self.store.transaction():
            self.register('first', 1, str(self.root / 'first'))
            self.register('second', 2, str(self.root / 'second'))
            self.register('dead', 100, str(self.root / 'dead'))
            self.job('closed-job', 'dead', 'closed')
            self.job('first-job', 'first')
            self.job('second-job', 'second')
        unaffected = self.snapshot('second')
        self.paths.clear()
        self.store.patch('first-job', state='closed')
        self.assertEqual(self.snapshot('first')['obligations'], [])
        self.assertEqual(self.snapshot('second'), unaffected)
        self.assertEqual(self.paths, [])
        cleared = self.snapshot('first')
        self.store.patch('second-job', internal_metadata='unrelated')
        self.assertEqual(self.snapshot('first'), cleared)
        self.assertEqual(self.snapshot('second'), unaffected)

    def test_stage_seven_recovers_missed_updates(self):
        self.job('job', 'unregistered')
        self.assertEqual(len(self.snapshot('unregistered')['obligations']), 1)
        with mock.patch.object(lc, 'write_snapshots', side_effect=OSError('publication failed')):
            self.store.patch('job', state='closed')
        self.assertEqual(self.store.get('job')['state'], 'closed')
        self.assertEqual(len(self.snapshot('unregistered')['obligations']), 1)
        self.store.reconciling = True
        h.reconcile_stage(self.store, 7, time.monotonic() + 4)
        self.assertEqual(self.snapshot('unregistered')['obligations'], [])

    def test_delayed_publication_cannot_replace_unchanged_newer_list(self):
        self.job('job', 'sid')
        original = self.snapshot('sid')
        with mock.patch.object(lc, 'write_snapshots') as delayed:
            self.store.patch('job', state='awaiting_continue')
        self.store.patch('job', state='review_ready')
        self.assertEqual(self.snapshot('sid'), original)
        lc.write_snapshots(*delayed.call_args.args, **delayed.call_args.kwargs)
        self.assertEqual(self.snapshot('sid'), original)

    def test_one_failed_file_does_not_prevent_other_publications(self):
        real_replace = os.replace

        def replace(source, destination):
            if destination == lc.snapshot_path(self.root, 'a'):
                raise OSError('synthetic file failure')
            return real_replace(source, destination)

        with mock.patch.object(lc.os, 'replace', side_effect=replace):
            with self.store.transaction():
                self.job('first', 'a')
                self.job('second', 'b')
        self.assertEqual(self.store.get('first')['state'], 'review_ready')
        self.assertEqual(self.snapshot('b')['obligations'][0]['job_id'], 'second')
        self.assertFalse(lc.snapshot_path(self.root, 'a').exists())
        lc.write_snapshots(self.root)
        self.assertEqual(self.snapshot('a')['obligations'][0]['job_id'], 'first')

    def test_remote_pending_request_disappears_and_transferred_job_clears_previous_file(self):
        self.job('local', 'original', created_by='creator')
        self.store.patch('local', responsible=dict(kind='session', id='next', reason='adopted', epoch=2))
        self.assertEqual(self.snapshot('original')['obligations'], [])
        self.assertEqual(self.snapshot('next')['obligations'][0]['category'], '인수')
        self.assertEqual(self.snapshot('creator')['obligations'][0]['category'], '다른 세션으로 넘어감')
        request = dict(request_id='pending', host='remote', state='unsent', created_by='requester',
                       responsible=dict(kind='session', id='requester'))
        h.remote.put(self.store, 'remote_requests', request)
        self.assertTrue(self.snapshot('requester')['obligations'][0]['remote_request'])
        h.remote.put(self.store, 'remote_requests', dict(request, state='confirmed'))
        self.assertEqual(self.snapshot('requester')['obligations'], [])

    def test_owner_changes_and_historical_checkout_preserve_matching(self):
        checkout = self.root / 'old-checkout'
        checkout.mkdir()
        owner_target = str(self.root / 'owner-target')
        matching = {'live': str(self.root / 'live'), 'old': str(checkout)}
        with self.store.transaction():
            self.register('live', 1, matching['live'])
            self.register('old', 100, matching['old'])
            self.register('unrelated', 101, str(self.root / 'missing'))
            self.job('finished', 'live', 'applied')
        with mock.patch.object(lc, 'project', side_effect=lambda p: 'shared'
                               if p in (owner_target, str(checkout)) else p) as probe:
            self.job('owner-job', 'creator', kind='owner', target_dir=owner_target)
        self.assertCountEqual([call.args[0] for call in probe.call_args_list],
                              [*matching.values(), owner_target])
        self.assertEqual(self.snapshot('old')['obligations'][0]['category'], '주인 없음')
        self.assertEqual(self.snapshot('creator')['obligations'][0]['category'], '다른 세션으로 넘어감')
        self.assertFalse(lc.snapshot_path(self.root, 'unrelated').exists())
        self.store.patch('owner-job', state='cancelled')
        self.assertEqual(self.snapshot('old')['obligations'], [])

    def capture_consumers(self, sid, cwd, fallback):
        fingerprint = self.root / 'prompt-fingerprints' / (sid + '.sha256')
        fingerprint.unlink(missing_ok=True)
        (self.root / 'stop-fingerprints' / (sid + '.json')).unlink(missing_ok=True)
        who = dict(instance='1', host='synthetic', boot='boot', pid=1, start=1,
                   session_id=sid, cwd=cwd)
        payload = json.dumps({'session_id': sid, 'cwd': cwd})
        with contextlib.ExitStack() as stack:
            for name, patch in [('caller', mock.Mock(return_value=who)),
                                ('process_start', mock.Mock(return_value=1)),
                                ('marker_values', mock.Mock(return_value={}))]:
                stack.enter_context(mock.patch.object(lc, name, patch))
            if fallback:
                stack.enter_context(mock.patch.object(lc, 'read_only',
                                    side_effect=sqlite3.OperationalError('synthetic DB unavailable')))
            outputs = {}
            for event in ('SessionStart', 'UserPromptSubmit', 'Stop'):
                with mock.patch.object(sys, 'stdin', io.StringIO(payload)), \
                     contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(lc.hook_main(event), 0)
                    outputs[event] = json.loads(out.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(h.main(['obligations', '--session', sid]), 0)
            outputs['obligations'] = json.loads(out.getvalue())
            outputs['status_line'] = status_line.render(status_line.collect(sid))
        return outputs

    def test_consumers_match_legacy_snapshot_for_live_db_and_fallback(self):
        sid = 'consumer'
        cwd = str(self.root / 'checkout')
        self.store.reconciling = True
        with self.store.transaction():
            self.register(sid, 1, cwd)
            self.job('own', sid)
            self.job('owner', 'different', kind='owner', target_dir=cwd)
            self.job('inherited', 'different', previous_sessions=[sid])
            self.job('done', sid, 'closed')
        with contextlib.closing(lc.read_only(self.root)) as db:
            view = lc.read_view(db)
        old_projects = lc.project_map(view['jobs'], view['instances'])
        old_items = lc.obligations(view, sid, lc.hub_roots(self.root), old_projects)
        self.assertEqual([(i['job_id'], i['category']) for i in old_items],
                         [('own', '내 작업'), ('owner', '주인 없음'), ('inherited', '다른 세션으로 넘어감')])
        path = lc.snapshot_path(self.root, sid)
        path.parent.mkdir()
        path.write_text(json.dumps(dict(generation=view['generation'], obligations=old_items)))
        old = [self.capture_consumers(sid, cwd, fallback) for fallback in (False, True)]
        self.assertEqual(old[0]['Stop']['decision'], 'block')
        self.assertIn('이후 변경은 빠졌을 수 있음', old[1]['Stop']['systemMessage'])
        self.assertEqual(old[0]['UserPromptSubmit'], {})
        self.assertEqual(old[1]['obligations']['obligations'], old_items)
        self.assertTrue(old[0]['status_line'])
        path.unlink()
        lc.write_snapshots(self.root)
        self.assertEqual([self.capture_consumers(sid, cwd, fallback) for fallback in (False, True)], old)
        # A metadata-only commit advances the DB's generation while the fallback
        # continues to use the saved list and its original generation.
        self.store.reconciling = False
        saved = path.read_bytes(), path.stat().st_ino
        self.store.patch('own', internal_metadata='unrelated')
        self.assertEqual((path.read_bytes(), path.stat().st_ino), saved)
        self.assertEqual(self.capture_consumers(sid, cwd, True), old[1])

    def test_synthetic_stage_seven_and_commit(self):
        self.store.reconciling = True
        with self.store.transaction():
            for n in range(420):
                self.register('session-%d' % n, n if n < 15 else 100 + n,
                              str(self.root / ('cwd-%d' % n)))
            for n in range(650):
                self.job('closed-%d' % n, 'session-%d' % (n % 420), 'closed')
            for n in range(30):
                self.job('open-%d' % n, 'session-%d' % n, kind='owner' if n < 5 else 'session')
        # Seed all 420 files in the old format so the measurement includes
        # the cost of an existing installation's historical files.
        with contextlib.closing(lc.read_only(self.root)) as db:
            view = lc.read_view(db)
        projects = lc.project_map(view['jobs'], view['instances'])
        roots = lc.hub_roots(self.root)
        for instance in view['instances']:
            sid = instance['session_id']
            lc.publish_snapshot(self.root, sid, dict(generation=view['generation'],
                                obligations=lc.obligations(view, sid, roots, projects)))
        self.store.reconciling = False
        self.paths.clear()
        start = time.monotonic()
        self.store.patch('open-6', state='awaiting_continue')
        commit = (time.monotonic() - start, len(self.paths))
        self.store.reconciling = True
        self.store.patch('open-7', state='awaiting_continue')
        self.paths.clear()
        start = time.monotonic()
        h.reconcile_stage(self.store, 7, start + 4)
        stage = (time.monotonic() - start, len(self.paths))
        print('snapshot synthetic, Python %s, commit %.6fs / %d probes, stage 7 %.6fs / %d probes'
              % ((sys.version.split()[0],) + commit + stage), flush=True)
        self.assertLess(stage[0], 4)
        self.assertEqual(self.snapshot('session-7')['obligations'][0]['state'], 'awaiting_continue')


class SnapshotSurveyTests(unittest.TestCase):
    def setUp(self):
        self.generation = 1
        self.state = 'review_ready'
        self.locked = False
        self.db = mock.Mock()
        self.db.execute.return_value.fetchone.side_effect = lambda: (self.generation,)
        self.publish = mock.Mock()
        patches = dict(read_only=mock.Mock(return_value=self.db), snapshot_inputs=self.inputs,
                       snapshot_lock=self.lock, alive=mock.Mock(return_value=False),
                       hub_roots=mock.Mock(return_value=set()), _publish_snapshot=self.publish)
        for name, replacement in patches.items():
            patch = mock.patch.object(lc, name, replacement)
            patch.start()
            self.addCleanup(patch.stop)

    def inputs(self, db):
        job = dict(job_id='job', state=self.state, target_dir=str(TESTS),
                   responsible={'kind': 'owner'})
        registered = [dict(instance='dead', session_id='sid', cwd=str(TESTS))]
        return {(None, 'job'): job}, registered

    @contextlib.contextmanager
    def lock(self, root):
        self.assertFalse(self.locked, 'snapshot lock re-entered during project survey')
        self.locked = True
        try:
            yield TESTS
        finally:
            self.locked = False

    def test_reentrant_owner_survey_only_publishes_current_generation(self):
        def probe(*args):
            if self.generation == 1:
                self.generation += 1
                self.state = 'failed'
                lc.write_snapshots(TESTS, session='sid')
            return {str(TESTS): 'checkout'}

        with mock.patch.object(lc, 'project_map', side_effect=probe):
            lc.write_snapshots(TESTS, session='sid')

        self.assertGreaterEqual(self.publish.call_count, 1)
        for call in self.publish.call_args_list:
            self.assertEqual(call.args[2]['generation'], 2)
            self.assertEqual(call.args[2]['obligations'][0]['state'], 'failed')

    def test_repeated_generation_changes_defer_publication(self):
        def probe(*args):
            self.generation += 1
            return {str(TESTS): 'checkout'}

        with mock.patch.object(lc, 'project_map', side_effect=probe) as survey:
            with self.assertRaises(OSError):
                lc.write_snapshots(TESTS, session='sid')
        self.assertEqual(survey.call_count, 2)
        self.publish.assert_not_called()


class SnapshotChangeTests(unittest.TestCase):
    def setUp(self):
        self.store = h.Store.__new__(h.Store)
        self.store.root = TESTS
        self.db = self.store.db = sqlite3.connect(':memory:', isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript(lc.SCHEMA + h.remote.SCHEMA + """
            CREATE TABLE meta(id INTEGER PRIMARY KEY, generation INTEGER);
            INSERT INTO meta VALUES(1,0);
            CREATE TABLE jobs(job_id TEXT PRIMARY KEY, state TEXT, data TEXT);
            CREATE TABLE bookkeeping(id INTEGER);
        """)
        self.store._snapshot_changes = lc.snapshot_change_tracker(self.db)

    def test_only_touched_inputs_supply_original_sessions(self):
        job = dict(job_id='local', state='running', responsible=dict(kind='session', id='old'))
        request = dict(request_id='remote', state='unsent', responsible=dict(kind='session', id='requester'))
        who = dict(instance='instance', host='host', boot='boot', pid=1, start=1, cwd=str(TESTS))
        self.db.execute('INSERT INTO jobs VALUES(?,?,?)', ('local', 'running', json.dumps(job)))
        self.db.execute('INSERT INTO remote_requests VALUES(?,?,?)', ('remote', 'host', json.dumps(request)))
        lc.register(self.db, dict(who, session_id='previous'), 1, hook=True)

        with mock.patch.object(lc, 'snapshot_inputs', side_effect=AssertionError('ledger scan under writer lock')), \
             mock.patch.object(lc, 'write_snapshots') as publish, self.store._transaction():
            for sid in ('intermediate', 'current'):
                updated = dict(job, responsible=dict(kind='session', id=sid))
                self.db.execute("UPDATE jobs SET data=? WHERE job_id='local'", (json.dumps(updated),))
            self.db.execute("UPDATE remote_requests SET data=? WHERE request_id='remote'",
                            (json.dumps(dict(request, state='confirmed')),))
            lc.register(self.db, dict(who, session_id='next'), 2, hook=True)
        before = publish.call_args.kwargs['before']
        self.assertEqual(lc.changed_snapshot_sessions(before, *lc.snapshot_inputs(self.db)),
                         {'old', 'current', 'requester', 'previous', 'next'})

    def test_bookkeeping_does_not_trigger_an_obligations_survey(self):
        with mock.patch.object(lc, 'snapshot_inputs', side_effect=AssertionError('unexpected ledger scan')), \
             mock.patch.object(lc, 'write_snapshots') as publish, self.store._transaction():
            self.db.execute('INSERT INTO bookkeeping VALUES(1)')
        self.assertEqual(self.db.execute('SELECT generation FROM meta').fetchone()[0], 1)
        publish.assert_not_called()
