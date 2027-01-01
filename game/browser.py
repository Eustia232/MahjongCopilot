""" Game Broswer class for controlling maj-soul web client operations"""
import logging
import time
import threading
import queue
import os
import uuid

from io import BytesIO
from playwright._impl._errors import TargetClosedError
from playwright.sync_api import sync_playwright, BrowserContext, Page
from common import utils
from common.utils import Folder, list_children
from common.log_helper import LOGGER
from common.ws_bus import WsType, WSMessage

# ---------------------------------------------------------------------------
# 局内悬浮层双模调色板注册表（集中定义，杜绝魔数与散落色值）
# ---------------------------------------------------------------------------
OVERLAY_ACCENT_BY_THEME = {
    "linear": {"accent": "#6ee7b7", "accent_strong": "#34d399", "border": "rgba(16, 185, 129, 0.72)"},
    "wa": {"accent": "#fbbf24", "accent_strong": "#f59e0b", "border": "rgba(217, 119, 6, 0.78)"},
    "native": {"accent": "#93c5fd", "accent_strong": "#60a5fa", "border": "rgba(59, 130, 246, 0.78)"},
}

OVERLAY_DARK_SURFACE = {
    "bg": "rgba(11, 14, 20, 0.78)",
    "title": "#94a3b8",
    "opt_primary": "#ffffff",
    "opt_secondary": "#cbd5e1",
    "perc_secondary": "#94a3b8",
    "danger_bg": "rgba(244, 63, 94, 0.18)",
    "danger_fg": "#fda4af",
}

OVERLAY_LIGHT_SURFACE = {
    "bg": "rgba(248, 250, 252, 0.90)",
    "title": "#475569",
    "opt_primary": "#0f172a",
    "opt_secondary": "#334155",
    "perc_secondary": "#475569",
    "danger_bg": "rgba(225, 29, 72, 0.14)",
    "danger_fg": "#be123c",
}

OVERLAY_LIGHT_ACCENT_BY_THEME = {
    "linear": {"accent": "#047857", "accent_strong": "#059669", "border": "rgba(5, 150, 105, 0.75)"},
    "wa": {"accent": "#b45309", "accent_strong": "#d97706", "border": "rgba(180, 83, 9, 0.75)"},
    "native": {"accent": "#1d4ed8", "accent_strong": "#2563eb", "border": "rgba(37, 99, 235, 0.75)"},
}


def _resolve_overlay_palette(theme_cfg: dict | None) -> dict:
    """根据 theme_cfg 解析悬浮层双模配色（默认半透明暗黑毛玻璃 + 皮肤强调色）。
    同时兼容 (theme/color_mode/follow_theme) 与 Settings 风格别名 (ui_theme/ui_color_mode/overlay_follow_theme)。
    """
    cfg = theme_cfg if isinstance(theme_cfg, dict) else {}
    theme = str(cfg.get("theme") or cfg.get("ui_theme") or "linear")
    if theme not in OVERLAY_ACCENT_BY_THEME:
        theme = "linear"
    follow_raw = cfg["follow_theme"] if "follow_theme" in cfg else cfg.get("overlay_follow_theme", False)
    follow = bool(follow_raw)
    mode = str(cfg.get("color_mode") or cfg.get("ui_color_mode") or "dark")

    use_light = follow and (mode == "light")
    surface = OVERLAY_LIGHT_SURFACE if use_light else OVERLAY_DARK_SURFACE
    accent = (OVERLAY_LIGHT_ACCENT_BY_THEME if use_light else OVERLAY_ACCENT_BY_THEME)[theme]
    return {**surface, **accent}


def _format_danger_line(danger_tiles: list | None) -> str:
    """将高危牌列表格式化为精简单行警示，如 '⚠ 4s 20% · 1s 14%'。"""
    if not danger_tiles:
        return ""
    parts = []
    for item in danger_tiles[:3]:
        if isinstance(item, dict):
            tile = item.get("tile")
            prob = item.get("prob")
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            tile, prob = item[0], item[1]
        else:
            continue
        if tile is None or prob is None:
            continue
        try:
            pct = int(round(float(prob) * 100.0))
        except (TypeError, ValueError):
            continue
        parts.append(f"{tile} {pct}%")
    return ("⚠ " + " · ".join(parts)) if parts else ""

