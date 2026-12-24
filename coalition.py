"""macOS launchd coalition identity and collection. No process-group fallback."""
import ctypes
import errno
import os
import signal
import socket
import subprocess
import sys
import time

import lifecycle as lc


def host():
    return socket.gethostname()


def coalition_id(pid):
    if sys.platform != 'darwin':
        raise OSError('macOS coalition required')
    lib = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
    # Apple XNU bsd/sys/proc_info_private.h: 2 IDs + 3 reserved uint64_t.
    buf = (ctypes.c_uint64 * 5)()
    size = lib.proc_pidinfo(int(pid), 20, 0, ctypes.byref(buf), ctypes.sizeof(buf))
    if size != ctypes.sizeof(buf):
        error = ctypes.get_errno()
        if error == errno.ESRCH:
            return None
        raise OSError(error, 'PROC_PIDCOALITIONINFO: %s' % pid)
    return int(buf[1])  # jetsam coalition, the launchd job's descendant container


def identity(pid, label):
    cid = coalition_id(pid)
    if not cid:
        raise OSError('coalition identity unavailable')
    return dict(host=host(), boot=lc.boot_id(), coalition=cid, label=label)


def current(record):
    # A boot session identifies the machine even after its hostname changes.
    same_boot = record['boot'] == lc.boot_id()
    if not same_boot and record['host'] != host():
        raise OSError('foreign-host coalition')
    return same_boot


def foreign(record):
    recorded_host, recorded_boot = record.get('host'), record.get('boot')
    # A hostname can change while its processes and boot session are still live.
    return bool(recorded_host and recorded_boot and
                recorded_host != host() and recorded_boot != lc.boot_id())


def pids():
    lib = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
    count = lib.proc_listallpids(None, 0)
    if count <= 0:
        raise OSError('proc_listallpids')
    while True:
        buf = (ctypes.c_int * (count + 256))()
        size = lib.proc_listallpids(buf, ctypes.sizeof(buf))
        if size <= 0:
            raise OSError('proc_listallpids')
        if size < len(buf):
            return [pid for pid in buf[:size] if pid > 0]
        count = size + 256


def members(record):
    if not current(record):
        return []
    found = []
    for pid in pids():
        try:
            if coalition_id(pid) == record['coalition']:
                # Ignore zombies: the kernel/launchd, not a signal, reaps them.
                lib = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
                info = ctypes.create_string_buffer(136)
                if lib.proc_pidinfo(pid, 3, 0, info, 136) == 136 and ctypes.c_uint32.from_buffer(info, 4).value == 5:
                    continue
                found.append(pid)
        except ProcessLookupError:
            continue
    return found


def launchctl(*args, timeout=4):
    return subprocess.run(['/bin/launchctl', *args], capture_output=True, text=True, timeout=timeout)


def signal_members(record, sig, exclude=()):
    for pid in members(record):
        if pid in exclude:
            continue
        # Recheck coalition after enumeration; never trust a recycled PID.
        try:
            if current(record) and coalition_id(pid) == record['coalition']:
                os.kill(pid, sig)
        except ProcessLookupError:
            pass


def reap(record, phase, timeout=4):
    """Outside collector: TERM this cycle, KILL next, remove label only after zero."""
    if not current(record):
        return True
    remaining = members(record)
    if os.getpid() in remaining:
        raise OSError('collector must be outside target coalition')
    if remaining:
        signal_members(record, signal.SIGTERM if phase == 'term' else signal.SIGKILL)
        return False
    result = launchctl('remove', record['label'], timeout=timeout)
    if result.returncode and 'Could not find' not in result.stderr and result.returncode not in (3, 113):
        raise OSError('launchctl remove: ' + result.stderr)
    return not members(record)


def guard_reap(record, supervisor, grace=2):
    """Inside watchdog: exclude self and supervisor, including during KILL."""
    exclude = {os.getpid(), supervisor}
    signal_members(record, signal.SIGTERM, exclude)
    if any(pid not in exclude for pid in members(record)):
        time.sleep(grace)
    signal_members(record, signal.SIGKILL, exclude)
    deadline = time.monotonic() + 1
    while any(pid not in exclude for pid in members(record)):
        if time.monotonic() >= deadline:
            raise OSError('coalition descendants remain after SIGKILL')
        time.sleep(0.01)
