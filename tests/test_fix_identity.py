import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import harness as h


class FolderIdentityTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir='/private/tmp', prefix='harness-identity-')
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def test_temporary_folder_with_old_device_is_removed(self):
        path = self.root / 'codex-harness-12345678-worker'
        path.mkdir(mode=0o700)
        info = path.stat()
        record = dict(path=str(path), device=info.st_dev + 1, inode=info.st_ino, kind='worker')
        h.remove_run_tmp(record, '12345678abcdef')
        self.assertFalse(path.exists())

    def test_replaced_temporary_folder_is_kept(self):
        path = self.root / 'codex-harness-12345678-worker'
        path.mkdir(mode=0o700)
        record = h.tmp_identity(path)
        path.rename(self.root / 'original')
        path.mkdir(mode=0o700)
        with self.assertRaisesRegex(h.HarnessError, '^임시 폴더 식별 불일치$'):
            h.remove_run_tmp(record, '12345678abcdef')
        self.assertTrue(path.is_dir())

    def test_prepare_with_old_device_checks_the_original_target(self):
        info = self.root.stat()
        job = dict(instruction=dict(target_dir=str(self.root), read_scope=['.'], write_scope=[]),
                   target_identity=[info.st_dev + 1, info.st_ino])
        with mock.patch.object(h, 'snapshot', side_effect=StopIteration) as snapshot:
            with self.assertRaises(StopIteration):
                h.prepare(None, job)
        snapshot.assert_called_once_with(self.root, ['.'])

    def test_new_target_identity_distinguishes_a_different_volume(self):
        record = h.directory_identity(self.root)
        self.assertEqual(set(record), {'path', 'inode', 'volume_uuid'})
        self.assertEqual(record['path'], str(self.root))
        self.assertEqual(record['inode'], self.root.stat().st_ino)
        other_uuid = 'ff' * 16 if record['volume_uuid'] != 'ff' * 16 else 'ee' * 16
        job = dict(instruction=dict(target_dir=str(self.root)),
                   target_identity=dict(record, volume_uuid=other_uuid))
        with self.assertRaisesRegex(h.HarnessError, '^대상 디렉터리 교체 감지$') as exc:
            h.prepare(None, job)
        self.assertEqual(exc.exception.code, 4)

    def test_temporary_folder_replacement_between_checks_is_refused(self):
        path = self.root / 'codex-harness-12345678-worker'
        path.mkdir(mode=0o700)
        info = path.stat()
        record = dict(path=str(path), device=info.st_dev + 1, inode=info.st_ino)
        real_stat = os.stat

        def replace_at_final_stat(name, *args, **kwargs):
            if name == path.name and kwargs.get('dir_fd') is not None:
                path.rename(self.root / 'original')
                path.mkdir(mode=0o700)
            return real_stat(name, *args, **kwargs)

        with mock.patch.object(h.os, 'stat', side_effect=replace_at_final_stat):
            with self.assertRaisesRegex(h.HarnessError, '^임시 폴더 교체 감지$'):
                h.remove_run_tmp(record, '12345678abcdef')
        self.assertTrue(path.is_dir())
