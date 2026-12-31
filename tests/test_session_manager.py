"""Tests for concurrent in-process browser-profile sessions."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from common.browser_profiles import BrowserProfileStore, DEFAULT_PROFILE_ID, ProfileError
from common.session_manager import MultiSessionManager


class _FakeBrowser:
    def __init__(self, worker):
        self.worker = worker

    def is_running(self):
        return self.worker.running

    def get_auto_login_status(self):
        return {"state": "idle", "message": ""}


class _FakeWorker:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.profile_id = kwargs["profile_id"]
        self.running = False
        self.browser = _FakeBrowser(self)
        self.scheduler = SimpleNamespace(profile_id=self.profile_id)
        self.bot_updates = 0
        self.overlay_updates = 0

    def start(self):
        self.running = True

    def stop(self, join_thread=True):
        self.running = False

    def is_running(self):
        return self.running

    def is_in_game(self):
        return False

    def set_bot_update(self):
        self.bot_updates += 1

    def update_overlay(self):
        self.overlay_updates += 1

    def configure_quick_stop(self):
        pass


class MultiSessionManagerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = BrowserProfileStore(base_dir=Path(self._tmp.name))
        self.created = []

        def factory(**kwargs):
            worker = _FakeWorker(**kwargs)
            self.created.append(worker)
            return worker

        self.st = SimpleNamespace(mitm_port=10999)
        self.mgr = MultiSessionManager(self.st, profile_store=self.store, worker_factory=factory)

    def tearDown(self):
        self._tmp.cleanup()

    def test_multiple_profiles_run_simultaneously_and_switching_view_keeps_them_running(self):
        p1 = self.store.create("账号1")
        p2 = self.store.create("账号2")
        self.mgr.start()
        self.mgr.start_profile(p1["id"])
        self.mgr.start_profile(p2["id"])
        state = {i["id"]: i for i in self.mgr.get_profile_state()["items"]}
        self.assertTrue(state[DEFAULT_PROFILE_ID]["running"])
        self.assertTrue(state[p1["id"]]["running"])
        self.assertTrue(state[p2["id"]]["running"])
        self.mgr.select_profile(p1["id"])
        self.assertEqual(self.mgr.get_profile_state()["active_id"], p1["id"])
        self.assertTrue(all(w.running for w in self.created))
        # Stop only one profile; other browsers keep running.
        self.mgr.stop_profile(p2["id"])
        state = {i["id"]: i for i in self.mgr.get_profile_state()["items"]}
        self.assertFalse(state[p2["id"]]["running"])
        self.assertTrue(state[p1["id"]]["running"])
        self.assertTrue(state[DEFAULT_PROFILE_ID]["running"])
        # Restart one profile without touching the others.
        self.mgr.start_profile(p2["id"])
        self.assertTrue(self.mgr.get_profile_state()["items"][-1]["running"])

    def test_start_all_and_stop_all(self):
        p1 = self.store.create("一号")
        p2 = self.store.create("二号")
        started = self.mgr.start_all_profiles()
        self.assertEqual(set(started), {DEFAULT_PROFILE_ID, p1["id"], p2["id"]})
        self.assertTrue(all(i["running"] for i in self.mgr.get_profile_state()["items"]))
        self.mgr.stop_all_profiles()
        self.assertFalse(any(i["running"] for i in self.mgr.get_profile_state()["items"]))

    def test_worker_ports_unique_and_each_worker_has_own_settings(self):
        p1 = self.store.create("一号")
        p2 = self.store.create("二号")
        self.mgr.start_all_profiles()
        by_id = {w.profile_id: w.kwargs for w in self.created}
        self.assertEqual(by_id[DEFAULT_PROFILE_ID]["index"], 0)
        self.assertIsNone(by_id[DEFAULT_PROFILE_ID]["mitm_port_override"])
        self.assertTrue(by_id[DEFAULT_PROFILE_ID]["enable_scheduler"])
        self.assertTrue(by_id[p1["id"]]["enable_scheduler"])
        self.assertTrue(by_id[p2["id"]]["enable_scheduler"])
        self.assertEqual(len({by_id[DEFAULT_PROFILE_ID]["mitm_port_override"],
                              by_id[p1["id"]]["mitm_port_override"],
                              by_id[p2["id"]]["mitm_port_override"]}), 3)
        self.assertIsNot(by_id[p1["id"]]["settings"], by_id[p2["id"]]["settings"])
        self.assertIsNot(by_id[p1["id"]]["settings"], by_id[DEFAULT_PROFILE_ID]["settings"])
        self.assertIs(self.mgr.scheduler, self.created[0].scheduler)

    def test_delete_running_profile_rejected_and_view_switch_never_stops(self):
        p1 = self.store.create("运行号")
        self.mgr.start_profile(p1["id"])
        self.mgr.select_profile(p1["id"])
        with self.assertRaises(ProfileError):
            self.mgr.delete_profile(p1["id"])
        self.mgr.stop_profile(p1["id"])
        self.mgr.delete_profile(p1["id"])
        self.assertEqual(self.mgr.get_profile_state()["active_id"], DEFAULT_PROFILE_ID)

    def test_broadcasts_reach_all_workers(self):
        p1 = self.store.create("一号")
        self.mgr.start_all_profiles()
        self.mgr.set_bot_update()
        self.mgr.update_overlay()
        for worker in self.created:
            self.assertEqual(worker.bot_updates, 1)
            self.assertEqual(worker.overlay_updates, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
