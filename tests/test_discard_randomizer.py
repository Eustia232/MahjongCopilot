# -*- coding: utf-8 -*-
"""Tests for the tiered, confidence-gated discard weakening policy."""
from __future__ import annotations

import json
import random
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.mj_helper import MjaiType  # noqa: E402
from common.settings import Settings  # noqa: E402
from game.automation import Automation  # noqa: E402
from game.discard_randomizer import (  # noqa: E402
    HIGH_CONFIDENCE, MAX_TIER, TIER_SPECS, choose_discard, clamp_tier,
)


# ---------------------------------------------------------------------------
# Pure policy tests
# ---------------------------------------------------------------------------
class DiscardRandomizerPolicyTests(unittest.TestCase):
    def test_high_confidence_always_keeps_top(self):
        options = [("1m", 0.90), ("2m", 0.07), ("3m", 0.03)]
        for tier in range(1, 6):
            for rv in (0.0, 0.5, 0.999999):
                decision = choose_discard(options, tier, rng=SimpleNamespace(random=lambda r=rv: r))
                self.assertEqual(decision.chosen, "1m")
                self.assertEqual(decision.reason, "high_confidence")
                self.assertEqual(decision.sampled_probability, 1.0)
                self.assertFalse(decision.changed)

    def test_smooth_gate_has_no_large_boundary_jump(self):
        above = choose_discard([("1m", 0.895), ("2m", 0.105)], 5)
        below = choose_discard([("1m", 0.885), ("2m", 0.115)], 5)
        self.assertGreater(above.candidate_count, 1)
        self.assertLess(above.effective_noise, below.effective_noise)
        self.assertLess(above.effective_noise, 0.02)
        self.assertLess(below.effective_noise, 0.06)
        at_saturation = choose_discard([("1m", 0.80), ("2m", 0.20)], 5)
        self.assertAlmostEqual(at_saturation.confidence_gate, 1.0)

    def test_tiers_are_monotonically_more_willing_to_deviate(self):
        options = [("1m", 0.75), ("2m", 0.20), ("3m", 0.05)]
        deviations = []
        for tier in range(1, 6):
            rng = random.Random(4242)
            n = 12000
            dev = sum(choose_discard(options, tier, rng=rng).changed for _ in range(n)) / n
            deviations.append(dev)
        self.assertEqual(deviations, sorted(deviations))
        self.assertLess(deviations[0], 0.06)
        self.assertGreater(deviations[-1], 0.35)
        # Even the strongest tier preserves the model's ranking; it never
        # deterministically jumps to the lowest option.
        rng = random.Random(99)
        counts = {k: 0 for k, _ in options}
        for _ in range(20000):
            counts[choose_discard(options, 5, rng=rng).chosen] += 1
        self.assertGreater(counts["1m"], counts["2m"])
        self.assertGreater(counts["2m"], counts["3m"])

    def test_deterministic_top_base_and_no_worst_option_branch(self):
        options = [("1m", 0.75), ("2m", 0.20), ("3m", 0.05)]
        # Tier 3: noise=0.35 -> baseline draw <0.65 keeps top.
        rng = SimpleNamespace(random=lambda: 0.0)
        self.assertEqual(choose_discard(options, 3, rng=rng).chosen, "1m")
        # Just inside exploration but early in the flattened CDF still picks top.
        rng = SimpleNamespace(random=lambda: 0.6501)
        decision = choose_discard(options, 3, rng=rng)
        self.assertEqual(decision.chosen, "1m")
        self.assertEqual(decision.reason, "keep_top")
        # Mid exploration favours second, not an automatic worst jump.
        rng = SimpleNamespace(random=lambda: 0.895)
        self.assertEqual(choose_discard(options, 3, rng=rng).chosen, "2m")

    def test_candidate_cap_and_probability_floor_are_respected(self):
        options = [("1m", 0.50), ("2m", 0.25), ("3m", 0.20),
                   ("4m", 0.03), ("5m", 0.015), ("6m", 0.005)]
        # Tier 1 cap is 3, so even an extreme draw stays within top three.
        d1 = choose_discard(options, 1, rng=SimpleNamespace(random=lambda: 0.999999))
        self.assertEqual(d1.candidate_count, 3)
        self.assertIn(d1.chosen, {"1m", "2m", "3m"})
        # Tier 4 cap 6 keeps 0.03 but drops entries under the 0.02 floor.
        d4 = choose_discard(options, 4, rng=SimpleNamespace(random=lambda: 0.999999))
        self.assertEqual(d4.candidate_count, 4)
        self.assertEqual(d4.chosen, "4m")
        self.assertNotIn("5m", [d4.chosen])
        self.assertNotIn("6m", [d4.chosen])

    def test_single_candidate_and_malformed_options_do_not_break(self):
        one = choose_discard([("1m", 0.60), ("2m", 0.01)], 5)
        self.assertEqual(one.chosen, "1m")
        self.assertEqual(one.reason, "single_candidate")
        self.assertIsNone(choose_discard([], 3).chosen)
        weird = choose_discard(
            [None, ("1m", "bad"), ("2m", float("nan")), ("pon", 0.999),
             ("3m", 0.80), ("4m", 0.20)], 999)
        self.assertEqual(weird.tier, 5)
        self.assertIn(weird.chosen, {"3m", "4m"})
        self.assertEqual(clamp_tier(0), 1)
        self.assertEqual(clamp_tier("x"), 2)
        self.assertEqual(clamp_tier(True), 2)

    def test_tier_specs_cover_all_levels(self):
        self.assertEqual(sorted(TIER_SPECS), [1, 2, 3, 4, 5])
        self.assertEqual(MAX_TIER, 5)
        self.assertGreaterEqual(HIGH_CONFIDENCE, 0.9)


