"""
This file contains the BotManager class, which manages the bot logic, game state, and automation
It also manages the browser and overlay display
The BotManager class is run in a separate thread, and provide interface methods for UI
"""
# pylint: disable=broad-exception-caught
import time
import queue
import threading

from game.browser import GameBrowser
from game.game_state import GameState
from game.automation import Automation, UiState, JOIN_GAME, END_GAME
import mitm
import proxinject
import liqi
from common.mj_helper import MjaiType, GameInfo, MJAI_TILE_2_UNICODE, ActionUnicode, MJAI_TILES_34, MJAI_AKA_DORAS
from common.log_helper import LOGGER
from common.settings import Settings
from common.lan_str import LanStr
from common.scheduler import SchedulerService
from common.game_result import GameResultTracker
from common.maka_rating import MakaRatingWorker
from common.run_profile import (
    MODEL_OVERRIDE_KEYS,
    plan_runtime_overrides,
    resolve_runtime_overrides,
)
from common.browser_profiles import BrowserProfileStore, ProfileError
from common import utils
from bot import Bot, get_bot
from bot.local.belief_engine import BeliefNetSidecar


METHODS_TO_IGNORE = [
    liqi.LiqiMethod.checkNetworkDelay,
    liqi.LiqiMethod.heartbeat,
    liqi.LiqiMethod.loginBeat,
    liqi.LiqiMethod.fetchAccountActivityData,
    liqi.LiqiMethod.fetchServerTime,
]

