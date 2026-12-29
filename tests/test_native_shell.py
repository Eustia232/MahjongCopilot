# -*- coding: utf-8 -*-
"""Unit tests for the optional frameless WebView2 shell bridge."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui.native_shell import (  # noqa: E402
    APP_TITLE,
    TRAY_EXIT_TEXT,
    TRAY_NOTIFY_MESSAGE,
    TRAY_NOTIFY_TITLE,
    TRAY_SHOW_TEXT,
    WindowApi,
)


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
        self.closing = _FakeEvent()


class _FakeWindow:
    def __init__(self):
        self.events = _FakeEvents()
        self.calls = []
        self.maximized = False

    def minimize(self):
        self.calls.append("minimize")

    def hide(self):
        self.calls.append("hide")

    def show(self):
        self.calls.append("show")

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


class _FakeTray:
    instances = []

    def __init__(self, title, icon_path, show_text, exit_text, on_show, on_exit):
        self.title = title
        self.icon_path = icon_path
        self.show_text = show_text
        self.exit_text = exit_text
        self.on_show = on_show
        self.on_exit = on_exit
        self.shown = []
        self.stopped = False
        self.start_result = True
        _FakeTray.instances.append(self)

    def show(self, notify_title=None, notify_message=None):
        self.shown.append((notify_title, notify_message))
        return self.start_result

    def stop(self):
        self.stopped = True


class NativeShellApiTests(unittest.TestCase):
    def setUp(self):
        _FakeTray.instances = []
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

    def test_minimize(self):
        self.assertTrue(self.api.minimize())
        self.assertEqual(self.win.calls, ["minimize"])

    def test_close_hides_to_tray_and_menu_restores(self):
        with patch("gui.native_shell.TrayIcon", _FakeTray):
            self.assertTrue(self.api.close())
            self.assertEqual(self.win.calls, ["hide"])
            self.assertEqual(len(_FakeTray.instances), 1)
            tray = _FakeTray.instances[0]
            self.assertEqual(tray.title, APP_TITLE)
            self.assertEqual(tray.show_text, TRAY_SHOW_TEXT)
            self.assertEqual(tray.exit_text, TRAY_EXIT_TEXT)
            self.assertTrue(tray.icon_path.endswith("icon.png"))
            self.assertEqual(tray.shown, [(TRAY_NOTIFY_TITLE, TRAY_NOTIFY_MESSAGE)])
            self.assertTrue(self.api._hidden_to_tray)  # pylint: disable=protected-access

            tray.on_show()
            self.assertEqual(self.win.calls, ["hide", "show"])
            self.assertFalse(self.api._hidden_to_tray)  # pylint: disable=protected-access

            # Hiding again reuses the running tray icon and does not re-notify.
            self.api.close()
            self.assertEqual(len(_FakeTray.instances), 1)
            self.assertEqual(
                tray.shown,
                [(TRAY_NOTIFY_TITLE, TRAY_NOTIFY_MESSAGE), (None, None)],
            )
            self.assertEqual(self.win.calls, ["hide", "show", "hide"])

    def test_restore_from_tray_keeps_maximized_state(self):
        with patch("gui.native_shell.TrayIcon", _FakeTray):
            self.api.toggle_maximize()
            self.api.close()
            _FakeTray.instances[0].on_show()
            self.assertEqual(self.win.calls, ["maximize", "hide", "show", "maximize"])

    def test_tray_exit_destroys_window_and_stops_tray(self):
        with patch("gui.native_shell.TrayIcon", _FakeTray):
            self.api.close()
            tray = _FakeTray.instances[0]
            tray.on_exit()
            self.assertEqual(self.win.calls, ["hide", "destroy"])
            self.assertTrue(tray.stopped)
            self.assertTrue(self.api._exiting)  # pylint: disable=protected-access

    def test_closing_event_cancels_and_hides(self):
        with patch("gui.native_shell.TrayIcon", _FakeTray):
            self.assertEqual(len(self.win.events.closing.items), 1)
            self.assertFalse(self.api._on_closing())  # pylint: disable=protected-access
            self.assertEqual(self.win.calls, ["hide"])
            _FakeTray.instances[0].on_exit()
            self.assertTrue(self.api._on_closing())  # pylint: disable=protected-access
            self.assertEqual(self.win.calls, ["hide", "destroy"])

    def test_tray_failure_restores_window(self):
        class _BrokenTray(_FakeTray):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.start_result = False

        with patch("gui.native_shell.TrayIcon", _BrokenTray):
            self.api.close()
            self.assertEqual(self.win.calls, ["hide", "show"])
            self.assertFalse(self.api._hidden_to_tray)  # pylint: disable=protected-access

    def test_cleanup_stops_existing_tray(self):
        with patch("gui.native_shell.TrayIcon", _FakeTray):
            self.api.close()
            tray = _FakeTray.instances[0]
            self.api._cleanup()  # pylint: disable=protected-access
            self.assertTrue(tray.stopped)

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
