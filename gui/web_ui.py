"""现代化 Web 桌面与跨端副屏 UI 后端服务（零额外依赖，支持 3 皮肤、AKASHA v3 读牌雷达与局域网 PIN 鉴权）。"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from bot import MODEL_TYPE_STRINGS
from bot_manager import BotManager, mjai_reaction_2_guide
from common import utils
from common.lan_str import LAN_OPTIONS
from common.log_helper import LOGGER
from common.mj_helper import GameInfo, MJAI_AKA_DORAS, MJAI_TILES_34, MjaiType
from common.settings import (
    DEFAULT_UI_COLOR_MODE,
    DEFAULT_UI_THEME,
    Settings,
    UI_COLOR_MODE_WHITELIST,
    UI_THEME_WHITELIST,
)
from common.utils import Folder, GAME_MODES, GameClientType, GameMode

# ---------------------------------------------------------------------------
# 集中式静态资源、平台与安全配置注册表（避免魔数与路径散落）
# ---------------------------------------------------------------------------
WEB_DIR = Path(__file__).resolve().parent / "web"
TILES_DIR = WEB_DIR / "tiles"

DEFAULT_PORT = 18820
MAX_POST_BODY_BYTES = 65536
TILE_CACHE_CONTROL = "public, max-age=86400"
LAN_PIN_LENGTH = 6
LAN_TOKEN_BYTES = 24
APP_WINDOW_SIZE = "1180,780"

# 合法 SVG 牌面文件名正则：仅允许字母、数字、连字符，禁止斜杠/点号穿越
TILE_FILENAME_PATTERN = re.compile(r"^[A-Za-z0-9-]+\.svg$")

# 静态文本资源白名单：路由 -> (相对文件名, Content-Type, Cache-Control)
STATIC_TEXT_ASSETS: Dict[str, Tuple[str, str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8", "no-store"),
    "/index.html": ("index.html", "text/html; charset=utf-8", "no-store"),
    "/bridge.js": ("bridge.js", "application/javascript; charset=utf-8", "no-store"),
    "/manifest.json": ("manifest.json", "application/manifest+json; charset=utf-8", "no-store"),
}

# 赤宝牌到 34 种标准牌的归一化映射（契约第 3.1 节）
# 注意：common.mj_helper.MJAI_TILES_34 末尾含占位符 "?"（共 35 项），此处显式剔除取严格 34 维
TILE_LIST_34 = tuple(t for t in MJAI_TILES_34 if t != "?")
AKA_DORA_NORMALIZE_MAP: Dict[str, str] = {
    "5mr": "5m",
    "5pr": "5p",
    "5sr": "5s",
    "0m": "5m",
    "0p": "5p",
    "0s": "5s",
}
MJAI_TILE_INDEX_34: Dict[str, int] = {tile: idx for idx, tile in enumerate(TILE_LIST_34)}

# 本机回环地址集合
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})

# 跨平台桌面浏览器路径与可执行名注册表（扩展点：新增平台/浏览器只需在此追加）
PLATFORM_BROWSER_REGISTRY: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "win32": {
        "paths": (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ),
        "which": ("msedge", "chrome", "google-chrome"),
    },
    "darwin": {
        "paths": (
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ),
        "which": ("microsoft-edge", "google-chrome", "chromium"),
    },
    "linux": {
        "paths": (
            "/usr/bin/microsoft-edge",
            "/usr/bin/google-chrome",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
        ),
        "which": ("microsoft-edge", "google-chrome", "chromium", "chromium-browser"),
    },
}


def _generate_lan_pin() -> str:
    """生成 6 位纯数字局域网副屏配对 PIN 码。"""
    upper = 10 ** LAN_PIN_LENGTH
    return f"{secrets.randbelow(upper):0{LAN_PIN_LENGTH}d}"


def _find_free_port(preferred: int = DEFAULT_PORT, host: str = "127.0.0.1") -> int:
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((host, port))
                return int(s.getsockname()[1])
            except OSError:
                continue
    return DEFAULT_PORT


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


def _resolve_safe_tile_path(request_path: str) -> Optional[Path]:
    """严格白名单解析 /tiles/*.svg，彻底阻断路径穿越与任意文件读取。"""
    parsed = urlparse(request_path)
    raw_path = unquote(parsed.path)
    if not raw_path.startswith("/tiles/"):
        return None
    filename = raw_path[len("/tiles/"):]
    if ("/" in filename) or ("\\" in filename) or (".." in filename):
        return None
    if not TILE_FILENAME_PATTERN.match(filename):
        return None

    tiles_root = TILES_DIR.resolve()
    candidate = (tiles_root / filename).resolve()
    if candidate.parent != tiles_root or not candidate.is_file():
        return None
    return candidate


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


def _normalize_hand_risks(
    joint_risk_34: Optional[List[float]],
    gi: Optional[GameInfo],
    existing_hand_risks: Optional[Dict[str, float]] = None,
) -> Dict[str, float]:
    """将 34 维联合放铳风险映射到当前手牌（含赤宝 5mr/5pr/5sr 归一化）。"""
    risks: Dict[str, float] = {}
    if isinstance(existing_hand_risks, dict):
        for k, v in existing_hand_risks.items():
            try:
                risks[str(k)] = round(float(v), 4)
            except (TypeError, ValueError):
                continue

    if not joint_risk_34 or len(joint_risk_34) < len(TILE_LIST_34) or gi is None:
        return risks

    hand_tiles: List[str] = list(gi.my_tehai or [])
    if gi.my_tsumohai and gi.my_tsumohai != "?":
        hand_tiles.append(gi.my_tsumohai)

    for tile in hand_tiles:
        norm = AKA_DORA_NORMALIZE_MAP.get(tile, tile)
        idx = MJAI_TILE_INDEX_34.get(norm)
        if idx is not None:
            risks[tile] = round(float(joint_risk_34[idx]), 4)
    return risks


def _extract_belief_payload(st: Settings, bm: BotManager, gi: Optional[GameInfo]) -> Optional[Dict[str, Any]]:
    """从 BotManager 提取 AKASHA v3 读牌雷达快照并补全手牌赤宝归一化风险。"""
    if not bool(getattr(st, "enable_belief_radar", True)):
        return None

    raw_belief = None
    for getter_name in ("get_latest_belief", "get_belief_state", "get_belief_snapshot"):
        getter = getattr(bm, getter_name, None)
        if callable(getter):
            try:
                raw_belief = getter()
                break
            except Exception as e:
                LOGGER.debug("Failed to read belief via %s: %s", getter_name, e)
                return None

    if raw_belief is None:
        gs = getattr(bm, "game_state", None)
        if gs is not None:
            gs_getter = getattr(gs, "get_belief_state", None) or getattr(gs, "get_belief", None)
            if callable(gs_getter):
                try:
                    raw_belief = gs_getter()
                except Exception:
                    raw_belief = None

    if not isinstance(raw_belief, dict):
        return None

    payload = dict(raw_belief)
    joint_34 = payload.get("joint_risk_34")
    payload["hand_risks"] = _normalize_hand_risks(
        joint_34 if isinstance(joint_34, list) else None,
        gi,
        payload.get("hand_risks"),
    )
    return payload


def _detect_inference_device(bm: BotManager) -> str:
    """探测当前推理设备标识（如 cuda / cpu），无侵入且不强依赖 torch。"""
    bot = getattr(bm, "bot", None)
    if bot is not None:
        for attr in ("device", "inference_device"):
            dev = getattr(bot, attr, None)
            if dev:
                return str(dev)
        engine = getattr(bot, "engine", None)
        if engine is not None and getattr(engine, "device", None):
            return str(engine.device)
    return "cpu"


def _has_belief_radar_capability(bm: BotManager) -> bool:
    """判断当前后端是否具备 BeliefNet 读牌雷达能力。"""
    for attr in ("is_belief_radar_available", "has_belief_radar", "is_belief_ready"):
        fn = getattr(bm, attr, None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                pass
    bot = getattr(bm, "bot", None)
    if bot is not None and hasattr(bot, "belief_engine"):
        return getattr(bot, "belief_engine") is not None
    return True


def build_state_snapshot(
    st: Settings,
    bm: BotManager,
    *,
    is_local_request: bool = True,
    lan_pin: Optional[str] = None,
) -> Dict[str, Any]:
    """构建供前端与移动端渲染的完整状态快照（严格对齐契约第 3 节）。"""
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
    belief_payload = _extract_belief_payload(st, bm, gi)

    err = bm.get_game_error() or bm.main_thread_exception
    err_str = str(err) if err else None

    lan_enabled = bool(getattr(st, "enable_lan_companion", False))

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
            "auto_launch_browser": bool(st.auto_launch_browser),
            "browser_width": int(st.browser_width),
            "browser_height": int(st.browser_height),
            "ms_url": str(st.ms_url),
            "enable_chrome_ext": bool(st.enable_chrome_ext),
            "mitm_port": int(st.mitm_port),
            "upstream_proxy": str(st.upstream_proxy or ""),
            "enable_proxinject": bool(st.enable_proxinject),
            "language": str(st.language),
            "model_type": str(st.model_type),
            "model_file": str(st.model_file),
            "model_file_3p": str(st.model_file_3p),
            "akagi_ot_url": str(st.akagi_ot_url or ""),
            "akagi_ot_apikey": str(st.akagi_ot_apikey or ""),
            "mjapi_url": str(st.mjapi_url or ""),
            "mjapi_user": str(st.mjapi_user or ""),
            "mjapi_secret": str(st.mjapi_secret or ""),
            "mjapi_models": list(st.mjapi_models or []),
            "mjapi_model_select": str(st.mjapi_model_select or ""),
            "enable_overlay": bool(st.enable_overlay),
            "enable_automation": bool(st.enable_automation),
            "auto_idle_move": bool(st.auto_idle_move),
            "auto_random_move": bool(st.auto_random_move),
            "auto_dahai_drag": bool(st.auto_dahai_drag),
            "ai_randomize_choice": int(st.ai_randomize_choice),
            "auto_reply_emoji_rate": float(st.auto_reply_emoji_rate),
            "delay_random_lower": float(st.delay_random_lower),
            "delay_random_upper": float(st.delay_random_upper),
            "auto_join_game": bool(st.auto_join_game),
            "auto_join_level": int(st.auto_join_level),
            "auto_join_mode": str(st.auto_join_mode),
            # 契约第 2 节新增 7 项配置
            "enable_belief_radar": bool(getattr(st, "enable_belief_radar", True)),
            "enable_belief_overlay": bool(getattr(st, "enable_belief_overlay", True)),
            "overlay_follow_theme": bool(getattr(st, "overlay_follow_theme", False)),
            "ui_theme": str(getattr(st, "ui_theme", DEFAULT_UI_THEME)),
            "ui_color_mode": str(getattr(st, "ui_color_mode", DEFAULT_UI_COLOR_MODE)),
            "ui_show_tooltips": bool(getattr(st, "ui_show_tooltips", False)),
            "enable_lan_companion": lan_enabled,
        },
        "meta": {
            "model_types": list(MODEL_TYPE_STRINGS),
            "languages": [{"code": k, "name": v.LANGUAGE_NAME} for k, v in LAN_OPTIONS.items()],
            "game_modes": list(GAME_MODES),
            "ui_themes": sorted(UI_THEME_WHITELIST),
            "ui_color_modes": sorted(UI_COLOR_MODE_WHITELIST),
            "platform": {
                "os": sys.platform,
                "device": _detect_inference_device(bm),
                "lan_enabled": lan_enabled,
                "lan_pin": lan_pin if (lan_enabled and is_local_request) else None,
                "capabilities": {
                    "browser_control": True,
                    "overlay": True,
                    "proxinject": sys.platform == "win32",
                    "belief_radar": _has_belief_radar_capability(bm),
                },
            },
        },
        "models": _list_local_models(),
        "game": game_payload,
        "reaction": reaction_payload,
        "belief": belief_payload,
    }


def _find_platform_browser_candidates(platform_name: Optional[str] = None) -> List[str]:
    """按平台注册表收集可用的独立窗口浏览器候选路径。"""
    plat = platform_name or sys.platform
    key = plat if plat in PLATFORM_BROWSER_REGISTRY else ("linux" if plat.startswith("linux") else "win32")
    spec = PLATFORM_BROWSER_REGISTRY[key]
    candidates: List[str] = list(spec["paths"])
    for cmd in spec["which"]:
        resolved = shutil.which(cmd)
        if resolved:
            candidates.append(resolved)
    return candidates


def _launch_desktop_app_window(url: str) -> Optional[subprocess.Popen]:
    """跨平台优先用 Edge/Chrome/Chromium --app 模式打开独立窗口，无可用时回退系统默认浏览器。"""
    profile_dir = str(Path(tempfile.gettempdir()) / "mjcopilot_next_ui_profile")
    for exe in _find_platform_browser_candidates():
        if exe and os.path.exists(exe):
            try:
                return subprocess.Popen(
                    [
                        exe,
                        f"--app={url}",
                        f"--user-data-dir={profile_dir}",
                        f"--window-size={APP_WINDOW_SIZE}",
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


def _open_folder_cross_platform(folder_path: str) -> None:
    """跨平台打开本地目录：win32 用 os.startfile，macOS 用 open，Linux 用 xdg-open。"""
    if sys.platform == "win32":
        os.startfile(folder_path)  # pylint: disable=no-member
    elif sys.platform == "darwin":
        subprocess.Popen(["open", folder_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        opener = shutil.which("xdg-open")
        if opener:
            subprocess.Popen([opener, folder_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            webbrowser.open(f"file://{folder_path}")


class ModernWebGUI:
    """现代化 Web 桌面与局域网副屏 GUI（与 MainGUI 接口对齐）。"""

    def __init__(self, setting: Settings, bot_manager: BotManager, port: int = DEFAULT_PORT):
        self.st = setting
        self.bm = bot_manager
        self.bind_host = "0.0.0.0" if bool(getattr(setting, "enable_lan_companion", False)) else "127.0.0.1"
        self.port = _find_free_port(port, host=self.bind_host)
        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._app_proc: Optional[subprocess.Popen] = None
        self._lan_pin: Optional[str] = (
            _generate_lan_pin() if bool(getattr(setting, "enable_lan_companion", False)) else None
        )
        self._auth_tokens: set[str] = set()

    def _is_origin_allowed(self, origin: str, host_header: str, lan_enabled: bool) -> bool:
        """校验 POST 请求 Origin，防止跨站 CSRF。"""
        if not origin:
            return True
        parsed = urlparse(origin)
        if parsed.scheme not in ("http", "https"):
            return False
        hostname = (parsed.hostname or "").lower()
        if hostname in ("127.0.0.1", "localhost", "::1"):
            return True
        if lan_enabled and host_header:
            req_host = host_header.split(":", 1)[0].strip().lower()
            if req_host and hostname == req_host:
                return True
        return False

    def _make_handler(self):
        gui = self
        st = self.st
        bm = self.bm
        stop_event = self._stop_event
        state_lock = self._state_lock

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # pylint: disable=redefined-builtin
                return  # 静默常规 HTTP 访问日志

            def _is_local_client(self) -> bool:
                client_ip = (self.client_address[0] if self.client_address else "").strip()
                return client_ip in LOOPBACK_HOSTS

            def _check_api_auth(self) -> bool:
                """非本机请求访问 /api/state 或 /api/action 时强制校验 LAN 开关与 X-MJC-Token。"""
                if self._is_local_client():
                    return True
                if not bool(getattr(st, "enable_lan_companion", False)):
                    self._send_json({"ok": False, "error": "lan companion disabled"}, HTTPStatus.FORBIDDEN)
                    return False
                token = (self.headers.get("X-MJC-Token") or "").strip()
                if not token or token not in gui._auth_tokens:
                    self._send_json({"ok": False, "error": "unauthorized"}, HTTPStatus.UNAUTHORIZED)
                    return False
                return True

            def _send_bytes(self, raw: bytes, content_type: str, cache_control: str = "no-store", status: int = HTTPStatus.OK):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", cache_control)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_json(self, obj: Any, status: int = HTTPStatus.OK):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self._send_bytes(raw, "application/json; charset=utf-8", "no-store", status)

            def _read_json_body(self) -> Optional[Dict[str, Any]]:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length > MAX_POST_BODY_BYTES:
                    self._send_json({"ok": False, "error": "payload too large"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                    return None
                body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    data = json.loads(body.decode("utf-8"))
                    if not isinstance(data, dict):
                        raise ValueError("json root must be object")
                    return data
                except Exception:
                    self._send_json({"ok": False, "error": "invalid json"}, HTTPStatus.BAD_REQUEST)
                    return None

            def do_GET(self):  # pylint: disable=invalid-name
                parsed_path = urlparse(self.path).path

                if parsed_path in STATIC_TEXT_ASSETS:
                    rel_name, ctype, cache_ctrl = STATIC_TEXT_ASSETS[parsed_path]
                    file_path = WEB_DIR / rel_name
                    if not file_path.is_file():
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    self._send_bytes(file_path.read_bytes(), ctype, cache_ctrl)
                    return

                if parsed_path.startswith("/tiles/"):
                    tile_path = _resolve_safe_tile_path(self.path)
                    if tile_path is None:
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    self._send_bytes(tile_path.read_bytes(), "image/svg+xml", TILE_CACHE_CONTROL)
                    return

                if parsed_path == "/api/state":
                    if not self._check_api_auth():
                        return
                    snapshot = build_state_snapshot(
                        st,
                        bm,
                        is_local_request=self._is_local_client(),
                        lan_pin=gui._lan_pin,
                    )
                    self._send_json(snapshot)
                    return

                self.send_error(HTTPStatus.NOT_FOUND)

            def do_POST(self):  # pylint: disable=invalid-name
                parsed_path = urlparse(self.path).path
                lan_enabled = bool(getattr(st, "enable_lan_companion", False))

                # 局域网 PIN 换 Token 鉴权端点
                if parsed_path == "/api/auth":
                    if not lan_enabled and not self._is_local_client():
                        self._send_json({"ok": False, "error": "lan companion disabled"}, HTTPStatus.FORBIDDEN)
                        return
                    req = self._read_json_body()
                    if req is None:
                        return
                    pin = str(req.get("pin") or "").strip()
                    expected_pin = gui._lan_pin or ""
                    if not expected_pin or not hmac.compare_digest(pin, expected_pin):
                        self._send_json({"ok": False, "error": "invalid pin"}, HTTPStatus.UNAUTHORIZED)
                        return
                    token = secrets.token_urlsafe(LAN_TOKEN_BYTES)
                    with state_lock:
                        gui._auth_tokens.add(token)
                    self._send_json({"ok": True, "token": token})
                    return

                if parsed_path != "/api/action":
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return

                origin = (self.headers.get("Origin") or "").strip()
                host_hdr = (self.headers.get("Host") or "").strip()
                if not gui._is_origin_allowed(origin, host_hdr, lan_enabled):
                    self._send_json({"ok": False, "error": "forbidden origin"}, HTTPStatus.FORBIDDEN)
                    return

                if not self._check_api_auth():
                    return

                req = self._read_json_body()
                if req is None:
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
                        # --- 契约第 3.3 节新增 7 项白名单动作 ---
                        elif action == "set_theme":
                            val = str(req.get("value") or "").strip()
                            if val not in UI_THEME_WHITELIST:
                                self._send_json({"ok": False, "error": "invalid ui_theme"}, HTTPStatus.BAD_REQUEST)
                                return
                            st.ui_theme = val
                            st.save_json()
                        elif action == "set_color_mode":
                            val = str(req.get("value") or "").strip()
                            if val not in UI_COLOR_MODE_WHITELIST:
                                self._send_json({"ok": False, "error": "invalid ui_color_mode"}, HTTPStatus.BAD_REQUEST)
                                return
                            st.ui_color_mode = val
                            st.save_json()
                        elif action == "toggle_tooltips":
                            st.ui_show_tooltips = bool(req.get("value"))
                            st.save_json()
                        elif action == "toggle_belief_radar":
                            st.enable_belief_radar = bool(req.get("value"))
                            st.save_json()
                        elif action == "toggle_belief_overlay":
                            st.enable_belief_overlay = bool(req.get("value"))
                            st.save_json()
                        elif action == "toggle_overlay_follow_theme":
                            st.overlay_follow_theme = bool(req.get("value"))
                            st.save_json()
                        elif action == "toggle_lan_companion":
                            enabled = bool(req.get("value"))
                            st.enable_lan_companion = enabled
                            if enabled and not gui._lan_pin:
                                gui._lan_pin = _generate_lan_pin()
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
                            need_bot_reload = False
                            need_restart_mitm = False
                            allowed_names = {""} | {m["name"] for m in _list_local_models()}

                            if "auto_launch_browser" in req:
                                st.auto_launch_browser = bool(req["auto_launch_browser"])
                            if "browser_width" in req and "browser_height" in req:
                                bw, bh = int(req["browser_width"]), int(req["browser_height"])
                                if 320 <= bw <= 7680 and 240 <= bh <= 4320:
                                    st.browser_width, st.browser_height = bw, bh
                            if "ms_url" in req and str(req["ms_url"]).strip():
                                st.ms_url = str(req["ms_url"]).strip()
                            if "enable_chrome_ext" in req:
                                st.enable_chrome_ext = bool(req["enable_chrome_ext"])
                            if "mitm_port" in req:
                                mp = int(req["mitm_port"])
                                if st.valid_mitm_port(mp) and mp != st.mitm_port:
                                    st.mitm_port = mp
                                    need_restart_mitm = True
                            if "upstream_proxy" in req:
                                up = str(req["upstream_proxy"]).strip()
                                if up != st.upstream_proxy:
                                    st.upstream_proxy = up
                                    need_restart_mitm = True
                            if "enable_proxinject" in req:
                                pi = bool(req["enable_proxinject"])
                                if pi != st.enable_proxinject:
                                    st.enable_proxinject = pi
                                    need_restart_mitm = True
                            if "language" in req and req["language"] in LAN_OPTIONS:
                                st.language = str(req["language"])

                            # 外观、读牌雷达与局域网副屏配置
                            if "ui_theme" in req:
                                val = str(req["ui_theme"]).strip()
                                if val not in UI_THEME_WHITELIST:
                                    self._send_json({"ok": False, "error": "invalid ui_theme"}, HTTPStatus.BAD_REQUEST)
                                    return
                                st.ui_theme = val
                            if "ui_color_mode" in req:
                                val = str(req["ui_color_mode"]).strip()
                                if val not in UI_COLOR_MODE_WHITELIST:
                                    self._send_json({"ok": False, "error": "invalid ui_color_mode"}, HTTPStatus.BAD_REQUEST)
                                    return
                                st.ui_color_mode = val
                            if "ui_show_tooltips" in req:
                                st.ui_show_tooltips = bool(req["ui_show_tooltips"])
                            if "enable_belief_radar" in req:
                                st.enable_belief_radar = bool(req["enable_belief_radar"])
                            if "enable_belief_overlay" in req:
                                st.enable_belief_overlay = bool(req["enable_belief_overlay"])
                            if "overlay_follow_theme" in req:
                                st.overlay_follow_theme = bool(req["overlay_follow_theme"])
                            if "enable_lan_companion" in req:
                                lan_val = bool(req["enable_lan_companion"])
                                if lan_val != bool(getattr(st, "enable_lan_companion", False)):
                                    need_restart_mitm = True
                                st.enable_lan_companion = lan_val
                                if lan_val and not gui._lan_pin:
                                    gui._lan_pin = _generate_lan_pin()

                            # AI 模型配置
                            if "model_type" in req and req["model_type"] in MODEL_TYPE_STRINGS:
                                if st.model_type != req["model_type"]:
                                    st.model_type = str(req["model_type"])
                                    need_bot_reload = True
                            for mf_key in ("model_file", "model_file_3p"):
                                if mf_key in req:
                                    val = str(req[mf_key] or "").strip()
                                    if ("/" in val) or ("\\" in val) or (val not in allowed_names):
                                        self._send_json({"ok": False, "error": f"{mf_key} not in whitelist"}, HTTPStatus.BAD_REQUEST)
                                        return
                                    if getattr(st, mf_key) != val:
                                        setattr(st, mf_key, val)
                                        need_bot_reload = True
                            for str_key in ("akagi_ot_url", "akagi_ot_apikey", "mjapi_url", "mjapi_user", "mjapi_secret", "mjapi_model_select"):
                                if str_key in req:
                                    val = str(req[str_key] or "").strip()
                                    if getattr(st, str_key) != val:
                                        setattr(st, str_key, val)
                                        need_bot_reload = True

                            # 自动打牌与拟人化
                            if "auto_idle_move" in req:
                                st.auto_idle_move = bool(req["auto_idle_move"])
                            if "auto_random_move" in req:
                                st.auto_random_move = bool(req["auto_random_move"])
                            if "auto_dahai_drag" in req:
                                st.auto_dahai_drag = bool(req["auto_dahai_drag"])
                            if "ai_randomize_choice" in req:
                                st.ai_randomize_choice = max(0, min(5, int(req["ai_randomize_choice"])))
                            if "auto_reply_emoji_rate" in req:
                                st.auto_reply_emoji_rate = max(0.0, min(1.0, float(req["auto_reply_emoji_rate"])))
                            if "delay_random_lower" in req:
                                st.delay_random_lower = max(0.0, float(req["delay_random_lower"]))
                            if "delay_random_upper" in req:
                                st.delay_random_upper = max(st.delay_random_lower, float(req["delay_random_upper"]))

                            # 自动续局
                            if "auto_join_level" in req:
                                lv = int(req["auto_join_level"])
                                if 0 <= lv <= 4:
                                    st.auto_join_level = lv
                            if "auto_join_mode" in req and req["auto_join_mode"] in GAME_MODES:
                                st.auto_join_mode = str(req["auto_join_mode"])

                            st.save_json()
                            if need_bot_reload:
                                bm.set_bot_update()
                            snapshot = build_state_snapshot(
                                st,
                                bm,
                                is_local_request=self._is_local_client(),
                                lan_pin=gui._lan_pin,
                            )
                            self._send_json({
                                "ok": True,
                                "need_restart_mitm": need_restart_mitm,
                                "reloading_bot": need_bot_reload,
                                "state": snapshot,
                            })
                            return
                        elif action == "open_log_folder":
                            log_dir = utils.sub_folder(Folder.LOG)
                            _open_folder_cross_platform(log_dir)
                        elif action == "shutdown":
                            stop_event.set()
                        else:
                            self._send_json({"ok": False, "error": f"unknown action: {action}"}, HTTPStatus.BAD_REQUEST)
                            return

                    snapshot = build_state_snapshot(
                        st,
                        bm,
                        is_local_request=self._is_local_client(),
                        lan_pin=gui._lan_pin,
                    )
                    self._send_json({"ok": True, "state": snapshot})
                except Exception as e:
                    LOGGER.error("Web UI action %s failed: %s", action, e, exc_info=True)
                    self._send_json({"ok": False, "error": str(e)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        return _Handler

    def start_server_only(self) -> str:
        """启动本地/局域网 HTTP 服务（默认仅绑定 127.0.0.1；开启局域网副屏时绑定 0.0.0.0）。"""
        lan_enabled = bool(getattr(self.st, "enable_lan_companion", False))
        self.bind_host = "0.0.0.0" if lan_enabled else "127.0.0.1"
        if lan_enabled and not self._lan_pin:
            self._lan_pin = _generate_lan_pin()
        self._server = ThreadingHTTPServer((self.bind_host, self.port), self._make_handler())
        self.port = int(self._server.server_address[1])
        t = threading.Thread(target=self._server.serve_forever, name="WebUIThread", daemon=True)
        t.start()
        return f"http://127.0.0.1:{self.port}/"

    def mainloop(self):
        """启动 BotManager 与现代 Web 桌面窗口，阻塞直到用户点退出或 Ctrl+C。"""
        self.bm.start()
        url = self.start_server_only()
        LOGGER.info("Modern Web UI listening at %s (bind=%s)", url, self.bind_host)
        print(f"\n[MahjongCopilot Next] Web UI 已启动: {url}")
        if self._lan_pin and self.bind_host == "0.0.0.0":
            print(f"[MahjongCopilot Next] 局域网副屏已启用，6 位配对 PIN: {self._lan_pin}")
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