class BotManager:
    """ Bot logic manager"""
    def __init__(self, setting:Settings, profile_store=None, profile_id:str=None,
                 enable_scheduler:bool=True, mitm_port_override:int=None) -> None:
        self.st = setting
        self.game_state:GameState = None
        self.profile_store = profile_store or BrowserProfileStore()
        self._browser_profile_id: str | None = profile_id or self.profile_store.active_id()
        self._enable_scheduler = bool(enable_scheduler)
        self._mitm_port_override = mitm_port_override

        self.liqi_parser = liqi.LiqiProto()
        self.mitm_server:mitm.MitmController = mitm.MitmController()      # no domain restrictions for now
        self.proxy_injector = proxinject.ProxyInjector()
        self.browser = GameBrowser(self.st.browser_width, self.st.browser_height)
        self.automation = Automation(self.browser, self.st)
        self.game_result_tracker = GameResultTracker(
            utils.sub_file(utils.Folder.LOG, "game_results")
        )
        self.bot:Bot = None
        # AKASHA v3 4P 独立旁路读牌雷达（缺失权重时静默降级，不阻塞启动）
        self.belief_sidecar = BeliefNetSidecar()
        self.pending_browser_shutdown:bool = False    # scheduler requested shutdown after current game
        self._quick_stop_lock = threading.RLock()
        self._quick_stop_active:bool = False
        self._quick_stop_triggered:bool = False
        self._quick_stop_reason:str = ""
        self._quick_stop_mode_runtime:str = "off"
        self._quick_stop_target:int = 0
        self._quick_stop_finish_game:bool = True
        self._quick_stop_games_done:int = 0
        self._quick_stop_started_mono:float | None = None
        self._quick_stop_deadline_mono:float | None = None
        # Runtime-only overrides used by scheduled sessions / quick-stop runs.
        # Owners are independent; user setting values are never mutated.
        self._session_force_lock = threading.RLock()
        self._force_automation_owners:set[str] = set()
        self._force_autojoin_owners:set[str] = set()
        self.scheduler:SchedulerService = SchedulerService(self, setting)

        self._thread:threading.Thread = None
        self._stop_event = threading.Event()
        self.maka_rating_worker = MakaRatingWorker(
            profile_dir=self.profile_store.profile_dir(self._browser_profile_id),
            output_dir=utils.sub_file(utils.Folder.LOG, "maka_rating"),
            browser_running=lambda: self.browser.is_running(),
            stop_event=self._stop_event,
            enabled=lambda: bool(getattr(self.st, "auto_maka_rating", False)),
        )

        self.lobby_flow_id:str = None                   # websocket flow Id for lobby
        self.game_flow_id = None                        # websocket flow that corresponds to the game/match
       
        self.bot_need_update:bool = True                # set this True to update bot in main thread
        self.mitm_proxinject_need_update:bool = False    # set this True to update mitm and prox inject in main thread
        self.is_loading_bot:bool = False                # is bot being loaded
        self.main_thread_exception:Exception = None     # Exception that had stopped the main thread
        self.game_exception:Exception = None            # game run time error (but does not break main thread)        
        
        
    def _sync_session_forces(self):
        """Push runtime-only overrides down to Automation (never to settings)."""
        with self._session_force_lock:
            force_auto = bool(self._force_automation_owners)
            force_join = bool(self._force_autojoin_owners)
        automation = getattr(self, "automation", None)
        if automation is not None and hasattr(automation, "set_runtime_forces"):
            automation.set_runtime_forces(force_auto, force_join)

    def acquire_session_forces(self, owner:str):
        """Hard-bind autoplay + auto-join for one task/session owner."""
        with self._session_force_lock:
            self._force_automation_owners.add(str(owner))
            self._force_autojoin_owners.add(str(owner))
            self._sync_session_forces()

    def release_session_forces(self, owner:str, automation:bool=True, autojoin:bool=True):
        """Release selected runtime overrides; user setting values remain intact."""
        stop_join_task = False
        with self._session_force_lock:
            if automation:
                self._force_automation_owners.discard(str(owner))
            if autojoin:
                self._force_autojoin_owners.discard(str(owner))
            self._sync_session_forces()
            if autojoin and not self._effective_autojoin_enabled():
                stop_join_task = True
        if stop_join_task and getattr(self, "automation", None) is not None:
            try:
                if self.automation.is_running_execution():
                    name, _d = self.automation.running_task_info()
                    if name in (JOIN_GAME, END_GAME):
                        self.automation.stop_previous()
            except Exception:  # pylint: disable=broad-except
                pass

    def release_all_session_forces(self):
        """Clear overrides when the associated browser/task has stopped."""
        with self._session_force_lock:
            self._force_automation_owners.clear()
            self._force_autojoin_owners.clear()
            self._sync_session_forces()

    def is_automation_forced(self) -> bool:
        with self._session_force_lock:
            return bool(self._force_automation_owners)

    def is_autojoin_forced(self) -> bool:
        with self._session_force_lock:
            return bool(self._force_autojoin_owners)

    def _effective_automation_enabled(self) -> bool:
        return bool(getattr(self.st, "enable_automation", False) or self.is_automation_forced())

    def _effective_autojoin_enabled(self) -> bool:
        return bool(getattr(self.st, "auto_join_game", False) or self.is_autojoin_forced())

    def is_automation_effectively_enabled(self) -> bool:
        return self._effective_automation_enabled()

    def is_autojoin_effectively_enabled(self) -> bool:
        return self._effective_autojoin_enabled()

    def get_runtime_control_status(self) -> dict:
        """Read-only diagnostics for effective vs saved UI toggle state."""
        with self._session_force_lock:
            return {
                "enable_automation": bool(getattr(self.st, "enable_automation", False)),
                "auto_join_game": bool(getattr(self.st, "auto_join_game", False)),
                "force_automation": bool(self._force_automation_owners),
                "force_autojoin": bool(self._force_autojoin_owners),
                "effective_automation": self._effective_automation_enabled(),
                "effective_autojoin": self._effective_autojoin_enabled(),
                "automation_owners": sorted(self._force_automation_owners),
                "autojoin_owners": sorted(self._force_autojoin_owners),
                "browser_ws_capture": (
                    self.browser.get_ws_capture_stats()
                    if hasattr(self.browser, "get_ws_capture_stats") else {}
                ),
            }

    def start(self):
        """ Start bot manager thread"""
        self._stop_event.clear()
        if not self.maka_rating_worker.is_alive():
            self.maka_rating_worker.start()
        self._thread = threading.Thread(
            target=self._run,
            name="BotThread",
            daemon=True
        )
        self._thread.start()
        if getattr(self, "_enable_scheduler", True):
            self.scheduler.start()
        
    
    def stop(self, join_thread:bool):
        """ Stop bot manager thread"""
        try:
            self.scheduler.stop(join_thread)
        except Exception as e:  # pylint: disable=broad-except
            LOGGER.warning("Scheduler stop failed: %s", e)
        self._stop_event.set()
        if join_thread:
            self._thread.join()
            
        
    def is_running(self) -> bool:
        """ return True if bot manager thread is running"""
        if self._thread and self._thread.is_alive():
            return True
        else:
            return False
        
                
    def is_in_game(self) -> bool:
        """ return True if the bot is currently in a game """
        if self.game_state:
            return True
        else:
            return False
        
        
    def get_game_info(self) -> GameInfo:
        """ Get gameinfo derived from game_state. can be None"""
        if self.game_state is None:
            return None
        
        return self.game_state.get_game_info()

    def is_belief_radar_available(self) -> bool:
        """返回 AKASHA v3 旁路读牌权重是否已就绪。"""
        return bool(self.belief_sidecar and self.belief_sidecar.available)

    def get_latest_belief(self) -> dict | None:
        """返回当前对局最新一帧 4P 旁路读牌雷达结果；关闭/3P/未开局时返回 None。"""
        if not getattr(self.st, "enable_belief_radar", True):
            if self.game_state is not None:
                self.game_state.set_belief_enabled(False)
            return None
        if self.game_state is None:
            return None
        self.game_state.set_belief_enabled(True)
        return self.game_state.get_latest_belief()
    
    
    def is_game_syncing(self) -> bool:
        """ is mjai syncing game messages (from disconnection) """
        if self.game_state:
            return self.game_state.is_ms_syncing
        
    
    def get_game_error(self) -> Exception:
        """ return game error msg if any, or none if not  
        These are errors that do not break the main thread, but main impact individual games
        e.g. game state error / ai bot error   
        """  
        return self.game_exception
    
    
    def get_game_client_type(self) -> utils.GameClientType:
        """ return the running game client type. return None if none is running"""
        if self.browser.is_running():
            return utils.GameClientType.PLAYWRIGHT
        elif self.lobby_flow_id or self.game_flow_id:
            return utils.GameClientType.PROXY
        else:
            return None        
        
    def start_browser(self, source: str = "manual"):
        """ Start the browser thread, open browser window.

        ``source="manual"`` arms manual quick-stop limits; scheduler runs pass
        ``source="scheduler"`` so manual one-shot limits never cut a plan short.
        """
        ms_url = self.st.ms_url
        direct_ws = self._direct_ws_capture_enabled()
        proxy = None if direct_ws else self.mitm_server.proxy_str
        store = getattr(self, "profile_store", None)
        profile_id = getattr(self, "_browser_profile_id", None) or (
            store.active_id() if store is not None else None)
        profile = store.get(profile_id) if (store is not None and profile_id) else None
        profile_dir = store.profile_dir(profile_id) if (store is not None and profile_id) else None
        if profile_dir is not None:
            profile_dir.mkdir(parents=True, exist_ok=True)
        credentials = store.get_credentials(profile_id) if (store is not None and profile_id) else {}
        auto_login = None
        if credentials.get("auto_login") and credentials.get("account") and credentials.get("password"):
            auto_login = {
                "account": credentials["account"],
                "password": credentials["password"],
            }
        worker = getattr(self, "maka_rating_worker", None)
        if worker is not None and profile_dir is not None:
            worker.profile_dir = str(profile_dir)
        LOGGER.info(
            "Starting browser transport: ws_capture=%s proxy=%s profile=%s(%s) auto_login=%s",
            "playwright-direct" if direct_ws else "mitm-proxy",
            "none" if direct_ws else proxy,
            (profile or {}).get("name", "-"), (profile or {}).get("id", "-"), bool(auto_login),
        )
        self.browser.start(
            ms_url, proxy, self.st.browser_width, self.st.browser_height, self.st.enable_chrome_ext,
            headless=bool(getattr(self.st, "headless_mode", False)),
            capture_ws=direct_ws,
            hardware_headless=bool(getattr(self.st, "hardware_headless", True)),
            user_data_dir=str(profile_dir) if profile_dir is not None else None,
            auto_login=auto_login,
        )
        if source == "manual":
            self._arm_quick_stop("browser_start")
        else:
            self._clear_quick_stop_runtime()

    def apply_schedule_runtime(self, plan: dict) -> dict:
        """Install a scheduled plan's runtime-only Settings overrides.

        Saved ``settings.json`` values (manual execution defaults) are never
        modified.  Model changes request a bot reload; browser/model/automation
        consumers read the overlay through normal ``self.st.<attr>`` access.
        """
        staged = getattr(self.st, "scheduled_settings", {}) or {}
        try:
            overrides = resolve_runtime_overrides(staged)
        except ValueError as exc:
            LOGGER.warning("Invalid profile scheduled settings ignored: %s", exc)
            overrides = {}
        overrides.update(plan_runtime_overrides(plan))
        old = self.st.get_runtime_overrides() if hasattr(self.st, "get_runtime_overrides") else {}
        if hasattr(self.st, "set_runtime_overrides"):
            self.st.set_runtime_overrides(overrides)
        old_model = {k: v for k, v in old.items() if k in MODEL_OVERRIDE_KEYS}
        new_model = {k: v for k, v in overrides.items() if k in MODEL_OVERRIDE_KEYS}
        if old_model != new_model:
            self.set_bot_update()
        # Scheduled plans own their start/stop rules; do not let a stale manual
        # quick-stop limit terminate a scheduled session.
        self._clear_quick_stop_runtime()
        LOGGER.info("Schedule runtime overrides applied: %s", overrides or "(manual defaults)")
        return overrides

    def clear_schedule_runtime(self, reason: str = "") -> None:
        """Restore manual defaults when a scheduled session ends."""
        old = self.st.get_runtime_overrides() if hasattr(self.st, "get_runtime_overrides") else {}
        if hasattr(self.st, "clear_runtime_overrides"):
            self.st.clear_runtime_overrides()
        if any(key in MODEL_OVERRIDE_KEYS for key in old):
            self.set_bot_update()
        if old:
            LOGGER.info("Schedule runtime overrides cleared (%s): %s", reason or "session_end", old)

    # ------------------------------------------------------- browser account profiles
    def get_profile_state(self) -> dict:
        state = self.profile_store.state()
        try:
            state["auto_login_status"] = (
                self.browser.get_auto_login_status()
                if hasattr(self.browser, "get_auto_login_status") else {}
            )
        except Exception:  # pylint: disable=broad-except
            state["auto_login_status"] = {}
        state["browser_profile_id"] = self._browser_profile_id
        return state

    def _scheduler_session_busy(self) -> bool:
        try:
            return bool(self.scheduler.get_status().get("session_active"))
        except Exception:  # pylint: disable=broad-except
            return False

    def _sync_active_profile_runtime(self) -> None:
        self._browser_profile_id = None
        try:
            self.maka_rating_worker.profile_dir = str(self.profile_store.active_dir())
        except Exception:  # pylint: disable=broad-except
            pass

    def select_profile(self, profile_id: str, force: bool = False) -> dict:
        """Switch active browser-account profile (closes browser if forced)."""
        if self._scheduler_session_busy():
            raise ProfileError("定时任务运行中，请先暂停定时托管再切换账号")
        if self.browser.is_running():
            if not force:
                raise ProfileError("浏览器正在运行，请先关闭当前浏览器，或确认强制切换账号")
            self.force_shutdown_browser()
        profile = self.profile_store.select(profile_id)
        self._sync_active_profile_runtime()
        LOGGER.info("Active browser profile switched: %s (%s)", profile["name"], profile["id"])
        return profile

    def create_profile(self, name: str) -> dict:
        profile = self.profile_store.create(name)
        if not self.browser.is_running() and not self._scheduler_session_busy():
            self.profile_store.select(profile["id"])
            self._sync_active_profile_runtime()
        return profile

    def rename_profile(self, profile_id: str, name: str) -> dict:
        return self.profile_store.rename(profile_id, name)

    def delete_profile(self, profile_id: str) -> None:
        if self.browser.is_running() and self.profile_store.active_id() == profile_id:
            raise ProfileError("当前账号的浏览器正在运行，请先关闭浏览器")
        if self._scheduler_session_busy() and self.profile_store.active_id() == profile_id:
            raise ProfileError("定时任务运行中，请先暂停定时托管再删除当前账号档案")
        self.profile_store.delete(profile_id)
        self._sync_active_profile_runtime()

    def set_profile_credentials(self, profile_id: str, account, password=None,
                                auto_login: bool = True, clear_password: bool = False) -> dict:
        return self.profile_store.set_credentials(
            profile_id, account, password=password, auto_login=auto_login,
            clear_password=clear_password,
        )

    def _record_lobby_login_profile(self, liqimsg: dict) -> None:
        """Save nickname/account id of the logged-in browser profile (display only)."""
        try:
            data = liqimsg.get("data") if isinstance(liqimsg, dict) else {}
            data = data if isinstance(data, dict) else {}
            account = data.get("account") if isinstance(data.get("account"), dict) else {}
            nickname = account.get("nickname") or data.get("nickname") or ""
            account_id = data.get("account_id", account.get("account_id"))
            profile_id = self._browser_profile_id or self.profile_store.active_id()
            if profile_id and (nickname or account_id is not None):
                self.profile_store.set_account_info(profile_id, str(nickname or ""), account_id)
                if nickname:
                    LOGGER.info("Browser profile %s logged in as nickname=%s", profile_id, nickname)
                if self.browser.is_running():
                    self.browser._auto_login_status = {"state": "success", "message": "已登录"}
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.debug("Record lobby login profile failed: %s", exc)

    def _direct_ws_capture_enabled(self) -> bool:
        """Use Playwright's own WebSocket events when browser traffic can go direct.

        Chrome extensions and the legacy external-client proxy injection path
        keep the MITM browser proxy; the persisted setting can also force MITM.
        """
        mode = getattr(self.st, "browser_ws_capture", "playwright")
        if mode != "playwright":
            return False
        if bool(getattr(self.st, "enable_chrome_ext", False)):
            return False
        if bool(getattr(self.st, "enable_proxinject", False)):
            return False
        return True

    def _mitm_transport_required(self) -> bool:
        """Whether the active capture path depends on the local MITM proxy.

        Direct Playwright WebSocket capture does not route the browser through
        MITM, so a dead/unbound MITM server (for example because a stale
        background instance still owns the port) must not surface as
        "对局发生错误" on the overlay.  MITM/extension/proxy-injection modes
        still report a missing MITM server as a game error.
        """
        return not self._direct_ws_capture_enabled()

    def _clear_quick_stop_runtime(self):
        with self._quick_stop_lock:
            self._quick_stop_active = False
            self._quick_stop_triggered = False
            self._quick_stop_reason = ""
            self._quick_stop_mode_runtime = "off"
            self._quick_stop_target = 0
            self._quick_stop_games_done = 0
            self._quick_stop_started_mono = None
            self._quick_stop_deadline_mono = None
        self.release_session_forces("quick_stop")

    def _arm_quick_stop(self, reason: str = "browser_start"):
        """Arm configured quick limit from this instant (fresh counters)."""
        mode = str(getattr(self.st, "quick_stop_mode", "off") or "off")
        if mode not in ("games", "minutes"):
            self._clear_quick_stop_runtime()
            return
        now = time.monotonic()
        with self._quick_stop_lock:
            self._quick_stop_active = True
            self._quick_stop_triggered = False
            self._quick_stop_reason = ""
            self._quick_stop_mode_runtime = mode
            self._quick_stop_finish_game = bool(getattr(self.st, "quick_stop_finish_game", True))
            self._quick_stop_started_mono = now
            self._quick_stop_games_done = 0
            if mode == "games":
                self._quick_stop_target = int(getattr(self.st, "quick_stop_games", 3))
                self._quick_stop_deadline_mono = None
                LOGGER.info("Quick stop armed: %d completed game(s) (reason=%s)", self._quick_stop_target, reason)
            else:
                minutes = int(getattr(self.st, "quick_stop_minutes", 120))
                self._quick_stop_target = minutes
                self._quick_stop_deadline_mono = now + minutes * 60.0
                LOGGER.info("Quick stop armed: %d minute(s), finish_current_game=%s (reason=%s)",
                            minutes, self._quick_stop_finish_game, reason)
        self.acquire_session_forces("quick_stop")

    def configure_quick_stop(self):
        """Re-arm a running session or clear runtime when browser is stopped."""
        if self.browser.is_running():
            self._arm_quick_stop("settings_updated")
        else:
            self._clear_quick_stop_runtime()

    def get_quick_stop_status(self) -> dict:
        """Snapshot for the topbar progress label (never raises)."""
        with self._quick_stop_lock:
            remaining = None
            if self._quick_stop_active and self._quick_stop_mode_runtime == "minutes" and self._quick_stop_deadline_mono is not None:
                remaining = max(0.0, self._quick_stop_deadline_mono - time.monotonic())
            return {
                "active": bool(self._quick_stop_active),
                "triggered": bool(self._quick_stop_triggered),
                "mode": self._quick_stop_mode_runtime,
                "target": int(self._quick_stop_target),
                "games_done": int(self._quick_stop_games_done),
                "finish_game": bool(self._quick_stop_finish_game),
                "remaining_seconds": None if remaining is None else round(remaining, 1),
                "reason": self._quick_stop_reason,
            }

    def _note_quick_game_finished(self):
        """Count a completed game; request shutdown at the games target."""
        trigger = False
        done = 0
        target = 0
        with self._quick_stop_lock:
            if not self._quick_stop_active or self._quick_stop_triggered:
                return
            if self._quick_stop_mode_runtime != "games":
                return
            self._quick_stop_games_done += 1
            done = self._quick_stop_games_done
            target = self._quick_stop_target
            if self._quick_stop_games_done >= target:
                self._quick_stop_triggered = True
                self._quick_stop_reason = "games_reached"
                self.pending_browser_shutdown = True
                trigger = True
        if trigger:
            self.release_session_forces("quick_stop", automation=False, autojoin=True)
            LOGGER.info("Quick stop: completed %d/%d game(s); closing browser after this game", done, target)

    def _check_quick_stop(self):
        """Check wall-clock limit from BotThread loop."""
        wait_game = False
        immediate = False
        with self._quick_stop_lock:
            if not self._quick_stop_active or self._quick_stop_triggered:
                return
            if self._quick_stop_mode_runtime != "minutes" or self._quick_stop_deadline_mono is None:
                return
            if time.monotonic() < self._quick_stop_deadline_mono:
                return
            in_game = bool(self.is_in_game())
            if self._quick_stop_finish_game and in_game:
                self._quick_stop_triggered = True
                self._quick_stop_reason = "time_reached_wait_game"
                self.pending_browser_shutdown = True
                wait_game = True
            else:
                self._quick_stop_triggered = True
                self._quick_stop_reason = "time_reached"
                immediate = True
        if wait_game:
            self.release_session_forces("quick_stop", automation=False, autojoin=True)
            LOGGER.info("Quick stop: time limit reached while in game; will close after current game")
            return
        if not immediate:
            return
        LOGGER.info("Quick stop: time limit reached; closing browser now")
        self.pending_browser_shutdown = False
        self.release_session_forces("quick_stop")
        try:
            self.automation.stop_previous()
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.debug("Quick stop stop_previous failed: %s", exc)
        try:
            if self.browser.is_running():
                self.browser.stop(True)
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.error("Quick stop browser.stop failed: %s", exc)
        with self._quick_stop_lock:
            self._quick_stop_active = False
    
    def request_browser_shutdown(self):
        """Request browser shutdown; if in game, wait until the current game ends."""
        self.pending_browser_shutdown = True
        if not self.is_in_game():
            LOGGER.info("No active game. Shutting down browser now.")
            self.pending_browser_shutdown = False
            if self.browser.is_running():
                self.browser.stop(True)
            self.release_all_session_forces()
            self._reset_runtime_after_browser_stop()
            self._clear_quick_stop_runtime()

    def cancel_browser_shutdown(self):
        """Cancel a previously requested deferred browser shutdown."""
        self.pending_browser_shutdown = False

    def force_shutdown_browser(self):
        """Shut the browser down immediately and clear any deferred flag."""
        self.pending_browser_shutdown = False
        if self.browser.is_running():
            self.browser.stop(True)
        self.release_all_session_forces()
        self._reset_runtime_after_browser_stop()
        self._clear_quick_stop_runtime()

    def recover_stuck_entry(self, attempt:int, last_attempt:bool=False) -> str:
        """Actively recover a scheduler session that is not entering a game.

        Called by SchedulerService only after its 0.5s watchdog reports no
        progress for 60s.  Scheduler-owned runtime forces stay bound so the
        user's saved automation / auto-join preferences are never changed.
        First re-arm a stalled lobby task; on the final bounded attempt, if
        the page still has not recovered, restart the browser.
        """
        try:
            if self.is_in_game():
                return "in_game"
        except Exception:  # pylint: disable=broad-except
            pass
        if not self.browser.is_running():
            self.start_browser(source="scheduler")
            return "start_browser"
        if not last_attempt:
            automation = getattr(self, "automation", None)
            rearm = getattr(automation, "rearm_stuck_lobby_task", None)
            if callable(rearm):
                try:
                    action = str(rearm() or "none")
                    if action != "none":
                        LOGGER.info("Scheduler recovery attempt %d: %s", attempt, action)
                        return action
                except Exception as exc:  # pylint: disable=broad-except
                    LOGGER.warning("Scheduler soft recovery failed: %s", exc)
            return "none"

        LOGGER.warning(
            "Scheduler recovery attempt %d: restarting browser after stalled entry",
            attempt,
        )
        try:
            if self.browser.is_running():
                self.browser.stop(True)
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.warning("Scheduler recovery browser stop failed: %s", exc)
        self.pending_browser_shutdown = False
        self.game_exception = None
        self._reset_runtime_after_browser_stop()
        self.start_browser()
        return "restart_browser"

    def _reset_runtime_after_browser_stop(self):
        """Clear page-bound state even when WebSocket close callbacks are lost."""
        self.game_state = None
        self.game_flow_id = None
        self.lobby_flow_id = None
        try:
            reset = getattr(self.automation, "reset_after_disconnect", None)
            if reset is not None:
                reset()
            else:
                self.automation.stop_previous()
        except Exception:  # pylint: disable=broad-except
            pass

    def is_browser_zoom_off(self):
        """ check browser zoom level, return true if zoomlevel is not 1"""
        if self.browser and self.browser.is_page_normal():
            zoom = self.browser.zoomlevel_check
            if zoom is not None:
                if abs(zoom - 1) > 0.001:
                    return True
        return False
        
    # mitm restart not working for now. disable this.        
    # def set_mitm_proxinject_update(self):
    #     """ restart mitm proxy server"""
    #     self.mitm_proxinject_need_update = True
        
        
    def set_bot_update(self):
        """ mark bot needs update"""
        self.bot_need_update = True
        
    
    def is_bot_created(self):
        """ return true if self.bot is not None"""
        return self.bot is not None
        

    def is_bot_calculating(self):
        """ return true if bot is calculating"""
        if self.game_state and self.game_state.is_bot_calculating:
            return True
        else:
            return False
        
        
    def get_pending_reaction(self) -> dict:
        """ returns the pending mjai output reaction (which hasn't been acted on)"""
        if self.game_state:
            reaction = self.game_state.get_pending_reaction()                      
            return reaction
        else:   # None
            return None
        
    
    def enable_overlay(self):
        """ Start the overlay thread"""
        LOGGER.debug("Bot Manager enabling overlay")
        self.st.enable_overlay = True
        
            
    def disable_overlay(self):
        """ disable browser overlay"""
        LOGGER.debug("Bot Manager disabling overlay")
        self.st.enable_overlay = False
        
    
    def update_overlay(self):
        """ update the overlay if conditions are met"""
        if self._update_overlay_conditions_met():
            self._update_overlay_guide()
            self._update_overlay_botleft()
            
        
    def enable_automation(self):
        """ enable automation"""
        LOGGER.debug("Bot Manager enabling automation")
        self.st.enable_automation = True
        self.automation.decide_lobby_action()
        
        
    def disable_automation(self):
        """ disable automation"""
        LOGGER.debug("Bot Manager disabling automation")
        self.st.enable_automation = False
        # A scheduled / quick-stop session hard-binds automation at runtime;
        # flipping the saved preference must not interrupt that active task.
        if not self.is_automation_forced():
            self.automation.stop_previous()
        
        
    def enable_autojoin(self):
        """ enable autojoin"""
        LOGGER.debug("Enabling Auto Join")
        self.st.auto_join_game = True
        
        
    def disable_autojoin(self):
        """ disable autojoin"""
        LOGGER.debug("Disabling Auto Join")
        self.st.auto_join_game = False
        # stop any lobby tasks unless a runtime session still hard-binds it
        if not self.is_autojoin_forced() and self.automation.is_running_execution():
            name, _d = self.automation.running_task_info()
            if name in (JOIN_GAME, END_GAME):
                self.automation.stop_previous()
        
    def _create_bot(self):
        """ create Bot object based on settings"""
        try:            
            self.is_loading_bot = True
            self.bot = None
            self.bot = get_bot(self.st)
            self.game_exception = None
            LOGGER.info("Created bot: %s. Supported Modes: %s", self.bot.name, self.bot.supported_modes)
        except Exception as e:
            LOGGER.warning("Failed to create bot: %s", e, exc_info=True)
            self.bot = None
            self.game_exception = e
        self.is_loading_bot = False
        
    def _create_mitm_and_proxinject(self):
        # create mitm and proxinject threads
        # enable proxyinject requires socks5, which disables upstream proxy
        if self.st.enable_proxinject:
            mode = mitm.SOCKS5
            LOGGER.debug("Enabling proxyinject requires socks5, and it disables upstream proxy")
        else:
            mode = mitm.HTTP

        mitm_port = getattr(self, "_mitm_port_override", None) or self.st.mitm_port
        self.mitm_server.start(mitm_port, mode, self.st.upstream_proxy)
        res = self.mitm_server.install_mitm_cert()
        if not res:
            self.main_thread_exception = utils.MitmCertNotInstalled(self.mitm_server.cert_file)
        
        if self.st.enable_proxinject and getattr(self, "_mitm_port_override", None) is None:
            self.proxy_injector.start(self.st.inject_process_name, "127.0.0.1", mitm_port)
        

    def _run(self):
        """ Keep running the main loop (blocking)"""
        try:
            self._create_mitm_and_proxinject()
            if self.st.auto_launch_browser:
                self.start_browser()

            while self._stop_event.is_set() is False:   # thread main loop
                # keep processing majsoul game messages forwarded from mitm server
                self._loop_pre_msg()
                try:                    
                    # Direct capture and the legacy MITM interceptor share the
                    # same WSMessage bus.  Prefer direct events when present.
                    msg = self.browser.get_ws_message() if self.browser is not None else None
                    if msg is None:
                        msg = self.mitm_server.get_message()
                    self._process_msg(msg)                                  
                except queue.Empty:
                    time.sleep(0.002)
                except Exception as e:
                    LOGGER.error("Message processing failed: %s", type(e).__name__)
                    self.game_exception = e                    
                self._loop_post_msg()
                                    
            # loop ended, clean up before exit
            LOGGER.info("Shutting down browser")
            self.browser.stop(True)                
            LOGGER.info("Shutting down MITM")
            self.mitm_server.stop()
            if self.proxy_injector.is_running():
                LOGGER.info("Shutting down proxy injector")
                self.proxy_injector.stop(True)
            LOGGER.info("Bot manager thread ending.")         
            
        except Exception as e:
            self.main_thread_exception = e
            LOGGER.error("Bot Manager Thread Exception: %s", e, exc_info=True)
            
    
    def _loop_pre_msg(self):
        """ things to do every loop before processing msg"""
        #  update bot if needed
        if self.bot_need_update and self.is_in_game() is False:
            self._create_bot()
            self.bot_need_update = False
            
        # update mitm if needed: when no one is using mitm
        if self.mitm_proxinject_need_update:
            if not (self.browser.is_running()):
                LOGGER.debug("Updating mitm and proxy injector")
                self.proxy_injector.stop(True)
                self.mitm_server.stop()
                self._create_mitm_and_proxinject()
                self.mitm_proxinject_need_update = False
        
                
    def _loop_post_msg(self):
        # things to do in every loop after processing msg
        # check mitm
        if self.mitm_server.is_running() is False and self._mitm_transport_required():
            self.game_exception = utils.MITMException("MITM server stopped")
        elif isinstance(self.game_exception, utils.MITMException):
            # clear once MITM is healthy, or when the active transport is
            # direct Playwright capture and never uses MITM in the first place
            self.game_exception = None
                
        # check overlay
        if self.browser and self.browser.is_page_normal():
            if self.st.enable_overlay:
                if self.browser.is_overlay_working() is False:
                    LOGGER.debug("Bot manager attempting turning on browser overlay")
                    self.browser.start_overlay()
                    # self._update_overlay_guide()
            else:
                if self.browser.is_overlay_working():
                    LOGGER.debug("Bot manager turning off browser overlay")
                    self.browser.stop_overlay()
        
        self.automation.automate_retry_pending(self.game_state)            # retry failed automation
        
        if not self.game_exception:     # skip on game error
            self.automation.decide_lobby_action()
        try:
            self._check_quick_stop()
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.debug("Quick stop tick failed: %s", exc)
            
        
    def _process_msg(self, msg:mitm.WSMessage):
        """ process websocket message from mitm server"""
        
        if msg.type == mitm.WsType.START:
            LOGGER.debug("Websocket Flow started: %s", msg.flow_id)
            
        elif msg.type == mitm.WsType.END:
            LOGGER.debug("Websocket Flow ended: %s", msg.flow_id)
            if msg.flow_id == self.game_flow_id:
                LOGGER.info("Game flow ended. processing end game")
                self._process_end_game()
                self.game_flow_id = None
            if msg.flow_id == self.lobby_flow_id:
                # lobby flow ended
                LOGGER.info("Lobby flow ended.")
                self.lobby_flow_id = None
                self.automation.on_exit_lobby()
                
        elif msg.type == mitm.WsType.MESSAGE:
            # process ws message
            try:
                liqimsg = self.liqi_parser.parse(msg.content)
            except Exception as e:
                LOGGER.warning("Liqi parse failed: bytes=%d error=%s", len(msg.content), type(e).__name__)
                return
            if not liqimsg:
                return
            liqi_type = liqimsg.get('type')
            liqi_method = liqimsg.get('method')
            try:
                self.game_result_tracker.observe(liqimsg)
            except Exception as e:  # pylint: disable=broad-except
                LOGGER.debug("Game result observe failed: %s", e)
            # liqi_data = liqimsg['data']
            # liqi_datalen = len(liqimsg['data'])
            
            if liqi_method in METHODS_TO_IGNORE:
                ...
            
            elif (liqi_type, liqi_method) == (liqi.MsgType.RES, liqi.LiqiMethod.oauth2Login):
                # lobby login msg
                if self.lobby_flow_id is None:  # record first time in lobby
                    LOGGER.info("Liqi method=%s type=%s bytes=%d", liqi_method, liqi_type, len(msg.content))
                    self.lobby_flow_id = msg.flow_id
                    self.automation.on_lobby_login(liqimsg)                    
                    self._record_lobby_login_profile(liqimsg)
                else:
                    LOGGER.warning("Ignoring duplicate lobby login")

            elif (liqi_type, liqi_method) == (liqi.MsgType.RES, liqi.LiqiMethod.login):
                # Password/account login uses .lq.Lobby.login (same ResLogin
                # shape as oauth2Login).  The automation state machine must
                # still receive the lobby-login notification, otherwise
                # auto-join/auto-play never leaves NOT_RUNNING after a
                # password-based auto-login.
                data = liqimsg.get("data") if isinstance(liqimsg, dict) else {}
                data = data if isinstance(data, dict) else {}
                login_ok = not data.get("error") and bool(
                    data.get("account_id") or data.get("account") or data.get("access_token")
                )
                if not login_ok:
                    LOGGER.warning("Lobby password login was rejected (error=%s)", data.get("error"))
                elif self.lobby_flow_id is None:
                    LOGGER.info("Liqi method=%s type=%s bytes=%d", liqi_method, liqi_type, len(msg.content))
                    self.lobby_flow_id = msg.flow_id
                    self.automation.on_lobby_login(liqimsg)
                    self._record_lobby_login_profile(liqimsg)
                else:
                    LOGGER.warning("Ignoring duplicate lobby login")
            
            elif (liqi_type, liqi_method) == (liqi.MsgType.REQ, liqi.LiqiMethod.authGame):
                # Game Start request msg: found game flow, initialize game state
                if self.game_flow_id is None:
                    LOGGER.info("Liqi method=%s type=%s bytes=%d", liqi_method, liqi_type, len(msg.content))
                    self.game_flow_id = msg.flow_id
                    try:
                        self.game_result_tracker.begin_game(msg.flow_id)
                    except Exception as e:  # pylint: disable=broad-except
                        LOGGER.debug("Game result begin failed: %s", e)
                    self.game_state = GameState(
                        self.bot,
                        belief_sidecar=self.belief_sidecar,
                        enable_belief_radar=getattr(self.st, "enable_belief_radar", True),
                    )    # create game state with bot & belief sidecar
                    self.game_state.input(liqimsg)      # authGame -> mjai:start_game, no reaction
                    self.game_exception = None
                    self.automation.on_enter_game()
                else:
                    LOGGER.warning("Ignoring duplicate game authentication")
                
            elif msg.flow_id == self.game_flow_id:
                # Game Flow Message (in-Game message)
                # Feed msg to game_state for processing with AI bot
                LOGGER.debug("Liqi method=%s type=%s bytes=%d", liqi_method, liqi_type, len(msg.content))
                reaction = self.game_state.input(liqimsg)
                if reaction:
                    self._do_automation(reaction)
                else:
                    self._process_idle_automation(liqimsg)
                # if self.game_state.is_game_ended:
                #     self._process_end_game()
            
            elif msg.flow_id == self.lobby_flow_id:
                LOGGER.debug(
                    'Lobby type=%s method=%s bytes=%d', liqi_type, liqi_method, len(msg.content))
                if liqi_type == liqi.MsgType.RES and liqi_method in (
                    ".lq.Lobby.fetchSeerReport",
                    ".lq.Lobby.fetchGameRecord",
                ):
                    self._dump_maka_or_record(liqi_method, liqimsg)

            else:
                LOGGER.debug("Liqi method=%s type=%s bytes=%d", liqi_method, liqi_type, len(msg.content))

    def _dump_maka_or_record(self, method: str, liqimsg: dict):
        """将 MAKA 分析报告 (fetchSeerReport) 与牌谱 (fetchGameRecord) 自动落盘为 JSON。"""
        import base64
        import json
        from pathlib import Path

        def _json_default(obj):
            if isinstance(obj, (bytes, bytearray)):
                return {"__b64__": base64.b64encode(bytes(obj)).decode("ascii")}
            return str(obj)

        try:
            out_dir = Path(utils.sub_folder(utils.Folder.LOG)) / "maka_reports"
            out_dir.mkdir(parents=True, exist_ok=True)
            short = method.rsplit(".", 1)[-1]
            ts = time.strftime("%Y%m%d_%H%M%S")
            out_path = out_dir / f"{ts}_{short}.json"
            out_path.write_text(
                json.dumps(liqimsg, ensure_ascii=False, default=_json_default),
                encoding="utf-8",
            )
            LOGGER.info("Captured %s -> %s", short, out_path)
        except Exception as e:
            LOGGER.warning("Failed to dump %s: %s", method, e)
                
    def _process_idle_automation(self, liqimsg:dict):
        """ do some idle action based on liqi msg"""
        liqi_method = liqimsg['method']
        if liqi_method == liqi.LiqiMethod.NotifyGameBroadcast:  # reply to emoji
        # {'id': -1, 'type': <MsgType.Notify: 1>, 'method': '.lq.NotifyGameBroadcast',
        # 'data': {'seat': 2, 'content': '{"emo":7}'}}
            if liqimsg["data"]["seat"] != self.game_state.seat: # not self
                self.automation.automate_send_emoji()
        else:           # move mouse around randomly
            self.automation.automate_idle_mouse_move(0.05)
        
    def _process_end_game(self):
        # End game processes
        # self.game_flow_id = None
        game_state = self.game_state
        completed_game = bool(
            game_state is not None
            and getattr(game_state, "is_round_started", False)
            and getattr(game_state, "is_game_ended", False)
        )
        self.game_state = None
        if self.browser:    # fix for corner case
            self.browser.overlay_clear_guidance()
        self.game_exception = None
        if completed_game:
            self._capture_completed_game_result(game_state)
        self.automation.on_end_game()
        if completed_game:
            try:
                self.scheduler.note_game_finished()
            except Exception as e:  # pylint: disable=broad-except
                LOGGER.debug("Scheduler note_game_finished failed: %s", e)
            try:
                self._note_quick_game_finished()
            except Exception as e:  # pylint: disable=broad-except
                LOGGER.debug("Quick stop note_game_finished failed: %s", e)
        else:
            LOGGER.info("Game flow ended before a completed game; not counting toward plan/quick-stop limits")
        if self.pending_browser_shutdown:
            LOGGER.info("Shutting down browser after game end.")
            self.pending_browser_shutdown = False
            # Runtime-only overrides end here. Never flip the user's saved
            # automation / auto-join toggle values when a session finishes.
            self.release_all_session_forces()
            try:
                self.automation.stop_previous()
            except Exception as e:  # pylint: disable=broad-except
                LOGGER.debug("automation.stop_previous after game end failed: %s", e)
            if self.browser.is_running():
                self.browser.stop(True)
            # Automatic shutdown must release the same page-bound lobby/game
            # flow ids and quick-stop runtime as an explicit close; otherwise
            # the native start_browser guard mistakes the closed session for a
            # legacy external PROXY client and refuses the next run.
            self._reset_runtime_after_browser_stop()
            self._clear_quick_stop_runtime()

    def _capture_completed_game_result(self, game_state):
        """Persist protocol settlement values and a post-game screenshot."""
        tracker = getattr(self, "game_result_tracker", None)
        if tracker is None:
            return
        try:
            shot = None
            if self.browser and self.browser.is_running():
                shot = self.browser.screen_shot()
            settings = getattr(self, "st", None)
            ai_enabled = bool(getattr(settings, "ai_randomize_enabled", False))
            game_mode = getattr(game_state, "game_mode", None)
            result_context = {
                "model_type": str(getattr(settings, "model_type", "")),
                "model_file": str(getattr(settings, "model_file", "")),
                "ai_randomize_enabled": ai_enabled,
                "ai_randomize_level": (
                    int(getattr(settings, "ai_randomize_level", 0)) if ai_enabled else 0
                ),
                "mode_id": getattr(game_state, "mode_id", None),
                "game_mode": getattr(game_mode, "name", None),
            }
            record = tracker.finalize(
                seat=getattr(game_state, "seat", None),
                game_flow_id=self.game_flow_id,
                screenshot=shot,
                context=result_context,
            )
            if record:
                me = record.get("self") or {}
                LOGGER.info(
                    "Captured game result: rank=%s final_score=%s rank_pt_delta=%s "
                    "grading_score=%s level=%s (score %s->%s)",
                    me.get("rank"), me.get("final_score"), me.get("rank_pt_delta"),
                    me.get("grading_score"), me.get("level_after"),
                    me.get("level_score_before"), me.get("level_score_after"),
                )
                worker = getattr(self, "maka_rating_worker", None)
                if worker is not None and bool(getattr(settings, "auto_maka_rating", False)):
                    worker.enqueue(record["result_id"], {
                        "result_id": record["result_id"],
                        "completed_at": record.get("completed_at"),
                        **result_context,
                        "rank": me.get("rank"),
                        "final_score": me.get("final_score"),
                        "rank_pt_delta": me.get("rank_pt_delta"),
                        "grading_score": me.get("grading_score"),
                        "level_before": me.get("level_before"),
                        "level_after": me.get("level_after"),
                        "purpose": "ai_evaluation_of_model_and_dumbness_policy",
                    })
        except Exception as e:  # pylint: disable=broad-except
            LOGGER.warning("Capturing game result failed: %s", e)

    def get_latest_game_result(self):
        tracker = getattr(self, "game_result_tracker", None)
        return tracker.get_latest_result() if tracker is not None else None

    def get_latest_game_result_summary(self):
        tracker = getattr(self, "game_result_tracker", None)
        return tracker.get_latest_summary() if tracker is not None else None

    def get_latest_maka_rating_summary(self):
        worker = getattr(self, "maka_rating_worker", None)
        return worker.get_latest_summary() if worker is not None else None
            
    
    def _update_overlay_conditions_met(self) -> bool:
        if not self.st.enable_overlay:
            return False
        if self.browser is None:
            return False
        if self.browser.is_page_normal() is False:
            return False
        return True
    
        
    def _update_overlay_guide(self):
        # Update overlay guide given pending reaction (with optional belief danger tiles & theme config)
        reaction = self.get_pending_reaction()
        if reaction:
            guide, options = mjai_reaction_2_guide(reaction, 3, self.st.lan())
            danger_tiles = None
            if getattr(self.st, "enable_belief_overlay", True):
                belief = self.get_latest_belief()
                if isinstance(belief, dict):
                    danger_tiles = belief.get("danger_tiles") or None
            theme_cfg = {
                "theme": getattr(self.st, "ui_theme", "linear"),
                "color_mode": getattr(self.st, "ui_color_mode", "dark"),
                "follow_theme": getattr(self.st, "overlay_follow_theme", False),
            }
            try:
                self.browser.overlay_update_guidance(
                    guide,
                    self.st.lan().OPTIONS_TITLE,
                    options,
                    danger_tiles=danger_tiles,
                    theme_cfg=theme_cfg,
                )
            except TypeError:
                # 向后兼容仅接收 3 个参数的旧版 overlay_update_guidance 实现或测试桩
                self.browser.overlay_update_guidance(guide, self.st.lan().OPTIONS_TITLE, options)
        else:
            self.browser.overlay_clear_guidance()
            
        
    def _update_overlay_botleft(self):
        # update overlay bottom left text        
        # maj copilot
        text = '😸' + self.st.lan().APP_TITLE

        # Model
        model_text = '🤖'
        if self.is_bot_created():
            model_text += self.st.lan().MODEL + ": " + self.st.model_type
        else:
            model_text += self.st.lan().MODEL_NOT_LOADED
        
        # autoplay
        if self.is_automation_effectively_enabled():
            autoplay_text = '✅' + self.st.lan().AUTOPLAY + ': ' + self.st.lan().ON
        else:
            autoplay_text = '⬛' + self.st.lan().AUTOPLAY + ': ' + self.st.lan().OFF
        if self.automation.is_running_execution():
            autoplay_text += "🖱️⏳"

        # line 4
        if self.main_thread_exception:
            line = '❌' + self.st.lan().MAIN_THREAD_ERROR
        elif self.game_exception:
            line = '❌' + self.st.lan().GAME_ERROR
        elif self.is_browser_zoom_off():
            line = '❌' + self.st.lan().CHECK_ZOOM
        elif self.is_game_syncing():
            line = '⏳'+ self.st.lan().SYNCING
        elif self.is_bot_calculating():
            line = '⏳'+ self.st.lan().CALCULATING
        elif self.is_in_game():
            line = '▶️' + self.st.lan().GAME_RUNNING
        else:
            line = '🟢' + self.st.lan().READY_FOR_GAME            
        
        text = '\n'.join((text, model_text, autoplay_text, line))       
        self.browser.overlay_update_botleft(text)

    
    def _do_automation(self, reaction:dict):
        # auto play given mjai reaction        
        if not reaction:    # no reaction given
            return False
        
        try:
            self.automation.automate_action(reaction, self.game_state)
        except Exception as e:
            LOGGER.error("Failed to automate action for %s: %s", reaction['type'], e, exc_info=True)


