import unittest
from unittest import mock

import coalition


class ForeignHostTests(unittest.TestCase):
    def test_host_and_boot_both_differ_for_foreign_record(self):
        with mock.patch.object(coalition, 'host', return_value='this-host'), \
                mock.patch.object(coalition.lc, 'boot_id', return_value='this-boot'):
            for host, boot, expected in (
                    ('old-host', 'old-boot', True),
                    ('old-host', 'this-boot', False),
                    ('this-host', 'old-boot', False),
                    ('this-host', 'this-boot', False),
                    ('old-host', None, False),
                    (None, 'old-boot', False)):
                with self.subTest(host=host, boot=boot):
                    self.assertIs(coalition.foreign(dict(host=host, boot=boot)), expected)
