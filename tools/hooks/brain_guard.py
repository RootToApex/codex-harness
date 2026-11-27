#!/usr/bin/env python3
"""Hub PreToolUse(Bash) guard; never reads settings, DBs or protected documents."""
import json
import os
import re
import shlex
import sys

REASON = '기록 직접 조회는 막습니다. brain search 또는 recall 을 쓰거나 일꾼에게 맡기라.'
RECORD_PATH = r'\.local/state/brain/record\.db'
RECORD_ARG = re.compile(r'(?:^|/)' + RECORD_PATH + r'(?:$|[?\s/])')
HISTORY_ARG = re.compile(r'(?:^|/)(?:Documents/handoff|\.claude/projects/[^/]+/memory)(?:/|$)')
UNPARSED_PATH = re.compile(
    r'''(?<![^/\s'"=])(?:''' + RECORD_PATH +
    r'''|Documents/handoff|\.claude/projects/[^/\n]+/memory)(?=$|[/\s'"?;&|()<>`])''')
SHELL_QUOTED = r"'[^']*'" r'|"(?:\\[\s\S]|[^"\\])*"'
HEREDOC_TOKENS = re.compile(
    r'\\[\s\S]|' + SHELL_QUOTED + r'''|(?<![^\s;&|()<>])#[^\n]*|<<<|'''
    r'''<<(-?)[ \t]*((?:\\[^\n]|''' + SHELL_QUOTED + r'''|[^\\'" \t\r\n;&|()<>])+)|\n''')


def without_heredoc_bodies(command):
    """Skip heredoc lines in delimiter order, leaving shell command lines intact."""
    delimiters, parts = [], []
    start = pos = 0
    while match := HEREDOC_TOKENS.search(command, pos):
        pos = match.end()
        if match[2] is not None:
            delimiters.append((shlex.split(match[2])[0], bool(match[1])))
        elif match[0].startswith('#'):
            parts.append(command[start:match.start()])
            start = pos  # Keep the newline that shlex would consume with the comment.
        elif match[0] == '\n' and delimiters:
            header_end = pos
            for delimiter, strip_tabs in delimiters:
                while pos < len(command):
                    end = command.find('\n', pos)
                    if end < 0:
                        end = len(command)
                    line = command[pos:end]
                    pos = end + 1
                    if (line.lstrip('\t') if strip_tabs else line) == delimiter:
                        break
                else:
                    return ''.join(parts) + command[start:]
            parts.append(command[start:header_end])
            start = pos
            delimiters.clear()
    return ''.join(parts) + command[start:]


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
    if executable == 'sqlite3':
        protected = RECORD_ARG
    elif executable in ('rg', 'grep'):
        protected = HISTORY_ARG
    else:
        return False
    return any(protected.search(arg.replace('${HOME}', '~').replace('$HOME', '~')) for arg in args)


def blocked(command):
    try:
        if '<<' in command:
            command = without_heredoc_bodies(command)
        if any(blocked(sub) for sub in substitutions(command)):
            return True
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
        return UNPARSED_PATH.search(command) is not None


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
