"""Inspect new bundle lines without copying local vocabulary into diagnostics."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re


CATEGORIES = ('record_id', 'personal_path', 'device', 'private_term', 'ai_tool')
DOCUMENTS = {'.md', '.rst', '.txt', '.adoc'}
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
    result = dict(ok=False, violations=[], exemptions=[], config_hash=None, error=None)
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
    for entry in bundle['entries']:
        before = set(lines(entry['before']))
        for number, line in enumerate(lines(entry['after']), 1):
            if line in before:
                continue
            for category in CATEGORIES:
                if category in disabled or category == 'ai_tool' and Path(entry['path']).suffix.lower() not in DOCUMENTS:
                    continue
                patterns = (private if category == 'private_term' else
                            [PATTERNS[category]] + (devices if category == 'device' else []))
                if any(pattern.search(line) for pattern in patterns):
                    result['violations'].append(dict(path=redact(entry['path']), line=number, category=category))
    result['ok'] = not result['violations']
    return result


def rejection(result):
    return result['error'] or '내용 검사 거부: ' + ', '.join(
        '{path}:{line}:{category}'.format(**item) for item in result['violations'])
