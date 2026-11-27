#!/usr/bin/env python3
"""Prepare an isolated worker home. Update AGENTS.md only with explicit --update."""
import argparse
import difflib
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def plan(home, auth_source, update=False):
    if home.is_symlink():
        raise ValueError('일꾼 홈 루트는 심볼릭 링크일 수 없습니다')
    if home.exists() and not home.is_dir():
        raise ValueError('일꾼 홈 루트는 디렉터리여야 합니다')
    actions = []
    for name in ('config.toml', 'AGENTS.md', 'auth.json'):
        target = home / name
        desired = str(auth_source) if name == 'auth.json' else (ROOT / 'worker_home' / name).read_text()
        exists = os.path.lexists(target)
        item = {'path': str(target), 'kind': 'symlink' if name == 'auth.json' else 'file'}
        if exists:
            if target.is_symlink():
                current = os.readlink(target)
            elif name == 'auth.json':
                current = None  # Never read/print existing credentials.
            elif target.is_file():
                try:
                    current = target.read_text()
                except (OSError, UnicodeError):
                    if name != 'config.toml':
                        raise
                    current = None
            else:
                current = None
            match = (current == desired and target.is_symlink() == (name == 'auth.json'))
            item['action'] = 'unchanged' if match else 'conflict'
            if not match and name == 'config.toml':
                item.update(action='warning', difference='실행 시 로드되지 않는 설정이 템플릿과 다름; 기존 경로 유지')
            elif update and name == 'AGENTS.md' and target.is_file() and not target.is_symlink() and not match:
                item.update(action='update', content=desired)
            if not match and name != 'config.toml':
                if name != 'auth.json' and isinstance(current, str):
                    item['diff'] = ''.join(difflib.unified_diff(current.splitlines(True), desired.splitlines(True), fromfile='existing', tofile='template'))
                else:
                    item['difference'] = '기존 경로 형식/링크 대상이 다름; 인증 내용은 읽지 않음'
        else:
            item['action'] = 'create'
            item['target' if name == 'auth.json' else 'content'] = desired
        actions.append(item)
    return actions


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('home', nargs='?', default='~/.codex-worker')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--update', action='store_true')
    args = parser.parse_args(argv)
    home = Path(args.home).expanduser().absolute()
    auth = Path.home() / '.codex/auth.json'
    try:
        actions = plan(home, auth, args.update)
    except ValueError as exc:
        parser.error(str(exc))
    if not args.dry_run:
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        for item in actions:
            if item['action'] == 'update':
                from harness import atomic_bytes
                atomic_bytes(item['path'], item['content'].encode())
                continue
            if item['action'] != 'create':
                continue
            try:
                if item['kind'] == 'symlink':
                    os.symlink(str(auth), item['path'])
                else:
                    fd = os.open(item['path'], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, 'w') as out:
                        out.write(item['content'])
            except FileExistsError:
                item['action'] = 'warning' if Path(item['path']).name == 'config.toml' else 'conflict'
                item['difference'] = '계획 뒤 경로가 생김; 덮어쓰지 않음'
    print(json.dumps({'home': str(home), 'dry_run': args.dry_run, 'actions': actions}, ensure_ascii=False, indent=2))
    return 1 if any(item['action'] == 'conflict' for item in actions) else 0


if __name__ == '__main__':
    raise SystemExit(main())
