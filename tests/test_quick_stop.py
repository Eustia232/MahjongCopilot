# -*- coding: utf-8 -*-
"""Tests for quick-stop limits, active browser close, and settings-tab nesting."""
from __future__ import annotations

import json
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from html.parser import HTMLParser

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot_manager import BotManager  # noqa: E402


class _FakeBrowser:
    def __init__(self, running=True):
        self.running = running
        self.stop_calls = []
        self.start_calls = []

    def is_running(self):
        return self.running

    def start(self, *args, **kwargs):
        self.start_calls.append((args, kwargs))
        self.running = True

    def stop(self, join_thread=False):
        self.stop_calls.append(join_thread)
        self.running = False

    def overlay_clear_guidance(self):
        pass


def _new_manager(mode="off", games=3, minutes=30, finish=True, running=True, in_game=False):
    bm = BotManager.__new__(BotManager)
    bm.st = SimpleNamespace(
        quick_stop_mode=mode, quick_stop_games=games, quick_stop_minutes=minutes,
        quick_stop_finish_game=finish, enable_automation=False, auto_join_game=False,
        save_json=lambda: None,
        ms_url="https://example.invalid/", browser_width=1280, browser_height=720,
        enable_chrome_ext=False, headless_mode=True,
    )
    bm.browser = _FakeBrowser(running=running)
    bm.mitm_server = SimpleNamespace(proxy_str="http://127.0.0.1:10999")
    bm.game_state = SimpleNamespace(is_round_started=True, is_game_ended=True) if in_game else None
    bm.pending_browser_shutdown = False
    bm._quick_stop_lock = threading.RLock()
    bm._quick_stop_active = False
    bm._quick_stop_triggered = False
    bm._quick_stop_reason = ""
    bm._quick_stop_mode_runtime = "off"
    bm._quick_stop_target = 0
    bm._quick_stop_finish_game = True
    bm._quick_stop_games_done = 0
    bm._quick_stop_started_mono = None
    bm._quick_stop_deadline_mono = None
    bm.automation = SimpleNamespace(
        on_end_game=lambda: None,
        stop_previous=lambda: None,
        runtime_force_automation=False,
        runtime_force_autojoin=False,
        stop_calls=0,
        is_running_execution=lambda: False,
        running_task_info=lambda: ("", ""),
    )
    def _set_runtime_forces(automation=False, autojoin=False):
        bm.automation.runtime_force_automation = bool(automation)
        bm.automation.runtime_force_autojoin = bool(autojoin)
    bm.automation.set_runtime_forces = _set_runtime_forces
    def _stop_previous():
        bm.automation.stop_calls += 1
    bm.automation.stop_previous = _stop_previous
    bm._session_force_lock = threading.RLock()
    bm._force_automation_owners = set()
    bm._force_autojoin_owners = set()
    bm.scheduler = SimpleNamespace(note_game_finished=lambda: None)
    return bm


