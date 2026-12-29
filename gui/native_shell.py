# -*- coding: utf-8 -*-
"""Integrated frameless desktop shell (Microsoft Edge WebView2 / pywebview).

The main MahjongCopilot process owns the local HTTP server, bots and watchers.
It spawns this tiny shell as a child process with ``--native-shell <url>``.
The shell only renders the same Web UI inside a borderless native WebView2
window whose titlebar is drawn in HTML/CSS (logo, drag area, min / max /
restore / close).  Window buttons call the small ``WindowApi`` exported to
JavaScript; closing the shell notifies the parent through the normal shutdown
action so the server and bots stop gracefully.

If WebView2 / pywebview is unavailable the parent detects the early exit and
falls back to the previous Edge ``--app`` window.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional

from .tray import TrayIcon

APP_TITLE = "MahjongCopilot"


def _window_title() -> str:
    """Window/tray title including the active multi-open instance name."""
    instance = os.environ.get("MAHJONGCOPILOT_INSTANCE")
    return f"{APP_TITLE} [{instance}]" if instance else APP_TITLE


WINDOW_WIDTH = 1220
WINDOW_HEIGHT = 820
MIN_WIDTH = 960
MIN_HEIGHT = 620
BG_COLOR = "#0b0d12"
TRAY_SHOW_TEXT = "显示主窗口"
TRAY_EXIT_TEXT = "退出程序"
TRAY_NOTIFY_TITLE = "已最小化到托盘"
TRAY_NOTIFY_MESSAGE = "程序仍在后台运行，点击托盘图标可重新显示窗口。"


def _notify_parent_shutdown(base_url: str) -> None:
    """Best-effort POST /api/action shutdown so the parent exits cleanly."""
    data = json.dumps({"action": "shutdown"}).encode("utf-8")
    req = urllib.request.Request(
        base_url.rstrip("/") + "/api/action",
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Origin": base_url.rstrip("/"),
            "User-Agent": "MahjongCopilotNativeShell",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            resp.read()
    except Exception:  # parent may already be shutting down
        pass


def _resource_icon(name: str = "icon.ico") -> Optional[str]:
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parents[1]
    icon = base / "resources" / name
    return str(icon) if icon.is_file() else None


def _apply_work_area_bounds(window: Any) -> None:
    """Constrain borderless WinForms maximize to the monitor working area."""
    try:
        native = getattr(window, "native", None)
        if native is None:
            return
        from System.Windows.Forms import Screen  # type: ignore  # pylint: disable=import-outside-toplevel
        native.MaximizedBounds = Screen.FromHandle(native.Handle).WorkingArea
    except Exception:  # pylint: disable=broad-except
        pass


class WindowApi:
    """Methods exposed to page JS as ``window.pywebview.api.*``."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        # Keep the pywebview Window private: public attributes on js_api are
        # introspected/serialized for the JS bridge and would recurse forever.
        self._window: Any = None
        self._maximized = False
        self._tray: Optional[TrayIcon] = None
        self._tray_notified = False
        self._hidden_to_tray = False
        self._exiting = False
        self._tray_lock = threading.RLock()

    def _bind(self, window: Any) -> None:
        self._window = window
        try:
            window.events.maximized += self._on_maximized
            window.events.restored += self._on_restored
            window.events.closing += self._on_closing
        except Exception:  # pylint: disable=broad-except
            pass

    def _on_maximized(self) -> None:
        self._maximized = True

    def _on_restored(self) -> None:
        self._maximized = False

    def _on_closing(self) -> bool:
        """Intercept Alt+F4 / system close and keep the process in the tray.

        pywebview cancels FormClosing when a closing handler returns False.
        Real exits (tray menu or parent shutdown) set ``_exiting`` first.
        """
        if self._exiting:
            return True
        self._hide_to_tray()
        return False

    def _ensure_tray_locked(self) -> Optional[TrayIcon]:
        if self._tray is not None:
            return self._tray
        icon_path = _resource_icon("icon.png") or _resource_icon()
        if not icon_path:
            LOGGER.warning("Tray icon resource not found")
            return None
        try:
            self._tray = TrayIcon(
                _window_title(),
                icon_path,
                TRAY_SHOW_TEXT,
                TRAY_EXIT_TEXT,
                self._restore_from_tray,
                self._exit_from_tray,
            )
        except Exception as e:  # pylint: disable=broad-exception-caught
            LOGGER.error("Failed to create tray icon: %s", e, exc_info=True)
            return None
        return self._tray

    def _hide_to_tray(self) -> None:
        """Hide the native window while keeping the parent app and bots alive."""
        with self._tray_lock:
            if self._exiting or self._window is None:
                return
            tray = self._ensure_tray_locked()
            if tray is None:
                return
            try:
                self._window.hide()
            except Exception as e:  # pylint: disable=broad-exception-caught
                LOGGER.warning("Failed to hide window to tray: %s", e)
                return
            notify = not self._tray_notified
            started = tray.show(
                TRAY_NOTIFY_TITLE if notify else None,
                TRAY_NOTIFY_MESSAGE if notify else None,
            )
            if not started:
                # Never leave an unreachable hidden window behind.
                try:
                    self._window.show()
                except Exception as e:  # pylint: disable=broad-exception-caught
                    LOGGER.warning("Failed to restore window after tray error: %s", e)
                return
            if notify:
                self._tray_notified = True
            self._hidden_to_tray = True

    def _restore_from_tray(self) -> None:
        """Show, activate and (if previously maximized) maximize the window."""
        with self._tray_lock:
            if self._exiting or self._window is None:
                return
            try:
                self._window.show()
                if self._maximized:
                    self._window.maximize()
                self._hidden_to_tray = False
            except Exception as e:  # pylint: disable=broad-exception-caught
                LOGGER.warning("Failed to restore window from tray: %s", e)

    def _exit_from_tray(self) -> None:
        """Really close the shell; run_native_shell then shuts the parent down."""
        with self._tray_lock:
            if self._exiting:
                return
            self._exiting = True
            self._hidden_to_tray = False
            tray = self._tray
            window = self._window
        try:
            if window is not None:
                window.destroy()
        except Exception as e:  # pylint: disable=broad-exception-caught
            LOGGER.warning("Failed to destroy window from tray: %s", e)
        finally:
            if tray is not None:
                tray.stop()

    def _cleanup(self) -> None:
        """Remove the tray icon when the shell's window loop is ending."""
        with self._tray_lock:
            self._exiting = True
            tray = self._tray
        if tray is not None:
            tray.stop()

    def minimize(self) -> bool:
        if self._window is not None:
            self._window.minimize()
        return True

    def is_maximized(self) -> bool:
        return bool(self._maximized)

    def toggle_maximize(self) -> dict:
        if self._window is None:
            return {"maximized": False}
        if self._maximized:
            self._maximized = False
            self._window.restore()
            return {"maximized": False}
        _apply_work_area_bounds(self._window)
        self._maximized = True
        self._window.maximize()
        return {"maximized": True}

    def close(self) -> bool:
        """Title-bar close button: hide to tray instead of quitting."""
        self._hide_to_tray()
        return True


