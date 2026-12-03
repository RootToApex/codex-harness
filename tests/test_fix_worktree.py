"""Worktree release against real Git registrations."""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

import harness as h


class WorktreeReleaseTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / '.harness-tmp'
        scratch.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(prefix='fix-worktree-', dir=scratch)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(self.root / 'state'))
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        h.git(self.repo, 'init', '-q')
        h.git(self.repo, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
              'commit', '--allow-empty', '-m', 'fixture')
        self.tree = self.add_worktree('tree')

    def add_worktree(self, name):
        path = self.root / name
        h.git(self.repo, 'worktree', 'add', '--detach', '--no-checkout', str(path), 'HEAD')
        return path

    def registered(self, path):
        result = h.git(self.repo, 'worktree', 'list', '--porcelain', '-z')
        return b'worktree ' + os.fsencode(path) in result.stdout.split(b'\0')

    def release(self):
        h._reconciler.release_worktree({}, dict(path=str(self.tree), git_root=str(self.repo)))

    def test_missing_git_file_leaves_residue_for_workspace_cleanup(self):
        (self.tree / '.git').unlink()
        (self.tree / 'residue').write_text('leftover')
        self.assertTrue(self.registered(self.tree))

        self.release()
        self.release()

        self.assertFalse(self.registered(self.tree))
        self.assertEqual((self.tree / 'residue').read_text(), 'leftover')

    def test_missing_folder_releases_registration(self):
        shutil.rmtree(self.tree)
        self.assertTrue(self.registered(self.tree))

        self.release()

        self.assertFalse(self.registered(self.tree))

    def test_healthy_worktree_uses_git_remove(self):
        with mock.patch.object(h, 'git', wraps=h.git) as git:
            self.release()

        git.assert_any_call(self.repo, 'worktree', 'remove', '--force', '--force', str(self.tree))
        self.assertFalse(self.registered(self.tree))
        self.assertFalse(self.tree.exists())

    def test_removed_repository_git_directory_preserves_residue(self):
        shutil.rmtree(self.repo / '.git')
        (self.tree / 'residue').write_text('leftover')

        with mock.patch.object(h, 'git') as git:
            self.release()

        git.assert_not_called()
        self.assertEqual((self.tree / 'residue').read_text(), 'leftover')

    def test_dangling_repository_git_link_is_not_treated_as_absent(self):
        shutil.rmtree(self.repo / '.git')
        (self.repo / '.git').symlink_to(self.root / 'missing-git')

        # 상위 폴더가 git 저장소여도 결과가 같도록 git 호출 여부로 확인한다.
        with mock.patch.object(h, 'git', side_effect=h.HarnessError('git 실패')) as git:
            with self.assertRaises(h.HarnessError):
                self.release()

        git.assert_called()
        self.assertTrue(self.tree.is_dir())
        self.assertTrue((self.repo / '.git').is_symlink())

    def test_similarly_named_stale_registration_is_preserved(self):
        other = self.add_worktree('tree-other')
        (self.tree / '.git').unlink()
        (other / '.git').unlink()

        self.release()

        self.assertFalse(self.registered(self.tree))
        self.assertTrue(self.registered(other))
        self.assertTrue(other.is_dir())

    def test_symlinked_registration_is_preserved(self):
        worktrees = self.repo / '.git' / 'worktrees'
        outside = self.root / 'outside-registration'
        shutil.copytree(worktrees / 'tree', outside)
        alias = worktrees / 'alias'
        alias.symlink_to(outside, target_is_directory=True)
        (self.tree / '.git').unlink()

        self.release()

        self.assertFalse((worktrees / 'tree').exists())
        self.assertTrue(alias.is_symlink())
        self.assertTrue((outside / 'gitdir').is_file())
