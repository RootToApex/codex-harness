"""Unprivileged brain CLI. FIFO paths are local to one harness run."""
import fcntl
import json
import os
from pathlib import Path
import select
import sys
import time
import uuid


def main():
    folder = Path(sys.argv[1])
    request = json.dumps({'id': uuid.uuid4().hex, 'argv': sys.argv[2:]}).encode() + b'\n'
    if len(request) > 16000:
        print('brain search 요청이 너무 큼', file=sys.stderr)
        return 2
    identity = json.loads(request)['id']
    with open(folder / 'client.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        reader = os.open(folder / 'response', os.O_RDWR | os.O_NONBLOCK)
        writer = os.open(folder / 'request', os.O_RDWR | os.O_NONBLOCK)
        try:
            pending = b''
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if request and select.select([], [writer], [], 0.1)[1]:
                    request = request[os.write(writer, request[:4096]):]
                if select.select([reader], [], [], 0.1)[0]:
                    pending += os.read(reader, 65536)
                    while b'\n' in pending:
                        line, pending = pending.split(b'\n', 1)
                        try:
                            result = json.loads(line)
                        except (ValueError, UnicodeError):
                            continue  # A write timeout may terminate a partial frame.
                        if result['id'] == identity:
                            print(result['output'], end='', file=sys.stdout if result['code'] == 0 else sys.stderr)
                            return result['code']
                    if len(pending) > 65536:
                        raise ValueError('응답 크기 초과')
            print('brain 검색 중계 응답 시간 초과', file=sys.stderr)
            return 1
        finally:
            os.close(reader)
            os.close(writer)


if __name__ == '__main__':
    sys.exit(main())
