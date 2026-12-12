"""Inspect new bundle lines without copying local vocabulary into diagnostics."""
import base64
import bz2
import gzip
import hashlib
import io
import json
import lzma
import os
from pathlib import Path
import re
import stat
import tarfile
import zipfile
import zlib


CATEGORIES = ('record_id', 'personal_path', 'device', 'private_term', 'ai_tool')
DOCUMENTS = {'.md', '.rst', '.txt', '.adoc'}
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 10000
MAX_ARCHIVE_DEPTH = 3
PATTERNS = {
    # ASCII-only edges: Korean particles ("Codex가") are word characters, so \b misses them.
    'record_id': re.compile(r'(?<![A-Za-z0-9])(DEC|TSK|KNW)-[0-9]+'),
    'personal_path': re.compile(r'/Users/(?!Shared/)[^/\s]+/'),
    'device': re.compile(r'맥미니|맥북|Mac mini|MacBook', re.IGNORECASE),
    'ai_tool': re.compile(r'(?<![A-Za-z0-9])(?:Codex|Claude|Anthropic|OpenAI|GPT|gpt-[0-9]+|'
                          r'Opus|Sonnet|Haiku|Fable)(?![A-Za-z0-9])', re.IGNORECASE),
}


def exemptions(value, source):
    if not isinstance(value, list):
        raise ValueError('내용 검사 예외 형식 오류')
    result = []
    for item in value:
        if (not isinstance(item, dict) or set(item) != {'category', 'reason'} or
                item['category'] not in CATEGORIES or
                not isinstance(item['reason'], str) or not item['reason'].strip() or
                source == 'instruction' and item['category'] == 'private_term'):
            raise ValueError('내용 검사 예외 형식 오류')
        result.append(dict(source=source, category=item['category'], reason=item['reason']))
    return result


def lines(entry):
    if not entry or entry.get('kind') != 'file':
        return []
    data = base64.b64decode(entry['content'], validate=True)
    if b'\0' in data:
        return []
    try:
        return data.decode('utf-8').splitlines()
    except UnicodeDecodeError:
        return []