# ---------------------------------------------------------------------------
# Automation integration: switch, legality, caching and retry idempotence
# ---------------------------------------------------------------------------
class DiscardRandomizerAutomationTests(unittest.TestCase):
    def _automation(self, enabled=True, level=5):
        automation = Automation.__new__(Automation)
        automation.st = SimpleNamespace(
            ai_randomize_enabled=enabled, ai_randomize_level=level)
        automation._discard_decision_cache = None
        return automation

    def _action(self, tie="9p"):
        return {
            "type": MjaiType.DAHAI,
            "actor": 2,
            "pai": "1m",
            "tsumogiri": False,
            "meta": {"opaque": True},
            "meta_options": [("1m", 0.75), ("2m", 0.20), ("3m", 0.05)],
            "custom_future_field": {"keep": "me"},
        }

    def _gi(self, tsumohai="9p"):
        return SimpleNamespace(my_tsumohai=tsumohai)

    def test_disabled_or_non_dahai_returns_exact_action(self):
        action = self._action()
        gi = self._gi()
        off = self._automation(enabled=False, level=5)
        self.assertIs(off.randomize_action(action, gi), action)
        on = self._automation(enabled=True, level=5)
        reach = {"type": MjaiType.REACH, "actor": 2, "pai": "1m",
                 "meta_options": action["meta_options"]}
        self.assertIs(on.randomize_action(reach, gi), reach)

    def test_changed_discard_preserves_fields_and_recomputes_tsumogiri(self):
        automation = self._automation(enabled=True, level=5)
        action = self._action()
        with mock.patch("game.discard_randomizer.random.random", return_value=0.999999):
            out = automation.randomize_action(action, self._gi(tsumohai="3m"))
        self.assertIsNot(out, action)
        self.assertEqual(out["pai"], "3m")  # worst among retained, but legal
        self.assertTrue(out["tsumogiri"])
        self.assertEqual(out["actor"], 2)
        self.assertEqual(out["type"], MjaiType.DAHAI)
        self.assertEqual(out["custom_future_field"], {"keep": "me"})
        self.assertNotIn("meta", out)
        self.assertNotIn("meta_options", out)
        # Original reaction dict is never mutated (it is used for retry cache).
        self.assertEqual(action["pai"], "1m")
        self.assertIn("meta_options", action)

    def test_retry_is_idempotent_for_same_reaction_object(self):
        automation = self._automation(enabled=True, level=5)
        action = self._action()
        gi = self._gi(tsumohai="9p")
        with mock.patch("game.discard_randomizer.random.random", return_value=0.999999):
            first = automation.randomize_action(action, gi)
        # A recomputation with this draw would choose top (draw 0 < baseline).
        with mock.patch("game.discard_randomizer.random.random", return_value=0.0):
            retry = automation.randomize_action(action, gi)
        self.assertEqual(first["pai"], "3m")
        self.assertEqual(retry["pai"], first["pai"])
        # A brand new reaction dict is allowed to draw a fresh decision.
        fresh = self._action()
        with mock.patch("game.discard_randomizer.random.random", return_value=0.0):
            out = automation.randomize_action(fresh, gi)
        self.assertIs(out, fresh)

    def test_keep_top_returns_original_action_object(self):
        automation = self._automation(enabled=True, level=3)
        action = self._action()
        with mock.patch("game.discard_randomizer.random.random", return_value=0.0):
            out = automation.randomize_action(action, self._gi())
        self.assertIs(out, action)


