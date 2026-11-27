"""Offline launchd defaults and a guard at the Python process boundary."""
import os
import subprocess
import sys

import coalition


class RealLaunchctlAttempt(BaseException):
    """Escape the harness's operational error handling and fail the test."""


def forbid_launchctl(event, args):
    if event in ('subprocess.Popen', 'os.exec', 'os.posix_spawn'):
        executable = os.fsdecode(args[0])
        if os.path.basename(executable) == 'launchctl':
            raise RealLaunchctlAttempt(executable)


def offline_launchctl(*args, timeout=4):
    if args == ('list',):
        return subprocess.CompletedProcess(args, 0, 'PID\tStatus\tLabel\n', '')
    if args == ('kickstart', 'gui/%d/com.codex-harness.reconcile' % os.getuid()):
        return subprocess.CompletedProcess(args, 0, '', '')
    raise AssertionError('launchctl fixture required for %r' % (args,))


real_launchctl = coalition.launchctl
sys.addaudithook(forbid_launchctl)
coalition.launchctl = offline_launchctl
