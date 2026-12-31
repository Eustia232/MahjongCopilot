"""现代化 Web 桌面与跨端副屏 UI 后端服务（零额外依赖，支持 3 皮肤、AKASHA v3 读牌雷达与局域网 PIN 鉴权）。"""

from __future__ import annotations

import hmac
import json
import math
import time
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
from urllib.parse import parse_qs, unquote, urlparse

from bot import MODEL_TYPE_STRINGS
from bot_manager import BotManager, mjai_reaction_2_guide
from common import utils
from common.lan_str import LAN_OPTIONS
from common.log_helper import LOGGER, LogHelper
from common.game_history import get_history_image_path, query_game_history
from common.mj_helper import GameInfo, MJAI_AKA_DORAS, MJAI_TILES_34, MjaiType
from common.scheduler import PlanValidationError as _SchedulePlanError
from common.scheduler import normalize_plans as _normalize_schedule_plans
from common.browser_profiles import ProfileError
from common.run_profile import normalize_scheduled_settings
from common.settings import (
    BROWSER_WS_CAPTURE_MODES,
    DEFAULT_UI_COLOR_MODE,
    DEFAULT_UI_THEME,
    Settings,
    local_model_files,
    model_category,
    QUICK_STOP_MODES,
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
LAN_PIN_TTL = 300
LAN_FAILURE_LIMIT = 5
LAN_LOCK_SECONDS = 60
APP_WINDOW_SIZE = "1180,780"

# 合法 SVG 牌面文件名正则：仅允许字母、数字、连字符，禁止斜杠/点号穿越
TILE_FILENAME_PATTERN = re.compile(r"^[A-Za-z0-9-]+\.svg$")

# 静态文本资源白名单：路由 -> (相对文件名, Content-Type, Cache-Control)
STATIC_TEXT_ASSETS: Dict[str, Tuple[str, str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8", "no-store"),
    "/index.html": ("index.html", "text/html; charset=utf-8", "no-store"),
    "/bridge.js": ("bridge.js", "application/javascript; charset=utf-8", "no-store"),
    "/manifest.json": ("manifest.json", "application/manifest+json; charset=utf-8", "no-store"),
    "/icon.png": ("icon.png", "image/png", "public, max-age=86400"),
    "/icon-192.png": ("icon-192.png", "image/png", "public, max-age=86400"),
}

# Local live-log viewer limits (byte-oriented incremental tailing).
LOG_TAIL_DEFAULT_BYTES = 131072
LOG_TAIL_MAX_BYTES = 1048576
LOG_CHUNK_MAX_BYTES = 262144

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
    out = []
    for p in local_model_files():
        name = p.name
        category = model_category(p)
        badge = "3-Seed 王者" if category == "4p" and "3seed" in name.lower() else category.upper()
        out.append({"name": name, "category": category, "size_mb": round(p.stat().st_size / 2**20, 1), "badge": badge})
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


def mask_proxy(value):
    if "@" not in value:
        return value
    try:
        parsed = urlparse(value if "://" in value else "//" + value)
        if not parsed.hostname:
            return "***"
        host = parsed.hostname
        if ":" in host:
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port is not None else ""
        scheme = f"{parsed.scheme}://" if parsed.scheme else ""
        return f"{scheme}***:***@{host}{port}"
    except ValueError:
        return "***"


def _display_belief(belief):
    if not belief:
        return None

    def tile_probs(items):
        return [{k: item[k] for k in ("tile", "prob") if k in item} for item in items]

    display = {k: belief[k] for k in ("enabled", "mode", "infer_ms", "joint_risk_34") if k in belief}
    display["hand_risks"] = {tile: risk for tile, risk in belief.get("hand_risks", {}).items()
                             if tile in MJAI_TILE_INDEX_34 or tile in AKA_DORA_NORMALIZE_MAP}
    display["danger_tiles"] = tile_probs(belief.get("danger_tiles", []))
    display["opponents"] = []
    for opponent in belief.get("opponents", []):
        entry = {k: opponent[k] for k in ("rel_seat", "label", "riichi", "tenpai_prob",
                                          "expected_shanten", "furiten_prob") if k in opponent}
        entry["top_waits"] = tile_probs(opponent.get("top_waits", []))
        display["opponents"].append(entry)
    return display


def _build_schedule_snapshot(bm) -> dict:
    """Return the scheduler status for the UI/diagnose payloads; never raise."""
    try:
        sched = getattr(bm, "scheduler", None)
        if sched is not None:
            return sched.get_status()
    except Exception as exc:  # pylint: disable=broad-except
        LOGGER.warning("build schedule snapshot failed: %s", exc)
    return {"enabled": False, "phase": "off", "summary": "定时：未启用", "next_text": ""}


def _build_profile_snapshot(bm) -> dict:
    """Return browser-account profile list/status; never expose passwords."""
    try:
        getter = getattr(bm, "get_profile_state", None)
        if callable(getter):
            return getter()
    except Exception as exc:  # pylint: disable=broad-except
        LOGGER.warning("build profile snapshot failed: %s", exc)
    return {"active_id": None, "items": []}


def _active_log_path() -> Optional[Path]:
    """Return the current process log file, falling back to newest matching log."""
    name = getattr(LogHelper, "log_file_name", None)
    if isinstance(name, str) and name:
        path = Path(name)
        try:
            # Configured current-process log: if it has not been created yet,
            # report missing instead of silently tailing a stale previous run.
            return path if path.is_file() else None
        except OSError:
            return None
    try:
        log_dir = Path(utils.sub_folder(utils.Folder.LOG))
        candidates = []
        for path in log_dir.glob("majsoul_copilot_*.log"):
            try:
                if path.is_file():
                    candidates.append((path.stat().st_mtime, path))
            except OSError:
                continue
        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            return candidates[0][1]
    except Exception:  # pylint: disable=broad-except
        pass
    return None


def read_log_stream(
    offset: int = 0,
    tail_bytes: int = 0,
    expected_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Read a complete-line UTF-8 chunk from the active log (local viewer only).

    Initial/tail or reset requests return the last *tail_bytes* bytes aligned
    to a line start.  Incremental requests read forward from *offset* and only
    return complete newline-terminated lines so UTF-8 characters are never
    split across responses.  The caller asks again if ``has_more`` is true.
    """
    path = _active_log_path()
    if path is None:
        return {"ok": True, "name": "", "size": 0, "mtime": 0, "offset": 0,
                "data": "", "reset": True, "has_more": False, "missing": True}
    try:
        stat = path.stat()
        size = int(stat.st_size)
    except OSError:
        return {"ok": False, "error": "log unavailable"}

    # A different/new log file (e.g. after a restart) resets the reader to tail.
    if expected_name and expected_name != path.name:
        tail_bytes = max(tail_bytes, LOG_TAIL_DEFAULT_BYTES)

    reset = False
    has_more = False
    raw = b""
    new_offset = 0
    try:
        if tail_bytes > 0 or offset < 0 or offset > size:
            tail = max(0, min(int(tail_bytes or LOG_TAIL_DEFAULT_BYTES), LOG_TAIL_MAX_BYTES))
            start = max(0, size - tail)
            with path.open("rb") as fh:
                fh.seek(start)
                raw = fh.read(size - start)
            if start > 0:
                first_nl = raw.find(b"\n")
                if first_nl != -1:
                    raw = raw[first_nl + 1:]
                    start += first_nl + 1
                else:
                    raw = b""
                    start = size
            reset = True
            new_offset = start + len(raw)
        else:
            start = max(0, offset)
            with path.open("rb") as fh:
                fh.seek(start)
                raw = fh.read(min(size - start, LOG_CHUNK_MAX_BYTES))
            last_nl = raw.rfind(b"\n")
            if last_nl == -1:
                raw = b""
            else:
                raw = raw[:last_nl + 1]
            new_offset = start + len(raw)
            has_more = bool(raw) and new_offset < size and (new_offset - start) >= LOG_CHUNK_MAX_BYTES
    except OSError:
        return {"ok": False, "error": "log unavailable"}

    return {
        "ok": True,
        "name": path.name,
        "size": size,
        "mtime": stat.st_mtime,
        "offset": new_offset,
        "data": raw.decode("utf-8", errors="replace"),
        "reset": reset,
        "has_more": has_more,
        "missing": False,
    }


def read_log_stream_query(query: str) -> Dict[str, Any]:
    """Parse ``/api/logs`` query parameters and return a log chunk payload."""
    qs = parse_qs(query or "", keep_blank_values=True)

    def _first(key: str) -> Optional[str]:
        values = qs.get(key)
        return values[0] if values else None

    try:
        offset = int(_first("offset") or "0")
    except (TypeError, ValueError):
        offset = 0
    try:
        tail = int(_first("tail") or "0")
    except (TypeError, ValueError):
        tail = 0
    tail = max(0, min(tail, LOG_TAIL_MAX_BYTES))
    if offset < 0:
        tail = max(tail, LOG_TAIL_DEFAULT_BYTES)
        offset = 0
    return read_log_stream(offset=offset, tail_bytes=tail, expected_name=_first("name"))


def build_state_snapshot(st, bm, *, is_local_request=True, lan_pin=None):
    with st._state_lock:
        runtime_overrides = (
            st.get_runtime_overrides() if hasattr(st, "get_runtime_overrides") else {}
        )
        manual_st = st.manual_view() if hasattr(st, "manual_view") else st
        snap = _snapshot(manual_st, bm, is_local_request=is_local_request, lan_pin=lan_pin)
        if is_local_request and isinstance(snap, dict):
            snap["runtime"] = {
                "overrides": dict(runtime_overrides),
                "active": bool(runtime_overrides),
            }
        return snap


def _snapshot(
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
    err_str = type(err).__name__ if err else None

    lan_enabled = bool(getattr(st, "enable_lan_companion", False))

    snapshot = {
        "status": {
            "bot_created": bm.is_bot_created(),
            "bot_loading": bool(bm.is_loading_bot),
            "bot_modes": bot_modes,
            "bot_info": bot_info,
            "in_game": bm.is_in_game(),
            "syncing": bool(bm.is_game_syncing()),
            "calculating": bool(bm.is_bot_calculating()),
            "browser_running": bool(bm.browser.is_running()),
            "browser_headless": bool(getattr(bm.browser, "headless", False) and bm.browser.is_running()),
            "mitm_running": bool(bm.mitm_server.is_running()),
            "client_type": client_name,
            "error": err_str,
            "quick_stop": (
                bm.get_quick_stop_status()
                if hasattr(bm, "get_quick_stop_status") else {}
            ),
            "runtime_control": (
                bm.get_runtime_control_status()
                if hasattr(bm, "get_runtime_control_status") else {}
            ),
        },
        "settings": {
            "auto_launch_browser": bool(st.auto_launch_browser),
            "browser_width": int(st.browser_width),
            "browser_height": int(st.browser_height),
            "headless_mode": bool(getattr(st, "headless_mode", False)),
            "watch_window": bool(getattr(st, "watch_window", True)),
            "watch_embedded": bool(getattr(st, "watch_embedded", True)),
            "browser_ws_capture": str(getattr(st, "browser_ws_capture", "playwright")),
            "hardware_headless": bool(getattr(st, "hardware_headless", True)),
            "auto_maka_rating": bool(getattr(st, "auto_maka_rating", False)),
            "ms_url": str(st.ms_url),
            "enable_chrome_ext": bool(st.enable_chrome_ext),
            "mitm_port": int(st.mitm_port),
            "upstream_proxy": mask_proxy(st.upstream_proxy or ""),
            "upstream_proxy_has_auth": "@" in (st.upstream_proxy or ""),
            "enable_proxinject": bool(st.enable_proxinject),
            "language": str(st.language),
            "model_type": str(st.model_type),
            "model_file": str(st.model_file),
            "model_file_3p": str(st.model_file_3p),
            "akagi_ot_url": str(st.akagi_ot_url or ""),
            "akagi_ot_apikey_configured": bool(st.akagi_ot_apikey),
            "mjapi_url": str(st.mjapi_url or ""),
            "mjapi_user": str(st.mjapi_user or ""),
            "mjapi_secret_configured": bool(st.mjapi_secret),
            "mjapi_models": list(st.mjapi_models or []),
            "mjapi_model_select": str(st.mjapi_model_select or ""),
            "enable_overlay": bool(st.enable_overlay),
            "enable_automation": bool(st.enable_automation),
            "auto_idle_move": bool(st.auto_idle_move),
            "auto_random_move": bool(st.auto_random_move),
            "auto_dahai_drag": bool(st.auto_dahai_drag),
            "ai_randomize_enabled": bool(getattr(st, "ai_randomize_enabled", True)),
            "ai_randomize_level": int(getattr(st, "ai_randomize_level", 2)),
            "quick_stop_mode": str(getattr(st, "quick_stop_mode", "off")),
            "quick_stop_games": int(getattr(st, "quick_stop_games", 3)),
            "quick_stop_minutes": int(getattr(st, "quick_stop_minutes", 120)),
            "quick_stop_finish_game": bool(getattr(st, "quick_stop_finish_game", True)),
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
            # scheduled auto-play settings: master switch + list of daily plans
            "schedule_enabled": bool(getattr(st, "schedule_enabled", False)),
            "schedule_plans": [
                {**p, "days": list(p.get("days", []))}
                for p in getattr(st, "schedule_plans", [])
                if isinstance(p, dict)
            ],
            "scheduled_settings": dict(getattr(st, "scheduled_settings", {}) or {}),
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
                    "automation": True,
                    "auto_join": True,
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
        "schedule": _build_schedule_snapshot(bm),
        "profiles": _build_profile_snapshot(bm),
        "last_game_result": (
            bm.get_latest_game_result_summary()
            if is_local_request and hasattr(bm, "get_latest_game_result_summary")
            else None
        ),
        "last_maka_rating": (
            bm.get_latest_maka_rating_summary()
            if is_local_request and hasattr(bm, "get_latest_maka_rating_summary")
            else None
        ),
    }

    if is_local_request:
        return snapshot
    platform = snapshot["meta"]["platform"]
    return {
        "status": {k: snapshot["status"][k] for k in (
            "in_game", "syncing", "calculating", "bot_modes", "bot_created", "bot_loading")},
        "settings": {k: snapshot["settings"][k] for k in (
            "ui_theme", "ui_color_mode", "ui_show_tooltips", "enable_belief_radar",
            "enable_belief_overlay", "enable_overlay", "enable_automation", "auto_join_game")},
        "meta": {"platform": {"lan_pin": None, "capabilities": {
            k: platform["capabilities"][k] for k in ("belief_radar", "automation", "auto_join")}}},
        "game": game_payload, "reaction": reaction_payload,
        "belief": _display_belief(belief_payload),
    }


BOOL_FIELDS = set("""auto_launch_browser enable_chrome_ext enable_proxinject ui_show_tooltips
enable_belief_radar enable_belief_overlay overlay_follow_theme enable_lan_companion auto_idle_move
auto_random_move auto_dahai_drag clear_mjapi_secret clear_akagi_ot_apikey schedule_enabled
headless_mode watch_window watch_embedded ai_randomize_enabled quick_stop_finish_game
hardware_headless auto_maka_rating""".split())
INT_RANGES = {"browser_width": (320, 7680), "browser_height": (240, 4320), "mitm_port": (1000, 65535),
              "ai_randomize_level": (1, 5), "auto_join_level": (0, 4),
              "quick_stop_games": (1, 999), "quick_stop_minutes": (1, 1440)}
FLOAT_RANGES = {"auto_reply_emoji_rate": (0, 1), "delay_random_lower": (0, math.inf),
                "delay_random_upper": (0, math.inf),
                }
ENUM_FIELDS = {"ui_theme": UI_THEME_WHITELIST, "ui_color_mode": UI_COLOR_MODE_WHITELIST,
               "model_type": MODEL_TYPE_STRINGS, "language": LAN_OPTIONS, "auto_join_mode": GAME_MODES,
               "quick_stop_mode": QUICK_STOP_MODES,
               "browser_ws_capture": BROWSER_WS_CAPTURE_MODES}
BOT_FIELDS = set("""model_type model_file model_file_3p akagi_ot_url akagi_ot_apikey mjapi_url
mjapi_user mjapi_secret mjapi_model_select""".split())


class InvalidSetting(ValueError):
    """A field-level error safe to return to clients."""


def _base_get(st, key, default=None):
    """Read persisted/manual Settings value (ignores scheduled runtime overlay)."""
    getter = getattr(st, "base_value", None)
    if callable(getter):
        return getter(key, default)
    return getattr(st, key, default)


def validate_model(name, category):
    available = {m["name"]: m["category"] for m in _list_local_models()}
    if name not in available:
        raise InvalidSetting("model not in local models whitelist")
    if available[name] != category:
        raise InvalidSetting(f"Expected {category} policy, selected {available[name]} model")


def pending_settings(st, req):
    pending = {}
    for key, value in req.items():
        if key == "action":
            continue
        if key in BOOL_FIELDS:
            if type(value) is not bool:
                raise InvalidSetting(f"invalid {key}")
        elif key in INT_RANGES or key in FLOAT_RANGES:
            try:
                if type(value) is bool or (key in INT_RANGES and isinstance(value, float) and not value.is_integer()):
                    raise ValueError
                value = int(value) if key in INT_RANGES else float(value)
                lo, hi = (INT_RANGES if key in INT_RANGES else FLOAT_RANGES)[key]
                if not math.isfinite(value) or not lo <= value <= hi:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                raise InvalidSetting(f"invalid {key}") from None
        elif key in ENUM_FIELDS or key in BOT_FIELDS or key in ("upstream_proxy", "ms_url"):
            if not isinstance(value, str):
                raise InvalidSetting(f"invalid {key}")
            value = value.strip()
            if key in ENUM_FIELDS and value not in ENUM_FIELDS[key]:
                raise InvalidSetting(f"invalid {key}")
            if key in ("model_file", "model_file_3p") and value:
                validate_model(value, "4p" if key == "model_file" else "3p")
            if key == "upstream_proxy":
                if value == mask_proxy(_base_get(st, "upstream_proxy", "") or ""):
                    continue
                if "***:***@" in value:
                    raise InvalidSetting("stale proxy settings, reopen settings to refresh")
            mjapi_models = _base_get(st, "mjapi_models", None) or []
            if key == "mjapi_model_select" and mjapi_models and value not in mjapi_models:
                raise InvalidSetting("invalid mjapi_model_select")
            if key in ("ms_url", "akagi_ot_url", "mjapi_url", "upstream_proxy") and (value or key == "ms_url"):
                try:
                    url = urlparse(value)
                    schemes = ("http", "https", "socks5", "socks5h") if key == "upstream_proxy" else ("http", "https")
                    if url.scheme not in schemes or not url.hostname or url.port == 0:
                        raise ValueError
                except ValueError:
                    raise InvalidSetting(f"invalid {key}") from None
        elif key == "schedule_plans":
            if not isinstance(value, list):
                raise InvalidSetting("计划列表格式无效")
            try:
                value = _normalize_schedule_plans(value)
            except _SchedulePlanError as e:
                raise InvalidSetting(str(e)) from None
        elif key == "scheduled_settings":
            try:
                value = normalize_scheduled_settings(value)
            except ValueError as e:
                raise InvalidSetting(str(e)) from None
            for model_key, category in (("model_file", "4p"), ("model_file_3p", "3p")):
                if value.get(model_key):
                    validate_model(value[model_key], category)
        else:
            raise InvalidSetting("unknown settings field")
        pending[key] = value
    for key in ("akagi_ot_apikey", "mjapi_secret"):
        if pending.pop("clear_" + key, False):
            pending[key] = ""
        elif pending.get(key) == "":
            del pending[key]
    base_lower = _base_get(st, "delay_random_lower", 0)
    base_upper = _base_get(st, "delay_random_upper", 0)
    if pending.get("delay_random_lower", base_lower) > pending.get("delay_random_upper", base_upper):
        raise InvalidSetting("invalid delay range")
    return {k: v for k, v in pending.items() if v != _base_get(st, k)}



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


def _native_shell_command(url: str) -> List[str]:
    """Command line that re-enters this app in the lightweight WebView2 shell."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--native-shell", url]
    main_py = Path(__file__).resolve().parents[1] / "main.py"
    return [sys.executable, str(main_py), "--native-shell", url]


def _launch_native_shell_window(url: str) -> Optional[subprocess.Popen]:
    """Start the frameless WebView2 shell on Windows; None if it cannot start."""
    if sys.platform != "win32":
        return None
    child_log = None
    try:
        log_path = Path(utils.sub_folder(utils.Folder.LOG)) / "native_shell.log"
        child_log = open(log_path, "ab", buffering=0)
        child_env = os.environ.copy()
        if child_env.get("MJC_NATIVE_SHELL_DEBUG"):
            child_env["MJC_NATIVE_DEBUG"] = "1"
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": child_log,
            "stderr": child_log,
            "close_fds": True,
            "env": child_env,
        }
        creationflags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0) or 0)
        if creationflags:
            kwargs["creationflags"] = creationflags
        proc = subprocess.Popen(_native_shell_command(url), **kwargs)
        child_log.close()
    except Exception as e:  # pylint: disable=broad-except
        if child_log is not None:
            try:
                child_log.close()
            except Exception:
                pass
        LOGGER.warning("Native WebView2 shell failed to spawn: %s", e)
        return None
    # Catch missing runtime/import errors quickly and fall back to Edge --app.
    time.sleep(0.9)
    code = proc.poll()
    if code is not None:
        LOGGER.warning("Native WebView2 shell exited during startup (code=%s); using Edge fallback", code)
        return None
    try:
        setattr(proc, "mjc_native", True)
    except Exception:  # pylint: disable=broad-except
        pass
    LOGGER.info("Native WebView2 shell started: pid=%s", proc.pid)
    return proc


