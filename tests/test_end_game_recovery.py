"""Regression tests for getting back to the lobby without opening game shops."""

import os
import sys
import threading
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from game import automation as auto_mod
from game.automation import (
    ActionStepClick, ActionStepDelay, ActionStepKey, ActionStepWheel,
    Automation, AutomationTask, UiState,
)
from game.browser import GameBrowser


class FakeVision:
    def __init__(self, matches_after):
        self.matches_after = matches_after
        self.calls = 0

    def comp_temp(self, _template):
        self.calls += 1
        return self.calls > self.matches_after, 16.0 if self.calls > self.matches_after else 61.0


class EndGameRecoveryTests(unittest.TestCase):
    def _automation(self, matches_after):
        automation = Automation.__new__(Automation)
        automation.g_v = FakeVision(matches_after)
        automation.ui_state = UiState.GAME_ENDING
        automation.steps_randomized_move_click = lambda x, y: [ActionStepClick(1)]
        return automation

    def test_bounded_exit_clicks_then_escape_and_back_recovery(self):
        automation = self._automation(matches_after=4)
        steps = []
        for step in automation._end_game_iter():
            steps.append(step)
            if len(steps) > 30:
                self.fail("end-game recovery did not terminate")
        clicks = [s for s in steps if isinstance(s, ActionStepClick)]
        keys = [s for s in steps if isinstance(s, ActionStepKey)]
        self.assertEqual(automation.ui_state, UiState.MAIN_MENU)
        self.assertEqual(len(clicks), 3)          # 2 bounded OK clicks + one BACK click
        self.assertEqual([k.key for k in keys], ["Escape", "Escape"])
        first_key = next(i for i, s in enumerate(steps) if isinstance(s, ActionStepKey))
        self.assertTrue(all(isinstance(s, ActionStepClick) for s in steps[:first_key]
                            if not isinstance(s, ActionStepDelay)))
        # No further blind GAMEOVER clicks after recovery begins.
        self.assertFalse(any(isinstance(s, ActionStepWheel) for s in steps))

    def test_main_menu_immediately_stops_without_any_click(self):
        automation = self._automation(matches_after=0)
        self.assertEqual(list(automation._end_game_iter()), [])
        self.assertEqual(automation.ui_state, UiState.MAIN_MENU)

    def test_forced_offline_dialog_gets_centered_confirm_click(self):
        automation = self._automation(matches_after=5)
        targets = []
        automation.steps_randomized_move_click = lambda x, y: (
            targets.append((x, y)) or [ActionStepClick(1)])
        steps = list(automation._end_game_iter())
        self.assertEqual(automation.ui_state, UiState.MAIN_MENU)
        self.assertIn(auto_mod.Positions.CONFIRM_CENTER, targets[2:])
        self.assertIn(auto_mod.Positions.BACK, targets[2:])
        # First two clicks remain bounded settlement OK attempts.
        self.assertEqual(targets[:2], [auto_mod.Positions.GAMEOVER[0]] * 2)
        self.assertEqual(len([s for s in steps if isinstance(s, ActionStepKey)]), 3)

    def test_key_step_calls_executor_keyboard_with_blocking(self):
        calls = []
        task = AutomationTask.__new__(AutomationTask)
        task.executor = SimpleNamespace(key_press=lambda key, blocking: calls.append((key, blocking)))
        task.last_exe_time = None
        task.run_step(ActionStepKey("Escape"))
        self.assertEqual(calls, [("Escape", True)])
        self.assertIsNotNone(task.last_exe_time)

    def test_browser_key_press_queues_playwright_keyboard_press(self):
        browser = GameBrowser.__new__(GameBrowser)
        browser._action_queue = __import__("queue").Queue()
        keys = []
        browser.page = SimpleNamespace(keyboard=SimpleNamespace(press=lambda key: keys.append(key)))
        done = threading.Event()
        browser._action_key_press("Escape", done)
        self.assertEqual(keys, ["Escape"])
        self.assertTrue(done.is_set())
        # Exceptions must still release a blocked caller.
        done2 = threading.Event()
        def broken(_key):
            raise RuntimeError("closed")
        browser.page = SimpleNamespace(keyboard=SimpleNamespace(press=broken))
        with self.assertRaises(RuntimeError):
            browser._action_key_press("Escape", done2)
        self.assertTrue(done2.is_set())


if __name__ == "__main__":
    unittest.main(verbosity=2)
