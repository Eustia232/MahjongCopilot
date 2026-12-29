"""Regression tests for getting back to the lobby without opening game shops."""

import os
import sys
import threading
import unittest
from io import BytesIO
from types import SimpleNamespace

from PIL import Image, ImageDraw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from game import automation as auto_mod
from game.automation import (
    ActionStepClick, ActionStepDelay, ActionStepKey, ActionStepWheel,
    Automation, AutomationTask, UiState,
)
from game.browser import GameBrowser
from game.img_proc import GameVisual


class FakeVision:
    def __init__(self, matches_after):
        self.matches_after = matches_after
        self.calls = 0

    def comp_temp(self, _template):
        self.calls += 1
        return self.calls > self.matches_after, 16.0 if self.calls > self.matches_after else 61.0


class SettlementConfirmVision(FakeVision):
    def __init__(self, *, visible_after, matches_after):
        super().__init__(matches_after)
        self.visible_after = visible_after
        self.confirm_checks = 0

    def has_gameover_confirm(self):
        self.confirm_checks += 1
        return self.confirm_checks > self.visible_after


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

    def test_settlement_confirm_is_reclicked_after_animation(self):
        automation = self._automation(matches_after=4)
        vision = SettlementConfirmVision(visible_after=2, matches_after=4)
        automation.g_v = vision
        steps = list(automation._end_game_iter())
        clicks = [s for s in steps if isinstance(s, ActionStepClick)]
        self.assertEqual(automation.ui_state, UiState.MAIN_MENU)
        # Two early misses during the reveal animation, then two clicks once
        # the real settlement confirm button is visible.
        self.assertEqual(len(clicks), 4)
        self.assertEqual(vision.confirm_checks, 4)
        self.assertFalse(any(isinstance(s, ActionStepKey) for s in steps))

    def test_visible_settlement_confirm_clicks_are_bounded(self):
        automation = self._automation(matches_after=10**9)
        automation.g_v = SettlementConfirmVision(visible_after=0, matches_after=10**9)
        steps = []
        for step in automation._end_game_iter():
            steps.append(step)
            if isinstance(step, ActionStepKey):
                break
        self.assertEqual(len([s for s in steps if isinstance(s, ActionStepClick)]), 12)
        self.assertEqual(next(s for s in steps if isinstance(s, ActionStepKey)).key, "Escape")

    def test_gameover_confirm_visual_detector(self):
        def png_bytes(img):
            buf = BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue()

        result_like = Image.new("RGB", (1280, 720), (8, 16, 28))
        ImageDraw.Draw(result_like).rectangle([1080, 625, 1215, 685], fill=(247, 219, 115))
        dark_like = Image.new("RGB", (1280, 720), (8, 16, 28))
        for payload, expected in ((png_bytes(result_like), True), (png_bytes(dark_like), False), (None, False)):
            visual = GameVisual.__new__(GameVisual)
            visual.browser = SimpleNamespace(screen_shot=lambda p=payload: p)
            self.assertIs(visual.has_gameover_confirm(), expected)

    def test_rearm_stuck_lobby_task_only_targets_stale_lobby_states(self):
        automation = Automation.__new__(Automation)
        calls = []
        automation.automate_end_game = lambda: calls.append("end") or True
        automation.automate_join_game = lambda: calls.append("join") or True
        automation.ui_state = UiState.GAME_ENDING
        self.assertEqual(automation.rearm_stuck_lobby_task(), "rearm_end_game")
        automation.ui_state = UiState.MAIN_MENU
        self.assertEqual(automation.rearm_stuck_lobby_task(), "rearm_join_game")
        automation.ui_state = UiState.IN_GAME
        self.assertEqual(automation.rearm_stuck_lobby_task(), "none")
        self.assertEqual(calls, ["end", "join"])

    def test_bot_manager_recovery_rearms_then_restarts_browser(self):
        from bot_manager import BotManager

        bm = BotManager.__new__(BotManager)
        events = []

        class FakeBrowser:
            running = True

            def is_running(self):
                return self.running

            def stop(self, join=False):
                events.append(("stop", join))
                self.running = False

        bm.browser = FakeBrowser()
        bm.automation = SimpleNamespace(
            rearm_stuck_lobby_task=lambda: events.append("rearm") or "rearm_end_game"
        )
        bm.is_in_game = lambda: False

        def start_browser():
            events.append("start")
            bm.browser.running = True

        bm.start_browser = start_browser
        bm._reset_runtime_after_browser_stop = lambda: events.append("reset")
        bm.pending_browser_shutdown = True
        bm.game_exception = RuntimeError("old page error")

        self.assertEqual(
            BotManager.recover_stuck_entry(bm, attempt=1, last_attempt=False),
            "rearm_end_game",
        )
        self.assertEqual(events, ["rearm"])
        self.assertEqual(
            BotManager.recover_stuck_entry(bm, attempt=3, last_attempt=True),
            "restart_browser",
        )
        self.assertEqual(events, ["rearm", ("stop", True), "reset", "start"])
        self.assertFalse(bm.pending_browser_shutdown)
        self.assertIsNone(bm.game_exception)
        self.assertTrue(bm.browser.running)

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