# ---------------------------------------------------------------------------
# Settings migration + legacy cleanup
# ---------------------------------------------------------------------------
class RandomizeSettingsMigrationTests(unittest.TestCase):
    def _load(self, raw):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        path = Path(td.name) / "settings.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        st = Settings(str(path))
        return st, json.loads(path.read_text(encoding="utf-8"))

    def test_defaults_are_enabled_level_two(self):
        st, raw = self._load({})
        self.assertTrue(st.ai_randomize_enabled)
        self.assertEqual(st.ai_randomize_level, 2)
        self.assertTrue(raw["ai_randomize_enabled"])
        self.assertEqual(raw["ai_randomize_level"], 2)
        self.assertNotIn("non_random_threshold", raw)

    def test_legacy_zero_migrates_to_disabled(self):
        st, raw = self._load({"ai_randomize_choice": 0, "non_random_threshold": 0.7})
        self.assertFalse(st.ai_randomize_enabled)
        self.assertEqual(st.ai_randomize_level, 2)
        self.assertNotIn("ai_randomize_choice", raw)
        self.assertNotIn("non_random_threshold", raw)

    def test_legacy_choice_maps_to_adjacent_tier(self):
        st, raw = self._load({"ai_randomize_choice": 3, "completely_random_probability": 0.2})
        self.assertTrue(st.ai_randomize_enabled)
        self.assertEqual(st.ai_randomize_level, 4)
        self.assertNotIn("ai_randomize_choice", raw)
        self.assertNotIn("completely_random_probability", raw)

    def test_explicit_new_settings_override_legacy(self):
        st, _ = self._load({"ai_randomize_choice": 5,
                            "ai_randomize_enabled": False, "ai_randomize_level": 1})
        self.assertFalse(st.ai_randomize_enabled)
        self.assertEqual(st.ai_randomize_level, 1)

    def test_web_settings_accept_only_new_switch_and_tier(self):
        from gui.web_ui import InvalidSetting, pending_settings
        st = SimpleNamespace(ai_randomize_enabled=True, ai_randomize_level=2,
                             delay_random_lower=1.0, delay_random_upper=2.0)
        pending = pending_settings(st, {"ai_randomize_enabled": False,
                                        "ai_randomize_level": 5})
        self.assertEqual(pending, {"ai_randomize_enabled": False,
                                   "ai_randomize_level": 5})
        for bad in ({"ai_randomize_level": 0}, {"ai_randomize_level": 6},
                    {"ai_randomize_level": True}, {"ai_randomize_level": 2.5},
                    {"ai_randomize_enabled": 1},
                    {"non_random_threshold": 0.5},
                    {"ai_randomize_choice": 1}):
            with self.assertRaises(InvalidSetting):
                pending_settings(st, bad)

    def test_ui_exposes_one_switch_and_tier_without_legacy_controls(self):
        html = (ROOT / "gui" / "web" / "index.html").read_text(encoding="utf-8")
        for marker in ('id="s-ai-randomize"', 'id="s-ai-randomize-level"',
                       "让 AI 变笨（受控随机出牌）", "1 · 轻微", "5 · 明显",
                       "ai_randomize_enabled: document.getElementById('s-ai-randomize').checked",
                       "ai_randomize_level: parseInt(document.getElementById('s-ai-randomize-level')"):
            self.assertIn(marker, html)
        for retired in ("s-rand-choice", "s-non-rand", "s-rev-th", "s-rev-deg",
                        "s-crand", "s-ptrunc", "自定义随机变笨 v2"):
            self.assertNotIn(retired, html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
