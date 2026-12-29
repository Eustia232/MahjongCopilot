"""Windows system tray icon for the native WebView2 shell."""
from __future__ import annotations

import threading
from typing import Callable, Optional

import pystray
from PIL import Image

from common.log_helper import LOGGER


class TrayIcon:
    """Owns a pystray icon whose menu actions run on pystray's message thread."""

    def __init__(
        self,
        title: str,
        icon_path: str,
        show_text: str,
        exit_text: str,
        on_show: Callable[[], None],
        on_exit: Callable[[], None],
    ):
        self._title = title
        self._show_text = show_text
        self._exit_text = exit_text
        self._on_show_callback = on_show
        self._on_exit_callback = on_exit
        self._started = False
        self._stopped = False
        self._ready = threading.Event()
        self._pending_notification: Optional[tuple[str, Optional[str]]] = None

        image = Image.open(icon_path).convert("RGBA")
        self._icon = pystray.Icon(
            "MahjongCopilot",
            image,
            title,
            menu=pystray.Menu(
                pystray.MenuItem(lambda _item: self._show_text, self._handle_show, default=True),
                pystray.MenuItem(lambda _item: self._exit_text, self._handle_exit),
            ),
        )

    def show(self, notify_title: Optional[str] = None,
             notify_message: Optional[str] = None) -> bool:
        """Show the tray icon, starting its message loop on first use."""
        if self._stopped:
            return False
        if self._started:
            return True
        try:
            if notify_message:
                self._pending_notification = (notify_message, notify_title)
            self._icon.run_detached(setup=self._setup)
            self._started = True
            return True
        except Exception as e:  # pylint: disable=broad-exception-caught
            LOGGER.error("Failed to start tray icon: %s", e, exc_info=True)
            return False

    def _setup(self, icon: pystray.Icon):
        """Called by pystray once the tray message loop is ready."""
        self._ready.set()
        icon.visible = True
        notification = self._pending_notification
        self._pending_notification = None
        if notification:
            message, title = notification
            try:
                icon.notify(message, title)
            except Exception as e:  # pylint: disable=broad-exception-caught
                LOGGER.warning("Failed to show tray notification: %s", e)

    def stop(self):
        """Remove the tray icon and stop its message loop."""
        if self._stopped:
            return
        self._stopped = True
        if not self._started:
            return
        try:
            # pystray.stop() is a no-op until its message loop is running.
            self._ready.wait(timeout=2)
            self._icon.stop()
        except Exception as e:  # pylint: disable=broad-exception-caught
            LOGGER.warning("Failed to stop tray icon: %s", e)

    def _handle_show(self, _icon=None, _item=None):
        try:
            self._on_show_callback()
        except Exception as e:  # pylint: disable=broad-exception-caught
            LOGGER.warning("Tray show callback failed: %s", e, exc_info=True)

    def _handle_exit(self, _icon=None, _item=None):
        try:
            self._on_exit_callback()
        except Exception as e:  # pylint: disable=broad-exception-caught
            LOGGER.warning("Tray exit callback failed: %s", e, exc_info=True)