def mjai_reaction_2_guide(reaction:dict, max_options:int=3, lan_str:LanStr=LanStr()) -> tuple[str, list]:
    """ Convert mjai reaction message to language specific AI guide 
    params:
        reaction(dict): reaction (output) message from mjai bot
        max_options(int): number of options to display. 0 to display no options
        lan_str(LanString): language specific string constants
        
    return:
        (action_str, options): action_str is the recommended action
        options is a list of options (str, float), each option being a tuple of tile str and a percentage number 
        
        sample output for Chinese:
        ("立直,切[西]", [("[西]", 0.9111111), ("立直", 0.077777), ("[一索]", 0.0055555)])        
        """
                
    if reaction is None:
        raise ValueError("Input reaction is None")
    re_type = reaction['type']
    
    def get_tile_str(mjai_tile:str):    # unicode + language specific name
        return MJAI_TILE_2_UNICODE[mjai_tile] + lan_str.mjai2str(mjai_tile)
    pai = reaction.get('pai', None)
    if pai:
        tile_str =  get_tile_str(pai)
    
    if re_type == MjaiType.DAHAI:
        action_str = f"{lan_str.DISCARD}{tile_str}"
    elif re_type == MjaiType.NONE:
        action_str = ActionUnicode.PASS + lan_str.PASS
    elif re_type == MjaiType.PON:
        action_str = f"{ActionUnicode.PON}{lan_str.PON}{tile_str}"
    elif re_type == MjaiType.CHI:
        comsumed = reaction['consumed']
        comsumed_strs = [f"{get_tile_str(x)}" for x in comsumed]
        action_str = f"{ActionUnicode.CHI}{lan_str.CHI}{tile_str}({''.join(comsumed_strs)})"         
    elif re_type == MjaiType.KAKAN:
        action_str = f"{ActionUnicode.KAN}{lan_str.KAN}{tile_str}({lan_str.KAKAN})"
    elif re_type == MjaiType.DAIMINKAN:
        action_str = f"{ActionUnicode.KAN}{lan_str.KAN}{tile_str}({lan_str.DAIMINKAN})"
    elif re_type == MjaiType.ANKAN:
        tile_str = get_tile_str(reaction['consumed'][1])
        action_str = f"{ActionUnicode.KAN}{lan_str.KAN}{tile_str}({lan_str.ANKAN})"
    elif re_type == MjaiType.REACH: # attach reach dahai options
        reach_dahai_reaction = reaction['reach_dahai']
        dahai_action_str, _dahai_options = mjai_reaction_2_guide(reach_dahai_reaction, 0, lan_str)
        action_str = f"{ActionUnicode.REACH}{lan_str.RIICHI}," + dahai_action_str
    elif re_type == MjaiType.HORA:
        if reaction['actor'] == reaction['target']:
            action_str = f"{ActionUnicode.AGARI}{lan_str.AGARI}({lan_str.TSUMO})"
        else:
            action_str = f"{ActionUnicode.AGARI}{lan_str.AGARI}({lan_str.RON})"
    elif re_type == MjaiType.RYUKYOKU:
        action_str = f"{ActionUnicode.RYUKYOKU}{lan_str.RYUKYOKU}"
    elif re_type == MjaiType.NUKIDORA:
        action_str = f"{lan_str.NUKIDORA}{MJAI_TILE_2_UNICODE['N']}"
    else:
        action_str = lan_str.mjai2str(re_type)
    
    options = []
    if max_options > 0 and 'meta_options' in reaction:
        # process options. display top options with their weights
        meta_options = reaction['meta_options'][:max_options]
        if meta_options:
            for (code, q) in meta_options:      # code is in MJAI_MASK_LIST                
                if code in MJAI_TILES_34 or code in MJAI_AKA_DORAS:
                    # if it is a tile
                    name_str = get_tile_str(code)
                elif code == MjaiType.NUKIDORA:
                    name_str = lan_str.mjai2str(code) + MJAI_TILE_2_UNICODE['N']
                else:
                    name_str = lan_str.mjai2str(code)                
                options.append((name_str, q))
        
    return (action_str, options)
