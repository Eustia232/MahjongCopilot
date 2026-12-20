# -*- coding: utf-8 -*-
"""Unit tests for the optional frameless WebView2 shell bridge."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui.native_shell import APP_TITLE, WindowApi  # noqa: E402


class _FakeEvent:
    def __init__(self):
        self.items = []

    def __iadd__(self, fn):
        self.items.append(fn)
        return self

    def fire(self):
        for fn in self.items:
            fn()


class _FakeEvents:
    def __init__(self):
        self.maximized = _FakeEvent()
        self.restored = _FakeEvent()


class _FakeWindow:
    def __init__(self):
        self.events = _FakeEvents()
        self.calls = []
        self.maximized = False

    def minimize(self):
        self.calls.append("minimize")

    def maximize(self):
        self.calls.append("maximize")
        self.maximized = True
        self.events.maximized.fire()

    def restore(self):
        self.calls.append("restore")
        self.maximized = False
        self.events.restored.fire()

    def destroy(self):
        self.calls.append("destroy")


class NativeShellApiTests(unittest.TestCase):
    def setUp(self):
        self.win = _FakeWindow()
        self.api = WindowApi("http://127.0.0.1:18820/")
        self.api._bind(self.win)  # pylint: disable=protected-access

    def test_window_reference_is_private_for_js_serialization(self):
        # A public .window attr made pywebview recurse while exposing js_api.
        self.assertFalse(hasattr(self.api, "window"))

    def test_toggle_maximize_restore_and_event_sync(self):
        self.assertEqual(self.api.toggle_maximize(), {"maximized": True})
        self.assertTrue(self.api.is_maximized())
        self.assertEqual(self.win.calls, ["maximize"])
        self.assertEqual(self.api.toggle_maximize(), {"maximized": False})
        self.assertFalse(self.api.is_maximized())
        self.assertEqual(self.win.calls, ["maximize", "restore"])

    def test_minimize_and_close(self):
        self.assertTrue(self.api.minimize())
        self.assertTrue(self.api.close())
        self.assertEqual(self.win.calls, ["minimize", "destroy"])

    def test_html_has_integrated_titlebar_and_controls(self):
        html = (ROOT / "gui" / "web" / "index.html").read_text(encoding="utf-8")
        for marker in (
            'id="native-titlebar"', "pywebview-drag-region", 'id="win-min-btn"',
            'id="win-max-btn"', 'id="win-close-btn"', "nativeToggleMaximize()",
            "nativeMinimize()", "nativeClose()", "native-shell",
        ):
            self.assertIn(marker, html)
        self.assertIn(APP_TITLE, html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
