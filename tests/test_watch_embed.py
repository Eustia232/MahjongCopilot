# -*- coding: utf-8 -*-
"""Unit tests for the embedded read-only watch preview and lazy fullscreen viewer."""
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui.watch_window import MaximizedWatchWindow, WatchHub  # noqa: E402


class _FakeBrowser:
    def __init__(self):
        self.running = True
        self.shots = 0
        self.lock = threading.Lock()

    def is_running(self):
        return self.running

    def screen_shot(self):
        with self.lock:
            self.shots += 1
            return b"\x89PNG\r\n\x1a\nframe-" + str(self.shots).encode()


class WatchEmbedTests(unittest.TestCase):
    def test_hub_captures_only_when_active_and_clears(self):
        browser = _FakeBrowser()
        hub = WatchHub(browser, interval=0.03)
        try:
            time.sleep(0.12)
            self.assertIsNone(hub.get_latest())
            self.assertEqual(browser.shots, 0)

            hub.set_active(True)
            deadline = time.time() + 1.5
            while hub.get_latest() is None and time.time() < deadline:
                time.sleep(0.02)
            data, seq = hub.get_latest_with_seq()
            self.assertIsNotNone(data)
            self.assertTrue(data.startswith(b"\x89PNG"))
            self.assertGreater(seq, 0)
            self.assertGreaterEqual(browser.shots, 1)

            hub.set_active(False)
            self.assertIsNone(hub.get_latest())
            shots = browser.shots
            time.sleep(0.1)
            self.assertEqual(browser.shots, shots)
        finally:
            hub.stop()
        self.assertIsNone(hub.get_latest())

    def test_maximized_window_is_lazy_until_explicitly_shown(self):
        hub = WatchHub(_FakeBrowser(), interval=0.05)
        viewer = MaximizedWatchWindow(hub)
        try:
            # Merely constructing the viewer must not create/pop any Tk window.
            self.assertIsNone(viewer._root)  # pylint: disable=protected-access
            viewer.set_visible(False)
            viewer.pump()
            self.assertIsNone(viewer._root)  # pylint: disable=protected-access
            viewer.stop()
        finally:
            hub.stop()

    def test_page_embeds_viewer_with_explicit_fullscreen_button(self):
        html = (ROOT / "gui" / "web" / "index.html").read_text(encoding="utf-8")
        for marker in (
            'id="watch-card"', 'id="watch-canvas"', "全屏观看",
            "syncEmbeddedWatch(st, cfg)", "/api/watch/frame",
            "requestFullscreenWatch()", "watch_fullscreen",
            "无头时在主窗口内嵌只读旁观",
            "cfg.watch_embedded !== false", "watch_embedded: document.getElementById('s-watch').checked",
            "watchDecodeFrame(blob)", "AbortController", "WATCH_REQUEST_TIMEOUT_MS",
            "WATCH_DECODE_TIMEOUT_MS", "watchNoteFailure", "WATCH_RELOAD_AFTER_MS",
            "location.reload()",
        ):
            self.assertIn(marker, html)
        self.assertNotIn("无头时显示只读旁观小窗", html)
        # WebView2 can stall on createImageBitmap(blob) for large frames; the
        # preview must decode via <img> with timeouts/cancellation instead.
        self.assertNotIn("await createImageBitmap(blob)", html)

    def test_fullscreen_action_is_local_only(self):
        source = (ROOT / "gui" / "web_ui.py").read_text(encoding="utf-8")
        self.assertIn('"watch_fullscreen"', source)
        self.assertIn('parsed_path == "/api/watch/frame"', source)
        self.assertIn("MaximizedWatchWindow(self._watch_hub", source)
        self.assertNotIn("WatchWindow(self.bm.browser", source)
        self.assertIn("watch_embedded", source)
        self.assertIn('state("zoomed")', (ROOT / "gui" / "watch_window.py").read_text(encoding="utf-8"))
        self.assertNotIn("overrideredirect(True)", (ROOT / "gui" / "watch_window.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
