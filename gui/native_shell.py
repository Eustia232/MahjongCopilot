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
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional

APP_TITLE = "MahjongCopilot"
WINDOW_WIDTH = 1220
WINDOW_HEIGHT = 820
MIN_WIDTH = 960
MIN_HEIGHT = 620
BG_COLOR = "#0b0d12"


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


def _resource_icon() -> Optional[str]:
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parents[1]
    icon = base / "resources" / "icon.ico"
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

    def _bind(self, window: Any) -> None:
        self._window = window
        try:
            window.events.maximized += self._on_maximized
            window.events.restored += self._on_restored
        except Exception:  # pylint: disable=broad-except
            pass

    def _on_maximized(self) -> None:
        self._maximized = True

    def _on_restored(self) -> None:
        self._maximized = False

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
        if self._window is not None:
            self._window.destroy()
        return True


def run_native_shell(url: str) -> int:
    """Create the frameless WebView2 window and block until it is closed."""
    base_url = url.rstrip("/")
    import webview  # imported only in the lightweight child process

    api = WindowApi(base_url)
    icon = _resource_icon()
    window = webview.create_window(
        title=APP_TITLE,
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
