"""Run artifact contracts; no real Codex or sandbox execution."""
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import unittest
from unittest import mock

import harness as h
import reconcile as r


class RunOutputsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent, prefix='outputs-')
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        env = mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.base / 'state'))
        env.start()
        self.addCleanup(env.stop)
        self.store = h.Store()
        self.addCleanup(self.store.db.close)
        self.job = dict(job_id='job', latest_run_id='run2', state='running',
                        created=time.time(), instruction_hash='fixture', instruction={})
        self.store.put(self.job)
        self.runs = []
        for sequence in (1, 2):
            raw = self.store.root / 'jobs/job' / ('run%d' % sequence)
            raw.mkdir(parents=True)
            run = dict(job_id='job', run_id=raw.name, sequence=sequence,
                       artifact_dir=str(raw), usage={})
            self.store.put_run(run)
            self.runs.append(run)
        self.run = self.runs[-1]

    def test_run_paths_and_resume_create_fresh_private_folders(self):
        first, second = [h.create_run_outputs(run) for run in self.runs]
        self.assertEqual(first, Path(self.runs[0]['artifact_dir']) / 'outputs')
        self.assertEqual(second, h.run_outputs(self.run))
        self.assertNotEqual(first, second)
        (first / 'keep').write_text('previous')
        self.assertEqual(h.previous_run_outputs(self.store, self.job, self.run), [first])
        self.assertEqual((first / 'keep').read_text(), 'previous')
        for path in (first, second):
            info = path.lstat()
            self.assertTrue(stat.S_ISDIR(info.st_mode))
            self.assertFalse(path.is_symlink())
            self.assertEqual((info.st_uid, stat.S_IMODE(info.st_mode)), (os.getuid(), 0o700))

    def test_existing_directory_and_link_are_refused_unchanged(self):
        path = Path(self.run['artifact_dir']) / 'outputs'
        path.mkdir(mode=0o755)
        (path / 'keep').write_text('keep')
        mode = path.stat().st_mode
        with self.assertRaises(h.HarnessError):
            h.create_run_outputs(self.run)
        self.assertEqual(path.stat().st_mode, mode)
        self.assertEqual((path / 'keep').read_text(), 'keep')
        (path / 'keep').unlink()
        path.rmdir()
        path.symlink_to(self.base, target_is_directory=True)
        with self.assertRaises(h.HarnessError):
            h.create_run_outputs(self.run)
        self.assertTrue(path.is_symlink())

    def test_mkdir_then_chmod_then_lstat_without_exist_ok(self):
        path = Path(self.run['artifact_dir']) / 'outputs'
        calls = []
        mkdir, chmod, lstat = Path.mkdir, Path.chmod, Path.lstat
        def make(p, *args, **kwargs):
            if p == path:
                calls.append('mkdir')
                self.assertEqual((args, kwargs), ((), {'mode': 0o700}))
            return mkdir(p, *args, **kwargs)
        def change(p, *args, **kwargs):
            if p == path:
                calls.append('chmod')
                self.assertEqual(args, (0o700,))
            return chmod(p, *args, **kwargs)
        def inspect(p):
            if p == path:
                calls.append('lstat')
            return lstat(p)
        with mock.patch.object(Path, 'mkdir', make), mock.patch.object(Path, 'chmod', change), \
             mock.patch.object(Path, 'lstat', inspect):
            h.create_run_outputs(self.run)
        self.assertEqual(calls[:3], ['mkdir', 'chmod', 'lstat'])

    def test_validation_refuses_wrong_mode_owner_and_type(self):
        path = Path(self.run['artifact_dir']) / 'outputs'
        for mode, uid in ((stat.S_IFDIR | 0o755, os.getuid()),
                          (stat.S_IFDIR | 0o700, os.getuid() + 1),
                          (stat.S_IFLNK | 0o700, os.getuid()),
                          (stat.S_IFREG | 0o700, os.getuid())):
            with self.subTest(mode=mode, uid=uid):
                info = mock.Mock(st_mode=mode, st_uid=uid)
                with mock.patch.object(Path, 'lstat', return_value=info), self.assertRaises(h.HarnessError):
                    h.create_run_outputs(self.run)
                self.assertTrue(path.exists())
                path.rmdir()

    def filesystem(self, args):
        value = next(a.split('=', 1)[1] for a in args
                     if a.startswith('permissions.harness.filesystem='))
        return json.loads(re.sub(r'("(?:[^"\\]|\\.)*")=', r'\1:', value))

    def test_permissions_current_write_previous_read_checks_neither(self):
        previous, current = [h.create_run_outputs(run) for run in self.runs]
        for mode in ('edit', 'research'):
            ins = dict(mode=mode, target_dir='/unused', read_scope=['.'], write_scope=[])
            args = h.permission_args(ins, self.base / 'tree', current, self.store.root,
                                     [], self.base / 'tmp', previous_outputs=[previous])
            fs = self.filesystem(args)
            self.assertEqual(fs[str(current)], 'write')
            self.assertEqual(fs[str(previous)], 'read')
            for path in (current.parent, current.parent / 'report.json', current.parent.parent):
                self.assertNotIn(str(path), fs)
            check_fs = self.filesystem(h.permission_args(ins, self.base / 'tree', None,
                                                        self.store.root, [], self.base / 'tmp'))
            self.assertNotIn(str(current), check_fs)
            self.assertNotIn(str(previous), check_fs)

    def test_prompt_current_previous_and_secret_prohibition(self):
        prompt = h.worker_prompt('{}', first_run=False, outputs=Path('/current/outputs'),
                                 previous_outputs=[Path('/previous/outputs')])
        self.assertIn('비밀·자격 증명·토큰을 상세 산출물에 쓰지 마라', prompt)
        self.assertIn('읽기 전용', prompt)
        self.assertIn('/previous/outputs', prompt)
        self.assertIn('/current/outputs', prompt)

    def test_inventory_nested_files_and_manifest_verification(self):
        outputs = h.create_run_outputs(self.run)
        (outputs / 'nested').mkdir()
        (outputs / 'nested/detail.txt').write_bytes(b'detail')
        inventory = h.collect_outputs(self.run)
        self.assertEqual(inventory['files'], [dict(path='nested/detail.txt', size=6,
                                                  sha256=h.digest(b'detail'))])
        self.assertEqual((inventory['file_count'], inventory['bytes'], inventory['violations']), (1, 6, []))
        self.run['outputs'] = inventory
        raw = Path(self.run['artifact_dir'])
        h.write_manifest(raw, self.run)
        self.assertEqual(h.read_json(raw / 'manifest.json')['outputs/nested/detail.txt'], h.digest(b'detail'))
        bundle = raw / 'changes.json'
        h.save_json(bundle, {})
        job = dict(preservation={'ok': True}, bundle_path=str(bundle), change_hash=h.digest(h.canonical({})))
        r.verify_workspace_evidence(job)
        (outputs / 'nested/detail.txt').write_text('tampered')
        with self.assertRaises(OSError):
            r.verify_workspace_evidence(job)

    def test_manifest_rejects_traversal_and_symlink_components(self):
        outputs = h.create_run_outputs(self.run)
        keep = self.base / 'keep'
        keep.write_bytes(b'keep')
        (outputs / 'link').symlink_to(self.base, target_is_directory=True)
        raw = Path(self.run['artifact_dir'])
        for name in ('../keep', str(keep), 'outputs/link/keep', 'outputs/../report.json'):
            h.save_json(raw / 'manifest.json', {name: h.digest(b'keep')})
            with self.subTest(name=name), self.assertRaises(h.HarnessError):
                h.verify_manifest(raw)

    def test_inventory_limits_and_links_special_files_are_retained(self):
        outputs = h.create_run_outputs(self.run)
        (outputs / 'one').write_bytes(b'1234')
        (outputs / 'two').write_bytes(b'56')
        (outputs / 'link').symlink_to(self.base, target_is_directory=True)
        os.mkfifo(outputs / 'fifo')
        with mock.patch.object(h, 'OUTPUTS_MAX_BYTES', 5), mock.patch.object(h, 'OUTPUTS_MAX_FILES', 1):
            inventory = h.collect_outputs(self.run)
        self.assertEqual((inventory['file_count'], inventory['bytes']), (2, 6))
        errors = '\n'.join(inventory['violations'])
        for value in ('link', 'fifo', '5', '1'):
            self.assertIn(value, errors)
        self.assertEqual(len(inventory['violations']), 4)
        self.assertTrue((outputs / 'link').is_symlink())
        self.assertTrue(stat.S_ISFIFO((outputs / 'fifo').lstat().st_mode))

    def test_limit_boundary_is_allowed(self):
        outputs = h.create_run_outputs(self.run)
        (outputs / 'one').write_bytes(b'1234')
        with mock.patch.object(h, 'OUTPUTS_MAX_BYTES', 4), mock.patch.object(h, 'OUTPUTS_MAX_FILES', 1):
            self.assertEqual(h.collect_outputs(self.run)['violations'], [])

    def test_execute_refusal_records_failure_without_starting_worker(self):
        outputs = h.create_run_outputs(self.run)
        (outputs / 'keep').write_text('keep')
        self.store.patch('job', policy_hash='policy', work_dir=str(self.base / 'tree'))
        self.store.patch_run(self.run['run_id'], sequence=2)
        with mock.patch.object(h, 'check_worker_home'), \
             mock.patch.object(h, 'policy_fingerprint', return_value='policy'), \
             mock.patch.object(h, 'preserve', return_value=[]), \
             mock.patch.object(h, 'run_guarded') as worker:
            h.execute(self.store, self.store.get('job'))
        worker.assert_not_called()
        self.assertEqual(self.store.get('job')['state'], 'failed')
        self.assertEqual(self.store.run(self.run['run_id'])['stop_reason'], 'preparation_or_storage_error')
        self.assertIn('생성 거부', self.store.run(self.run['run_id'])['error'])
        self.assertEqual((outputs / 'keep').read_text(), 'keep')