class QuickStopTests(unittest.TestCase):
    def test_start_browser_arms_games_limit_and_counts_completed_games(self):
        bm = _new_manager(mode="games", games=3, running=False)
        bm.start_browser()
        s = bm.get_quick_stop_status()
        self.assertTrue(s["active"])
        self.assertEqual((s["mode"], s["target"], s["games_done"]), ("games", 3, 0))
        self.assertTrue(bm.is_automation_effectively_enabled())
        self.assertTrue(bm.is_autojoin_effectively_enabled())
        self.assertFalse(bm.st.enable_automation)
        self.assertFalse(bm.st.auto_join_game)

        def complete_game():
            bm.game_state = SimpleNamespace(is_round_started=True, is_game_ended=True)
            bm._process_end_game()

        complete_game()  # game 1
        complete_game()  # game 2
        self.assertEqual(bm.get_quick_stop_status()["games_done"], 2)
        self.assertFalse(bm.pending_browser_shutdown)
        self.assertTrue(bm.browser.is_running())

        bm.lobby_flow_id = "pw-lobby"
        bm.game_flow_id = "pw-game"
        complete_game()  # game 3 reaches target
        self.assertEqual(bm.browser.stop_calls, [True])
        self.assertFalse(bm.browser.is_running())
        self.assertFalse(bm.is_automation_effectively_enabled())
        self.assertFalse(bm.is_autojoin_effectively_enabled())
        # Saved UI toggles were neither read nor written by quick-stop.
        self.assertFalse(bm.st.enable_automation)
        self.assertFalse(bm.st.auto_join_game)
        s = bm.get_quick_stop_status()
        self.assertFalse(s["active"])
        self.assertFalse(s["triggered"])
        self.assertEqual(s["reason"], "")
        self.assertIsNone(bm.lobby_flow_id)
        self.assertIsNone(bm.game_flow_id)
        self.assertIsNone(bm.get_game_client_type())

    def test_updating_limit_while_running_rearms_from_zero(self):
        bm = _new_manager(mode="games", games=2, running=True)
        bm._arm_quick_stop()
        bm._note_quick_game_finished()
        self.assertEqual(bm.get_quick_stop_status()["games_done"], 1)
        bm.st.quick_stop_games = 4
        bm.configure_quick_stop()
        s = bm.get_quick_stop_status()
        self.assertTrue(s["active"])
        self.assertEqual((s["target"], s["games_done"]), (4, 0))

    def test_clock_limit_waits_for_current_game_then_stops_on_end(self):
        bm = _new_manager(mode="minutes", minutes=10, finish=True, running=True, in_game=True)
        bm._arm_quick_stop()
        bm._quick_stop_deadline_mono = time.monotonic() - 0.1
        bm._check_quick_stop()
        self.assertTrue(bm.pending_browser_shutdown)
        self.assertTrue(bm.browser.is_running())
        s = bm.get_quick_stop_status()
        self.assertTrue(s["triggered"])
        self.assertEqual(s["reason"], "time_reached_wait_game")
        bm._process_end_game()  # game_state still present from helper's in_game setup
        self.assertEqual(bm.browser.stop_calls, [True])
        self.assertFalse(bm.get_quick_stop_status()["active"])
        self.assertFalse(bm.st.enable_automation)
        self.assertFalse(bm.st.auto_join_game)

    def test_aborted_connection_is_not_counted_as_completed_game(self):
        bm = _new_manager(mode="games", games=2, running=True)
        bm._arm_quick_stop()
        # No round ever started / game was never finalized: flow ended early.
        bm.game_state = SimpleNamespace(is_round_started=False, is_game_ended=False)
        bm._process_end_game()
        self.assertEqual(bm.get_quick_stop_status()["games_done"], 0)
        self.assertTrue(bm.browser.is_running())
        self.assertFalse(bm.pending_browser_shutdown)
        # Normal finished game still counts.
        bm.game_state = SimpleNamespace(is_round_started=True, is_game_ended=True)
        bm._process_end_game()
        self.assertEqual(bm.get_quick_stop_status()["games_done"], 1)

    def test_clock_limit_without_finish_game_closes_immediately(self):
        bm = _new_manager(mode="minutes", minutes=10, finish=False, running=True, in_game=True)
        bm._arm_quick_stop()
        bm._quick_stop_deadline_mono = time.monotonic() - 0.1
        bm._check_quick_stop()
        self.assertEqual(bm.browser.stop_calls, [True])
        self.assertFalse(bm.is_automation_effectively_enabled())
        self.assertFalse(bm.st.enable_automation)
        self.assertGreaterEqual(bm.automation.stop_calls, 1)
        s = bm.get_quick_stop_status()
        self.assertFalse(s["active"])
        self.assertEqual(s["reason"], "time_reached")

    def test_clock_limit_in_lobby_stops_even_if_finish_flag_set(self):
        bm = _new_manager(mode="minutes", minutes=1, finish=True, running=True, in_game=False)
        bm._arm_quick_stop()
        s = bm.get_quick_stop_status()
        self.assertIsNotNone(s["remaining_seconds"])
        self.assertLessEqual(s["remaining_seconds"], 60.0)
        bm._quick_stop_deadline_mono = time.monotonic() - 0.1
        bm._check_quick_stop()
        self.assertEqual(bm.browser.stop_calls, [True])
        self.assertFalse(bm.get_quick_stop_status()["active"])

    def test_manual_force_close_disarms_limit(self):
        bm = _new_manager(mode="minutes", minutes=10, running=True)
        bm._arm_quick_stop()
        self.assertTrue(bm.is_automation_effectively_enabled())
        bm.pending_browser_shutdown = True
        bm.force_shutdown_browser()
        self.assertEqual(bm.browser.stop_calls, [True])
        self.assertFalse(bm.pending_browser_shutdown)
        self.assertFalse(bm.get_quick_stop_status()["active"])
        self.assertFalse(bm.get_quick_stop_status()["triggered"])
        self.assertFalse(bm.is_automation_effectively_enabled())
        self.assertFalse(bm.is_autojoin_effectively_enabled())
        self.assertFalse(bm.st.enable_automation)

    def test_forced_runtime_survives_user_toggle_preferences(self):
        bm = _new_manager(mode="games", games=2, running=True)
        bm._arm_quick_stop()
        self.assertTrue(bm.is_automation_forced())
        self.assertTrue(bm.is_autojoin_forced())
        # Flipping saved preferences during a hard-bound session must neither
        # clear the force nor abort its running task.
        BotManager.disable_automation(bm)
        BotManager.disable_autojoin(bm)
        self.assertFalse(bm.st.enable_automation)
        self.assertFalse(bm.st.auto_join_game)
        self.assertTrue(bm.is_automation_effectively_enabled())
        self.assertTrue(bm.is_autojoin_effectively_enabled())
        self.assertEqual(bm.automation.stop_calls, 0)
        status = bm.get_runtime_control_status()
        self.assertEqual(status["automation_owners"], ["quick_stop"])
        self.assertTrue(status["force_automation"] and status["force_autojoin"])

    def test_automation_effective_flags_without_writing_settings(self):
        from game.automation import Automation
        automation = Automation.__new__(Automation)
        automation.st = SimpleNamespace(enable_automation=False, auto_join_game=False)
        automation.executor = SimpleNamespace(is_page_normal=lambda: True)
        automation._task = None
        automation._runtime_force_automation = False
        automation._runtime_force_autojoin = False
        self.assertFalse(automation.can_automate())
        self.assertFalse(automation.autojoin_enabled())
        automation.set_runtime_forces(True, True)
        self.assertTrue(automation.can_automate())
        self.assertTrue(automation.automation_enabled())
        self.assertTrue(automation.autojoin_enabled())
        self.assertFalse(automation.st.enable_automation)
        self.assertFalse(automation.st.auto_join_game)
        automation.set_runtime_forces(False, False)
        self.assertFalse(automation.can_automate())
        self.assertFalse(automation.autojoin_enabled())

    def test_force_stop_clears_page_bound_state_even_without_ws_close(self):
        bm = _new_manager(mode="games", games=1, running=True)
        bm._arm_quick_stop()
        bm.game_state = SimpleNamespace(is_round_started=True, is_game_ended=False)
        bm.game_flow_id = "pw-dead"
        bm.lobby_flow_id = "pw-lobby"
        bm.force_shutdown_browser()
        self.assertIsNone(bm.game_state)
        self.assertIsNone(bm.game_flow_id)
        self.assertIsNone(bm.lobby_flow_id)
        self.assertFalse(bm.get_quick_stop_status()["active"])
        self.assertFalse(bm.is_automation_forced())
        self.assertFalse(bm.st.enable_automation)

    def test_off_mode_and_settings_validation(self):
        bm = _new_manager(mode="off", running=True)
        bm._arm_quick_stop()
        self.assertFalse(bm.get_quick_stop_status()["active"])
        from gui.web_ui import InvalidSetting, pending_settings
        st = SimpleNamespace(
            quick_stop_mode="off", quick_stop_games=3, quick_stop_minutes=120,
            quick_stop_finish_game=True,
            delay_random_lower=1.0, delay_random_upper=2.0,
        )
        p = pending_settings(st, {
            "quick_stop_mode": "games", "quick_stop_games": 5,
            "quick_stop_minutes": 90, "quick_stop_finish_game": False,
        })
        self.assertEqual(p["quick_stop_mode"], "games")
        self.assertEqual(p["quick_stop_games"], 5)
        for bad in ({"quick_stop_mode": "hours"}, {"quick_stop_games": 0},
                    {"quick_stop_games": 1000}, {"quick_stop_minutes": 0},
                    {"quick_stop_minutes": 1441}, {"quick_stop_finish_game": 1},
                    {"quick_stop_games": 2.5}):
            with self.assertRaises(InvalidSetting):
                pending_settings(st, bad)

    def test_ui_has_active_close_button_and_inline_quick_stop(self):
        html = (ROOT / "gui" / "web" / "index.html").read_text(encoding="utf-8")
        for marker in ('id="quick-stop-box"', 'id="qstop-mode"', 'id="qstop-finish"',
                       "onBrowserButton()", "stop_browser", "关闭无头浏览器", "关闭浏览器",
                       'id="s-ai-randomize"'):
            self.assertIn(marker, html)
        source = (ROOT / "gui" / "web_ui.py").read_text(encoding="utf-8")
        self.assertIn('elif action == "stop_browser":', source)
        self.assertIn("bm.force_shutdown_browser()", source)

    def test_settings_have_no_save_button_and_auto_apply_edits(self):
        html = (ROOT / "gui" / "web" / "index.html").read_text(encoding="utf-8")
        modal = html[html.index('id="settings-modal"'):html.index('<!-- 局域网副屏 PIN')]
        self.assertNotIn("saveFullSettings()", modal)
        self.assertNotIn(">保存</button>", modal)
        self.assertNotIn(">取消</button>", modal)
        for marker in ("scheduleSettingsAutoSave", "settingsSaving",
                       "scheduleSettingsAutoSave(650)", "scheduleSettingsAutoSave(120)",
                       "if (settingsSaveTimer !== null) {",
                       "已生效", "const settingsModalNode = document.getElementById('settings-modal')"):
            self.assertIn(marker, html)


