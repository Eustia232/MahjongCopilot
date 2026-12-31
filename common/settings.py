""" Settings file and options """

import json
import os
import tempfile
import zipfile
from contextlib import contextmanager
from functools import lru_cache
import threading
from pathlib import Path
from typing import Callable
from .log_helper import LOGGER
from .lan_str import LanStr, LAN_OPTIONS
from .scheduler import PlanValidationError, normalize_plans
from .run_profile import normalize_scheduled_settings
from . import utils

DEFAULT_SETTING_FILE = 'settings.json'

# 契约白名单常量（集中定义，避免魔数/字符串散落）
UI_THEME_WHITELIST: frozenset[str] = frozenset({"linear", "wa", "native"})
UI_COLOR_MODE_WHITELIST: frozenset[str] = frozenset({"dark", "light", "auto"})
QUICK_STOP_MODES: frozenset[str] = frozenset({"off", "games", "minutes"})
BROWSER_WS_CAPTURE_MODES: frozenset[str] = frozenset({"playwright", "mitm"})

DEFAULT_UI_THEME: str = "linear"
DEFAULT_UI_COLOR_MODE: str = "dark"

@lru_cache(maxsize=128)
def _has_belief_heads(path, size, mtime_ns):
    """Read only bounded tensor-name metadata, without unpickling the checkpoint."""
    try:
        with zipfile.ZipFile(path) as archive:
            for member in archive.infolist():
                if member.filename.endswith("/data.pkl") and member.file_size <= 2**20:
                    metadata = archive.read(member)
                    return b"shanten_head.weight" in metadata and b"waits_head.weight" in metadata
    except (OSError, zipfile.BadZipFile):
        pass
    return False


def model_category(path) -> str:
    path = Path(path)
    stem = path.stem.lower()
    if "belief" in stem or "radar" in stem:
        return "belief"
    stat = path.stat()
    if _has_belief_heads(path.resolve(), stat.st_size, stat.st_mtime_ns):
        return "belief"
    return "3p" if "3p" in stem or "sanma" in stem else "4p"


def local_model_files():
    root = utils.sub_folder(utils.Folder.MODEL)
    return sorted(p for p in root.glob("*.pth") if p.is_file() and p.resolve().parent == root)


def recommended_model(saved):
    available = {p.name for p in local_model_files() if model_category(p) == "4p"}
    for name in (saved, "zc211_M00_3seed_king.pth", "zc211_bplus1_S3_single.pth", "mortal.pth"):
        if isinstance(name, str) and name in available:
            return name
    return min(available, default="mortal.pth")


class _ManualSettingsView:
    """Attribute proxy exposing only persisted/manual Settings values."""

    def __init__(self, settings: "Settings") -> None:
        object.__setattr__(self, "_settings", settings)

    def __getattr__(self, name):
        settings = object.__getattribute__(self, "_settings")
        values = object.__getattribute__(settings, "__dict__")
        if name in values:
            return values[name]
        return getattr(settings, name)


