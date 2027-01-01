# -*- coding: utf-8 -*-
"""MITM health must only gate gameplay when MITM is actually the transport."""
from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot_manager import BotManager
from common import utils


class _FakeAutomation:
    def __init__(self):
        self.retry_calls = 0
        self.lobby_calls = 0

    def automate_retry_pending(self, _game_state):
        self.retry_calls += 1

    def decide_lobby_action(self):
        self.lobby_calls += 1


def _make_manager(ws_capture="playwright", mitm_running=False,
                  chrome_ext=False, proxinject=False):
    bm = BotManager.__new__(BotManager)
    bm.st = SimpleNamespace(
        browser_ws_capture=ws_capture,
        enable_chrome_ext=chrome_ext,
        enable_proxinject=proxinject,
    )
    bm.mitm_server = SimpleNamespace(is_running=lambda: mitm_running)
    bm.browser = None
    bm.game_state = None
    bm.game_exception = None
    bm.automation = _FakeAutomation()
    bm._check_quick_stop = lambda: None
    return bm


class MitmErrorGateTests(unittest.TestCase):
    def test_direct_capture_dead_mitm_is_not_a_game_error(self):
        bm = _make_manager(ws_capture="playwright", mitm_running=False)
        bm._loop_post_msg()
        self.assertIsNone(bm.game_exception)
        self.assertFalse(bm._mitm_transport_required())
        self.assertEqual(bm.automation.lobby_calls, 1)

    def test_direct_capture_clears_stale_mitm_error(self):
        bm = _make_manager(ws_capture="playwright", mitm_running=False)
        bm.game_exception = utils.MITMException("MITM server stopped")
        bm._loop_post_msg()
        self.assertIsNone(bm.game_exception)
        self.assertEqual(bm.automation.lobby_calls, 1)

    def test_direct_capture_keeps_unrelated_game_error(self):
        bm = _make_manager(ws_capture="playwright", mitm_running=False)
        real_error = RuntimeError("bot failed")
        bm.game_exception = real_error
        bm._loop_post_msg()
        self.assertIs(bm.game_exception, real_error)
        self.assertEqual(bm.automation.lobby_calls, 0)
        self.assertEqual(bm.automation.retry_calls, 1)

    def test_mitm_mode_reports_dead_mitm_as_game_error(self):
        bm = _make_manager(ws_capture="mitm", mitm_running=False)
        bm._loop_post_msg()
        self.assertIsInstance(bm.game_exception, utils.MITMException)
        self.assertTrue(bm._mitm_transport_required())
        self.assertEqual(bm.automation.lobby_calls, 0)

    def test_mitm_mode_clears_error_once_server_is_running(self):
        bm = _make_manager(ws_capture="mitm", mitm_running=True)
        bm.game_exception = utils.MITMException("MITM server stopped")
        bm._loop_post_msg()
        self.assertIsNone(bm.game_exception)
        self.assertEqual(bm.automation.lobby_calls, 1)

    def test_chrome_extension_mode_still_requires_mitm(self):
        bm = _make_manager(ws_capture="playwright", mitm_running=False, chrome_ext=True)
        bm._loop_post_msg()
        self.assertIsInstance(bm.game_exception, utils.MITMException)

    def test_proxy_injection_mode_still_requires_mitm(self):
        bm = _make_manager(ws_capture="playwright", mitm_running=False, proxinject=True)
        bm._loop_post_msg()
        self.assertIsInstance(bm.game_exception, utils.MITMException)


if __name__ == "__main__":
    unittest.main(verbosity=2)
