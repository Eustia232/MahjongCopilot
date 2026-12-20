# -*- coding: utf-8 -*-
"""Read-only live viewing for the headless game browser.

The main window embeds the preview (``GET /api/watch/frame`` polls the latest
frame from :class:`WatchHub`).  No separate window is created by default.

Only when the user explicitly clicks 「全屏观看」 does the main thread show
:class:`MaximizedWatchWindow`, a normal decorated Tk window that starts
maximized (``zoomed``, keeping the Windows taskbar visible).  Neither the
embedded canvas nor the maximized viewer forwards mouse, wheel or keyboard
input to Playwright/the game; close the window or press Esc to dismiss it.
"""
from __future__ import annotations

import threading
import time
from io import BytesIO
from typing import Any, Callable, Optional

WATCH_TITLE = "MahjongCopilot · 只读旁观"
WATCH_INTERVAL_S = 0.22


class WatchHub:
    """Capture screenshots from a headless browser into a one-frame cache."""

    def __init__(self, browser: Any, *, interval: float = WATCH_INTERVAL_S) -> None:
        self.browser = browser
        self.interval = float(interval)
        self._active = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._frame: Optional[bytes] = None
        self._seq = 0
        self._captured_at = 0.0
        self._thread: Optional[threading.Thread] = None

    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="WatchHubCapture", daemon=True)
        self._thread.start()

    def set_active(self, active: bool) -> None:
        active = bool(active)
        if active:
            was = self._active.is_set()
            self._active.set()
            self._ensure_thread()
            if not was:
                with self._lock:
                    self._frame = None
                    self._captured_at = 0.0
                    self._seq += 1
        else:
            self._active.clear()
            with self._lock:
                if self._frame is not None:
                    self._frame = None
                    self._captured_at = 0.0
                    self._seq += 1

    def is_active(self) -> bool:
        return self._active.is_set()

    def get_latest(self) -> Optional[bytes]:
        with self._lock:
            return self._frame

    def get_latest_with_seq(self) -> tuple[Optional[bytes], int]:
        with self._lock:
            return self._frame, self._seq

    def _loop(self) -> None:
        while not self._stop.is_set():
            if not self._active.wait(0.1):
                continue
            if self._stop.is_set():
                break
            started = time.monotonic()
            data = None
            try:
                if self.browser is not None and self.browser.is_running():
                    data = self.browser.screen_shot()
            except Exception:  # pylint: disable=broad-except
                data = None
            if data and self._active.is_set() and not self._stop.is_set():
                with self._lock:
                    self._frame = data
                    self._seq += 1
                    self._captured_at = time.time()
            elapsed = time.monotonic() - started
            self._stop.wait(max(0.02, self.interval - elapsed))

    def stop(self) -> None:
        self._stop.set()
        self._active.clear()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)
        self._thread = None
        with self._lock:
            self._frame = None
            self._seq += 1


class MaximizedWatchWindow:
    """Lazily-created normal window, maximized to the work area (Esc closes)."""

    def __init__(
        self,
        hub: WatchHub,
        *,
        on_exit: Optional[Callable[[], None]] = None,
        title: str = WATCH_TITLE,
    ) -> None:
        self.hub = hub
        self.title = title
        self._on_exit = on_exit
        self._root = None
        self._label = None
        self._tk = None
        self._Image = None
        self._ImageTk = None
        self._photo = None
        self._visible = False
        self._rendered_seq = -1
        self._size = (0, 0)

    # --------------------------------------------------------------- creation
    def _ensure_root(self) -> None:
        if self._root is not None:
            return
        import tkinter as tk
        from PIL import Image, ImageTk

        self._tk = tk
        self._Image = Image
        self._ImageTk = ImageTk
        root = tk.Tk()
        self._root = root
        root.title(self.title)
        root.configure(bg="#000000")
        root.withdraw()  # show() decides when the explicit viewer appears
        label = tk.Label(
            root, text="等待无头旁观画面…", bg="#000000", fg="#94a3b8",
            font=("Microsoft YaHei UI", 14), bd=0, highlightthickness=0,
        )
        label.pack(fill="both", expand=True)
        self._label = label
        root.bind("<Escape>", lambda _ev: self.hide_from_user())
        root.protocol("WM_DELETE_WINDOW", self.hide_from_user)

    # ------------------------------------------------------------- visibility
    def set_visible(self, visible: bool) -> None:
        visible = bool(visible)
        if visible:
            self._ensure_root()
            if not self._visible:
                self._visible = True
                self._rendered_seq = -1
                try:
                    self._root.deiconify()
                    # "全屏观看" means a normally decorated, maximized window
                    # (not borderless full-screen and not over the taskbar).
                    self._root.state("zoomed")
                    self._root.lift()
                    self._root.focus_force()
                    self._root.update_idletasks()
                    self._size = (
                        max(1, int(self._root.winfo_width())),
                        max(1, int(self._root.winfo_height())),
                    )
                except Exception:  # pylint: disable=broad-except
                    pass
        elif self._visible:
            self._visible = False
            if self._root is not None:
                try:
                    self._root.withdraw()
                except Exception:  # pylint: disable=broad-except
                    pass

    def hide_from_user(self) -> None:
        self.set_visible(False)
        if self._on_exit is not None:
            try:
                self._on_exit()
            except Exception:  # pylint: disable=broad-except
                pass

    def pump(self) -> None:
        """Paint newest hub frame and pump Tk events (main thread only)."""
        if not self._visible or self._root is None:
            return
        try:
            self._draw_latest()
            self._root.update()
        except Exception:  # pylint: disable=broad-except
            self._root = None
            self._label = None
            self._visible = False

    def _draw_latest(self) -> None:
        if self._label is None or self._root is None:
            return
        data, seq = self.hub.get_latest_with_seq()
        if not data or seq == self._rendered_seq:
            return
        Image = self._Image
        ImageTk = self._ImageTk
        if Image is None or ImageTk is None:
            return
        image = Image.open(BytesIO(data))
        image.load()
        image = image.convert("RGB")
        sw, sh = self._size
        lw = max(1, int(self._root.winfo_width()))
        lh = max(1, int(self._root.winfo_height()))
        if lw <= 1 or lh <= 1:
            lw, lh = sw, sh
        src_w, src_h = image.size
        scale = min(lw / float(src_w), lh / float(src_h))
        out_w = max(1, int(src_w * scale))
        out_h = max(1, int(src_h * scale))
        if (out_w, out_h) != (src_w, src_h):
            image = image.resize((out_w, out_h), Image.Resampling.BILINEAR)
        photo = ImageTk.PhotoImage(image)
        self._photo = photo
        self._label.configure(image=photo, text="")
        self._rendered_seq = seq

    def stop(self) -> None:
        self._visible = False
        root = self._root
        self._root = None
        if root is not None:
            try:
                root.destroy()
            except Exception:  # pylint: disable=broad-except
                pass
        self._label = None
        self._photo = None