def run_native_shell(url: str) -> int:
    """Create the frameless WebView2 window and block until it is closed."""
    base_url = url.rstrip("/")
    import webview  # imported only in the lightweight child process

    api = WindowApi(base_url)
    icon = _resource_icon()
    window = webview.create_window(
        title=_window_title(),
        url=base_url + "/?native_shell=1",
        js_api=api,
        width=WINDOW_WIDTH,
        height=WINDOW_HEIGHT,
        min_size=(MIN_WIDTH, MIN_HEIGHT),
        frameless=True,
        easy_drag=False,       # drag only from .pywebview-drag-region (titlebar)
        shadow=True,
        focus=True,
        resizable=True,
        confirm_close=False,
        background_color=BG_COLOR,
        text_select=True,
        zoomable=False,
        draggable=False,
    )
    api._bind(window)  # pylint: disable=protected-access

    def _on_started() -> None:
        _apply_work_area_bounds(window)

    try:
        webview.start(func=_on_started, gui="edgechromium", icon=icon,
                      debug=bool(os.environ.get("MJC_NATIVE_DEBUG")))
    finally:
        try:
            api._cleanup()  # pylint: disable=protected-access
        finally:
            _notify_parent_shutdown(base_url)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    args = list(sys.argv if argv is None else argv)
    try:
        idx = args.index("--native-shell")
        url = args[idx + 1]
    except (ValueError, IndexError):
        print("usage: --native-shell <app-url>", file=sys.stderr)
        return 2
    return run_native_shell(url)


if __name__ == "__main__":
    raise SystemExit(main())
