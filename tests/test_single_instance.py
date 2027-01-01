# -*- coding: utf-8 -*-
"""Unit tests for the per-installation single-instance guard."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from common import single_instance


class MutexNameTests(unittest.TestCase):
    def test_deterministic_and_per_installation(self):
        first = single_instance.mutex_name(r"D:\Apps\MahjongCopilot")
        again = single_instance.mutex_name(r"D:\Apps\MahjongCopilot")
        other = single_instance.mutex_name(r"D:\Codes\MahjongCopilot")
        self.assertEqual(first, again)
        self.assertNotEqual(first, other)
        self.assertTrue(first.startswith(single_instance.MUTEX_PREFIX))
        self.assertLessEqual(len(first), 64)

    def test_windows_case_and_trailing_separator_are_normalized(self):
        if sys.platform != "win32":
            self.skipTest("Windows path semantics only")
        base = r"D:\Apps\MahjongCopilot"
        self.assertEqual(
            single_instance.mutex_name(base),
            single_instance.mutex_name(base.lower() + "\\"),
        )


@unittest.skipUnless(sys.platform == "win32", "Windows named mutex only")
class AcquireSingleInstanceTests(unittest.TestCase):
    def test_first_acquire_wins_and_second_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Avoid touching any real window/MessageBox when the second copy
            # is rejected inside this test process.
            original = single_instance.activate_existing_window
            calls = []
            single_instance.activate_existing_window = lambda: calls.append(1) or True
            try:
                self.assertTrue(single_instance.acquire_single_instance(tmp))
                self.assertFalse(single_instance.acquire_single_instance(tmp))
                self.assertEqual(len(calls), 1)
            finally:
                single_instance.activate_existing_window = original

    def test_distinct_installations_get_distinct_mutexes(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            self.assertTrue(single_instance.acquire_single_instance(first))
            self.assertTrue(single_instance.acquire_single_instance(second))


if __name__ == "__main__":
    unittest.main(verbosity=2)
