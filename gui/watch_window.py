"""Read-only floating watch window for headless game browser runs.

The headless Chromium page lives in the BrowserThread.  This module only asks
the browser for PNG screenshots at a low frame rate and paints them in a tiny
always-on-top Tk window.  The preview window has no input forwarding of any
kind: mouse clicks, wheel, keyboard and focus changes stay local to the Tk
viewer and are never sent to Playwright or the game page.
"""
from __future__ import annotations

import threading
import time
from io import BytesIO
from typing import Any, Callable, Optional


WATCH_TITLE = "MahjongCopilot · 只读旁观"
WATCH_WIDTH = 480
WATCH_HEIGHT = 270
WATCH_INTERVAL_S = 0.22
WATCH_FOOTER = "只读旁观 · 画面仅供观看，鼠标 / 键盘不会传入游戏"


class WatchWindow:
    """Small always-on-top preview painted from headless browser screenshots."""

    def __init__(
        self,
        browser: Any,
        setting: Any,
        *,
        on_user_close: Optional[Callable[[], None]] = None,
        width: int = WATCH_WIDTH,
        height: int = WATCH_HEIGHT,
        interval: float = WATCH_INTERVAL_S,
    ) -> None:
        self.browser = browser
        self.st = setting
        self._on_user_close = on_user_close
        self.width = int(width)
        self.height = int(height)
        self.interval = float(interval)

        self._root = None
        self._label = None
        self._status_var = None
        self._tk = None
        self._Image = None
        self._ImageTk = None
        self._photo = None
        self._tk_icon = None
        self._label_size = (0, 0)

        self._active = threading.Event()
        self._stop = threading.Event()
        self._capture_thread: Optional[threading.Thread] = None
        self._frame_lock = threading.Lock()
        self._frame_bytes: Optional[bytes] = None
        self._frame_seq = 0
        self._rendered_seq = -1
        self._last_frame_info = ""

    # ------------------------------------------------------------------ Tk UI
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
        root.title(WATCH_TITLE)
        root.configure(bg="#0b0e14")
        try:
            from common import utils
            icon_path = utils.sub_file(utils.Folder.RES, "icon.png")
            self._tk_icon = tk.PhotoImage(file=icon_path)
            root.iconphoto(True, self._tk_icon)
        except Exception:  # pylint: disable=broad-except
            self._tk_icon = None
        root.minsize(320, 200)
        try:
            root.attributes("-topmost", True)
        except Exception:  # pylint: disable=broad-except
            pass
        sw = root.winfo_screenwidth()
        x = max(8, sw - self.width - 36)
        y = 72
        root.geometry(f"{self.width}x{self.height}+{x}+{y}")
        root.protocol("WM_DELETE_WINDOW", self._handle_user_close)

        status_var = tk.StringVar(value=WATCH_FOOTER)
        self._status_var = status_var
        status = tk.Label(
            root, textvariable=status_var, bg="#111722", fg="#8b97ab",
            font=("Microsoft YaHei UI", 8), anchor="w", padx=8, pady=4,
        )
        status.pack(side="bottom", fill="x")
        label = tk.Label(
            root, text="等待无头浏览器画面…", bg="#05070b", fg="#7c879b",
            font=("Microsoft YaHei UI", 10), bd=0, highlightthickness=0,
        )
        self._label = label
        label.pack(side="top", fill="both", expand=True)
        label.bind("<Configure>", self._on_label_resize)

    def _on_label_resize(self, _event: Any = None) -> None:
        if self._label is None:
            return
        try:
            size = (int(self._label.winfo_width()), int(self._label.winfo_height()))
        except Exception:  # pylint: disable=broad-except
            return
        if size != self._label_size:
            self._label_size = size
            self._rendered_seq = -1  # repaint the last frame at the new size

    def _handle_user_close(self) -> None:
        """Closing the small window only turns the preview off; game keeps running."""
        self._active.clear()
        try:
            if self._root is not None:
                self._root.withdraw()
        except Exception:  # pylint: disable=broad-except
            pass
        if self._on_user_close is not None:
            try:
                self._on_user_close()
            except Exception:  # pylint: disable=broad-except
                pass

    # --------------------------------------------------------------- lifecycle
    def _ensure_capture_thread(self) -> None:
        if self._capture_thread is not None and self._capture_thread.is_alive():
            return
        self._stop.clear()
        self._capture_thread = threading.Thread(
            target=self._capture_loop, name="WatchCapture", daemon=True
        )
        self._capture_thread.start()

    def set_active(self, active: bool) -> None:
        """Show/hide the preview.  Only meaningful for a headless browser."""
        active = bool(active)
        was_active = self._active.is_set()
        if active:
            self._active.set()
            self._ensure_root()
            self._ensure_capture_thread()
            if not was_active and self._root is not None:
                try:
                    self._root.deiconify()
                    self._root.lift()
                    self._root.update_idletasks()
                    self._on_label_resize()
                except Exception:  # pylint: disable=broad-except
                    pass
        else:
            self._active.clear()
            if was_active and self._root is not None:
                try:
                    self._root.withdraw()
                except Exception:  # pylint: disable=broad-except
                    pass
            with self._frame_lock:
                self._frame_bytes = None
            self._rendered_seq = -1

    def stop(self) -> None:
        self._stop.set()
        self._active.clear()
        thread = self._capture_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)
        self._capture_thread = None
        root = self._root
        self._root = None
        if root is not None:
            try:
                root.destroy()
            except Exception:  # pylint: disable=broad-except
                pass
        self._label = None
        self._status_var = None
        self._photo = None
        self._tk_icon = None

    # ---------------------------------------------------------------- capture
    def _capture_loop(self) -> None:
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
                with self._frame_lock:
                    self._frame_bytes = data
                    self._frame_seq += 1
            elapsed = time.monotonic() - started
            self._stop.wait(max(0.02, self.interval - elapsed))

    # ---------------------------------------------------------------- drawing
    def pump(self) -> None:
        """Process Tk events and paint the newest screenshot (main thread only)."""
        if self._root is None:
            return
        try:
            self._draw_latest()
            self._root.update()
        except Exception:  # pylint: disable=broad-except
            # Tk can raise if the window was destroyed externally; simply drop it.
            self._root = None
            self._label = None

    def _draw_latest(self) -> None:
        if self._label is None or self._root is None:
            return
        with self._frame_lock:
            seq = self._frame_seq
            data = self._frame_bytes
        if data is None or seq == self._rendered_seq:
            return
        lw, lh = self._label.winfo_width(), self._label.winfo_height()
        if lw < 8 or lh < 8:
            return
        Image = self._Image
        ImageTk = self._ImageTk
        if Image is None or ImageTk is None:
            return
        image = Image.open(BytesIO(data))
        image.load()
        src_w, src_h = image.size
        image = image.convert("RGB")
        scale = min(lw / float(src_w), lh / float(src_h))
        out_w = max(1, int(src_w * scale))
        out_h = max(1, int(src_h * scale))
        resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
        if (out_w, out_h) != (src_w, src_h):
            image = image.resize((out_w, out_h), resample)
        photo = ImageTk.PhotoImage(image)
        self._photo = photo
        self._label.configure(image=photo, text="")
        self._rendered_seq = seq
        info = f"{src_w}×{src_h}"
        if info != self._last_frame_info and self._status_var is not None:
            self._last_frame_info = info
            self._status_var.set(f"只读旁观 · 无头 {info} · 不接收鼠标 / 键盘输入")
