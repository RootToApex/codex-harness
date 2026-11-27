import unittest

import harness as h


class CloseArgumentTests(unittest.TestCase):
    def test_superseded_requires_valid_successor_id(self):
        args = ['close', 'a' * 32, '--outcome', 'superseded',
                '--request-id', 'close-request', '--expect-revision', '1']
        for extra in ([], ['--successor'], ['--successor', 'incorrect'],
                      ['--successor', 'g' * 32]):
            with self.subTest(extra=extra):
                with self.assertRaises(h.HarnessError) as error:
                    h.parse_args(args + extra)
                self.assertEqual(error.exception.code, 2)
                self.assertIn('--successor <후속 작업 ID>', str(error.exception))
        self.assertEqual(h.parse_args(args + ['--successor', 'b' * 32]).successor, 'b' * 32)
