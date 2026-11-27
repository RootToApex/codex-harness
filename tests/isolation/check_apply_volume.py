#!/usr/bin/env python3
"""Offline real-volume probe: --state-volume must be a mounted repository path.

Example: create/attach a temporary APFS image under .test-tmp, run this probe,
then detach the image. It never creates or modifies an existing user repository.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tests.test_apply_v2 import ApplyV2Tests, entry
import harness as h


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--state-volume', required=True)
    args = parser.parse_args()
    volume = Path(args.state_volume).resolve()
    volume.relative_to(ROOT)
    fixture = ApplyV2Tests()
    fixture.setUp()
    try:
        fixture.store.db.close()
        with mock.patch.dict(os.environ, HARNESS_STATE_DIR=str(volume/'state')):
            fixture.store = h.Store()
        fixture.addCleanup(fixture.store.db.close)
        repo = fixture.base/'repo'; repo.mkdir()
        def git(*argv):
            return subprocess.check_output(['git','-C',str(repo),*argv], stderr=subprocess.STDOUT)
        git('init')
        git('-c','user.name=fixture','-c','user.email=fixture@example.invalid',
            'commit','--allow-empty','-m','fixture')
        target = fixture.base/'linked'
        git('worktree','add','--detach',str(target))
        fixture.target = target
        fixture.make_job([dict(path='a',before=entry('before'),after=entry('after'))])
        original = (target/'a').stat().st_ino
        assert volume.stat().st_dev != target.stat().st_dev
        assert not h.apply_v2.same_volume(fixture.store.root, target)
        result, code = fixture.apply()
        assert (code,result['state']) == (0,'applied'), result
        held = Path(result['apply_result']['held_root'])/'a'
        assert held.is_relative_to(target) if hasattr(held,'is_relative_to') else str(held).startswith(str(target)+'/')
        assert held.stat().st_ino == original
        exclude = subprocess.check_output(['git','-C',str(target),'rev-parse','--git-path','info/exclude'],text=True).strip()
        assert '.harness-held/' in Path(exclude).read_text()
        assert '.harness-held' not in subprocess.check_output(['git','-C',str(target),'status','--porcelain'],text=True)
        fixture.interrupted()
        result, code = fixture.recover('rollback')
        assert (code,result['state']) == (0,'review_ready'), result
        assert (target/'a').stat().st_ino == original
        print(json.dumps(dict(state_device=volume.stat().st_dev,target_device=target.stat().st_dev,
                              forward='applied',rollback='review_ready',original_inode_preserved=True,
                              linked_worktree_exclude=True)))
    finally:
        fixture.doCleanups()


if __name__ == '__main__':
    main()
