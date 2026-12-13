"""现代化 Web 桌面 UI 后端桥接（零额外依赖，原生 Edge/Chrome --app 独立窗口模式）。"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

from bot_manager import BotManager, mjai_reaction_2_guide
from common import utils
from common.log_helper import LOGGER
from common.mj_helper import GameInfo, MJAI_AKA_DORAS, MJAI_TILES_34, MjaiType
from common.settings import Settings
from common.utils import Folder, GameClientType, GameMode


WEB_DIR = Path(__file__).resolve().parent / "web"


def _find_free_port(preferred: int = 18820) -> int:
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return int(s.getsockname()[1])
            except OSError:
                continue
    return 18820


def _list_local_models() -> List[Dict[str, Any]]:
    model_dir = Path(utils.sub_folder(Folder.MODEL))
    if not model_dir.exists():
        return []
    out: List[Dict[str, Any]] = []
    for p in sorted(model_dir.glob("*.pth")):
        name = p.name
        size_mb = round(p.stat().st_size / (1024 * 1024), 1)
        badge = "3-Seed 王者" if "M00" in name or "3seed" in name.lower() else ("3P" if "3p" in name.lower() else "4P")
        out.append({"name": name, "size_mb": size_mb, "badge": badge})
    return out


def _extract_reaction_payload(reaction: Optional[dict], lan_str) -> Optional[Dict[str, Any]]:
    if not reaction:
        return None
    try:
        guide_str, _ = mjai_reaction_2_guide(reaction, 5, lan_str)
    except Exception:
        guide_str = str(reaction.get("type", ""))

    re_type = reaction.get("type", "")
    primary_tile = reaction.get("pai")
    if re_type == MjaiType.REACH and isinstance(reaction.get("reach_dahai"), dict):
        primary_tile = reaction["reach_dahai"].get("pai")
    elif re_type == MjaiType.ANKAN and reaction.get("consumed"):
        primary_tile = reaction["consumed"][0]

    options = []
    for code, weight in (reaction.get("meta_options") or [])[:5]:
        is_tile = (code in MJAI_TILES_34) or (code in MJAI_AKA_DORAS)
        label = lan_str.mjai2str(code) if hasattr(lan_str, "mjai2str") else str(code)
        options.append({
            "code": str(code),
            "label": str(label),
            "is_tile": bool(is_tile),
            "prob": round(float(weight) * 100.0, 1),
        })

    return {
        "type": str(re_type),
        "title": guide_str,
        "primary_tile": primary_tile,
        "consumed": reaction.get("consumed") or [],
        "options": options,
    }


def build_state_snapshot(st: Settings, bm: BotManager) -> Dict[str, Any]:
    """构建供前端 250ms 渲染的完整状态快照。"""
    client_type = bm.get_game_client_type()
    client_name = client_type.name if client_type else None

    bot_modes: List[str] = []
    bot_info = ""
    if bm.is_bot_created() and bm.bot is not None:
        bot_modes = [m.value for m in GameMode if m in bm.bot.supported_modes]
        bot_info = getattr(bm.bot, "info_str", "") or ""

    gi: Optional[GameInfo] = bm.get_game_info()
    game_payload = None
    if gi is not None:
        game_payload = {
            "bakaze": gi.bakaze,
            "jikaze": gi.jikaze,
            "kyoku": gi.kyoku,
            "honba": gi.honba,
            "my_tehai": list(gi.my_tehai) if gi.my_tehai else [],
            "my_tsumohai": gi.my_tsumohai,
            "self_reached": bool(gi.self_reached),
            "self_seat": gi.self_seat,
            "player_reached": list(gi.player_reached) if gi.player_reached else [False] * 4,
        }

    pending = bm.get_pending_reaction()
    reaction_payload = _extract_reaction_payload(pending, st.lan())

    err = bm.get_game_error() or bm.main_thread_exception
    err_str = str(err) if err else None

    return {
        "status": {
            "bot_created": bm.is_bot_created(),
            "bot_loading": bool(bm.is_loading_bot),
            "bot_modes": bot_modes,
            "bot_info": bot_info,
            "in_game": bm.is_in_game(),
            "syncing": bool(bm.is_game_syncing()),
            "calculating": bool(bm.is_bot_calculating()),
            "browser_running": bool(bm.browser.is_running()),
            "mitm_running": bool(bm.mitm_server.is_running()),
            "client_type": client_name,
            "error": err_str,
        },
        "settings": {
            "model_type": st.model_type,
            "model_file": st.model_file,
            "model_file_3p": st.model_file_3p,
            "enable_overlay": bool(st.enable_overlay),
            "enable_automation": bool(st.enable_automation),
            "auto_join_game": bool(st.auto_join_game),
            "auto_dahai_drag": bool(st.auto_dahai_drag),
            "delay_random_lower": float(st.delay_random_lower),
            "delay_random_upper": float(st.delay_random_upper),
            "mitm_port": int(st.mitm_port),
            "upstream_proxy": str(st.upstream_proxy or ""),
            "ms_url": str(st.ms_url),
        },
        "models": _list_local_models(),
        "game": game_payload,
        "reaction": reaction_payload,
    }


def _launch_desktop_app_window(url: str) -> Optional[subprocess.Popen]:
    """优先用本机 Edge/Chrome --app 模式（独立 profile）打开无地址栏原生桌面窗口。"""
    import tempfile
    profile_dir = str(Path(tempfile.gettempdir()) / "mjcopilot_next_ui_profile")
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        shutil.which("msedge"),
        shutil.which("chrome"),
        shutil.which("google-chrome"),
    ]
    for exe in candidates:
        if exe and os.path.exists(exe):
            try:
                return subprocess.Popen(
                    [
                        exe,
                        f"--app={url}",
                        f"--user-data-dir={profile_dir}",
                        "--window-size=1080,740",
                        "--no-first-run",
                        "--no-default-browser-check",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception as e:
                LOGGER.warning("Failed to launch app window via %s: %s", exe, e)
    webbrowser.open(url)
    return None


class ModernWebGUI:
    """现代化 Web 桌面 GUI（与 MainGUI 接口对齐，直接替换老旧 Tkinter）。"""

    def __init__(self, setting: Settings, bot_manager: BotManager, port: int = 18820):
        self.st = setting
        self.bm = bot_manager
        self.port = _find_free_port(port)
        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._app_proc: Optional[subprocess.Popen] = None

    def _make_handler(self):
        st = self.st
        bm = self.bm
        stop_event = self._stop_event
        state_lock = self._state_lock

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # pylint: disable=redefined-builtin
                return  # 静默常规 HTTP 访问日志

            def _send_json(self, obj: Any, status: int = HTTPStatus.OK):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # pylint: disable=invalid-name
                if self.path in ("/", "/index.html"):
                    html_path = WEB_DIR / "index.html"
                    raw = html_path.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                elif self.path == "/api/state":
                    self._send_json(build_state_snapshot(st, bm))
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)

            def do_POST(self):  # pylint: disable=invalid-name
                if self.path != "/api/action":
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                # 防 CSRF：若携带 Origin，仅允许本机回环源
                origin = (self.headers.get("Origin") or "").strip().lower()
                if origin and not (
                    origin.startswith("http://127.0.0.1:") or origin.startswith("http://localhost:")
                ):
                    self._send_json({"ok": False, "error": "forbidden origin"}, HTTPStatus.FORBIDDEN)
                    return
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length > 65536:
                    self._send_json({"ok": False, "error": "payload too large"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                    return
                body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    req = json.loads(body.decode("utf-8"))
                except Exception:
                    self._send_json({"ok": False, "error": "invalid json"}, HTTPStatus.BAD_REQUEST)
                    return

                action = req.get("action")
                try:
                    with state_lock:
                        if action == "start_browser":
                            if not bm.browser.is_running() and bm.get_game_client_type() != GameClientType.PROXY:
                                bm.start_browser()
                        elif action == "toggle_overlay":
                            if bool(req.get("value")):
                                bm.enable_overlay()
                            else:
                                bm.disable_overlay()
                            st.save_json()
                        elif action == "toggle_automation":
                            if bool(req.get("value")):
                                bm.enable_automation()
                            else:
                                bm.disable_automation()
                            st.save_json()
                        elif action == "toggle_autojoin":
                            if bool(req.get("value")):
                                bm.enable_autojoin()
                            else:
                                bm.disable_autojoin()
                            st.save_json()
                        elif action == "select_model":
                            model_file = str(req.get("model_file") or "").strip()
                            allowed_names = {m["name"] for m in _list_local_models()}
                            if (not model_file) or ("/" in model_file) or ("\\" in model_file) or (model_file not in allowed_names):
                                self._send_json({"ok": False, "error": "model not in local models whitelist"}, HTTPStatus.BAD_REQUEST)
                                return
                            st.model_type = "Local"
                            st.model_file = model_file
                            st.save_json()
                            bm.set_bot_update()
                        elif action == "save_settings":
                            if "upstream_proxy" in req:
                                st.upstream_proxy = str(req["upstream_proxy"]).strip()
                            if "delay_random_lower" in req:
                                st.delay_random_lower = max(0.0, float(req["delay_random_lower"]))
                            if "delay_random_upper" in req:
                                st.delay_random_upper = max(st.delay_random_lower, float(req["delay_random_upper"]))
                            if "auto_dahai_drag" in req:
                                st.auto_dahai_drag = bool(req["auto_dahai_drag"])
                            st.save_json()
                        elif action == "shutdown":
                            stop_event.set()
                        else:
                            self._send_json({"ok": False, "error": f"unknown action: {action}"}, HTTPStatus.BAD_REQUEST)
                            return
                    self._send_json({"ok": True, "state": build_state_snapshot(st, bm)})
                except Exception as e:
                    LOGGER.error("Web UI action %s failed: %s", action, e, exc_info=True)
                    self._send_json({"ok": False, "error": str(e)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        return _Handler

    def start_server_only(self) -> str:
        """仅启动本地 HTTP 服务（供自动化测试或浏览器直连使用）。"""
        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), self._make_handler())
        t = threading.Thread(target=self._server.serve_forever, name="WebUIThread", daemon=True)
        t.start()
        return f"http://127.0.0.1:{self.port}/"

    def mainloop(self):
        """启动 BotManager 与现代 Web 桌面窗口，阻塞直到用户点退出或 Ctrl+C。"""
        self.bm.start()
        url = self.start_server_only()
        LOGGER.info("Modern Web UI listening at %s", url)
        print(f"\n[MahjongCopilot Next] Web UI 已启动: {url}")
        print("[MahjongCopilot Next] 请在窗口点击「退出」按钮或按 Ctrl+C 结束程序。\n", flush=True)
        self._app_proc = _launch_desktop_app_window(url)

        try:
            # 绝不因 Edge/Chrome 启动器子进程把窗口委派给主进程而误退出；
            # 仅响应 UI「退出」按钮 (/api/action shutdown) 或终端 Ctrl+C。
            # 同时驱动 BotManager 刷新局内 Overlay 叠层（原由旧 Tkinter 定时器驱动）。
            while not self._stop_event.is_set():
                try:
                    if hasattr(self.bm, "update_overlay"):
                        self.bm.update_overlay()
                except Exception as e:
                    LOGGER.debug("update_overlay tick error: %s", e)
                self._stop_event.wait(0.2)
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()

    def shutdown(self):
        self._stop_event.set()
        try:
            self.st.save_json()
        except Exception:
            pass
        try:
            if self.bm.is_running():
                self.bm.stop(True)
        except Exception:
            pass
        try:
            if self._server is not None:
                self._server.shutdown()
                self._server.server_close()
        except Exception:
            pass