def inspect(job, bundle):
    result = dict(ok=False, violations=[], unchecked=[], exemptions=[], config_hash=None, error=None)
    try:
        path = Path(os.environ.get('HARNESS_CONTENT_RULES',
                                   '~/.config/codex-harness/content-rules.json')).expanduser()
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            config = {}
        else:
            result['config_hash'] = hashlib.sha256(raw).hexdigest()
            config = json.loads(raw)
        if not isinstance(config, dict) or set(config) - {'private_terms', 'devices', 'exempt'}:
            raise ValueError('설정 형식 오류')
        for key in ('private_terms', 'devices'):
            words = config.get(key, [])
            if not isinstance(words, list) or any(not isinstance(w, str) or not w.strip() for w in words):
                raise ValueError('설정 낱말 목록 형식 오류')
        local = config.get('exempt', {})
        if not isinstance(local, dict):
            raise ValueError('설정 예외 형식 오류')
        enabled_exemptions = []
        for target, items in local.items():
            if not Path(target).is_absolute():
                raise ValueError('설정 대상 경로 형식 오류')
            validated = exemptions(items, 'local')
            if os.path.normpath(target) == os.path.normpath(job['target_dir']):
                enabled_exemptions.extend(validated)
        enabled_exemptions.extend(exemptions(job.get('instruction', {}).get('content_exempt', []),
                                              'instruction'))
    except (OSError, ValueError, TypeError, RecursionError):
        # Parser and filesystem errors can contain private settings or paths.
        result['error'] = '내용 검사 설정 또는 예외 형식 오류'
        return result

    private = [re.compile(re.escape(word), re.IGNORECASE) for word in config.get('private_terms', [])]
    devices = [re.compile(re.escape(word), re.IGNORECASE) for word in config.get('devices', [])]
    def redact(value):
        for pattern in private:
            value = pattern.sub('[redacted]', value)
        return value

    result['exemptions'] = [dict(item, reason=redact(item['reason'])) for item in enabled_exemptions]
    disabled = {item['category'] for item in enabled_exemptions}

    def check_line(path, number, line):
        for category in CATEGORIES:
            if category in disabled or category == 'ai_tool' and Path(path).suffix.lower() not in DOCUMENTS:
                continue
            patterns = (private if category == 'private_term' else
                        [PATTERNS[category]] + (devices if category == 'device' else []))
            if any(pattern.search(line) for pattern in patterns):
                result['violations'].append(dict(path=redact(path), line=number, category=category))

    used_bytes = 0
    used_members = 0

    def unchecked(path, reason):
        result['unchecked'].append(dict(path=redact(path), reason=reason))

    def inspect_data(path, data, depth=0, before=()):
        nonlocal used_bytes, used_members
        lower = path.lower()
        archive_kind = next((suffix for suffix in
                            ('.tar.gz', '.tar.bz2', '.tar.xz', '.tgz', '.tar', '.zip', '.gz')
                            if lower.endswith(suffix)), None)
        if archive_kind is None:
            if b'\0' in data:
                unchecked(path, 'binary')
                return
            try:
                text = data.decode('utf-8')
            except UnicodeDecodeError:
                unchecked(path, 'not_utf8')
                return
            for number, line in enumerate(text.splitlines(), 1):
                if line not in before:
                    check_line(path, number, line)
            return
        if depth >= MAX_ARCHIVE_DEPTH:
            unchecked(path, 'archive_limit')
            return

        def read_member(member_path, stream, size=None, prepaid=False):
            nonlocal used_bytes
            remaining = size if prepaid else MAX_ARCHIVE_BYTES - used_bytes
            if size is not None and size > remaining:
                unchecked(member_path, 'archive_limit')
                return
            payload = stream.read(remaining + 1)
            if len(payload) > remaining:
                unchecked(member_path, 'archive_limit')
                used_bytes = MAX_ARCHIVE_BYTES
                return
            if not prepaid:
                used_bytes += len(payload)
            inspect_data(member_path, payload, depth + 1)

        try:
            if archive_kind == '.gz':
                used_members += 1
                if used_members > MAX_ARCHIVE_MEMBERS:
                    unchecked(path, 'archive_limit')
                    return
                with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                    read_member(path + '!' + Path(path).name[:-3], stream)
                return
            if archive_kind == '.zip':
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    for member in archive.infolist():
                        used_members += 1
                        if used_members > MAX_ARCHIVE_MEMBERS:
                            unchecked(path, 'archive_limit')
                            break
                        member_path = path + '!' + member.filename
                        if member.flag_bits & 1 or stat.S_ISLNK(member.external_attr >> 16):
                            unchecked(member_path, 'archive_error')
                        elif not member.is_dir():
                            try:
                                with archive.open(member) as stream:
                                    read_member(member_path, stream, member.file_size)
                            except (OSError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile,
                                    zlib.error, NotImplementedError):
                                unchecked(member_path, 'archive_error')
                return
            # Bound decompression before parsing tar headers, including metadata records.
            opener = {'.tar.gz': gzip.open, '.tgz': gzip.open,
                      '.tar.bz2': bz2.BZ2File, '.tar.xz': lzma.LZMAFile}.get(archive_kind)
            if opener:
                with opener(io.BytesIO(data)) as stream:
                    data = stream.read(MAX_ARCHIVE_BYTES - used_bytes + 1)
                if len(data) > MAX_ARCHIVE_BYTES - used_bytes:
                    unchecked(path, 'archive_limit')
                    return
                used_bytes += len(data)
            with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as archive:
                for member in archive:
                    used_members += 1
                    if used_members > MAX_ARCHIVE_MEMBERS:
                        unchecked(path, 'archive_limit')
                        break
                    member_path = path + '!' + member.name
                    if member.isfile():
                        with archive.extractfile(member) as stream:
                            read_member(member_path, stream, member.size,
                                        prepaid=bool(opener) and not member.issparse())
                    elif not member.isdir():
                        unchecked(member_path, 'archive_error')
        except (OSError, ValueError, RuntimeError, EOFError, tarfile.TarError,
                zipfile.BadZipFile, lzma.LZMAError, zlib.error, NotImplementedError):
            unchecked(path, 'archive_error')

    for entry in bundle['entries']:
        after = entry['after']
        if after is None:
            continue
        if entry['before'] is None:
            check_line(entry['path'], 0, entry['path'])
        if after.get('kind') == 'file':
            inspect_data(entry['path'], base64.b64decode(after['content'], validate=True),
                         before=set(lines(entry['before'])))
    result['ok'] = not result['violations']
    return result


def rejection(result):
    return result['error'] or '내용 검사 거부: ' + ', '.join(
        '{path}:{line}:{category}'.format(**item) for item in result['violations'])
