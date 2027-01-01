# -*- coding: utf-8 -*-
"""Unit tests for the Unity-canvas credential filling sequence."""
from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import mitm
from bot_manager import BotManager
from liqi import LiqiMethod, MsgType
from game.browser import GameBrowser


class _FakeKeyboard:
    def __init__(self, events):
        self.events = events

    def press(self, key):
        self.events.append(("key_press", key))

    def type(self, text, delay=None):
        self.events.append(("key_type", text, delay))

    def insert_text(self, text):
        self.events.append(("insert_text", text))


class _FakeCanvas:
    def __init__(self, events):
        self.events = events

    def click(self, position=None):
        self.events.append(("click", position["x"], position["y"]))


class _FakePage:
    def __init__(self):
        self.events = []
        self.keyboard = _FakeKeyboard(self.events)
        self.canvas = _FakeCanvas(self.events)

    def evaluate(self, _script):
        return {"x": 0.0, "y": 0.0, "w": 1280.0, "h": 720.0}

    def locator(self, selector):
        assert selector == "#unity-canvas"
        return self.canvas

    def bring_to_front(self):
        self.events.append(("bring_to_front",))

    def wait_for_timeout(self, ms):
        self.events.append(("wait", ms))


class CanvasLoginTests(unittest.TestCase):
    def test_clears_fields_and_types_character_by_character(self):
        page = _FakePage()
        browser = SimpleNamespace(_auto_login_status={"state": "attempting"})
        account = "user@example.com"
        password = "ab123456"
        GameBrowser._perform_canvas_login(browser, {"account": account, "password": password}, page)
        events = page.events
        # No bulk insert_text: both fields must use per-character key events.
        self.assertNotIn("insert_text", [e[0] for e in events])
        types = [e for e in events if e[0] == "key_type"]
        self.assertEqual([t[1] for t in types], [account, password])
        self.assertTrue(all(isinstance(t[2], int) and t[2] > 0 for t in types))

        # Each field is clicked, then cleared with Ctrl+A + Backspace before typing.
        clicks = [i for i, e in enumerate(events) if e[0] == "click"]
        self.assertEqual(len(clicks), 3)  # account, password, submit
        for idx, text in zip(clicks[:2], [account, password]):
            seq = events[idx:idx + 12]
            kinds = [e[0] for e in seq]
            self.assertIn("key_press", kinds)
            self.assertIn("key_type", kinds)
            first_press = kinds.index("key_press")
            type_at = kinds.index("key_type")
            self.assertLess(first_press, type_at)
            presses = [e[1] for e in seq[first_press:type_at] if e[0] == "key_press"]
            self.assertEqual(presses, ["Control+A", "Backspace"])
            self.assertEqual(seq[type_at][1], text)
        # Password field is below account field, submit button below both.
        self.assertGreater(clicks[1], clicks[0])
        self.assertGreater(clicks[2], clicks[1])
        self.assertGreater(events[clicks[2]][2], events[clicks[1]][2])

    def test_missing_canvas_falls_back_to_manual(self):
        class _EmptyPage(_FakePage):
            def evaluate(self, _script):
                return None

        browser = SimpleNamespace(_auto_login_status={"state": "attempting"})
        page = _EmptyPage()
        GameBrowser._perform_canvas_login(browser, {"account": "a", "password": "b"}, page)
        self.assertEqual(browser._auto_login_status["state"], "fallback_manual")


class PasswordLoginLobbyNotificationTests(unittest.TestCase):
    def _manager(self, liqimsg):
        manager = BotManager.__new__(BotManager)
        manager.lobby_flow_id = None
        manager.game_flow_id = None
        manager.liqi_parser = MagicMock()
        manager.liqi_parser.parse.return_value = liqimsg
        manager.game_result_tracker = MagicMock()
        manager.automation = MagicMock()
        manager._record_lobby_login_profile = MagicMock()
        return manager

    def _message(self, data):
        return {
            "type": MsgType.RES,
            "method": LiqiMethod.login,
            "data": data,
        }

    def test_successful_password_login_notifies_automation(self):
        manager = self._manager(self._message({
            "account_id": 123456,
            "account": {"nickname": "tester"},
        }))
        msg = SimpleNamespace(type=mitm.WsType.MESSAGE, content=b"payload", flow_id="pw-lobby")
        manager._process_msg(msg)
        self.assertEqual(manager.lobby_flow_id, "pw-lobby")
        manager.automation.on_lobby_login.assert_called_once()
        manager._record_lobby_login_profile.assert_called_once()

    def test_rejected_password_login_does_not_notify_automation(self):
        manager = self._manager(self._message({
            "error": {"code": 1, "message": "wrong password"},
        }))
        msg = SimpleNamespace(type=mitm.WsType.MESSAGE, content=b"payload", flow_id="pw-lobby")
        manager._process_msg(msg)
        self.assertIsNone(manager.lobby_flow_id)
        manager.automation.on_lobby_login.assert_not_called()
        manager._record_lobby_login_profile.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
