"""Per-account manual vs scheduled settings separation tests."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from bot_manager import BotManager
from common.browser_profiles import BrowserProfileStore
from common.session_manager import MultiSessionManager
from common.settings import Settings


class _CaptureWorker:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.profile_id = kwargs["profile_id"]
        self.settings = kwargs["settings"]
        self.running = False


class ProfileSettingsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root_settings = Settings(str(self.base / "settings.json"))
        self.store = BrowserProfileStore(base_dir=self.base)
        self.workers = []

        def factory(**kwargs):
            worker = _CaptureWorker(**kwargs)
            self.workers.append(worker)
            return worker

        self.mgr = MultiSessionManager(self.root_settings, profile_store=self.store,
                                       worker_factory=factory)

    def tearDown(self):
        self._tmp.cleanup()

    def test_each_account_has_independent_manual_and_schedule_settings(self):
        p1 = self.mgr.create_profile("账号1")
        p2 = self.mgr.create_profile("账号2")
        s1 = self.mgr.settings_for(p1["id"])
        s2 = self.mgr.settings_for(p2["id"])
        s0 = self.mgr.settings_for("default")
        self.assertIsNot(s1, s2)
        self.assertIsNot(s1, s0)
        self.assertIsNot(s2, s0)

        s1.headless_mode = True
        s1.ai_randomize_level = 5
        s1.schedule_enabled = True
        s1.schedule_plans = [{"id": "p1", "time": "08:00", "mode": "games", "games": 2,
                              "days": [0, 1, 2, 3, 4, 5, 6], "enabled": True, "finish_game": True}]
        s1.scheduled_settings = {"headless_mode": False, "ai_randomize_enabled": False}
        s1.save_json()

        self.assertFalse(s2.headless_mode)
        self.assertFalse(s0.headless_mode)
        self.assertNotEqual(s2.ai_randomize_level, 5)
        self.assertFalse(s2.schedule_enabled)
        self.assertEqual(s2.schedule_plans, [])
        self.assertFalse(s0.schedule_enabled)
        self.assertEqual(s1.scheduled_settings.get("headless_mode"), False)

        # Reloading the profile's file must preserve its own values.
        reloaded = Settings(str(self.mgr._settings_path(p1["id"])))
        self.assertTrue(reloaded.headless_mode)
        self.assertEqual(reloaded.ai_randomize_level, 5)
        self.assertTrue(reloaded.schedule_enabled)
        self.assertEqual(reloaded.scheduled_settings.get("ai_randomize_enabled"), False)
        # Different profile files are physically separate.
        self.assertNotEqual(self.mgr._settings_path(p1["id"]), self.mgr._settings_path(p2["id"]))

    def test_scheduled_settings_only_override_while_schedule_session_active(self):
        p1 = self.mgr.create_profile("账号1")
        st = self.mgr.settings_for(p1["id"])
        st.headless_mode = False
        st.ai_randomize_enabled = True
        st.ai_randomize_level = 2
        st.scheduled_settings = {"headless_mode": True, "ai_randomize_enabled": False}
        st.save_json()
        dummy = SimpleNamespace(st=st, bot_updates=0, quick_clears=0)
        dummy.set_bot_update = lambda: setattr(dummy, "bot_updates", dummy.bot_updates + 1)
        dummy._clear_quick_stop_runtime = lambda: setattr(
            dummy, "quick_clears", dummy.quick_clears + 1)
        plan = {"id": "p1", "time": "08:00", "mode": "games", "games": 2}
        BotManager.apply_schedule_runtime(dummy, plan)
        # Scheduled context sees scheduled settings...
        self.assertTrue(st.headless_mode)
        self.assertFalse(st.ai_randomize_enabled)
        # ...while the persisted/manual values stay untouched.
        self.assertFalse(st.base_value("headless_mode"))
        self.assertTrue(st.base_value("ai_randomize_enabled"))
        st.save_json()
        saved = Settings(str(self.mgr._settings_path(p1["id"])))
        self.assertFalse(saved.headless_mode)
        self.assertTrue(saved.ai_randomize_enabled)
        # Ending the schedule session restores manual values.
        BotManager.clear_schedule_runtime(dummy, "test_end")
        self.assertFalse(st.headless_mode)
        self.assertTrue(st.ai_randomize_enabled)

    def test_active_settings_proxy_follows_profile_switch(self):
        p1 = self.mgr.create_profile("账号1")
        s1 = self.mgr.settings_for(p1["id"])
        s1.headless_mode = True
        self.mgr.select_profile(p1["id"])
        self.assertTrue(self.mgr.settings_proxy.headless_mode)
        self.mgr.select_profile("default")
        self.assertFalse(self.mgr.settings_proxy.headless_mode)


if __name__ == "__main__":
    unittest.main(verbosity=2)
