"""Local secret protection for saved browser-profile credentials.

On Windows this uses DPAPI (per-user encryption via ``CryptProtectData``) so
passwords are never stored in plain text in JSON/log files.  Other platforms
fall back to base64 obfuscation to keep the app importable; the primary target
for account auto-login is the Windows desktop build.
"""
from __future__ import annotations

import base64
import ctypes
import sys

_DPAPI_UI_FORBIDDEN = 0x01


if sys.platform == "win32":
    from ctypes import wintypes

    class _DataBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob), wintypes.LPCWSTR, ctypes.POINTER(_DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.POINTER(_DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p


if sys.platform == "win32":
    def _blob_for(data: bytes):
        buffer = ctypes.create_string_buffer(data, len(data))
        blob = _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
        return blob, buffer

    def protect_text(text: str) -> str:
        """Encrypt a UTF-8 string for the current Windows user."""
        raw = text.encode("utf-8")
        in_blob, _buffer = _blob_for(raw)
        out_blob = _DataBlob()
        ok = _crypt32.CryptProtectData(
            ctypes.byref(in_blob), "MahjongCopilot", None, None, None,
            _DPAPI_UI_FORBIDDEN, ctypes.byref(out_blob),
        )
        if not ok:
            raise OSError("CryptProtectData failed")
        try:
            encrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            _kernel32.LocalFree(out_blob.pbData)
        return "dpapi:" + base64.b64encode(encrypted).decode("ascii")

    def unprotect_text(token: str) -> str:
        """Decrypt a token produced by :func:`protect_text`."""
        if not isinstance(token, str) or not token:
            return ""
        if not token.startswith("dpapi:"):
            raise ValueError("unsupported credential token")
        encrypted = base64.b64decode(token.split(":", 1)[1])
        in_blob, _buffer = _blob_for(encrypted)
        out_blob = _DataBlob()
        ok = _crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None,
            _DPAPI_UI_FORBIDDEN, ctypes.byref(out_blob),
        )
        if not ok:
            raise OSError("CryptUnprotectData failed")
        try:
            raw = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            _kernel32.LocalFree(out_blob.pbData)
        return raw.decode("utf-8")
else:
    def protect_text(text: str) -> str:
        return "b64:" + base64.b64encode(("mjc:" + text).encode("utf-8")).decode("ascii")

    def unprotect_text(token: str) -> str:
        if not token:
            return ""
        if not token.startswith("b64:"):
            raise ValueError("unsupported credential token")
        raw = base64.b64decode(token.split(":", 1)[1]).decode("utf-8")
        return raw[4:] if raw.startswith("mjc:") else raw
