"""Unit tests for the proxy-less Playwright WebSocket capture adapter."""

import os
import sys
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from common.ws_bus import WSMessage, WsType
from common.settings import BROWSER_WS_CAPTURE_MODES
from game.browser import GameBrowser
from bot_manager import BotManager


class FakeWebSocket:
    def __init__(self, url):
        self.url = url
        self.handlers = {}

    def on(self, name, callback):
        self.handlers[name] = callback

    def emit(self, name, *args):
        callback = self.handlers.get(name)
        if callback is not None:
            return callback(*args)


class DirectWebSocketCaptureTests(unittest.TestCase):
    def setUp(self):
        self.browser = GameBrowser(1280, 720)
        self.browser._reset_ws_stats(True)
        self.browser._ws_direct_capture = True

    def tearDown(self):
        self.browser._ws_direct_capture = False

    def _drain(self):
        out = []
        while True:
            msg = self.browser.get_ws_message()
            if msg is None:
                return out
            out.append(msg)

    def test_binary_and_text_frames_flow_through_shared_message_type(self):
        ws = FakeWebSocket("wss://route-5.maj-soul.com/gateway")
        self.browser._on_direct_websocket(ws)
        binary = b"\x02\x01\x00\x0a\x03\xff\x00\x7f"
        ws.emit("framesent", binary)
        ws.emit("framereceived", b"\x03\x01\x00\x0a\x00")
        ws.emit("framereceived", "plain-text")
        events = self._drain()
        self.assertEqual([e.type for e in events],
                         [WsType.START, WsType.MESSAGE, WsType.MESSAGE, WsType.MESSAGE])
        self.assertIsInstance(events[0], WSMessage)
        flow_id = events[0].flow_id
        self.assertTrue(flow_id.startswith("pw-"))
        self.assertTrue(all(e.flow_id == flow_id for e in events))
        self.assertEqual(events[1].content, binary)
        self.assertEqual(events[2].content, b"\x03\x01\x00\x0a\x00")
        self.assertEqual(events[3].content, b"plain-text")
        self.assertEqual([type(e.content) for e in events[1:]], [bytes, bytes, bytes])
        stats = self.browser.get_ws_capture_stats()
        self.assertEqual(stats["started"], 1)
        self.assertEqual(stats["sent_frames"], 1)
        self.assertEqual(stats["recv_frames"], 2)
        self.assertEqual(stats["sent_bytes"], len(binary))
        self.assertEqual(stats["recv_bytes"], 5 + len("plain-text"))
        self.assertEqual(stats["open_flows"], 1)

    def test_close_emits_one_end_and_distinct_flows_get_distinct_ids(self):
        first = FakeWebSocket("wss://route-5.maj-soul.com/gateway")
        second = FakeWebSocket("wss://route-3.maj-soul.com:8443/gateway")
        self.browser._on_direct_websocket(first)
        self.browser._on_direct_websocket(second)
        first.emit("close")
        first.emit("close")  # duplicate callback must not emit a second END
        second.emit("framereceived", b"ok")
        second.emit("close")
        events = self._drain()
        self.assertEqual([e.type for e in events],
                         [WsType.START, WsType.START, WsType.END, WsType.MESSAGE, WsType.END])
        self.assertNotEqual(events[0].flow_id, events[1].flow_id)
        self.assertEqual(events[2].flow_id, events[0].flow_id)
        self.assertEqual(events[4].flow_id, events[1].flow_id)
        stats = self.browser.get_ws_capture_stats()
        self.assertEqual(stats["started"], 2)
        self.assertEqual(stats["ended"], 2)
        self.assertEqual(stats["open_flows"], 0)

    def test_disabled_adapter_ignores_late_callbacks(self):
        ws = FakeWebSocket("wss://route-5.maj-soul.com/gateway")
        self.browser._ws_direct_capture = False
        self.browser._on_direct_websocket(ws)
        self.assertEqual(self._drain(), [])
        self.assertEqual(self.browser.get_ws_capture_stats()["started"], 0)

    def test_stop_ignores_frames_and_close_after_disarm(self):
        ws = FakeWebSocket("wss://route-5.maj-soul.com/gateway")
        self.browser._on_direct_websocket(ws)
        self.assertEqual(len(self._drain()), 1)  # START
        self.browser._ws_direct_capture = False
        ws.emit("framereceived", b"late")
        ws.emit("close")
        self.assertEqual(self._drain(), [])

    def test_capture_mode_selection_and_fallbacks(self):
        bm = BotManager.__new__(BotManager)
        bm.st = SimpleNamespace(browser_ws_capture="playwright",
                                enable_chrome_ext=False, enable_proxinject=False)
        self.assertTrue(bm._direct_ws_capture_enabled())
        bm.st.browser_ws_capture = "mitm"
        self.assertFalse(bm._direct_ws_capture_enabled())
        bm.st.browser_ws_capture = "playwright"
        bm.st.enable_chrome_ext = True
        self.assertFalse(bm._direct_ws_capture_enabled())
        bm.st.enable_chrome_ext = False
        bm.st.enable_proxinject = True
        self.assertFalse(bm._direct_ws_capture_enabled())

    def test_settings_and_ui_expose_rollback_mode(self):
        html = open(os.path.join(ROOT, "gui", "web", "index.html"),
                    encoding="utf-8").read()
        self.assertIn('id="s-ws-capture"', html)
        self.assertIn('browser_ws_capture: document.getElementById(\'s-ws-capture\').value', html)
        self.assertIn('<option value="mitm">MITM 代理兼容</option>', html)
        self.assertIn("playwright", BROWSER_WS_CAPTURE_MODES)
        self.assertIn("mitm", BROWSER_WS_CAPTURE_MODES)
        self.assertIn('id="s-hardware-headless"', html)
        self.assertIn("hardware_headless: document.getElementById('s-hardware-headless').checked", html)

    def test_hardware_headless_browser_detection_and_env_override(self):
        self.assertTrue(os.path.isfile(GameBrowser._find_hardware_browser() or ""))
        previous = os.environ.get("MJC_BROWSER_PATH")
        try:
            os.environ["MJC_BROWSER_PATH"] = sys.executable
            self.assertEqual(GameBrowser._find_hardware_browser(), sys.executable)
        finally:
            if previous is None:
                os.environ.pop("MJC_BROWSER_PATH", None)
            else:
                os.environ["MJC_BROWSER_PATH"] = previous


if __name__ == "__main__":
    unittest.main(verbosity=2)
