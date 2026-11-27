#!/usr/bin/env python3
"""Hub PreToolUse(Bash) guard; never reads settings, DBs or protected documents."""
import json
import os
import re
import shlex
import sys

REASON = '기록 직접 조회는 막습니다. brain search 또는 recall 을 쓰거나 일꾼에게 맡기라.'


def substitutions(command):
    """Extract executable substitutions, ignoring single-quoted literal text."""
    quote, i = None, 0
    while i < len(command):
        c = command[i]
        if c == '\\' and quote != "'":
            i += 2
            continue
        if c in "\"'" and (quote is None or quote == c):
            quote = c if quote is None else None
        if quote != "'" and command.startswith('$(', i):
            start, depth = i + 2, 1
            i += 2
            while i < len(command) and depth:
                depth += (command[i] == '(') - (command[i] == ')')
                i += 1
            yield command[start:i - 1]
            continue
        if quote != "'" and c == '`':
            end = command.find('`', i + 1)
            if end >= 0:
                yield command[i + 1:end]
                i = end + 1
                continue
        i += 1


def segment_blocked(tokens):
    while tokens and (re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', tokens[0]) or
                      os.path.basename(tokens[0]) in ('env', 'command', 'builtin', 'sudo', 'xargs') or
                      tokens[0].startswith('-')):
        tokens = tokens[1:]
    if not tokens:
        return False
    executable, args = os.path.basename(tokens[0]), tokens[1:]
    if executable in ('bash', 'sh', 'zsh'):
        for i, arg in enumerate(args[:-1]):
            if arg.startswith('-') and 'c' in arg:
                return blocked(args[i + 1])
    if executable in ('brain', 'recall', 'rec', 'brain-rec'):
        return False
    paths = [arg.replace('${HOME}', '~').replace('$HOME', '~') for arg in args]
    if executable == 'sqlite3':
        return any(re.search(r'(?:^|/)\.local/state/brain/record\.db(?:$|[?\s/])', p) for p in paths)
    if executable in ('rg', 'grep'):
        return any(re.search(r'(?:^|/)Documents/handoff(?:/|$)|(?:^|/)\.claude/projects/[^/]+/memory(?:/|$)', p)
                   for p in paths)
    return False


def blocked(command):
    if any(blocked(sub) for sub in substitutions(command)):
        return True
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|()<>\n')
        lexer.whitespace = ' \t\r'
        lexer.whitespace_split = True
        tokens, segments = [], []
        for token in lexer:
            if token and all(c in ';&|()<>\n' for c in token):
                segments.append(tokens)
                tokens = []
            else:
                tokens.append(token)
        segments.append(tokens)
        return any(segment_blocked(segment) for segment in segments)
    except ValueError:
        return True


def main(stdin=None, stdout=None):
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    try:
        event = json.load(stdin)
        deny = event.get('tool_name') == 'Bash' and blocked(event['tool_input']['command'])
    except (ValueError, KeyError, TypeError, AttributeError):
        deny = True
    if deny:
        json.dump({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                  'permissionDecision': 'deny', 'permissionDecisionReason': REASON}}, stdout, ensure_ascii=False)
        stdout.write('\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
