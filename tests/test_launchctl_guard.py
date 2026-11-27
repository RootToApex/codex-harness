import unittest
from unittest import mock

import harness as h
from tests import launchctl_fixture


class LaunchctlGuardTests(unittest.TestCase):
    def test_real_launchctl_is_blocked_when_the_double_is_removed(self):
        with mock.patch.object(h.coalition, 'launchctl', launchctl_fixture.real_launchctl):
            with self.assertRaisesRegex(launchctl_fixture.RealLaunchctlAttempt, 'launchctl'):
                h.wake_reconciler()
