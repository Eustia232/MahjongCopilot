# -*- coding: utf-8 -*-
"""Cross-process single-instance guard for the desktop application.

The native shell hides to the system tray when its window is closed, so the
first copy keeps running in the background and users can easily launch a
second copy.  Two copies of the same installation would share profile
directories, settings files and the local MITM ports.  A per-installation
named mutex lets a second launch restore the existing window and exit before
it touches any shared state.

Only Windows needs the explicit guard; other platforms return True and keep
their existing behaviour.
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import sys
import time

APP_WINDOW_TITLE = "MahjongCopilot"
APP_WINDOW_CLASS_PREFIXES = ("WindowsForms10", "Chrome_WidgetWin_1")
MUTEX_PREFIX = "Local\\MahjongCopilot-"
ERROR_ALREADY_EXISTS = 183

# Keep the mutex handle alive for the whole process lifetime.
_HELD_HANDLES: list = []


def mutex_name(app_root: str) -> str:
    """Return the per-installation mutex name for ``app_root``."""
    normalized = os.path.normcase(os.path.abspath(str(app_root)))
    digest = hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:16]
    return MUTEX_PREFIX + digest


def _window_matches(hwnd, title: str, class_prefixes) -> bool:
    """Return True if ``hwnd`` is the visible/hidden app shell window."""
    import ctypes.wintypes as wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int

    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return False
    text = ctypes.create_unicode_buffer(length + 1)
    if not user32.GetWindowTextW(hwnd, text, length + 1):
        return False
    if text.value != title:
        return False
    class_buf = ctypes.create_unicode_buffer(256)
    if not user32.GetClassNameW(hwnd, class_buf, 256):
        return False
    return class_buf.value.startswith(tuple(class_prefixes))


def activate_existing_window(title: str = APP_WINDOW_TITLE) -> bool:
    """Restore and focus the existing app window; notify if none is found."""
    if sys.platform != "win32":
        return False
    import ctypes.wintypes as wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    found: list = []

    def _callback(hwnd, _lparam):
        if _window_matches(hwnd, title, APP_WINDOW_CLASS_PREFIXES):
            found.append(hwnd)
        return True

    user32.EnumWindows(enum_proc(_callback), 0)
    if found:
        # SW_RESTORE shows a hidden/minimized window and activates it.
        user32.ShowWindow(found[0], 9)
        user32.SetForegroundWindow(found[0])
        return True

    user32.MessageBoxW.argtypes = [
        wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT,
    ]
    user32.MessageBoxW.restype = ctypes.c_int
    user32.MessageBoxW(
        None,
        "MahjongCopilot 已在运行中（关闭窗口后它会最小化到系统托盘继续工作）。\n"
        "请点击任务栏通知区域的程序图标恢复窗口，或从托盘菜单选择“退出程序”。",
        title,
        0x40 | 0x4000,  # MB_ICONINFORMATION | MB_SETFOREGROUND
    )
    return False


def acquire_single_instance(app_root: str) -> bool:
    """Return False when another copy for the same installation is running.

    The first copy owns a named mutex for its lifetime.  A later copy restores
    the existing window (waiting briefly while the first copy creates it) and
    returns False so it can exit before initializing logging/settings/bots.
    """
    if sys.platform != "win32":
        return True

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool

    handle = kernel32.CreateMutexW(None, False, mutex_name(app_root))
    already_exists = ctypes.get_last_error() == ERROR_ALREADY_EXISTS
    if not handle:
        # Never brick startup because the guard itself could not be created.
        return True
    if not already_exists:
        _HELD_HANDLES.append(handle)
        return True

    kernel32.CloseHandle(handle)
    # The first copy may still be creating its window; give it a moment.
    for _ in range(15):
        if activate_existing_window():
            return False
        time.sleep(0.2)
    return False
