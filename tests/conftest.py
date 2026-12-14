"""Pytest 跨平台轻量 CI 适配层（仅在无原生二进制依赖的 Ubuntu CI 环境中注入最小 stub）。

注意：
- 本机 Windows 完整环境存在真实 `libriichi` / `playwright` / `mitmproxy` 时，本模块不会覆盖任何真实包；
- 仅在 Ubuntu 轻量 CI 隔离了 Windows `.pyd` 且未安装重型浏览器/代理依赖时，注入最小模块占位以保障纯 CPU 契约测试可正常收集并运行。
"""

from __future__ import annotations

import importlib.util
import sys
import types


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _install_libriichi_stub_if_missing() -> None:
    if _module_available("libriichi") or _module_available("riichi"):
        return

    mod = types.ModuleType("libriichi")
    mod.__mjc_stub__ = True  # 供单测识别当前为 CI stub 环境

    consts = types.ModuleType("libriichi.consts")
    consts.obs_shape = lambda version: (1012, 34) if int(version) == 4 else (938, 34)
    consts.ACTION_SPACE = 46
    consts.GRP_SIZE = 7
    consts.MAX_VERSION = 4

    state_mod = types.ModuleType("libriichi.state")

    class _StubPlayerState:
        def __init__(self, seat: int):
            self.seat = seat

        def update(self, _mjai_json: str) -> None:
            return None

        def encode_obs(self, _version: int = 4, _at_kan_select: bool = False):
            import numpy as np
            return np.zeros((1012, 34), dtype=np.float32), np.ones((46,), dtype=bool)

    state_mod.PlayerState = _StubPlayerState

    mjai_mod = types.ModuleType("libriichi.mjai")
    mjai_mod.Bot = object

    mod.consts = consts
    mod.state = state_mod
    mod.mjai = mjai_mod

    sys.modules["libriichi"] = mod
    sys.modules["libriichi.consts"] = consts
    sys.modules["libriichi.state"] = state_mod
    sys.modules["libriichi.mjai"] = mjai_mod


def _install_playwright_stub_if_missing() -> None:
    if _module_available("playwright"):
        return

    pw = types.ModuleType("playwright")
    pw_impl = types.ModuleType("playwright._impl")
    pw_err = types.ModuleType("playwright._impl._errors")

    class TargetClosedError(Exception):
        pass

    pw_err.TargetClosedError = TargetClosedError
    pw_sync = types.ModuleType("playwright.sync_api")
    pw_sync.sync_playwright = None
    pw_sync.Page = object
    pw_sync.BrowserContext = object
    pw_sync.Error = Exception

    sys.modules["playwright"] = pw
    sys.modules["playwright._impl"] = pw_impl
    sys.modules["playwright._impl._errors"] = pw_err
    sys.modules["playwright.sync_api"] = pw_sync


def _install_optional_gui_stubs_if_missing() -> None:
    """在无 mitmproxy 的轻量 CI 中兜底导入。"""
    if _module_available("mitmproxy"):
        return
    mitm = types.ModuleType("mitmproxy")
    mitm_http = types.ModuleType("mitmproxy.http")
    class _Resp:
        @staticmethod
        def make(status=200, content=b"", headers=None):
            return types.SimpleNamespace(status_code=status, content=content, headers=headers or {})
    mitm_http.Response = _Resp
    mitm_http.HTTPFlow = object

    mitm_opts = types.ModuleType("mitmproxy.options")
    mitm_opts.Options = object

    mitm_tools = types.ModuleType("mitmproxy.tools")
    mitm_dump = types.ModuleType("mitmproxy.tools.dump")
    mitm_dump.DumpMaster = object
    mitm_main = types.ModuleType("mitmproxy.tools.main")

    mitm.http = mitm_http
    mitm.options = mitm_opts
    mitm.tools = mitm_tools
    mitm_tools.dump = mitm_dump
    mitm_tools.main = mitm_main

    sys.modules["mitmproxy"] = mitm
    sys.modules["mitmproxy.http"] = mitm_http
    sys.modules["mitmproxy.options"] = mitm_opts
    sys.modules["mitmproxy.tools"] = mitm_tools
    sys.modules["mitmproxy.tools.dump"] = mitm_dump
    sys.modules["mitmproxy.tools.main"] = mitm_main


_install_libriichi_stub_if_missing()
_install_playwright_stub_if_missing()
_install_optional_gui_stubs_if_missing()