class Settings:
    """ Settings class to load and save settings to json file"""
    def __init__(self, json_file:str=DEFAULT_SETTING_FILE) -> None:
        self._json_file = Path(utils.sub_file(".", json_file))
        self._state_lock = threading.RLock()
        # Runtime-only overlay for scheduled sessions.  Saved settings and UI
        # forms always use the base values in __dict__; reads via attributes
        # (``st.headless_mode`` etc.) see active session overrides.
        self._runtime_overrides: dict = {}
        self._settings_dict:dict = self.load_json()        
        # read settings or set default values
        # variable names must match keys in json, for saving later

        # UI settings
        self.update_url:str = self._get_value("update_url", "https://update.mjcopilot.com", self.valid_url) # not shown
        self.auto_launch_browser:bool = self._get_value("auto_launch_browser", False, self.valid_bool)
        self.gui_set_dpi:bool = self._get_value("gui_set_dpi", True, self.valid_bool)
        self.browser_width:int = self._get_value("browser_width", 1280, lambda x: 0 < x < 19999)
        self.browser_height:int = self._get_value("browser_height", 720, lambda x: 0 < x < 19999)
        # Headless game browser + optional read-only preview. ``watch_window``
        # is the legacy popup flag kept for config compatibility; the new
        # in-page viewer is controlled separately by ``watch_embedded``.
        self.headless_mode:bool = self._get_value("headless_mode", False, self.valid_bool)
        self.watch_window:bool = self._get_value("watch_window", True, self.valid_bool)
        self.watch_embedded:bool = self._get_value("watch_embedded", True, self.valid_bool)
        # How game WebSocket frames reach the bot.  "playwright" launches the
        # game browser direct (no MITM proxy) and observes frames via the
        # Playwright WebSocket events; "mitm" keeps the legacy proxy path.
        self.browser_ws_capture:str = self._get_value(
            "browser_ws_capture", "playwright",
            lambda x: x in BROWSER_WS_CAPTURE_MODES)
        # Prefer installed Edge/Chrome with --headless=new and hardware GPU
        # instead of bundled Chromium's old headless SwiftShader renderer.
        self.hardware_headless:bool = self._get_value("hardware_headless", True, self.valid_bool)
        # After a completed game and browser release, open the newest replay's
        # MAKA report and click analyze; each run consumes one of the daily 10.
        self.auto_maka_rating:bool = self._get_value("auto_maka_rating", False, self.valid_bool)
        self.ms_url:str = self._get_value("ms_url", "https://game.maj-soul.com/1/",self.valid_url)
        self.enable_chrome_ext:bool = self._get_value("enable_chrome_ext", False, self.valid_bool)
        self.mitm_port:int = self._get_value("mitm_port", 10999, self.valid_mitm_port)
        self.upstream_proxy:str = self._get_value("upstream_proxy","")  # mitm upstream proxy server e.g. http://ip:port
        self.enable_proxinject:bool = self._get_value("enable_proxinject", False, self.valid_bool)
        self.inject_process_name:str = self._get_value("inject_process_name", "jantama_mahjongsoul")
        self.language:str = self._get_value("language", list(LAN_OPTIONS.keys())[-1], self.valid_language)  # language code
        self.enable_overlay:bool = self._get_value("enable_overlay", True, self.valid_bool) # not shown

        # AKASHA v3 旁路读牌雷达与专业跨端 UI 配置（契约第 2 节）
        self.enable_belief_radar:bool = self._get_value("enable_belief_radar", True, self.valid_bool)
        self.enable_belief_overlay:bool = self._get_value("enable_belief_overlay", True, self.valid_bool)
        self.overlay_follow_theme:bool = self._get_value("overlay_follow_theme", False, self.valid_bool)
        self.ui_theme:str = self._get_value("ui_theme", DEFAULT_UI_THEME, self.valid_ui_theme)
        self.ui_color_mode:str = self._get_value("ui_color_mode", DEFAULT_UI_COLOR_MODE, self.valid_ui_color_mode)
        self.ui_show_tooltips:bool = self._get_value("ui_show_tooltips", False, self.valid_bool)
        self.enable_lan_companion:bool = self._get_value("enable_lan_companion", False, self.valid_bool)
        
        # AI Model settings
        self.model_type:str = self._get_value("model_type", "Local")
        """ model type: local, mjapi"""
        # for local model
        self.model_file:str = recommended_model(self._settings_dict.get("model_file"))
        self.model_file_3p:str = self._get_value("model_file_3p", "mortal_3p.pth")
        # akagi ot model
        self.akagi_ot_url:str = self._get_value("akagi_ot_url", "")
        self.akagi_ot_apikey:str = self._get_value("akagi_ot_apikey", "")
        # for mjapi
        self.mjapi_url:str = self._get_value("mjapi_url", "https://mjai.7xcnnw11phu.eu.org", self.valid_url)
        self.mjapi_user:str = self._get_value("mjapi_user", "")
        self.mjapi_secret:str = self._get_value("mjapi_secret", "")
        self.mjapi_models:list = self._get_value("mjapi_models",[])
        self.mjapi_model_select:str = self._get_value("mjapi_model_select","baseline")
        
        # Automation settings
        self.enable_automation:bool = self._get_value("enable_automation", False, self.valid_bool)
        self.auto_idle_move:bool = self._get_value("auto_idle_move", False, self.valid_bool)
        self.auto_random_move:bool = self._get_value("auto_random_move", False, self.valid_bool)
        self.auto_reply_emoji_rate:float = self._get_value("auto_reply_emoji_rate", 0.3, lambda x: 0 <= x <= 1)
        self.auto_emoji_intervel:float = self._get_value("auto_emoji_intervel", 5.0, lambda x: 1.0 < x < 30.0)
        self.auto_dahai_drag:bool = self._get_value("auto_dahai_drag", True, self.valid_bool)
        # Controlled discard weakening: one enable flag + tiers 1..5.
        # Migrate the old ``ai_randomize_choice``: 0 meant off; its 1..5
        # levels map to the adjacent new tier (1 -> 2 ... 4 -> 5, 5 -> 5).
        # The five old raw v2 tuning fields are intentionally retired.
        legacy_choice = self._settings_dict.get("ai_randomize_choice", None)
        legacy_enabled = True
        legacy_level = 2
        if isinstance(legacy_choice, int) and not isinstance(legacy_choice, bool) and 0 <= legacy_choice <= 5:
            if legacy_choice == 0:
                legacy_enabled = False
            else:
                legacy_level = min(5, legacy_choice + 1)
        self.ai_randomize_enabled:bool = self._get_value(
            "ai_randomize_enabled", legacy_enabled, self.valid_bool)
        self.ai_randomize_level:int = self._get_value(
            "ai_randomize_level", legacy_level,
            lambda x: isinstance(x, int) and not isinstance(x, bool) and 1 <= x <= 5)
        # One-shot quick limits for the next/prepared browser session.  They
        # are independent from scheduled plans and re-arm on every start.
        self.quick_stop_mode:str = self._get_value(
            "quick_stop_mode", "off", lambda x: x in QUICK_STOP_MODES)
        self.quick_stop_games:int = self._get_value(
            "quick_stop_games", 3, lambda x: isinstance(x, int) and not isinstance(x, bool) and 1 <= x <= 999)
        self.quick_stop_minutes:int = self._get_value(
            "quick_stop_minutes", 120, lambda x: isinstance(x, int) and not isinstance(x, bool) and 1 <= x <= 1440)
        self.quick_stop_finish_game:bool = self._get_value(
            "quick_stop_finish_game", True, self.valid_bool)
        self.delay_random_lower:float = self._get_value("delay_random_lower", 1, lambda x: 0 <= x )
        self.delay_random_upper:float = self._get_value(
            "delay_random_upper",max(2, self.delay_random_lower), lambda x: x >= self.delay_random_lower)
        self.auto_retry_interval:float = self._get_value("auto_retry_interval", 1.5, lambda x: 0.5 < x < 30.0)  # not shown
        
        self.auto_join_game:bool = self._get_value("auto_join_game", False, self.valid_bool)
        self.auto_join_level:int = self._get_value("auto_join_level", 1, self.valid_game_level)
        self.auto_join_mode:int = self._get_value("auto_join_mode", utils.GAME_MODES[0], self.valid_game_mode)

        # Scheduled auto-play settings: master switch + unlimited-ish list of
        # independent daily plans, each with its own start time and stop rule.
        self.schedule_enabled:bool = self._get_value("schedule_enabled", False, self.valid_bool)
        raw_plans = self._settings_dict.get("schedule_plans", [])
        self.schedule_plans:list = self._normalize_schedule_plans(raw_plans)
        # Per-profile scheduled-run execution settings (separate from manual
        # values above).  Empty means scheduled runs inherit manual settings.
        try:
            self.scheduled_settings: dict = normalize_scheduled_settings(
                self._settings_dict.get("scheduled_settings", {}))
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.warning("Invalid scheduled_settings (%s); using empty overrides", exc)
            self.scheduled_settings = {}

        self.save_json()
        LOGGER.info("Settings initialized and saved to %s", self._json_file)

    # ------------------------------------------------------------------ runtime overlay
    def __getattribute__(self, name):
        if not name.startswith("_"):
            values = object.__getattribute__(self, "__dict__")
            overrides = values.get("_runtime_overrides")
            if overrides and name in overrides:
                return overrides[name]
        return object.__getattribute__(self, name)

    def set_runtime_overrides(self, overrides: dict) -> dict:
        """Replace runtime-only overrides; returns the previous mapping."""
        with self._state_lock:
            old = dict(self._runtime_overrides)
            self._runtime_overrides = {
                str(k): v for k, v in dict(overrides or {}).items()
                if not str(k).startswith("_")
            }
            return old

    def clear_runtime_overrides(self) -> dict:
        """Drop runtime overrides; saved/manual values become visible again."""
        with self._state_lock:
            old = dict(self._runtime_overrides)
            self._runtime_overrides = {}
            return old

    def get_runtime_overrides(self) -> dict:
        with self._state_lock:
            return dict(self._runtime_overrides)

    def base_value(self, key: str, default=None):
        """Read the persisted/manual value, ignoring runtime overrides."""
        return object.__getattribute__(self, "__dict__").get(key, default)

    def manual_view(self):
        """Read-only settings view that always exposes persisted/manual values."""
        return _ManualSettingsView(self)

    @contextmanager
    def manual_context(self):
        """Temporarily expose manual values on this object (RLock protected)."""
        with self._state_lock:
            saved = self._runtime_overrides
            self._runtime_overrides = {}
            try:
                yield self
            finally:
                self._runtime_overrides = saved
        
    def load_json(self) -> dict:
        """ Load settings from json file into dict"""
        try:
            full = self._json_file
            with open(full, 'r',encoding='utf-8') as file:
                settings_dict = json.load(file)
                if not isinstance(settings_dict, dict):
                    raise ValueError("settings must be an object")
        except Exception as e:
            LOGGER.warning("Error loading settings. Will use defaults. Error: %s", e)
            settings_dict = {}
        
        return settings_dict
    
    def save_json(self):
        """ Save settings into json file"""
        # save all non-private variables (not starting with "_") into dict
        with self._state_lock:
            values = {k: v for k, v in vars(self).items() if not k.startswith("_") and not callable(v)}
            path = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self._json_file.parent,
                                                 delete=False) as file:
                    path = Path(file.name)
                    json.dump(values, file, indent=4)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(path, self._json_file)
            finally:
                if path is not None:
                    path.unlink(missing_ok=True)

    def _get_value(self, key:str, default_value:any, validator:Callable[[any],bool]=None) -> any:
        """ Get value from settings dictionary, or return default_value if error"""
        try:
            value = self._settings_dict[key]
            if not validator:
                return value
            if validator(value):
                return value
            else:
                LOGGER.warning("Invalid setting %s, using default", key)
                return default_value
        except Exception as e:
            LOGGER.warning("setting '%s' use default value '%s' due to error: %s", key, default_value,e)
            return default_value
    
    def lan(self) -> LanStr:
        """ return the LanString instance"""
        return LAN_OPTIONS[self.language]
    
    ### Validate functions: return true if the value is valid
       
    def valid_language(self, lan_code:str):
        """ return True if given language code is valid"""
        return (lan_code in LAN_OPTIONS)
    
    def valid_mitm_port(self, port:int):
        """ return true if port number if valid"""
        if 1000 <= port <= 65535:
            return True
        else:
            return False
    
    def valid_bool(self, value):
        """ return true if value is bool"""
        if isinstance(value,bool):
            return True
        else:
            return False
        
    def valid_username(self, username:str) -> bool:
        """ return true if username valid"""
        if username:
            if len(username) > 1:
                return True
        else:
            return False
    
    def valid_game_level(self, level:int) -> bool:
        """ return true if game level is valid"""
        if 0 <= level <= 4:
            # 0 Bronze 1 Silver  2 Gold  3 Jade  4 Throne
            return True
        else:
            return False
        
    def valid_game_mode(self, mode:str) -> bool:
        """ return true if game mode is valid"""
        if mode in utils.GAME_MODES:
            return True
        else:
            return False
        
    def valid_url(self, url:str) -> bool:
        """ validate url"""
        valid_prefix = ["https://", "http://"]
        for p in valid_prefix:
            if url.startswith(p):
                return True
        return False

    @staticmethod
    def _normalize_schedule_plans(raw) -> list:
        """Validate persisted plans; corrupted entries fall back to no plans."""
        if raw is None:
            return []
        try:
            return normalize_plans(raw)
        except PlanValidationError as e:
            LOGGER.warning("Invalid schedule_plans (%s); using no plans", e)
            return []

    def valid_ui_theme(self, theme:str) -> bool:
        """校验 UI 皮肤是否在白名单内。"""
        return isinstance(theme, str) and theme in UI_THEME_WHITELIST

    def valid_ui_color_mode(self, mode:str) -> bool:
        """校验深浅色模式是否在白名单内。"""
        return isinstance(mode, str) and mode in UI_COLOR_MODE_WHITELIST