def _launch_edge_app_window(url: str) -> Optional[subprocess.Popen]:
    """Fallback: Edge/Chrome/Chromium --app window, then default browser."""
    profile_dir = str(Path(tempfile.gettempdir()) / "mjcopilot_ui_profile")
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


def _launch_desktop_app_window(url: str) -> Optional[subprocess.Popen]:
    """Prefer integrated frameless WebView2 window; fall back to Edge --app."""
    native = _launch_native_shell_window(url)
    if native is not None:
        return native
    return _launch_edge_app_window(url)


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
        self._state_lock = setting._state_lock
        self._server: Optional[ThreadingHTTPServer] = None
        self._app_proc: Optional[subprocess.Popen] = None
        self._watch_window = None
        self._watch_hub = None
        self._watch_fullscreen = None
        self._watch_fullscreen_wanted = False
        self._lan_pin = None
        self._pin_issued = 0.0
        self._pin_failures = 0
        self._locked_until = 0.0
        self._auth_tokens: set[str] = set()

    def _set_fullscreen_watch(self, wanted: bool):
        """Request/show or close the explicit full-screen watch viewer."""
        self._watch_fullscreen_wanted = bool(wanted)

    def _reset_pairing(self):
        self._lan_pin = None
        self._auth_tokens.clear()
        self._pin_failures = 0
        self._locked_until = 0.0

    def _rotate_pin(self):
        previous = self._lan_pin
        while self._lan_pin == previous:
            self._lan_pin = _generate_lan_pin()
        self._pin_issued = time.monotonic()

    def _current_pin(self):
        if self.st.enable_lan_companion and (not self._lan_pin or time.monotonic() - self._pin_issued >= LAN_PIN_TTL):
            self._rotate_pin()
        return self._lan_pin

    def _pair(self, pin):
        with self._state_lock:
            if not self.st.enable_lan_companion:
                return {"ok": False, "error": "lan companion disabled"}, HTTPStatus.FORBIDDEN
            now = time.monotonic()
            if now < self._locked_until:
                return {"ok": False, "error": "try again later"}, HTTPStatus.TOO_MANY_REQUESTS
            if not self._lan_pin or now - self._pin_issued >= LAN_PIN_TTL:
                self._rotate_pin()
                return {"ok": False, "error": "invalid pin"}, HTTPStatus.UNAUTHORIZED
            if not isinstance(pin, str) or not pin.isascii() or not hmac.compare_digest(pin, self._lan_pin):
                self._pin_failures += 1
                if self._pin_failures >= LAN_FAILURE_LIMIT:
                    self._locked_until = now + LAN_LOCK_SECONDS
                    self._pin_failures = 0
                return {"ok": False, "error": "invalid pin"}, HTTPStatus.UNAUTHORIZED
            token = secrets.token_urlsafe(LAN_TOKEN_BYTES)
            self._auth_tokens.add(token)
            self._rotate_pin()
            self._pin_failures = 0
            return {"ok": True, "token": token}, HTTPStatus.OK

    def _snapshot(self, local):
        with self._state_lock:
            return build_state_snapshot(self.st, self.bm, is_local_request=local,
                                        lan_pin=self._current_pin() if local else None)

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
                    with state_lock:
                        if not self._check_api_auth():
                            return
                        snapshot = gui._snapshot(self._is_local_client())
                    self._send_json(snapshot)
                    return

                if parsed_path == "/api/logs":
                    # Logs can contain local paths/account hints: desktop loopback only.
                    if not self._is_local_client():
                        self._send_json({"ok": False, "error": "logs are local only"},
                                        HTTPStatus.FORBIDDEN)
                        return
                    try:
                        payload = read_log_stream_query(urlparse(self.path).query)
                    except Exception as exc:  # pylint: disable=broad-except
                        LOGGER.error("Log stream endpoint failed: %s", exc)
                        payload = {"ok": False, "error": "log unavailable"}
                    self._send_json(payload)
                    return

                if parsed_path in ("/api/game_history", "/api/game_history/image"):
                    # Local match history (and screenshots) are desktop-only,
                    # like /api/logs.  No raw protocol payloads are returned.
                    if not self._is_local_client():
                        self._send_json({"ok": False, "error": "history is local only"},
                                        HTTPStatus.FORBIDDEN)
                        return
                    game_dir = utils.sub_file(Folder.LOG, "game_results")
                    maka_dir = utils.sub_file(Folder.LOG, "maka_rating")
                    if parsed_path == "/api/game_history":
                        try:
                            payload = query_game_history(
                                game_dir, maka_dir, urlparse(self.path).query)
                        except Exception as exc:  # pylint: disable=broad-except
                            LOGGER.warning("Game history query failed: %s", exc)
                            payload = {"ok": False, "error": "history unavailable"}
                        self._send_json(payload)
                        return
                    query = parse_qs(urlparse(self.path).query)
                    result_id = (query.get("result_id") or [""])[0]
                    kind = (query.get("kind") or ["settlement"])[0]
                    try:
                        image_path = get_history_image_path(
                            game_dir, maka_dir, result_id, kind)
                    except Exception as exc:  # pylint: disable=broad-except
                        LOGGER.warning("Game history image lookup failed: %s", exc)
                        image_path = None
                    if image_path is None:
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    self._send_bytes(image_path.read_bytes(), "image/png", "no-store")
                    return

                if parsed_path == "/api/watch/frame":
                    # Latest headless screenshot for the embedded read-only viewer.
                    with state_lock:
                        if not self._check_api_auth():
                            return
                        hub = getattr(gui, "_watch_hub", None)
                    data = hub.get_latest() if hub is not None else None
                    if data:
                        self._send_bytes(data, "image/png", "no-store")
                    else:
                        self.send_response(HTTPStatus.NO_CONTENT)
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                    return

                if parsed_path in ("/api/diagnose", "/api/diagnose/screenshot"):
                    if not self._check_api_auth():
                        return
                    sched = getattr(bm, "scheduler", None)
                    if parsed_path == "/api/diagnose":
                        if sched is None:
                            self._send_json({"ok": False, "error": "scheduler unavailable"},
                                            HTTPStatus.SERVICE_UNAVAILABLE)
                            return
                        try:
                            snap = sched.capture_diagnostics(reason="on_demand")
                        except Exception as exc:  # pylint: disable=broad-except
                            LOGGER.error("Diagnose endpoint failed: %s", exc, exc_info=True)
                            self._send_json({"ok": False, "error": "diagnose failed"},
                                            HTTPStatus.INTERNAL_SERVER_ERROR)
                            return
                        self._send_json(snap)
                        return
                    png_path = sched.latest_screenshot_path() if sched is not None else None
                    if png_path and png_path.is_file():
                        self._send_bytes(png_path.read_bytes(), "image/png", "no-store")
                    else:
                        self.send_error(HTTPStatus.NOT_FOUND)
                    return

                self.send_error(HTTPStatus.NOT_FOUND)

            def do_POST(self):  # pylint: disable=invalid-name
                parsed_path = urlparse(self.path).path

                # 局域网 PIN 换 Token 鉴权端点
                if parsed_path == "/api/auth":
                    req = self._read_json_body()
                    if req is not None:
                        self._send_json(*gui._pair(req.get("pin")))
                    return

                if parsed_path != "/api/action":
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return

                origin = (self.headers.get("Origin") or "").strip()
                host_hdr = (self.headers.get("Host") or "").strip()
                req = self._read_json_body()
                if req is None:
                    return

                action = req.get("action")
                try:
                    with state_lock:
                        if not gui._is_origin_allowed(origin, host_hdr, st.enable_lan_companion):
                            self._send_json({"ok": False, "error": "forbidden origin"}, HTTPStatus.FORBIDDEN)
                            return
                        if not self._check_api_auth():
                            return
                        if not self._is_local_client() and action in (
                            "shutdown", "open_log_folder", "save_settings", "start_browser",
                            "stop_browser", "select_model", "toggle_lan_companion", "watch_fullscreen",
                            "profile_create", "profile_rename", "profile_delete",
                            "profile_select", "profile_set_credentials",
                            "profile_start", "profile_stop",
                            "profiles_start_all", "profiles_stop_all",
                        ):
                            self._send_json({"ok": False, "error": "local action required"}, HTTPStatus.FORBIDDEN)
                            return
                        if action == "start_browser":
                            if not bm.browser.is_running() and bm.get_game_client_type() != GameClientType.PROXY:
                                bm.start_browser()
                        elif action == "stop_browser":
                            bm.force_shutdown_browser()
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
                            pending = pending_settings(st, {"enable_lan_companion": req.get("value")})
                            gui._commit_settings(pending)
                        elif action == "select_model":
                            model_file = req.get("model_file")
                            if not isinstance(model_file, str):
                                raise InvalidSetting("invalid model name")
                            validate_model(model_file, "4p")
                            gui._commit_settings({"model_type": "Local", "model_file": model_file})
                            bm.set_bot_update()
                        elif action == "profile_create":
                            bm.create_profile(req.get("name") if isinstance(req.get("name"), str) else "")
                        elif action == "profile_rename":
                            profile_id = req.get("id")
                            if not isinstance(profile_id, str) or not profile_id:
                                raise ProfileError("账号档案不存在")
                            bm.rename_profile(profile_id, req.get("name") if isinstance(req.get("name"), str) else "")
                        elif action == "profile_delete":
                            profile_id = req.get("id")
                            if not isinstance(profile_id, str) or not profile_id:
                                raise ProfileError("账号档案不存在")
                            bm.delete_profile(profile_id)
                        elif action == "profile_select":
                            profile_id = req.get("id")
                            if not isinstance(profile_id, str) or not profile_id:
                                raise ProfileError("账号档案不存在")
                            bm.select_profile(profile_id, force=bool(req.get("force", False)))
                        elif action == "profile_start":
                            profile_id = req.get("id")
                            if not isinstance(profile_id, str) or not profile_id:
                                raise ProfileError("账号档案不存在")
                            bm.start_profile(profile_id)
                        elif action == "profile_stop":
                            profile_id = req.get("id")
                            if not isinstance(profile_id, str) or not profile_id:
                                raise ProfileError("账号档案不存在")
                            bm.stop_profile(profile_id)
                        elif action == "profiles_start_all":
                            bm.start_all_profiles()
                        elif action == "profiles_stop_all":
                            bm.stop_all_profiles()
                        elif action == "profile_set_credentials":
                            profile_id = req.get("id")
                            if not isinstance(profile_id, str) or not profile_id:
                                raise ProfileError("账号档案不存在")
                            password = req.get("password")
                            if password is not None and not isinstance(password, str):
                                raise ProfileError("密码格式无效")
                            bm.set_profile_credentials(
                                profile_id,
                                req.get("account") if isinstance(req.get("account"), str) else "",
                                password=password if isinstance(password, str) and password else None,
                                auto_login=bool(req.get("auto_login", False)),
                                clear_password=bool(req.get("clear_password", False)),
                            )
                        elif action == "save_settings":
                            pending = pending_settings(st, req)
                            gui._commit_settings(pending)
                            reload_bot = bool(BOT_FIELDS.intersection(pending))
                            if reload_bot:
                                bm.set_bot_update()
                            if {"quick_stop_mode", "quick_stop_games",
                                "quick_stop_minutes", "quick_stop_finish_game"}.intersection(pending):
                                if hasattr(bm, "configure_quick_stop"):
                                    bm.configure_quick_stop()
                            self._send_json({
                                "ok": True,
                                "need_restart_mitm": bool({"mitm_port", "upstream_proxy", "enable_proxinject",
                                                           "enable_lan_companion"}.intersection(pending)),
                                "reloading_bot": reload_bot,
                                "state": gui._snapshot(True),
                            })
                            return
                        elif action == "open_log_folder":
                            log_dir = utils.sub_folder(Folder.LOG)
                            _open_folder_cross_platform(log_dir)
                        elif action == "watch_fullscreen":
                            gui._set_fullscreen_watch(bool(req.get("value", True)))
                        elif action == "shutdown":
                            stop_event.set()
                        else:
                            self._send_json({"ok": False, "error": "unknown action"}, HTTPStatus.BAD_REQUEST)
                            return

                        snapshot = gui._snapshot(self._is_local_client())
                    self._send_json({"ok": True, "state": snapshot})
                except (InvalidSetting, ProfileError) as e:
                    self._send_json({"ok": False, "error": str(e)}, HTTPStatus.BAD_REQUEST)
                except Exception as e:
                    LOGGER.error("Web UI action failed: %s", type(e).__name__)
                    self._send_json({"ok": False, "error": "action failed"}, HTTPStatus.INTERNAL_SERVER_ERROR)

        return _Handler

    def _commit_settings(self, pending):
        old = {key: _base_get(self.st, key) for key in pending}
        try:
            for key, value in pending.items():
                setattr(self.st, key, value)
            self.st.save_json()
        except Exception:
            for key, value in old.items():
                setattr(self.st, key, value)
            raise
        try:
            sched = getattr(getattr(self, "bm", None), "scheduler", None)
            if sched is not None:
                sched.notify()
        except Exception:  # pylint: disable=broad-except
            pass
        if "enable_lan_companion" in pending:
            self._reset_pairing()

    def start_server_only(self) -> str:
        """启动本地/局域网 HTTP 服务（默认仅绑定 127.0.0.1；开启局域网副屏时绑定 0.0.0.0）。"""
        lan_enabled = bool(getattr(self.st, "enable_lan_companion", False))
        self.bind_host = "0.0.0.0" if lan_enabled else "127.0.0.1"
        with self._state_lock:
            self._current_pin()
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
        print(f"\n[MahjongCopilot] Web UI 已启动: {url}")
        print("[MahjongCopilot] 请在窗口点击「退出」按钮或按 Ctrl+C 结束程序。\n", flush=True)
        self._app_proc = _launch_desktop_app_window(url)

        from gui.watch_window import WatchHub, MaximizedWatchWindow

        self._watch_hub = WatchHub(self.bm.browser)

        def _on_fullscreen_exit():
            self._watch_fullscreen_wanted = False

        # The viewer is embedded into the main Web UI. No auxiliary window is
        # created until the user explicitly clicks 「全屏观看」, which opens a
        # normally decorated, maximized (not borderless full-screen) window.
        fullscreen_watch = MaximizedWatchWindow(self._watch_hub, on_exit=_on_fullscreen_exit)
        self._watch_fullscreen = fullscreen_watch
        self._watch_window = fullscreen_watch
        last_overlay_tick = 0.0
        try:
            # 绝不因 Edge/Chrome 启动器子进程把窗口委派给主进程而误退出；
            # 仅响应 UI「退出」按钮 (/api/action shutdown) 或终端 Ctrl+C。
            # 同时驱动 BotManager 刷新局内 Overlay 叠层（原由旧 Tkinter 定时器驱动），
            # 以及无头运行时只读旁观小窗的截图绘制。
            while not self._stop_event.is_set():
                # Integrated WebView2 shell died unexpectedly -> fall back to Edge.
                if self._app_proc is not None and getattr(self._app_proc, "mjc_native", False):
                    exit_code = self._app_proc.poll()
                    if exit_code is not None:
                        self._app_proc = None
                        # Normal window close sends /api/action shutdown just before exiting.
                        if self._stop_event.wait(0.55):
                            break
                        LOGGER.warning("Native shell exited unexpectedly (code=%s); falling back to Edge app window", exit_code)
                        self._app_proc = _launch_edge_app_window(url)
                now = time.monotonic()
                if now - last_overlay_tick >= 0.2:
                    last_overlay_tick = now
                    try:
                        if hasattr(self.bm, "update_overlay"):
                            self.bm.update_overlay()
                    except Exception as e:
                        LOGGER.debug("update_overlay tick error: %s", e)
                try:
                    active = bool(
                        getattr(self.bm.browser, "headless", False)
                        and self.bm.browser.is_running()
                        and getattr(self.st, "watch_embedded", True)
                    )
                    if getattr(self, "_watch_hub", None) is not None:
                        try:
                            self._watch_hub.browser = self.bm.browser
                        except Exception:  # pylint: disable=broad-except
                            pass
                    self._watch_hub.set_active(active)
                    want_fullscreen = bool(active and self._watch_fullscreen_wanted)
                    if not active:
                        self._watch_fullscreen_wanted = False
                    fullscreen_watch.set_visible(want_fullscreen)
                    fullscreen_watch.pump()
                except Exception as e:  # pylint: disable=broad-except
                    LOGGER.debug("watch viewer tick error: %s", e)
                self._stop_event.wait(0.05)
        except KeyboardInterrupt:
            pass
        finally:
            try:
                fullscreen_watch.stop()
            except Exception as e:  # pylint: disable=broad-except
                LOGGER.debug("fullscreen watch stop error: %s", e)
            try:
                self._watch_hub.stop()
            except Exception as e:  # pylint: disable=broad-except
                LOGGER.debug("watch hub stop error: %s", e)
            self.shutdown()

    def shutdown(self):
        self._stop_event.set()
        proc = self._app_proc
        self._app_proc = None
        if proc is not None and getattr(proc, "mjc_native", False) and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:  # pylint: disable=broad-except
                try:
                    proc.kill()
                except Exception:
                    pass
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