class GameBrowser:
    """ Wrapper for Playwright browser controlling maj-soul operations
    Browser runs in a thread, and actions are queued to be processed by the thread"""

    def __init__(self, width:int, height:int):
        """ Set browser with viewport size (width, height)"""
        self.width = width
        self.height = height
        self._action_queue = queue.Queue()       # thread safe queue for actions
        self._stop_event = threading.Event()    # set this event to stop processing actions
        self._browser_thread = None
        # Direct Playwright WebSocket capture (no MITM in the browser path).
        # Kept across init_vars(): lifecycle events live in this queue until
        # BotManager consumes them on its own thread.
        self._ws_queue = queue.Queue()
        self._ws_stats_lock = threading.Lock()
        self._ws_direct_capture = False
        self._ws_stats = {}
        self._ws_open_flows = set()
        self._reset_ws_stats(False)

        self.init_vars()

    def init_vars(self):
        """ initialize internal variables"""
        self.context:BrowserContext = None
        self.page:Page = None        # playwright page, only used by thread
        self.headless:bool = False   # True while launched in headless mode
        self._ws_direct_active:bool = False

        # for tracking page info
        self._page_title:str = None
        self._last_update_time:float = 0
        self.zoomlevel_check:float = None

        # overlay info
        self._canvas_id = None              # for overlay
        self._last_botleft_text = None
        self._last_guide = None
        self._last_guide_clear_height = 0
        self._auto_login_status = {"state": "idle", "message": ""}

    def __del__(self):
        self.stop()

    def start(self, url:str, proxy:str=None, width:int=None, height:int=None, enable_chrome_ext:bool=False,
              headless:bool=False, capture_ws:bool=False, hardware_headless:bool=True,
              user_data_dir:str=None, auto_login:dict=None):
        """ Launch the browser in a thread, and start processing action queue
        params:
            url(str): url of the page to open upon browser launch
            proxy(str): proxy server to use. e.g. http://1.2.3.4:555"
            width, height: viewport width and height
            enable_ext: True to enable chrome extensions
            headless: run Chromium without a visible browser window
            capture_ws: capture WebSocket frames directly with Playwright
                (intended for direct, proxy-less browser mode)
            hardware_headless: when headless is requested, prefer installed
                Edge with ``--headless=new`` so WebGL uses the real GPU
            user_data_dir: isolated Chromium persistent profile directory
            auto_login: optional {"account","password"} for best-effort
                Majsoul Unity-canvas auto-login; failures fall back to manual
        """
        # using thread here to avoid playwright sync api not usable in async context (textual) issue
        if self.is_running():
            logging.info('Browser already running.')
            return
        if width is not None:
            self.width = width
        if height is not None:
            self.height = height
        self._clear_action_queue()
        self._clear_ws_queue()
        self._reset_ws_stats(bool(capture_ws))
        self._stop_event.clear()
        self.headless = bool(headless)
        clean_auto = None
        if isinstance(auto_login, dict) and auto_login.get("account") and auto_login.get("password"):
            clean_auto = {
                "account": str(auto_login.get("account")),
                "password": str(auto_login.get("password")),
            }
        self._auto_login_status = {
            "state": "pending" if clean_auto else "manual",
            "message": "已排队尝试自动登录" if clean_auto else "手动登录（使用浏览器缓存）",
        }
        profile_dir = str(user_data_dir) if user_data_dir else str(utils.sub_folder(Folder.BROWSER_DATA))
        self._browser_thread = threading.Thread(
            target=self._run_browser_and_action_queue,
            args=(url, proxy, enable_chrome_ext, self.headless, bool(capture_ws),
                  bool(hardware_headless), profile_dir, clean_auto),
            name="BrowserThread",
            daemon=True)
        self._browser_thread.start()

    # ------------------------------------------------------------------ WS bus
    def _clear_ws_queue(self):
        while True:
            try:
                self._ws_queue.get_nowait()
            except queue.Empty:
                return

    @staticmethod
    def _find_hardware_browser():
        """Locate an installed Chromium browser that supports new headless."""
        env_path = os.environ.get("MJC_BROWSER_PATH", "").strip('" ')
        if env_path and os.path.isfile(env_path):
            return env_path
        candidates = []
        if os.name == "nt":
            for root in (os.environ.get("PROGRAMFILES(X86)"),
                         os.environ.get("PROGRAMFILES"),
                         os.environ.get("LOCALAPPDATA")):
                if not root:
                    continue
                candidates.extend([
                    os.path.join(root, "Microsoft", "Edge", "Application", "msedge.exe"),
                    os.path.join(root, "Google", "Chrome", "Application", "chrome.exe"),
                ])
        for path in candidates:
            if os.path.isfile(path):
                return path
        return None

    def _reset_ws_stats(self, direct:bool):
        with self._ws_stats_lock:
            self._ws_open_flows.clear()
            self._ws_stats = {
                "started": 0,
                "recv_frames": 0,
                "sent_frames": 0,
                "recv_bytes": 0,
                "sent_bytes": 0,
                "ended": 0,
                "last_frame_at": None,
                "direct": bool(direct),
            }

    def get_ws_message(self):
        """Return one raw WebSocket event queued by the direct adapter, or None."""
        try:
            return self._ws_queue.get_nowait()
        except queue.Empty:
            return None

    def get_ws_capture_stats(self) -> dict:
        """Small diagnostics snapshot for startup/capture verification."""
        with self._ws_stats_lock:
            data = dict(self._ws_stats)
            data["active"] = bool(getattr(self, "_ws_direct_active", False))
            data["open_flows"] = len(self._ws_open_flows)
        return data

    def _on_direct_websocket(self, ws):
        """Translate a Playwright WebSocket into the BotManager event bus."""
        if not self._ws_direct_capture:
            return
        flow_id = f"pw-{uuid.uuid4()}"
        with self._ws_stats_lock:
            self._ws_stats["started"] += 1
            self._ws_open_flows.add(flow_id)
        self._ws_queue.put(WSMessage(flow_id, time.time(), None, WsType.START))
        LOGGER.debug("Direct Playwright WebSocket started: %s (flow=%s)", ws.url, flow_id)

        def enqueue_payload(direction:str, payload):
            if not self._ws_direct_capture:
                return
            try:
                if isinstance(payload, str):
                    content = payload.encode("utf-8")
                elif isinstance(payload, (bytes, bytearray, memoryview)):
                    content = bytes(payload)
                else:
                    return
                now = time.time()
                with self._ws_stats_lock:
                    key = "recv" if direction == "recv" else "sent"
                    self._ws_stats[f"{key}_frames"] += 1
                    self._ws_stats[f"{key}_bytes"] += len(content)
                    self._ws_stats["last_frame_at"] = now
                self._ws_queue.put(WSMessage(flow_id, now, content, WsType.MESSAGE))
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.debug("Direct WS frame enqueue failed: %s", exc)

        def on_close(_ws=None):
            with self._ws_stats_lock:
                was_open = flow_id in self._ws_open_flows
                self._ws_open_flows.discard(flow_id)
                if was_open:
                    self._ws_stats["ended"] += 1
            if was_open and self._ws_direct_capture:
                self._ws_queue.put(WSMessage(flow_id, time.time(), None, WsType.END))
                LOGGER.debug("Direct Playwright WebSocket ended: %s (flow=%s)", ws.url, flow_id)

        ws.on("framereceived", lambda payload: enqueue_payload("recv", payload))
        ws.on("framesent", lambda payload: enqueue_payload("sent", payload))
        ws.on("close", on_close)
        ws.on("socketerror", lambda err: LOGGER.debug("Direct Playwright WebSocket error: %s", err))


    def _run_browser_and_action_queue(self, url:str, proxy:str, enable_chrome_ext:bool=False,
                                       headless:bool=False, capture_ws:bool=False,
                                       hardware_headless:bool=True,
                                       user_data_dir:str=None, auto_login:dict=None):
        """ run browser and keep processing action queue (blocking)"""
        
        if proxy:
            proxy_object = {"server": proxy}
        else:
            proxy_object = None

        # read all subfolder names from Folder.CRX and form extension list
        if enable_chrome_ext:
            extensions_list = list_children(Folder.CHROME_EXT, True, False, True)
            # extensions_list = []
            # for root, dirs, files in os.walk(utils.sub_folder(Folder.CHROME_EXT)):
            #     for extension_dir in dirs:
            #         extensions_list.append(os.path.join(root, extension_dir))
            LOGGER.info('Extensions loaded: %s', extensions_list)
            disable_extensions_except_args = "--disable-extensions-except=" + ",".join(extensions_list)
            load_extension_args = "--load-extension=" + ",".join(extensions_list)

        stealth_args = [
            "--noerrdialogs",
            "--no-sandbox",
            "--ignore-certificate-errors",
            "--disable-blink-features=AutomationControlled",
            "--disable-backgrounding-occluded-windows",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--no-pings",
        ]
        launch_kwargs = {}
        launch_args = list(stealth_args)
        effective_headless = bool(headless)
        hardware_edge = None
        if headless and hardware_headless:
            hardware_edge = self._find_hardware_browser()
            if hardware_edge:
                # Do not let Playwright add its old ``--headless`` switch,
                # which forces SwiftShader on this bundled Chromium.  Edge's
                # new headless keeps D3D11 hardware WebGL and real page
                # screenshots while still showing no browser window.
                launch_kwargs["executable_path"] = hardware_edge
                effective_headless = False
                launch_args = [
                    "--headless=new", "--enable-gpu", "--ignore-gpu-blocklist",
                    "--use-angle=d3d11",
                ] + launch_args
                LOGGER.info("Using installed browser for hardware-accelerated new headless: %s", hardware_edge)
            else:
                LOGGER.warning("No installed Edge/Chrome found for hardware headless; falling back to bundled Chromium")
        LOGGER.info('Starting Chromium, viewport=%dx%d, proxy=%s, headless=%s, hardware_headless=%s',
                    self.width, self.height, proxy, headless, bool(hardware_edge))
        with sync_playwright() as playwright:
            if enable_chrome_ext:
                try:
                    # Initilize browser
                    chromium = playwright.chromium
                    self.context = chromium.launch_persistent_context(
                        user_data_dir=user_data_dir or utils.sub_folder(Folder.BROWSER_DATA),
                        headless=effective_headless,
                        viewport={'width': self.width, 'height': self.height},
                        proxy=proxy_object,
                        ignore_https_errors=True,
                        ignore_default_args=["--enable-automation"],
                        args=launch_args + [
                            disable_extensions_except_args,
                            load_extension_args
                        ],
                        **launch_kwargs
                    )
                except Exception as e:
                    LOGGER.error('Error launching the browser: %s', e, exc_info=True)
                    return
            else:
                try:
                    # Initilize browser
                    chromium = playwright.chromium
                    self.context = chromium.launch_persistent_context(
                        user_data_dir=user_data_dir or utils.sub_folder(Folder.BROWSER_DATA),
                        headless=effective_headless,
                        viewport={'width': self.width, 'height': self.height},
                        proxy=proxy_object,
                        ignore_https_errors=True,
                        ignore_default_args=["--enable-automation"],
                        args=launch_args,
                        **launch_kwargs
                    )
                except Exception as e:
                    LOGGER.error('Error launching the browser: %s', e, exc_info=True)
                    return

            try:
                self.page = self.context.new_page()
                self._ws_direct_capture = bool(capture_ws)
                self._ws_direct_active = bool(capture_ws)
                if capture_ws:
                    # Must be attached before navigation to see sockets opened
                    # by the initial page bundle.
                    self.page.on("websocket", self._on_direct_websocket)
                    LOGGER.info("Direct Playwright WebSocket capture enabled (no MITM proxy for browser)")
                self.page.goto(url)
                # launch_persistent_context opens with an initial about:blank tab;
                # close it so only the game page remains.
                if len(self.context.pages) == 2:
                    initial_page = self.context.pages[0]
                    initial_page.close()
            except Exception as e:
                LOGGER.error('Error opening page. Check if certificate is installed. \n%s',e)

            # # Do not allow new page tab
            # def on_page(page:Page):
            #     LOGGER.info("Closing additional page. Only one Majsoul page is allowed")
            #     page.close()

            # if not enable_extensions:
            #     self.context.on("page", on_page)

            self._clear_action_queue()
            login_check = {"base_len": None, "attempted": False, "attempt_at": None,
                           "started_at": time.time()}
            # keep running actions until stop event is set
            while self._stop_event.is_set() is False:
                try:        # test if page is stil alive
                    if time.time() - self._last_update_time > 1:
                        self._page_title = self.page.title()
                        # check zoom level
                        self.zoomlevel_check = self.page.evaluate("() => window.devicePixelRatio")
                        self._last_update_time = time.time()
                except Exception as e:
                    LOGGER.warning("Page error %s. exiting.", e)
                    break

                try:
                    action = self._action_queue.get_nowait()
                    action()
                    # LOGGER.debug("Browser action %s",str(action))
                except queue.Empty:
                    if auto_login and not self._stop_event.is_set():
                        self._auto_login_tick(auto_login, login_check)
                    if capture_ws and self.page is not None:
                        # Sync Playwright callbacks are dispatched while the
                        # API pumps its event loop. wait_for_timeout also keeps
                        # latency low (about 8ms) without a busy spin.
                        try:
                            self.page.wait_for_timeout(8)
                        except Exception:
                            time.sleep(0.004)
                    else:
                        time.sleep(0.002)
                except Exception as e:
                    LOGGER.error('Error processing action: %s', e, exc_info=True)

            # stop event is set: close browser
            LOGGER.debug("Closing browser")
            try:
                if self.page.is_closed() is False:
                    self.page.close()
                if self.context:
                    self.context.close()
            except TargetClosedError as e:
                # ok if closed already
                pass
            except Exception as e:
                LOGGER.error('Error closing browser: %s', e ,exc_info=True)
            self.init_vars()
            with self._ws_stats_lock:
                self._ws_open_flows.clear()
        return

    # ------------------------------------------------------- best-effort auto login
    def get_auto_login_status(self) -> dict:
        """Return the current auto-login state for UI/diagnostics."""
        status = getattr(self, "_auto_login_status", None)
        return dict(status) if isinstance(status, dict) else {"state": "idle", "message": ""}

    def _auto_login_tick(self, cfg: dict, check: dict) -> None:
        """Try Majsoul's Unity-canvas login form once, then wait for result.

        The web client renders its login form inside ``#unity-canvas`` rather
        than DOM inputs.  This performs a bounded, calibrated click/type pass
        at the standard 16:9 layout; any captcha, layout change or failure
        falls back to normal manual login in the visible browser window.
        """
        page = self.page
        if page is None:
            return
        now = time.time()
        if now - float(check.get("last_probe_at") or 0.0) < 1.2:
            return
        check["last_probe_at"] = now
        try:
            probe = page.evaluate("""() => ({
                hasView: (() => {
                    try { if (typeof view !== 'undefined') return true; } catch (e) {}
                    try { return typeof window.view !== 'undefined'; } catch (e) { return false; }
                })(),
                len: document.documentElement ? document.documentElement.outerHTML.length : 0
            })""")
        except Exception as exc:
            if self._auto_login_status.get("state") == "pending":
                LOGGER.warning("Auto-login probe failed: %s", exc)
            return
        has_view = bool(probe.get("hasView"))
        doc_len = int(probe.get("len") or 0)
        if check["base_len"] is None:
            check["base_len"] = doc_len
        if has_view:
            if not check["attempted"]:
                self._auto_login_status = {
                    "state": "cached", "message": "检测到已登录会话，直接使用浏览器缓存",
                }
                check["attempted"] = True
            elif check["attempt_at"] is not None and now - check["attempt_at"] < 30:
                self._auto_login_status = {"state": "success", "message": "自动登录成功"}
            return
        if not check["attempted"]:
            # Unity renders the login overlay inside the canvas, so DOM length
            # is only a hint (network speed varies).  Also sample the login
            # button region: the loading screen is nearly black there while
            # the loaded login screen has a bright gold button.
            ready = doc_len >= check["base_len"] + 1000
            if not ready and now - check["started_at"] >= 3:
                try:
                    from io import BytesIO
                    from PIL import Image
                    png = page.screenshot(timeout=1500)
                    img = Image.open(BytesIO(png)).convert("RGB")
                    w, h = img.size
                    box = (int(w * 0.66), int(h * 0.565), int(w * 0.82), int(h * 0.615))
                    avg = sum(img.crop(box).resize((1, 1)).getpixel((0, 0))) / 3.0
                    ready = avg >= 45
                except Exception:  # pylint: disable=broad-except
                    ready = False
            if ready:
                check["attempted"] = True
                check["attempt_at"] = now
                self._auto_login_status = {
                    "state": "attempting", "message": "检测到雀魂登录界面，正在尝试自动登录",
                }
                self._perform_canvas_login(cfg, page)
            return
        attempt_at = check["attempt_at"]
        if attempt_at is not None and now - attempt_at >= 22:
            self._auto_login_status = {
                "state": "fallback_manual",
                "message": "自动登录未确认成功，请在浏览器窗口内手动登录（会保留缓存）",
            }

    def _perform_canvas_login(self, cfg: dict, page) -> None:
        try:
            box = page.evaluate("""() => {
                const c = document.querySelector('#unity-canvas');
                if (!c) return null;
                const r = c.getBoundingClientRect();
                return {x: r.x, y: r.y, w: r.width, h: r.height};
            }""")
            if not box or box["w"] <= 0 or box["h"] <= 0:
                raise RuntimeError("canvas not ready")
            # Unity WebGL keeps hidden DOM inputs behind the canvas.  Sending
            # the whole string with keyboard.insert_text can append to a
            # remembered/prefilled field or arrive as one bulk edit that the
            # Unity input bridge drops or truncates (the login RPC then carries
            # a wrong password).  Clear each field first, then type with real
            # per-character key events and leave time for Unity to commit the
            # value before submitting.
            # Coordinates are ratios of the canvas box, so they scale with the
            # configured 16:9 viewport.
            page.bring_to_front()
            canvas = page.locator("#unity-canvas")

            def fill_field(x_ratio: float, y_ratio: float, value: str, key_delay_ms: int) -> None:
                canvas.click(position={"x": box["w"] * x_ratio, "y": box["h"] * y_ratio})
                page.wait_for_timeout(450)
                # Clear any prefilled account / remembered password before typing.
                page.keyboard.press("Control+A")
                page.wait_for_timeout(100)
                page.keyboard.press("Backspace")
                page.wait_for_timeout(150)
                page.keyboard.type(value, delay=key_delay_ms)
                page.wait_for_timeout(500)

            fill_field(0.742, 0.291, str(cfg["account"]), 45)
            fill_field(0.742, 0.401, str(cfg["password"]), 75)
            page.wait_for_timeout(350)
            canvas.click(position={"x": box["w"] * 0.742, "y": box["h"] * 0.592})
            LOGGER.info(
                "Auto-login: typed credentials character-by-character and submitted "
                "(account_chars=%d, password_chars=%d)",
                len(str(cfg["account"])), len(str(cfg["password"])),
            )
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.warning("Auto-login attempt failed: %s", exc)
            self._auto_login_status = {
                "state": "fallback_manual",
                "message": "自动登录尝试失败，请在浏览器窗口内手动登录",
            }

    def _clear_action_queue(self):
        """ Clear the action queue"""
        while True:
            try:
                self._action_queue.get_nowait()
            except queue.Empty:
                break

    def stop(self, join_thread:bool=False):
        """ Shutdown browser thread"""
        if self.is_running():
            self._stop_event.set()
            self._ws_direct_capture = False
            self._ws_direct_active = False
            if join_thread:
                self._browser_thread.join()
            self._browser_thread = None

    def is_running(self):
        """ return True if browser thread is still running"""
        if self._browser_thread and self._browser_thread.is_alive():
            return True
        else:
            return False

    def is_headless(self) -> bool:
        """ True when the currently running Playwright browser is headless."""
        return bool(getattr(self, "headless", False) and self.is_running())

    def is_page_normal(self):
        """ return True if page is loaded """
        if self.page:
            if self._page_title:
                return True
        else:
            return False

    def is_overlay_working(self):
        """ return True if overlay is on and working"""
        if self.page is None:
            return False
        if self._canvas_id is None:
            return False
        return True

    def mouse_move(self, x:int, y:int, steps:int=5, blocking:bool=False):
        """ Queue action: mouse move to (x,y) on viewport
        if block, wait until action is done"""
        finish_event = threading.Event()
        self._action_queue.put(lambda: self._action_mouse_move(x, y, steps, finish_event))
        if blocking:
            finish_event.wait()

    def mouse_click(self, delay:float=80, blocking:bool=False):
        """ Queue action: mouse click at (x,y) on viewport
        if block, wait until action is done"""
        finish_event = threading.Event()
        self._action_queue.put(lambda: self._action_mouse_click(delay, finish_event))
        if blocking:
            finish_event.wait()

    def mouse_down(self, blocking:bool=False):
        """ Queue action: mouse down on page"""
        finish_event = threading.Event()
        self._action_queue.put(lambda: self._action_mouse_down(finish_event))
        if blocking:
            finish_event.wait()

    def mouse_up(self,blocking:bool=False):
        """ Queue action: mouse up on page"""
        finish_event = threading.Event()
        self._action_queue.put(lambda: self._action_mouse_up(finish_event))
        if blocking:
            finish_event.wait()

    def mouse_wheel(self, dx:float, dy:float, blocking:bool=False):
        """ Queue action for mouse wheel"""
        finish_event = threading.Event()
        self._action_queue.put(lambda: self._action_mouse_wheel(dx, dy, finish_event))
        if blocking:
            finish_event.wait()

    def key_press(self, key:str, blocking:bool=False):
        """Queue a keyboard press (used to Escape accidental game submenus)."""
        finish_event = threading.Event()
        self._action_queue.put(lambda: self._action_key_press(key, finish_event))
        if blocking:
            finish_event.wait()

    def auto_hu(self):
        """ Queue action: Autohu action"""
        self._action_queue.put(self._action_autohu)

    def start_overlay(self):
        """ Queue action: Start showing the overlay"""
        self._last_botleft_text = None
        self._last_guide = None
        self._action_queue.put(self._action_start_overlay)

    def stop_overlay(self):
        """ Queue action: Stop showing the overlay"""
        self._action_queue.put(self._action_stop_overlay)

    def overlay_update_guidance(
        self,
        guide_str: str,
        option_subtitle: str,
        options: list,
        danger_tiles: list = None,
        theme_cfg: dict = None,
    ):
        """ Queue action: update text area（向后兼容旧 3 参数调用，新增高危牌警示与双模主题）
        params:
            guide_str(str): AI guide str (recommendation action)
            option_subtitle(str): subtitle for options (display before option list)
            options(list): list of (str, float), indicating action/tile with its probability
            danger_tiles(list|None): 高危牌列表 [{"tile": "4s", "prob": 0.198}, ...]
            theme_cfg(dict|None): {"theme": "linear"|"wa"|"native", "color_mode": "dark"|"light"|"auto", "follow_theme": bool}
        """
        danger_line = _format_danger_line(danger_tiles)
        palette = _resolve_overlay_palette(theme_cfg)
        cache_key = (guide_str, option_subtitle, tuple(options or ()), danger_line, tuple(sorted(palette.items())))
        if self._last_guide == cache_key:  # skip if same guide
            return
        self._action_queue.put(
            lambda: self._action_overlay_update_guide(guide_str, option_subtitle, options, danger_tiles, theme_cfg)
        )

    def overlay_clear_guidance(self):
        """ Queue action: clear overlay text area"""
        if self._last_guide is None:  # skip if already cleared
            return
        self._action_queue.put(self._action_overlay_clear_guide)

    def overlay_update_botleft(self, text:str):
        """ update bot-left corner text area
        params:
            text(str): Text, can have linebreak '\n'. None to clear text
        """
        if text == self._last_botleft_text:     # skip if same text
            return
        self._action_queue.put(lambda: self._action_overlay_update_botleft(text))


    def screen_shot(self) -> bytes | None:
        """ Take broswer page screenshot and return buff if success, or None if not"""
        if not self.is_page_normal():
            return None
        res_queue = queue.Queue()
        try:
            self._action_queue.put(lambda: self._action_screen_shot(res_queue))
            res:BytesIO = res_queue.get(True,5)
        except queue.Empty:
            return None
        except Exception as e:
            LOGGER.error("Error taking screenshot: %s", e, exc_info=True)
            return None

        if res is None:
            return None
        else:
            return res

    def _action_mouse_move(self, x:int, y:int, steps:int, finish_event:threading.Event):
        """ move mouse to (x,y) with steps, and set finish_event when done"""
        self.page.mouse.move(x=x, y=y, steps=steps)
        finish_event.set()

    def _action_mouse_click(self, delay:float, finish_event:threading.Event):
        """ mouse click on page at (x,y)"""
        # self.page.mouse.click(x=x, y=y, delay=delay)
        self.page.mouse.down()
        time.sleep(delay/1000)
        self.page.mouse.up()
        finish_event.set()

    def _action_mouse_down(self, finish_event:threading.Event):
        """ mouse down on page"""
        self.page.mouse.down()
        finish_event.set()

    def _action_mouse_up(self, finish_event:threading.Event):
        """ mouse up on page"""
        self.page.mouse.up()
        finish_event.set()

    def _action_mouse_wheel(self, dx:float, dy:float, finish_event:threading.Event):
        self.page.mouse.wheel(dx, dy)
        finish_event.set()

    def _action_key_press(self, key:str, finish_event:threading.Event):
        try:
            self.page.keyboard.press(key)
        finally:
            finish_event.set()

    def _action_autohu(self):
        """ call autohu function in page"""
        self.page.evaluate("() => view.DesktopMgr.Inst.setAutoHule(true)")

    def _ensure_overlay_canvas_js(self) -> str:
        """生成自愈式 Canvas 获取/重建 JS，防止雀魂 Laya 引擎重建 DOM 导致叠层消失。"""
        return f"""
            let canvas = document.getElementById('{self._canvas_id}');
            if (!canvas) {{
                canvas = document.createElement('canvas');
                canvas.id = '{self._canvas_id}';
                canvas.width = {self.width};
                canvas.height = {self.height};
                canvas.style.position = 'fixed';
                canvas.style.left = '0';
                canvas.style.top = '0';
                canvas.style.width = '100vw';
                canvas.style.height = '100vh';
                canvas.style.zIndex = '2147483647';
                canvas.style.pointerEvents = 'none';
                (document.body || document.documentElement).appendChild(canvas);
            }}
        """

    def _action_start_overlay(self):
        """ Display overlay on page. Will ignore if already exist, or page is None"""
        if self.is_overlay_working():   # skip if overlay already working
            return
        self._canvas_id = utils.random_str(8) # random 8-byte alpha-numeric string
        js_code = f"""(() => {{
            {self._ensure_overlay_canvas_js()}
        }})()"""
        self.page.evaluate(js_code)

    def _action_stop_overlay(self):
        """ Remove overlay from page"""

        if self.is_overlay_working() is False:
            return
        js_code = f"""(() => {{
            const canvas = document.getElementById('{self._canvas_id}');
            if (canvas) {{
                canvas.remove();
            }}
            }})()"""
        self.page.evaluate(js_code)
        self._canvas_id = None
        self._botleft_text = None
        self._last_guide = None

    def _overlay_text_params(self):
        font_size = int(self.height/45)  # e.g., 22
        line_space = int(self.height/45/2)
        min_box_width = font_size * 15  # Minimum box width
        initial_box_height = line_space * 2 + (font_size + line_space) * 6  # based on number of lines
        box_top = int(self.height * 0.44)  # Distance from the top
        box_left = int(self.width * 0.14)  # Distance from the left
        return (font_size, line_space, min_box_width, initial_box_height, box_top, box_left)

    def _action_overlay_update_guide(
        self,
        line1: str,
        option_title: str,
        options: list[tuple[str, float]],
        danger_tiles: list = None,
        theme_cfg: dict = None,
    ):
        if not self.is_overlay_working():
            return

        import json
        font_size, line_space, min_box_width, initial_box_height, box_top, box_left = self._overlay_text_params()
        if options:
            options_data = [[text, f"{perc*100:4.0f}%"] for text, perc in options]
        else:
            options_data = []

        danger_line = _format_danger_line(danger_tiles)
        palette = _resolve_overlay_palette(theme_cfg)
        extra_danger_height = (font_size + line_space * 2) if danger_line else 0
        dynamic_box_height = initial_box_height + extra_danger_height
        clear_height = max(initial_box_height, dynamic_box_height, int(self._last_guide_clear_height or 0))

        js_line1 = json.dumps(line1, ensure_ascii=False)
        js_title = json.dumps(option_title, ensure_ascii=False)
        js_opts = json.dumps(options_data, ensure_ascii=False)
        js_danger = json.dumps(danger_line, ensure_ascii=False)
        js_palette = json.dumps(palette, ensure_ascii=False)

        js_code = f"""
        (() => {{
            {self._ensure_overlay_canvas_js()}
            if (!canvas || !canvas.getContext) {{
                return;
            }}
            const ctx = canvas.getContext('2d');
            const line1 = {js_line1};
            const optTitle = {js_title};
            const options = {js_opts};
            const dangerLine = {js_danger};
            const pal = {js_palette};

            ctx.font = "bold {font_size * 2}px 'Microsoft YaHei', Arial, sans-serif";
            const firstLineMetrics = ctx.measureText(line1);
            let box_width = Math.max(firstLineMetrics.width + {font_size} * 2.4, {min_box_width});
            if (dangerLine) {{
                ctx.font = "bold {int(font_size * 0.92)}px 'Microsoft YaHei', Arial, sans-serif";
                const dangerMetrics = ctx.measureText(dangerLine);
                box_width = Math.max(box_width, dangerMetrics.width + {font_size} * 2.6);
            }}
            let box_height = {dynamic_box_height};

            ctx.clearRect({box_left} - 8, {box_top} - 8, {self.width} - {box_left} + 16, {clear_height} + 16);
            ctx.fillStyle = pal.bg;
            ctx.strokeStyle = pal.border;
            ctx.lineWidth = 2;
            ctx.beginPath();
            if (ctx.roundRect) {{
                ctx.roundRect({box_left}, {box_top}, box_width, box_height, 14);
            }} else {{
                ctx.rect({box_left}, {box_top}, box_width, box_height);
            }}
            ctx.fill();
            ctx.stroke();

            ctx.font = "bold {font_size * 2}px 'Microsoft YaHei', Arial, sans-serif";
            ctx.fillStyle = pal.accent;
            ctx.textBaseline = "top";
            ctx.fillText(line1, {box_left} + {font_size}, {box_top} + {line_space} * 2);

            let yPos = {box_top} + {font_size * 2} + {line_space} * 4;
            ctx.font = "{font_size}px 'Microsoft YaHei', Arial, sans-serif";
            ctx.fillStyle = pal.title;
            ctx.fillText(optTitle, {box_left} + {font_size} * 1.4, yPos);
            yPos += {font_size} + {line_space};

            options.forEach((option, idx) => {{
                const [text, perc] = option;
                ctx.fillStyle = idx === 0 ? pal.opt_primary : pal.opt_secondary;
                ctx.fillText(text, {box_left} + {font_size} * 1.4, yPos);
                ctx.fillStyle = idx === 0 ? pal.accent_strong : pal.perc_secondary;
                ctx.fillText(perc, {box_left} + {font_size} * 11, yPos);
                yPos += {font_size} + {line_space};
            }});

            if (dangerLine) {{
                const barTop = {box_top} + {initial_box_height} - {line_space};
                const barH = {font_size} + {line_space};
                ctx.fillStyle = pal.danger_bg;
                ctx.beginPath();
                if (ctx.roundRect) {{
                    ctx.roundRect({box_left} + {font_size} * 0.8, barTop, box_width - {font_size} * 1.6, barH, 8);
                }} else {{
                    ctx.rect({box_left} + {font_size} * 0.8, barTop, box_width - {font_size} * 1.6, barH);
                }}
                ctx.fill();
                ctx.font = "bold {int(font_size * 0.92)}px 'Microsoft YaHei', Arial, sans-serif";
                ctx.fillStyle = pal.danger_fg;
                ctx.fillText(dangerLine, {box_left} + {font_size} * 1.3, barTop + {int(line_space * 0.45)});
            }}
        }})();"""
        self.page.evaluate(js_code)
        self._last_guide_clear_height = dynamic_box_height
        self._last_guide = (line1, option_title, tuple(options or ()), danger_line, tuple(sorted(palette.items())))

    def _action_overlay_clear_guide(self):
        """ delete text and the background box（按历史最大高度彻底清除，杜绝高危警示行残影）"""
        if self.is_overlay_working() is False:
            return
        font_size, line_space, min_box_width, initial_box_height, box_top, box_left = self._overlay_text_params()
        clear_height = max(initial_box_height, int(self._last_guide_clear_height or 0))

        js_code = f"""(() => {{
            const canvas = document.getElementById('{self._canvas_id}');
            if (!canvas || !canvas.getContext) {{
                return;
            }}
            const ctx = canvas.getContext('2d');
            ctx.clearRect({box_left} - 8, {box_top} - 8, {self.width} - {box_left} + 16, {clear_height} + 16);
        }})();"""
        self.page.evaluate(js_code)
        self._last_guide = None
        self._last_guide_clear_height = 0

    def _action_overlay_update_botleft(self, text:str=None):
        if self.is_overlay_working() is False:
            return

        font_size = int(self.height/48)
        box_top = 0.885
        box_left = 0
        box_width = 0.115
        box_height = 1- box_top

        # Escape JavaScript special characters and convert newlines
        js_text = text.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n') if text else ''

        js_code = f"""(() => {{
            // find canvas context
            const canvas = document.getElementById('{self._canvas_id}');
            if (!canvas || !canvas.getContext) {{
                return;
            }}
            const ctx = canvas.getContext('2d');  
            
            // clear box          
            const box_left = canvas.width * {box_left};
            const box_top = canvas.height * {box_top};
            const box_width = canvas.width * {box_width};
            const box_height = canvas.height * {box_height};
            ctx.clearRect(box_left, box_top, box_width, box_height);
            
            // transparent box background
            ctx.fillStyle = "rgba(0, 0, 0, 0.2)";
            ctx.fillRect(box_left, box_top, box_width, box_height);            
            
            // draw text
            const text = "{js_text}"
            if (!text) {{
                return; // Skip drawing if text is empty
            }}
            
            ctx.fillStyle = "#FFFFFF";
            ctx.textBaseline = "top"
            ctx.font = "{font_size}px Arial";
            
            // Split text into lines and draw each line
            const lines = text.split('\\n');
            const textX = {font_size} * 0.25
            let startY = canvas.height * {box_top} + {font_size}*0.5;
            const lineHeight = {font_size} * 1.2; // Adjust line height as needed
            lines.forEach((line, index) => {{
                ctx.fillText(line, canvas.width * {box_left} + textX, startY + (lineHeight * index));
            }});            
        }})()"""
        self.page.evaluate(js_code)
        self._last_botleft_text = text

    def _overlay_update_indicators(self, bars:list):
        """ Update the indicators on overlay """
        # TODO
        for x,y,height in bars:
            pass


    def _action_screen_shot(self, res_queue:queue.Queue, time_ms:int=5000):
        """ take screen shot from browser page
        Params:
            res_queue: queue for saving the image buff data"""
        if self.is_page_normal():
            try:
                ss_bytes:BytesIO = self.page.screenshot(timeout=time_ms)
                res_queue.put(ss_bytes)
            except Exception as e:
                LOGGER.error("Error taking screenshot: %s", e, exc_info=True)
                res_queue.put(None)
        else:
            res_queue.put(None)
            LOGGER.debug("Page not loaded, no screenshot")

    def capture_diagnostics(self, timeout:float=8.0) -> dict | None:
        """Capture page screenshot + DOM hints for the external AI inspector.

        Executes inside the browser thread via the action queue and returns a dict
        containing a 'screenshot' bytes entry (callers persist it and strip it
        before writing JSON). Returns None when the page is not ready.
        """
        if not self.is_page_normal():
            return None
        res_queue:queue.Queue = queue.Queue()
        try:
            self._action_queue.put(lambda: self._action_capture_diagnostics(res_queue))
            return res_queue.get(True, timeout)
        except queue.Empty:
            return {"error": "capture_timeout"}
        except Exception as e:  # pylint: disable=broad-except
            LOGGER.error("Error capturing diagnostics: %s", e, exc_info=True)
            return {"error": str(e)}

    def _action_capture_diagnostics(self, res_queue:queue.Queue, time_ms:int=5000):
        """Browser-thread task for capture_diagnostics."""
        data = {
            "captured_epoch": time.time(),
            "url": None, "title": None, "ready_state": None,
            "buttons": [], "dialogs": [], "canvases": [], "body_text": "",
            "screenshot": None,
        }
        try:
            info = self.page.evaluate(DIAG_PAGE_JS)
            if isinstance(info, dict):
                data.update({k: info.get(k) for k in (
                    "url", "title", "ready_state", "buttons", "dialogs", "canvases", "body_text")})
        except Exception as e:  # pylint: disable=broad-except
            data["dom_error"] = str(e)[:300]
        try:
            data["screenshot"] = self.page.screenshot(timeout=time_ms)
        except Exception as e:  # pylint: disable=broad-except
            data["screenshot_error"] = str(e)[:300]
        res_queue.put(data)


