"""Tests for per-plan scheduled execution overrides (manual vs scheduled)."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from bot_manager import BotManager
from common import utils
from common.run_profile import plan_runtime_overrides
from common.scheduler import (
    PlanValidationError,
    normalize_plan,
    plan_exec_text,
)
from common.settings import Settings


def _games_plan(**extra):
    raw = {"id": "p1", "time": "08:00", "mode": "games", "games": 3, "enabled": True}
    raw.update(extra)
    return raw


class PlanOverrideNormalizationTests(unittest.TestCase):
    def test_optional_overrides_roundtrip(self):
        plan = normalize_plan(_games_plan(
            model_file="strong.pth",
            model_file_3p="strong3p.pth",
            ai_randomize_level=4,
            headless_mode=True,
            hardware_headless=False,
            auto_maka_rating=True,
        ))
        self.assertEqual(plan["model_file"], "strong.pth")
        self.assertEqual(plan["model_file_3p"], "strong3p.pth")
        self.assertEqual(plan["ai_randomize_level"], 4)
        self.assertIs(plan["headless_mode"], True)
        self.assertIs(plan["hardware_headless"], False)
        self.assertIs(plan["auto_maka_rating"], True)
        text = plan_exec_text(plan)
        self.assertIn("无头:开", text)
        self.assertIn("4P模型:strong.pth", text)
        self.assertIn("变笨:4", text)

    def test_absent_or_null_overrides_are_omitted(self):
        plan = normalize_plan(_games_plan(
            headless_mode=None, model_file="", ai_randomize_level=None,
            hardware_headless="", auto_maka_rating=None,
        ))
        for key in ("headless_mode", "model_file", "model_file_3p",
                    "ai_randomize_level", "hardware_headless", "auto_maka_rating"):
            self.assertNotIn(key, plan)
        self.assertEqual(plan_exec_text(plan), "")

    def test_invalid_overrides_rejected(self):
        bad_cases = [
            {"headless_mode": "yes"},
            {"model_file": "../evil.pth"},
            {"model_file": "sub/dir.pth"},
            {"ai_randomize_level": 6},
            {"ai_randomize_level": True},
            {"hardware_headless": 1},
        ]
        for extra in bad_cases:
            with self.subTest(extra=extra):
                with self.assertRaises(PlanValidationError):
                    normalize_plan(_games_plan(**extra))

    def test_plan_runtime_overrides_mapping(self):
        categories = {"strong.pth": "4p", "weak.pth": "4p", "strong3p.pth": "3p"}
        with mock.patch("common.run_profile._available_model_categories", return_value=categories):
            ov = plan_runtime_overrides({
                "model_file": "strong.pth",
                "model_file_3p": "strong3p.pth",
                "ai_randomize_level": 4,
                "headless_mode": True,
                "hardware_headless": False,
                "auto_maka_rating": True,
            })
        self.assertEqual(ov, {
            "model_file": "strong.pth",
            "model_file_3p": "strong3p.pth",
            "ai_randomize_enabled": True,
            "ai_randomize_level": 4,
            "headless_mode": True,
            "hardware_headless": False,
            "auto_maka_rating": True,
        })
        with mock.patch("common.run_profile._available_model_categories", return_value=categories):
            off = plan_runtime_overrides({"ai_randomize_level": 0, "model_file": "missing.pth"})
        self.assertEqual(off, {"ai_randomize_enabled": False, "ai_randomize_level": 2})
        # 3P model cannot be injected into the 4P field and vice versa.
        with mock.patch("common.run_profile._available_model_categories", return_value=categories):
            wrong = plan_runtime_overrides({"model_file": "strong3p.pth"})
        self.assertEqual(wrong, {})


class RuntimeOverlayAndBotManagerTests(unittest.TestCase):
    def setUp(self):
        utils.reset_instance_context()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        utils.configure_instance("profile", instances_dir=self.tmp_path)
        self.st = Settings()

    def tearDown(self):
        utils.reset_instance_context()
        self._tmp.cleanup()

    def _dummy_manager(self):
        dummy = SimpleNamespace(st=self.st, bot_updates=0, quick_clears=0)
        dummy.set_bot_update = lambda: setattr(dummy, "bot_updates", dummy.bot_updates + 1)
        dummy._clear_quick_stop_runtime = lambda: setattr(
            dummy, "quick_clears", dummy.quick_clears + 1)
        return dummy

    def test_overlay_reads_override_but_persists_manual_values(self):
        base = {"headless_mode": self.st.headless_mode, "ai_randomize_enabled": self.st.ai_randomize_enabled,
                "ai_randomize_level": self.st.ai_randomize_level, "model_file": self.st.model_file}
        old = self.st.set_runtime_overrides({
            "headless_mode": not base["headless_mode"],
            "hardware_headless": False,
            "ai_randomize_enabled": False,
            "ai_randomize_level": 5,
            "model_file": "override.pth",
        })
        self.assertEqual(old, {})
        self.assertIs(self.st.headless_mode, not base["headless_mode"])
        self.assertIs(self.st.hardware_headless, False)
        self.assertIs(self.st.ai_randomize_enabled, False)
        self.assertEqual(self.st.ai_randomize_level, 5)
        self.assertEqual(self.st.model_file, "override.pth")

        self.assertEqual(self.st.base_value("headless_mode"), base["headless_mode"])
        self.assertEqual(self.st.base_value("model_file"), base["model_file"])
        self.assertEqual(self.st.manual_view().headless_mode, base["headless_mode"])
        self.assertEqual(self.st.manual_view().model_file, base["model_file"])

        self.st.save_json()
        saved = json.loads(self.st._json_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["headless_mode"], base["headless_mode"])
        self.assertEqual(saved["model_file"], base["model_file"])
        self.assertEqual(saved["ai_randomize_level"], base["ai_randomize_level"])
        self.assertNotIn("_runtime_overrides", saved)

        self.st.clear_runtime_overrides()
        self.assertEqual(self.st.headless_mode, base["headless_mode"])
        self.assertEqual(self.st.model_file, base["model_file"])
        self.assertEqual(self.st.ai_randomize_enabled, base["ai_randomize_enabled"])

    def test_bot_manager_applies_and_clears_schedule_runtime(self):
        dummy = self._dummy_manager()
        categories = {"strong.pth": "4p"}
        plan = normalize_plan(_games_plan(
            model_file="strong.pth", ai_randomize_level=0, headless_mode=True,
            auto_maka_rating=False,
        ))
        with mock.patch("common.run_profile._available_model_categories", return_value=categories):
            BotManager.apply_schedule_runtime(dummy, plan)
        self.assertTrue(dummy.st.headless_mode)
        self.assertFalse(dummy.st.ai_randomize_enabled)
        self.assertFalse(dummy.st.auto_maka_rating)
        self.assertEqual(dummy.st.model_file, "strong.pth")
        self.assertGreaterEqual(dummy.bot_updates, 1)
        self.assertGreaterEqual(dummy.quick_clears, 1)
        self.assertFalse(dummy.st.base_value("headless_mode"))
        self.assertNotEqual(dummy.st.base_value("model_file"), "strong.pth")

        updates_before = dummy.bot_updates
        BotManager.clear_schedule_runtime(dummy, "test_end")
        self.assertEqual(dummy.st.headless_mode, dummy.st.base_value("headless_mode"))
        self.assertEqual(dummy.st.model_file, dummy.st.base_value("model_file"))
        self.assertEqual(dummy.bot_updates, updates_before + 1)

    def test_pending_settings_compares_against_manual_base(self):
        from gui.web_ui import pending_settings
        base_headless = self.st.headless_mode
        self.st.set_runtime_overrides({"headless_mode": not base_headless})
        # Requesting the same value as manual base must be a no-op even though
        # the active scheduled override is the opposite value.
        self.assertEqual(pending_settings(self.st, {"headless_mode": base_headless}), {})
        self.assertEqual(pending_settings(self.st, {"headless_mode": not base_headless}),
                         {"headless_mode": not base_headless})


if __name__ == "__main__":
    unittest.main(verbosity=2)
