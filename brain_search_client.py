"""Unprivileged brain CLI. FIFO paths are local to one harness run."""
import fcntl
import json
import os
from pathlib import Path
import select
import sys
import time
import uuid


TIMEOUT = 60
POLL_INTERVAL = 0.1
MAX_RESPONSE = 128 * 1024  # The relay's 12,000 characters may each expand when JSON-escaped.
TIMEOUT_MESSAGE = 'brain 검색 중계 응답 시간 초과\n'


def lock_before(lock, deadline):
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            time.sleep(min(POLL_INTERVAL, remaining))


def exchange(reader, writer, request, identity, deadline):
    pending = b''
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 1, TIMEOUT_MESSAGE
        readable, writable, _ = select.select([reader], [writer] if request else [], [],
                                              min(POLL_INTERVAL, remaining))
        if writable:
            try:
                request = request[os.write(writer, request[:4096]):]
            except BlockingIOError:
                pass
        if not readable:
            continue
        try:
            pending += os.read(reader, 65536)
        except BlockingIOError:
            continue  # The relay may have drained the partial frame after select().
        while b'\n' in pending:
            line, pending = pending.split(b'\n', 1)
            try:
                result = json.loads(line)
            except (ValueError, RecursionError):
                continue  # A write timeout may terminate a partial frame.
            if isinstance(result, dict) and result.get('id') == identity:
                code, output = result.get('code'), result.get('output')
                if type(code) is int and isinstance(output, str):
                    return code, output
        if len(pending) > MAX_RESPONSE:
            return 1, 'brain 검색 중계 응답 크기 초과\n'


def main():
    folder = Path(sys.argv[1])
    identity = uuid.uuid4().hex
    request = json.dumps({'id': identity, 'argv': sys.argv[2:]}).encode() + b'\n'
    if len(request) > 16000:
        print('brain search 요청이 너무 큼', file=sys.stderr)
        return 2
    deadline = time.monotonic() + TIMEOUT
    code, output = 1, TIMEOUT_MESSAGE
    with open(folder / 'client.lock', 'a') as lock:
        if lock_before(lock, deadline):
            reader = os.open(folder / 'response', os.O_RDWR | os.O_NONBLOCK)
            try:
                writer = os.open(folder / 'request', os.O_RDWR | os.O_NONBLOCK)
                try:
                    # End any incomplete request left by a previous client.
                    code, output = exchange(reader, writer, b'\n' + request, identity, deadline)
                finally:
                    os.close(writer)
            finally:
                os.close(reader)
    print(output, end='', file=sys.stdout if code == 0 else sys.stderr)
    return code


if __name__ == '__main__':
    sys.exit(main())
