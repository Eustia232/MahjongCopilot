"""In-process manager for multiple simultaneous browser-account sessions.

One MahjongCopilot process owns a ``BotManager`` worker per browser profile.
Switching the active profile only changes which worker the UI displays; it
never stops other workers or closes their browsers.  Each worker has its own
Chromium data directory, WebSocket parser, game state, AI bot and MITM port.
Manual settings remain shared; only the default profile's worker hosts the
global scheduler.
"""
from __future__ import annotations

import threading
from typing import Any

from common.browser_profiles import BrowserProfileStore, DEFAULT_PROFILE_ID, ProfileError
from common.log_helper import LOGGER


class MultiSessionManager:
    """Owns and delegates to one BotManager worker per browser profile."""

    def __init__(self, setting, profile_store=None, worker_factory=None) -> None:
        self.st = setting
        self.profile_store = profile_store or BrowserProfileStore()
        self._worker_factory = worker_factory or self._default_worker_factory
        self._lock = threading.RLock()
        self._workers: dict[str, Any] = {}
        self._indices: dict[str, int] = {DEFAULT_PROFILE_ID: 0}
        self._started = False

    def _default_worker_factory(self, *, profile_id, index, enable_scheduler, mitm_port_override):
        from bot_manager import BotManager
        return BotManager(
            self.st,
            profile_store=self.profile_store,
            profile_id=profile_id,
            enable_scheduler=enable_scheduler,
            mitm_port_override=mitm_port_override,
        )

    def _index_for_locked(self, profile_id: str) -> int:
        if profile_id == DEFAULT_PROFILE_ID:
            self._indices[profile_id] = 0
            return 0
        if profile_id not in self._indices:
            used = set(self._indices.values())
            index = 1
            while index in used:
                index += 1
            self._indices[profile_id] = index
        return self._indices[profile_id]

    def _ensure_worker_locked(self, profile_id: str):
        worker = self._workers.get(profile_id)
        if worker is not None:
            return worker
        profile = self.profile_store.get(profile_id)
        if profile is None:
            raise ProfileError("账号档案不存在")
        index = self._index_for_locked(profile_id)
        base_port = int(getattr(self.st, "mitm_port", 10999) or 10999)
        port_override = None if index == 0 else base_port + index * 2
        worker = self._worker_factory(
            profile_id=profile_id,
            index=index,
            enable_scheduler=(profile_id == DEFAULT_PROFILE_ID),
            mitm_port_override=port_override,
        )
        self._workers[profile_id] = worker
        return worker

    def _ensure_worker(self, profile_id: str):
        with self._lock:
            return self._ensure_worker_locked(profile_id)

    def _active_worker(self):
        with self._lock:
            active_id = self.profile_store.active_id()
            if self.profile_store.get(active_id) is None:
                active_id = DEFAULT_PROFILE_ID
            return self._ensure_worker_locked(active_id)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._active_worker(), name)

    @property
    def scheduler(self):
        """Global scheduler always belongs to the default-profile worker."""
        return self._ensure_worker(DEFAULT_PROFILE_ID).scheduler

    # ------------------------------------------------------------------ lifecycle
    def start(self):
        """Start the primary worker (and its global scheduler) at app launch."""
        with self._lock:
            if self._started:
                return
            self._started = True
            worker = self._ensure_worker_locked(DEFAULT_PROFILE_ID)
        if not worker.is_running():
            worker.start()

    def stop(self, join_thread: bool = True):
        workers = self._collect_workers()
        for worker in workers:
            try:
                worker.stop(join_thread)
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.warning("Worker stop failed: %s", exc)
        with self._lock:
            self._workers.clear()
            self._started = False

    def _collect_workers(self) -> list[Any]:
        with self._lock:
            return list(self._workers.values())

    def is_running(self) -> bool:
        return any(worker.is_running() for worker in self._collect_workers())

    # ------------------------------------------------------------------ profile control
    def start_profile(self, profile_id: str):
        worker = self._ensure_worker(profile_id)
        if not worker.is_running():
            worker.start()
        if hasattr(worker, "start_browser") and not worker.browser.is_running():
            worker.start_browser(source="manual")
        LOGGER.info("Started browser profile worker: %s", profile_id)
        return worker

    def start_browser(self, source: str = "manual"):
        """Topbar 雀魂 button: start active profile's worker+browser if needed."""
        worker = self._active_worker()
        if not worker.is_running():
            worker.start()
        return worker.start_browser(source=source)

    def stop_profile(self, profile_id: str):
        with self._lock:
            worker = self._workers.get(profile_id)
        if worker is None:
            return False
        if worker.is_running():
            worker.stop(True)
            LOGGER.info("Stopped browser profile worker: %s", profile_id)
        with self._lock:
            if self._workers.get(profile_id) is worker:
                self._workers.pop(profile_id, None)
        return True

    def start_all_profiles(self) -> list[str]:
        started = []
        profiles = self.profile_store.list_profiles()
        profiles.sort(key=lambda p: 0 if p["id"] == DEFAULT_PROFILE_ID else 1)
        for profile in profiles:
            try:
                self.start_profile(profile["id"])
                started.append(profile["id"])
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.warning("Start profile %s failed: %s", profile["id"], exc)
        return started

    def stop_all_profiles(self) -> None:
        for profile in self.profile_store.list_profiles():
            try:
                self.stop_profile(profile["id"])
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.warning("Stop profile %s failed: %s", profile["id"], exc)

    def select_profile(self, profile_id: str, force: bool = False) -> dict:
        """Switch the UI's active view only; never close other browsers."""
        profile = self.profile_store.select(profile_id)
        with self._lock:
            self._ensure_worker_locked(profile_id)
        LOGGER.info("Active browser profile view switched: %s (%s)", profile["name"], profile_id)
        return profile

    def create_profile(self, name: str) -> dict:
        profile = self.profile_store.create(name)
        self.profile_store.select(profile["id"])
        with self._lock:
            self._ensure_worker_locked(profile["id"])
        return profile

    def rename_profile(self, profile_id: str, name: str) -> dict:
        return self.profile_store.rename(profile_id, name)

    def delete_profile(self, profile_id: str) -> None:
        with self._lock:
            worker = self._workers.get(profile_id)
        if worker is not None and worker.is_running():
            raise ProfileError("该账号档案的浏览器正在运行，请先停止后再删除")
        self.profile_store.delete(profile_id)
        with self._lock:
            self._workers.pop(profile_id, None)
            self._indices.pop(profile_id, None)
        self._active_worker()

    def set_profile_credentials(self, profile_id: str, account, password=None,
                                auto_login: bool = True, clear_password: bool = False) -> dict:
        return self.profile_store.set_credentials(
            profile_id, account, password=password, auto_login=auto_login,
            clear_password=clear_password,
        )

    def get_profile_state(self) -> dict:
        state = self.profile_store.state()
        active_id = state.get("active_id")
        with self._lock:
            workers = dict(self._workers)
        for item in state.get("items", []):
            worker = workers.get(item["id"])
            running = bool(worker is not None and worker.is_running())
            item["running"] = running
            item["browser_running"] = bool(
                worker is not None and getattr(worker, "browser", None) is not None
                and worker.browser.is_running()
            )
            item["in_game"] = bool(running and worker.is_in_game())
            if worker is not None and hasattr(worker.browser, "get_auto_login_status"):
                item["auto_login_status"] = worker.browser.get_auto_login_status()
            else:
                item["auto_login_status"] = {}
        active_worker = workers.get(active_id)
        state["auto_login_status"] = (
            active_worker.browser.get_auto_login_status()
            if active_worker is not None and hasattr(active_worker.browser, "get_auto_login_status")
            else {}
        )
        state["browser_profile_id"] = active_id
        return state

    # ------------------------------------------------------------------ broadcasts
    def set_bot_update(self):
        for worker in self._collect_workers():
            try:
                worker.set_bot_update()
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.debug("set_bot_update failed: %s", exc)

    def configure_quick_stop(self):
        for worker in self._collect_workers():
            try:
                worker.configure_quick_stop()
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.debug("configure_quick_stop failed: %s", exc)

    def update_overlay(self):
        for worker in self._collect_workers():
            try:
                if worker.is_running():
                    worker.update_overlay()
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.debug("update_overlay failed: %s", exc)