class _TabParser(HTMLParser):
    """Track nesting depth/ids to catch a settings tab nested inside another."""
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.depth = 0
        self.tabs = {}
        self.ancestors = {}

    def handle_starttag(self, tag, attrs):
        if tag in self.VOID:
            return
        self.depth += 1
        ident = dict(attrs).get("id")
        if ident in ("tab-general", "tab-model", "tab-auto", "tab-join", "tab-schedule"):
            self.tabs[ident] = self.depth

    def handle_endtag(self, tag):
        if tag not in self.VOID:
            self.depth = max(0, self.depth - 1)


class SettingsLayoutTests(unittest.TestCase):
    def test_all_settings_tabs_are_siblings_not_nested(self):
        html = (ROOT / "gui" / "web" / "index.html").read_text(encoding="utf-8")
        parser = _TabParser()
        parser.feed(html)
        self.assertEqual(set(parser.tabs), {"tab-general", "tab-model", "tab-auto", "tab-join", "tab-schedule"})
        self.assertEqual(len(set(parser.tabs.values())), 1, f"nested tab panes: {parser.tabs}")

    def test_watch_placeholder_does_not_overlay_transient_errors(self):
        html = (ROOT / "gui" / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn("let watchHasFrame = false", html)
        self.assertIn("if (!watchHasFrame) {", html)
        self.assertIn("保留最后画面", html)
        self.assertIn("WATCH_INTERVAL_S = 0.5", (ROOT / "gui" / "watch_window.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