DIAG_PAGE_JS = r"""
() => {
  const vis = (el) => { try { const r=el.getBoundingClientRect(); const cs=getComputedStyle(el);
    return r.width>2 && r.height>2 && cs.display!=='none' && cs.visibility!=='hidden' && parseFloat(cs.opacity||'1')>0.05; } catch(e) { return false; } };
  const txt = (el) => ((el.innerText || el.textContent || el.value || el.getAttribute('aria-label') || '') + '').replace(/\s+/g,' ').trim();
  let buttons = [];
  try { buttons = Array.from(document.querySelectorAll('button,[role="button"],a,input[type="button"],input[type="submit"]')).filter(vis).map(txt).filter(Boolean).slice(0,40); } catch(e) {}
  let dialogs = [];
  try { dialogs = Array.from(document.querySelectorAll('[role="dialog"],[aria-modal="true"],.modal,.popup,.dialog,.alert,.toast,.mask')).filter(vis).slice(0,12).map(el => ({tag: el.tagName, cls: String(el.className||'').slice(0,120), text: txt(el).slice(0,500)})); } catch(e) {}
  let canvases = [];
  try { canvases = Array.from(document.querySelectorAll('canvas')).filter(vis).map(c => ({id: String(c.id||''), w: c.width, h: c.height, cls: String(c.className||'').slice(0,80)})); } catch(e) {}
  let bodyText = '';
  try { bodyText = (document.body ? document.body.innerText : '').replace(/\n{2,}/g,'\n').trim().slice(0,1500); } catch(e) {}
  return {url: String(location.href), title: String(document.title||''), ready_state: String(document.readyState||''),
          buttons, dialogs, canvases, body_text: bodyText};
}
"""
