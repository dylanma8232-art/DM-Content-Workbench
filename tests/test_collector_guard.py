import unittest

import collector_guard


class GuardMatching(unittest.TestCase):
    def test_match(self):
        self.assertEqual(collector_guard.match_protected_viewer('Main Brand | @main_x', ['main_x']), 'main_x')
        self.assertIsNone(collector_guard.match_protected_viewer('burner_01', ['main_x']))
        self.assertIsNone(collector_guard.match_protected_viewer('', ['main_x']))

    def test_local_origin_only(self):
        with self.assertRaises(Exception):
            collector_guard.validated_local_origin('https://evil.example')
        self.assertEqual(collector_guard.validated_local_origin('http://127.0.0.1:8765/x'), 'http://127.0.0.1:8765')
