"""Unit tests for the per-plan daily auto-play scheduler.

Pure time/plan tests need no I/O.  Service tests use a fake clock, fake
browser/actuators and a temporary event-log directory, so no real browser is
launched and no real game is touched.

Run: D:\\Codes\\MahjongCopilot\\.venv\\Scripts\\python.exe tests\\test_scheduler.py
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.scheduler import (  # noqa: E402
    ALL_DAYS,
    PHASE_DRAINING,
    PHASE_ERROR,
    PHASE_OFF,
    PHASE_ON,
    PHASE_STARTING,
    PHASE_WAITING,
    PlanValidationError,
    SchedulerService,
    format_duration,
    normalize_plan,
    normalize_plans,
    plan_days_text,
    plan_deadline,
    plan_latest_occurrence,
    plan_next_occurrence,
    plan_rule_text,
    plan_short_text,
    valid_hhmm,
    validate_plans,
)

TZ = timezone(timedelta(hours=8))


def dt(h, m=0, s=0, day=20, month=12, year=2026):
    return datetime(year, month, day, h, m, s, tzinfo=TZ)


def games_plan(pid="g1", time="01:00", games=3, days=None, enabled=True):
    return {"id": pid, "time": time, "mode": "games", "games": games,
            "days": list(ALL_DAYS if days is None else days), "enabled": enabled}


def duration_plan(pid="d1", time="14:00", minutes=120, days=None, enabled=True, finish=True):
    return {"id": pid, "time": time, "mode": "duration", "duration_minutes": minutes,
            "days": list(ALL_DAYS if days is None else days), "enabled": enabled,
            "finish_game": finish}


def until_plan(pid="u1", time="13:00", end_time="14:30", days=None, enabled=True, finish=True):
    return {"id": pid, "time": time, "mode": "until", "end_time": end_time,
            "days": list(ALL_DAYS if days is None else days), "enabled": enabled,
            "finish_game": finish}


class FakeSettings:
    def __init__(self):
        self.auto_launch_browser = False
        self.enable_overlay = False
        self.enable_belief_radar = False
        self.enable_belief_overlay = False
        self.enable_automation = False
        self.auto_join_game = False
        self.auto_join_level = 1
        self.auto_join_mode = "4E"
        self.model_file = "zc211_M00_3seed_king.pth"
        self.schedule_enabled = False
        self.schedule_plans = []
        self.saves = 0

    def save_json(self):
        self.saves += 1


class FakeBrowser:
    def __init__(self):
        self.running = False
        self.capture_calls = 0
        self.stop_calls = 0

    def is_running(self):
        return self.running

    def stop(self, join=False):
        self.stop_calls += 1
        self.running = False

    def capture_diagnostics(self):
        self.capture_calls += 1
        return {
            "captured_epoch": 123.0,
            "url": "https://game.maj-soul.com/1/",
            "title": "雀魂麻將",
            "ready_state": "complete",
            "buttons": ["关闭", "确定"],
            "dialogs": [{"tag": "DIV", "cls": "popup", "text": "活动公告"}],
            "canvases": [{"id": "", "w": 1280, "h": 720}],
            "body_text": "",
            "screenshot": b"\x89PNG\r\n\x1a\nFAKE",
        }


class FakeAutomation:
    def __init__(self):
        self.running = False

    def is_running_execution(self):
        return self.running

    def running_task_info(self):
        return ("JOIN_GAME", "") if self.running else ("", "")

    def stop_previous(self):
        self.running = False


class FakeBM:
    def __init__(self, st):
        self.st = st
        self.browser = FakeBrowser()
        self.automation = FakeAutomation()
        self.pending_browser_shutdown = False
        self.in_game = False
        self.actions = []
        self.bot = SimpleNamespace(info_str="Local Mortal Bot: [4P]")
        self.is_loading_bot = False
        self.main_thread_exception = None
        self.game_error = None
        self.game_state = None
        self.force_automation_owners = set()
        self.force_autojoin_owners = set()

    # --- observed state ---
    def is_in_game(self):
        return self.in_game

    def is_game_syncing(self):
        return False

    def is_bot_calculating(self):
        return False

    def is_bot_created(self):
        return True

    def get_game_error(self):
        return self.game_error

    def get_game_client_type(self):
        if self.browser.running:
            return SimpleNamespace(name="PLAYWRIGHT")
        return None

    # --- actuators ---
    def start_browser(self):
        self.actions.append("start_browser")
        self.browser.running = True

    def acquire_session_forces(self, owner):
        self.actions.append(f"acquire_forces:{owner}")
        self.force_automation_owners.add(owner)
        self.force_autojoin_owners.add(owner)

    def release_session_forces(self, owner, automation=True, autojoin=True):
        self.actions.append(f"release_forces:{owner}:{int(automation)}{int(autojoin)}")
        if automation:
            self.force_automation_owners.discard(owner)
        if autojoin:
            self.force_autojoin_owners.discard(owner)

    def release_all_session_forces(self):
        self.force_automation_owners.clear()
        self.force_autojoin_owners.clear()

    def is_automation_effectively_enabled(self):
        return bool(self.st.enable_automation or self.force_automation_owners)

    def is_autojoin_effectively_enabled(self):
        return bool(self.st.auto_join_game or self.force_autojoin_owners)

    def enable_automation(self):
        self.actions.append("enable_automation")
        self.st.enable_automation = True

    def disable_automation(self):
        self.actions.append("disable_automation")
        self.st.enable_automation = False
        self.automation.running = False

    def enable_autojoin(self):
        self.actions.append("enable_autojoin")
        self.st.auto_join_game = True

    def disable_autojoin(self):
        self.actions.append("disable_autojoin")
        self.st.auto_join_game = False

    def request_browser_shutdown(self):
        self.actions.append("request_shutdown")
        self.pending_browser_shutdown = True
        if not self.is_in_game():
            self.pending_browser_shutdown = False
            self.browser.stop(True)
            self.release_all_session_forces()

    def cancel_browser_shutdown(self):
        self.actions.append("cancel_shutdown")
        self.pending_browser_shutdown = False

    def force_shutdown_browser(self):
        self.actions.append("force_shutdown")
        self.pending_browser_shutdown = False
        self.release_all_session_forces()
        if self.browser.running:
            self.browser.stop(True)

    def recover_stuck_entry(self, attempt, last_attempt=False):
        action = "restart_browser" if last_attempt else "rearm_end_game"
        self.actions.append(f"recover:{attempt}:{action}")
        return action


class TestSchedulerService(SchedulerService):
    def __init__(self, bm, st, log_root):
        self._test_now = dt(0, 0)
        super().__init__(bm, st, clock=lambda: self._test_now)
        self._test_log_root = Path(log_root)

    def _log_root(self):
        return self._test_log_root

    def _tick(self, now):
        # Keep get_status()/event timestamps deterministic in tests.
        self._test_now = now
        super()._tick(now)


# ===========================================================================
# Pure plan/time tests
# ===========================================================================
class PurePlanTests(unittest.TestCase):
    def test_hhmm_validation(self):
        self.assertTrue(valid_hhmm("01:00"))
        self.assertTrue(valid_hhmm("23:59"))
        self.assertFalse(valid_hhmm("1:00"))
        self.assertFalse(valid_hhmm("24:00"))
        self.assertFalse(valid_hhmm("08:60"))
        self.assertFalse(valid_hhmm("0100"))
        self.assertFalse(valid_hhmm(None))

    def test_normalize_games_duration_until_modes(self):
        g = normalize_plan(games_plan(games=3))
        self.assertEqual(g, {"id": "g1", "time": "01:00", "mode": "games", "games": 3,
                             "finish_game": True, "days": list(ALL_DAYS), "enabled": True})

        d = normalize_plan(duration_plan(minutes=120, finish=False))
        self.assertEqual(d["duration_minutes"], 120)
        self.assertFalse(d["finish_game"])
        self.assertNotIn("games", d)
        self.assertNotIn("end_time", d)

        u = normalize_plan(until_plan(time="23:00", end_time="01:00", finish=True))
        self.assertEqual(u["end_time"], "01:00")
        self.assertTrue(u["finish_game"])
        self.assertNotIn("duration_minutes", u)

        # defaults + generated id
        auto = normalize_plan({"time": "06:30", "mode": "games", "games": 1})
        self.assertTrue(auto["id"])
        self.assertEqual(auto["days"], list(ALL_DAYS))
        self.assertTrue(auto["enabled"])
        self.assertTrue(auto["finish_game"])

    def test_normalize_rejects_bad_values(self):
        bad = [
            {"id": "x", "time": "1:00", "mode": "games", "games": 3},
            {"id": "x", "time": "01:00", "mode": "games", "games": 0},
            {"id": "x", "time": "01:00", "mode": "games", "games": 3.5},
            {"id": "x", "time": "01:00", "mode": "games", "games": True},
            {"id": "x", "time": "01:00", "mode": "duration", "duration_minutes": 0},
            {"id": "x", "time": "01:00", "mode": "duration", "duration_minutes": 1441},
            {"id": "x", "time": "01:00", "mode": "until", "end_time": "01:00"},
            {"id": "x", "time": "01:00", "mode": "until", "end_time": "25:00"},
            {"id": "x", "time": "01:00", "mode": "rotate", "games": 3},
            {"id": "x", "time": "01:00", "mode": "games", "games": 3, "days": []},
            {"id": "x", "time": "01:00", "mode": "games", "games": 3, "days": [7]},
            {"id": "x", "time": "01:00", "mode": "games", "games": 3, "enabled": "yes"},
            {"id": "bad id!", "time": "01:00", "mode": "games", "games": 3},
            {"id": "x", "time": "01:00", "mode": "games", "games": 3, "finish_game": 0},
            "not-a-dict",
        ]
        for raw in bad:
            with self.subTest(raw=raw):
                with self.assertRaises(PlanValidationError):
                    normalize_plan(raw)

    def test_validate_plans_duplicate_rules(self):
        # Same enabled start time with overlapping days is ambiguous.
        errors = validate_plans([
            games_plan("a", "01:00", 3),
            duration_plan("b", "01:00", 60),
        ])
        self.assertTrue(any("开始时间重复" in e and "01:00" in e for e in errors), errors)

        # Same clock time is fine when enabled days are disjoint.
        self.assertEqual(validate_plans([
            games_plan("a", "01:00", 3, days=[0, 2, 4]),
            duration_plan("b", "01:00", 60, days=[1, 3, 5]),
        ]), [])

        # Disabled plans do not conflict; duplicate ids always do.
        self.assertEqual(validate_plans([
            games_plan("a", "01:00", 3, enabled=False),
            duration_plan("b", "01:00", 60, enabled=True),
        ]), [])
        errors = validate_plans([
            games_plan("same", "01:00", 3),
            duration_plan("same", "02:00", 60),
        ])
        self.assertTrue(any("标识重复" in e for e in errors), errors)

        # Errors carry plan numbers; invalid entries are reported individually.
        errors = validate_plans([
            games_plan("a", "01:00", 3),
            {"id": "b", "time": "02:00", "mode": "games", "games": 0},
        ])
        self.assertTrue(any(e.startswith("计划 2：") for e in errors), errors)

        self.assertTrue(validate_plans("nope"))
        with self.assertRaises(PlanValidationError):
            normalize_plans([games_plan("a", "01:00", 0)])

    def test_plan_text_formatting(self):
        self.assertEqual(format_duration(120), "2 小时")
        self.assertEqual(format_duration(90), "1 小时 30 分钟")
        self.assertEqual(format_duration(45), "45 分钟")
        self.assertEqual(plan_short_text(games_plan(games=3)), "打 3 局")
        self.assertEqual(plan_rule_text(duration_plan(minutes=120)), "玩满 2 小时后结束")
        self.assertEqual(plan_short_text(until_plan(time="23:00", end_time="01:00")), "到次日 01:00")
        self.assertEqual(plan_days_text(list(ALL_DAYS)), "每天")
        self.assertEqual(plan_days_text([0, 1, 2, 3, 4]), "工作日")
        self.assertEqual(plan_days_text([5, 6]), "周末")
        self.assertEqual(plan_days_text([0, 2, 4]), "周一、三、五")

    def test_weekday_occurrences(self):
        # 2026-12-21 is a Monday; 2026-12-20 is Sunday.
        plan = games_plan("mon", "01:30", 1, days=[0, 2, 4])
        self.assertEqual(dt(0, day=21).weekday(), 0)

        now = dt(0, 0, day=21)
        self.assertEqual(plan_next_occurrence(plan, now), dt(1, 30, day=21))
        self.assertEqual(plan_next_occurrence(plan, dt(2, 0, day=21)), dt(1, 30, day=23))
        self.assertEqual(plan_next_occurrence(plan, dt(1, 30, day=21)), dt(1, 30, day=23))
        self.assertEqual(plan_next_occurrence(plan, dt(1, 30, day=21), inclusive=True),
                         dt(1, 30, day=21))
        self.assertEqual(plan_latest_occurrence(plan, dt(1, 29, day=21)),
                         dt(1, 30, day=18))
        self.assertEqual(plan_latest_occurrence(plan, dt(1, 30, day=21)),
                         dt(1, 30, day=21))

    def test_deadlines_for_duration_and_until(self):
        start = dt(14, 0)
        self.assertEqual(plan_deadline(duration_plan(minutes=125), start, start),
                         dt(16, 5))
        # catch-up start changes actual duration start, not occurrence
        late = dt(14, 4)
        self.assertEqual(plan_deadline(duration_plan(minutes=60), start, late), dt(15, 4))
        self.assertIsNone(plan_deadline(games_plan(games=3), start, start))

        self.assertEqual(plan_deadline(until_plan(time="13:00", end_time="14:30"), start, start),
                         dt(14, 30))
        night = dt(23, 0, day=20)
        self.assertEqual(plan_deadline(until_plan(time="23:00", end_time="01:00"), night, night),
                         dt(1, 0, day=21))


# ===========================================================================
# Service state-machine tests
# ===========================================================================
class ServiceStateMachineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.st = FakeSettings()
        self.bm = FakeBM(self.st)
        self.svc = TestSchedulerService(self.bm, self.st, self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _tick(self, now):
        self.svc._tick(now)

    def _finish_game(self, now, *, end_browser=False):
        """Simulate BotManager's end-of-game callback followed by scheduler tick."""
        self.bm.in_game = False
        self.svc.note_game_finished()
        if end_browser:
            self.bm.pending_browser_shutdown = False
            self.bm.browser.running = False
            self.bm.release_all_session_forces()
        self._tick(now)

    # ------------------------------------------------------------------ examples
    def test_user_example_three_games_at_one_then_two_hours_at_two(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [
            games_plan("morning", "01:00", 3),
            duration_plan("afternoon", "14:00", 120),
        ]

        self._tick(dt(0, 59))
        self.assertEqual(svc._phase, PHASE_OFF)
        self.assertFalse(bm.browser.running)

        # ---- 01:00 -> play exactly three games ---------------------------
        self._tick(dt(1, 0))
        self.assertTrue(svc._session_active)
        self.assertEqual(svc._active_plan_id, "morning")
        self.assertEqual(svc._phase, PHASE_STARTING)
        self.assertTrue(bm.browser.running)
        self.assertTrue(bm.is_automation_effectively_enabled())
        self.assertTrue(bm.is_autojoin_effectively_enabled())
        self.assertFalse(st.enable_automation)   # saved toggles stay untouched
        self.assertFalse(st.auto_join_game)

        bm.in_game = True
        self._tick(dt(1, 1))
        self.assertEqual(svc._phase, PHASE_ON)
        status = svc.get_status()
        self.assertIn("托管中", status["summary"])
        self.assertIn("计划 1", status["summary"])
        self.assertIn("0/3", status["summary"])
        self.assertEqual(status["games_target"], 3)
        self.assertIn("还差 3 局", status["next_text"])

        for n, minute in ((1, 6), (2, 7)):
            self._finish_game(dt(1, minute))
            self.assertTrue(svc._session_active)
            self.assertEqual(svc._phase, PHASE_STARTING)  # waiting for next game to begin
            self.assertTrue(bm.is_autojoin_effectively_enabled())
            self.assertFalse(st.auto_join_game)
            self.assertTrue(bm.browser.running)
            self.assertEqual(svc.get_status()["games_done"], n)
            bm.in_game = True
            self._tick(dt(1, minute, 10))
            self.assertEqual(svc._phase, PHASE_ON)

        self._finish_game(dt(1, 8))
        self.assertFalse(svc._session_active)
        self.assertEqual(svc._phase, PHASE_OFF)
        self.assertFalse(bm.browser.running)
        self.assertFalse(bm.is_automation_effectively_enabled())
        self.assertFalse(bm.is_autojoin_effectively_enabled())
        self.assertFalse(st.enable_automation)
        self.assertFalse(st.auto_join_game)
        self.assertEqual(svc._last_stop_reason, "games_done")
        last = svc.get_status()["last_result"]
        self.assertEqual(last["plan_id"], "morning")
        self.assertEqual(last["plan_index"], 1)
        self.assertEqual(last["games_done"], 3)
        self.assertEqual(last["reason"], "games_done")

        # Completed its 3 games: must stay off until the 14:00 plan.
        for minute in (30, 59):
            self._tick(dt(13, minute))
            self.assertEqual(svc._phase, PHASE_OFF)
            self.assertFalse(svc._session_active)
            self.assertFalse(bm.browser.running)
        status = svc.get_status()
        self.assertIn("待机", status["summary"])
        self.assertIn("计划 2", status["next_text"])
        self.assertIn("14:00", status["next_on_at"])
        self.assertEqual(status["next_plan_id"], "afternoon")

        # ---- 14:00 -> play for two hours ---------------------------------
        self._tick(dt(14, 0))
        self.assertTrue(svc._session_active)
        self.assertEqual(svc._active_plan_id, "afternoon")
        self.assertEqual(svc._phase, PHASE_STARTING)
        self.assertTrue(bm.browser.running)
        self.assertTrue(bm.is_automation_effectively_enabled())
        self.assertTrue(bm.is_autojoin_effectively_enabled())
        self.assertFalse(st.enable_automation)
        self.assertFalse(st.auto_join_game)
        self.assertEqual(svc.get_status()["deadline_at"], dt(16, 0).isoformat())

        bm.in_game = True
        self._tick(dt(14, 1))
        self.assertEqual(svc._phase, PHASE_ON)
        status = svc.get_status()
        self.assertIn("计划 2", status["summary"])
        self.assertIn("玩 2 小时", status["summary"])
        self.assertIn("本场 12-20 16:00 结束", status["next_text"])
        self.assertEqual(status["deadline_at"], dt(16, 0).isoformat())

        self._tick(dt(15, 59, 59))
        self.assertEqual(svc._phase, PHASE_ON)

        # 16:00 reached in a game: stop auto-join, finish this game, then quit.
        self._tick(dt(16, 0))
        self.assertEqual(svc._phase, PHASE_DRAINING)
        self.assertTrue(svc._session_active)
        self.assertFalse(bm.is_autojoin_effectively_enabled())
        self.assertTrue(bm.is_automation_effectively_enabled())
        self.assertFalse(st.auto_join_game)
        self.assertFalse(st.enable_automation)
        self.assertTrue(bm.pending_browser_shutdown)
        self.assertTrue(bm.browser.running)
        status = svc.get_status()
        self.assertIn("等待本局结束", status["summary"])
        self.assertIn("等待本局结束", status["next_text"])
        self.assertEqual(status["last_stop_reason"], "duration_reached")

        # BotManager closes the browser after this game ends.
        self._finish_game(dt(16, 8), end_browser=True)
        self.assertFalse(svc._session_active)
        self.assertEqual(svc._phase, PHASE_OFF)
        self.assertFalse(bm.browser.running)
        last = svc.get_status()["last_result"]
        self.assertEqual(last["plan_id"], "afternoon")
        self.assertEqual(last["plan_index"], 2)
        self.assertEqual(last["reason"], "duration_reached")
        self.assertEqual(last["games_done"], 1)
        self.assertEqual(svc.get_status()["last_stop_reason"], "duration_reached")

        # ---- next day 01:00 -> morning plan starts fresh ------------------
        self._tick(dt(1, 0, day=21))
        self.assertTrue(svc._session_active)
        self.assertEqual(svc._active_plan_id, "morning")
        self.assertEqual(svc.get_status()["games_done"], 0)
        self.assertEqual(svc.get_status()["games_target"], 3)
        self.assertTrue(bm.browser.running)
        self.assertTrue(bm.is_automation_effectively_enabled())
        self.assertTrue(bm.is_autojoin_effectively_enabled())
        self.assertFalse(st.enable_automation)
        self.assertFalse(st.auto_join_game)

    # -------------------------------------------------------------- stop rules
    def test_duration_immediate_does_not_wait_for_current_game(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [duration_plan("fast", "10:00", 60, finish=False)]
        self._tick(dt(10, 0))
        bm.in_game = True
        self._tick(dt(10, 1))
        self.assertEqual(svc._phase, PHASE_ON)
        self._tick(dt(10, 59, 59))
        self.assertEqual(svc._phase, PHASE_ON)
        self._tick(dt(11, 0))
        self.assertEqual(svc._phase, PHASE_OFF)
        self.assertFalse(svc._session_active)
        self.assertFalse(bm.pending_browser_shutdown)
        self.assertFalse(bm.browser.running)
        self.assertFalse(bm.is_automation_effectively_enabled())
        self.assertFalse(st.enable_automation)  # saved toggle also unchanged
        self.assertEqual(svc._last_stop_reason, "duration_reached")

    def test_until_stops_at_fixed_clock_across_midnight(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [until_plan("night", "23:00", "01:00", finish=True)]
        self._tick(dt(23, 0, day=20))
        self.assertEqual(svc._active_plan_id, "night")
        bm.in_game = True
        self._tick(dt(23, 1, day=20))
        self.assertEqual(svc._phase, PHASE_ON)
        self.assertEqual(svc.get_status()["deadline_at"], dt(1, 0, day=21).isoformat())
        self._tick(dt(23, 59, day=20))
        self.assertEqual(svc._phase, PHASE_ON)
        self._tick(dt(0, 59, 59, day=21))
        self.assertEqual(svc._phase, PHASE_ON)
        self._tick(dt(1, 0, day=21))
        self.assertEqual(svc._phase, PHASE_DRAINING)
        self.assertEqual(svc._last_stop_reason, "until_reached")
        self.assertTrue(bm.pending_browser_shutdown)
        self.assertFalse(bm.is_autojoin_effectively_enabled())
        self.assertFalse(st.auto_join_game)

    def test_until_same_day_can_stop_immediately_when_requested(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [until_plan("day", "13:00", "14:30", finish=False)]
        self._tick(dt(13, 0))
        bm.in_game = True
        self._tick(dt(13, 1))
        self._tick(dt(14, 29, 59))
        self.assertEqual(svc._phase, PHASE_ON)
        self._tick(dt(14, 30))
        self.assertEqual(svc._phase, PHASE_OFF)
        self.assertFalse(svc._session_active)
        self.assertFalse(bm.browser.running)
        self.assertEqual(svc._last_stop_reason, "until_reached")

    def test_editing_games_target_mid_session_takes_effect(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [games_plan("g", "08:00", 3)]
        self._tick(dt(8, 0))
        bm.in_game = True
        self._tick(dt(8, 1))
        self._finish_game(dt(8, 10))
        self.assertEqual(svc.get_status()["games_done"], 1)
        self.assertTrue(svc._session_active)
        # User edits the same plan to "one game only" while session is active.
        st.schedule_plans = [games_plan("g", "08:00", 1)]
        self._tick(dt(8, 11))
        self.assertEqual(svc._phase, PHASE_OFF)
        self.assertEqual(svc._last_stop_reason, "games_done")
        self.assertEqual(svc.get_status()["last_result"]["games_done"], 1)

    # ---------------------------------------------------------------- occurrence
    def test_weekday_gate_and_catch_up_window(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [games_plan("mon", "01:00", 5, days=[0])]  # Mondays only

        # Sunday 23:00 -> nothing.
        self._tick(dt(23, 0, day=20))
        self.assertEqual(svc._phase, PHASE_OFF)
        # Monday 01:04 is inside the 5 minute wake/restart catch-up window.
        self._tick(dt(1, 4, day=21))
        self.assertTrue(svc._session_active)
        self.assertEqual(svc._active_plan_id, "mon")
        self.assertEqual(svc.get_status()["next_on_at"], dt(1, 0, day=28).isoformat())

        # A fresh service starting 5m01s late must not start the missed plan.
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        st2, bm2 = FakeSettings(), None
        bm2 = FakeBM(st2)
        svc2 = TestSchedulerService(bm2, st2, tmp2.name)
        st2.schedule_enabled = True
        st2.schedule_plans = [games_plan("mon", "01:00", 5, days=[0])]
        svc2._tick(dt(1, 5, 1, day=21))
        self.assertEqual(svc2._phase, PHASE_OFF)
        self.assertFalse(bm2.browser.running)
        # ...and the following Monday's real occurrence still fires.
        svc2._tick(dt(1, 0, day=28))
        self.assertTrue(svc2._session_active)
        self.assertEqual(svc2._active_plan_id, "mon")

    def test_wake_after_sleep_missed_inside_window_catches_up_but_long_gap_skips(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [duration_plan("p", "02:00", 30)]
        self._tick(dt(1, 59))
        self.assertEqual(svc._phase, PHASE_OFF)
        # Brief sleep: wakes at 02:02, catches up and duration counts from actual start.
        self._tick(dt(2, 2))
        self.assertTrue(svc._session_active)
        self.assertEqual(svc.get_status()["session_started_at"], dt(2, 2).isoformat())
        self.assertEqual(svc.get_status()["deadline_at"], dt(2, 32).isoformat())

        # Long sleep to next day 03:00 (stale by 1h) -> skipped, next day remains armed.
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        st2 = FakeSettings()
        bm2 = FakeBM(st2)
        svc2 = TestSchedulerService(bm2, st2, tmp2.name)
        st2.schedule_enabled = True
        st2.schedule_plans = [games_plan("p", "02:00", 3)]
        svc2._tick(dt(1, 0, day=20))
        svc2._tick(dt(3, 0, day=21))
        self.assertEqual(svc2._phase, PHASE_OFF)
        self.assertFalse(bm2.browser.running)
        svc2._tick(dt(2, 0, day=22))
        self.assertTrue(svc2._session_active)

    def test_new_plan_supersedes_draining_session(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [
            duration_plan("first", "13:00", 60, finish=True),
            games_plan("second", "14:05", 2),
        ]
        self._tick(dt(13, 0))
        bm.in_game = True
        self._tick(dt(13, 1))
        self._tick(dt(14, 0))
        self.assertEqual(svc._phase, PHASE_DRAINING)
        self.assertTrue(bm.pending_browser_shutdown)
        self.assertFalse(bm.is_autojoin_effectively_enabled())
        self.assertFalse(st.auto_join_game)

        # Still playing the old game when the next plan's time arrives.
        self._tick(dt(14, 5))
        self.assertTrue(svc._session_active)
        self.assertEqual(svc._active_plan_id, "second")
        self.assertEqual(svc._phase, PHASE_ON)  # already in a game
        self.assertFalse(bm.pending_browser_shutdown)
        self.assertTrue(bm.browser.running)
        self.assertTrue(bm.is_autojoin_effectively_enabled())
        self.assertFalse(st.auto_join_game)
        self.assertEqual(svc._games_done, 0)
        self.assertIn("计划 2", svc.get_status()["summary"])

        # The in-flight game counts as game 1 of the new plan.
        self._finish_game(dt(14, 10))
        self.assertEqual(svc._games_done, 1)
        self.assertTrue(svc._session_active)
        bm.in_game = True
        self._tick(dt(14, 15))
        self._finish_game(dt(14, 20))
        self.assertEqual(svc._phase, PHASE_OFF)
        last = svc.get_status()["last_result"]
        self.assertEqual(last["plan_id"], "second")
        self.assertEqual(last["games_done"], 2)
        self.assertEqual(last["reason"], "games_done")

    # ------------------------------------------------------ manual / overrides
    def test_disable_master_cancels_drain_but_keeps_manual_run(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [duration_plan("p", "13:00", 60, finish=True)]
        self._tick(dt(13, 0))
        bm.in_game = True
        self._tick(dt(13, 1))
        self._tick(dt(14, 0))
        self.assertEqual(svc._phase, PHASE_DRAINING)
        self.assertTrue(bm.pending_browser_shutdown)

        st.schedule_enabled = False
        self._tick(dt(14, 1))
        self.assertEqual(svc._phase, PHASE_OFF)
        self.assertFalse(svc._session_active)
        self.assertFalse(bm.pending_browser_shutdown)
        self.assertTrue(bm.browser.running)   # manual/current run left untouched
        self.assertFalse(bm.is_automation_effectively_enabled())
        self.assertFalse(st.enable_automation)  # saved toggle never changed
        self.assertIn("未启用", svc.get_status()["summary"])

        # Re-enabling inside the same occurrence must not re-fire it.
        actions_before = list(bm.actions)
        st.schedule_enabled = True
        self._tick(dt(14, 2))
        self.assertFalse(svc._session_active)
        self.assertEqual(bm.actions, actions_before)
        # Next day's occurrence starts normally.
        self._tick(dt(13, 0, day=21))
        self.assertTrue(svc._session_active)
        self.assertEqual(svc._active_plan_id, "p")

    def test_disabling_or_removing_active_plan_releases_without_stopping_run(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [duration_plan("p", "13:00", 60, finish=True)]
        self._tick(dt(13, 0))
        bm.in_game = True
        self._tick(dt(13, 1))
        self._tick(dt(14, 0))
        self.assertEqual(svc._phase, PHASE_DRAINING)
        self.assertTrue(bm.pending_browser_shutdown)

        st.schedule_plans = [duration_plan("p", "13:00", 60, finish=True, enabled=False)]
        self._tick(dt(14, 1))
        self.assertEqual(svc._phase, PHASE_OFF)
        self.assertFalse(svc._session_active)
        self.assertFalse(bm.pending_browser_shutdown)
        self.assertTrue(bm.browser.running)
        self.assertFalse(bm.is_automation_effectively_enabled())
        self.assertFalse(st.enable_automation)
        self.assertIn("暂无启用", svc.get_status()["summary"])

    def test_manual_setting_flip_is_ignored_while_session_force_is_bound(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [games_plan("p", "08:00", 3)]
        self._tick(dt(8, 0))
        bm.in_game = True
        self._tick(dt(8, 1))
        st.enable_automation = False  # saved UI preference is irrelevant in session
        actions_before = list(bm.actions)
        self._tick(dt(8, 2))
        self.assertEqual(bm.actions, actions_before)
        self.assertFalse(st.enable_automation)
        self.assertTrue(bm.is_automation_effectively_enabled())
        self.assertTrue(bm.is_autojoin_effectively_enabled())
        status = svc.get_status()
        self.assertFalse(status["manual_override"])
        self.assertNotIn("自动打牌", status["manual_missing"])
        self.assertNotIn("手动关闭", status["summary"])

    # ------------------------------------------------------- configuration
    def test_enabled_with_no_plans_is_idle_with_hint(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        self._tick(dt(8, 0))
        self.assertEqual(svc._phase, PHASE_OFF)
        self.assertEqual(bm.actions, [])
        status = svc.get_status()
        self.assertTrue(status["enabled"])
        self.assertEqual(status["plan_count"], 0)
        self.assertIn("暂无启用", status["summary"])
        self.assertEqual(status["next_text"], "")

    def test_invalid_config_enters_error_without_actions(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [{"id": "bad", "time": "08:00", "mode": "games", "games": 0}]
        self._tick(dt(8, 0))
        self.assertEqual(svc._phase, PHASE_ERROR)
        self.assertEqual(bm.actions, [])
        status = svc.get_status()
        self.assertFalse(status["valid"])
        self.assertTrue(status["errors"])
        self.assertIn("配置无效", status["summary"])
        self.assertIn("计划 1", status["error"])

    def test_duplicate_enabled_start_time_is_invalid(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [
            games_plan("a", "01:00", 3),
            duration_plan("b", "01:00", 60),
        ]
        self._tick(dt(1, 0))
        self.assertEqual(svc._phase, PHASE_ERROR)
        self.assertEqual(bm.actions, [])
        self.assertTrue(any("开始时间重复" in e for e in svc.get_status()["errors"]))

    # -------------------------------------------------------------- watchdog
    def test_entry_stuck_captures_diagnostics_and_retries_then_error(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [games_plan("p", "08:00", 3)]
        self._tick(dt(8, 0))
        self.assertEqual(svc._phase, PHASE_STARTING)

        # no progress for > 60s -> waiting_entry + diagnostics
        self._tick(dt(8, 1, 1))
        self.assertEqual(svc._phase, PHASE_WAITING)
        self.assertEqual(bm.browser.capture_calls, 1)
        diag_dir = Path(self.tmp.name) / "diag"
        self.assertTrue((diag_dir / "latest.json").is_file())
        self.assertTrue((diag_dir / "latest.png").is_file())
        self.assertTrue((Path(self.tmp.name) / "scheduler_events.jsonl").is_file())
        snap = json.loads((diag_dir / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(snap["schema"], "mjc.diagnose.v1")
        self.assertEqual(snap["reason"], "entry_stuck")
        self.assertEqual(snap["page"]["title"], "雀魂麻將")
        self.assertEqual(snap["page"]["buttons"], ["关闭", "确定"])
        self.assertTrue(snap["screenshot"]["bytes"] > 0)
        self.assertTrue(any(e["kind"] == "entry_stuck" for e in snap["recent_events"]))
        self.assertIn("plan_id", json.dumps(snap["recent_events"], ensure_ascii=False))

        # Retry decisions happen per backoff.  The final retry restarts the
        # browser and gets a cold-start grace period before ERROR is declared.
        for _ in range(3):
            retry_at = svc._next_retry_at
            self.assertIsNotNone(retry_at)
            self._tick(retry_at)
            self.assertEqual(svc._phase, PHASE_WAITING)
        self.assertEqual(
            [a for a in bm.actions if a.startswith("recover:")],
            ["recover:1:rearm_end_game", "recover:2:rearm_end_game",
             "recover:3:restart_browser"],
        )
        waiting_status = svc.get_status()
        self.assertEqual(waiting_status["recovery_count"], 3)
        self.assertEqual(waiting_status["last_recovery_action"], "restart_browser")
        self.assertIsNotNone(svc._next_retry_at)
        self.assertGreaterEqual((svc._next_retry_at - retry_at).total_seconds(), 60.0)
        self._tick(svc._next_retry_at)

        self.assertEqual(svc._phase, PHASE_ERROR)
        self.assertFalse(svc._session_active)
        self.assertFalse(bm.is_autojoin_effectively_enabled())
        self.assertFalse(st.auto_join_game)
        self.assertTrue(bm.browser.running)  # kept open for human/AI inspection
        self.assertEqual(bm.browser.capture_calls, 1 + 3 + 1)
        status = svc.get_status()
        self.assertIn("异常", status["summary"])
        self.assertTrue(status["error"])
        self.assertEqual(status["error_kind"], "entry")
        self.assertEqual(status["last_result"]["reason"], "entry_error")
        self.assertEqual(status["recovery_count"], 3)
        self.assertEqual(status["last_recovery_action"], "restart_browser")
        self.assertIn("下次", status["next_text"])

        # The next day's occurrence clears the error and starts a fresh session.
        self._tick(dt(8, 0, day=21))
        self.assertTrue(svc._session_active)
        self.assertEqual(svc._phase, PHASE_STARTING)
        self.assertFalse(svc.get_status()["error"])
        self.assertTrue(bm.is_autojoin_effectively_enabled())
        self.assertFalse(st.auto_join_game)  # UI toggle remains untouched
        self.assertEqual(svc.get_status()["recovery_count"], 0)
        self.assertIsNone(svc.get_status()["last_recovery_action"])

    def test_entry_recovery_progress_resets_retry_and_records_action(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [games_plan("p", "08:00", 3)]
        self._tick(dt(8, 0))
        self._tick(dt(8, 1, 1))
        self.assertEqual(svc._phase, PHASE_WAITING)
        self._tick(svc._next_retry_at)
        self.assertEqual(svc._entry_retries, 1)
        self.assertEqual(svc._last_recovery_action, "rearm_end_game")
        self.assertEqual(svc.get_status()["recovery_count"], 1)

        bm.in_game = True
        self._tick(dt(8, 2, 0))
        self.assertEqual(svc._phase, PHASE_ON)
        self.assertEqual(svc._entry_retries, 0)
        self.assertIsNone(svc._next_retry_at)
        status = svc.get_status()
        self.assertEqual(status["recovery_count"], 1)
        self.assertEqual(status["last_recovery_action"], "rearm_end_game")

    def test_polling_ticks_are_idempotent(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [games_plan("p", "08:00", 3)]
        self._tick(dt(8, 0))
        first_actions = list(bm.actions)
        self._tick(dt(8, 0, 1))
        self._tick(dt(8, 0, 2))
        self.assertEqual(bm.actions, first_actions)
        self.assertEqual(svc._phase, PHASE_STARTING)
        self.assertEqual(svc._games_done, 0)

    def test_completed_games_before_session_starts_are_not_counted(self):
        st, bm, svc = self.st, self.bm, self.svc
        st.schedule_enabled = True
        st.schedule_plans = [games_plan("p", "08:00", 2)]
        # No active session yet -> random game-end callbacks are ignored.
        svc.note_game_finished()
        self.assertEqual(svc._games_done, 0)
        self._tick(dt(8, 0))
        bm.in_game = True
        self._tick(dt(8, 1))
        self._finish_game(dt(8, 5))
        self.assertEqual(svc._games_done, 1)
        self.assertTrue(svc._session_active)

    def test_on_demand_diagnostics_without_session(self):
        snap = self.svc.capture_diagnostics(reason="on_demand")
        self.assertEqual(snap["reason"], "on_demand")
        self.assertEqual(snap["schema"], "mjc.diagnose.v1")
        self.assertTrue((Path(self.tmp.name) / "diag" / "latest.json").is_file())
        self.assertEqual(self.bm.browser.capture_calls, 0)
        self.assertEqual(snap["schedule"]["plan_count"], 0)


class RuntimeProfileHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.st = FakeSettings()
        self.bm = FakeBM(self.st)
        self.applied = []
        self.cleared = []
        self.bm.apply_schedule_runtime = lambda plan: self.applied.append(dict(plan))
        self.bm.clear_schedule_runtime = lambda reason: self.cleared.append(reason)
        self.svc = TestSchedulerService(self.bm, self.st, self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _tick(self, when):
        self.svc._tick(when)

    def test_apply_on_start_and_clear_on_duration_stop(self):
        self.st.schedule_enabled = True
        plan = duration_plan("prof", "08:00", 1, finish=False)
        plan.update({"headless_mode": True, "model_file": "strong.pth", "ai_randomize_level": 0})
        self.st.schedule_plans = [plan]
        self._tick(dt(8, 0))
        self.assertEqual(len(self.applied), 1)
        self.assertEqual(self.applied[0]["id"], "prof")
        self.assertTrue(self.applied[0]["headless_mode"])
        self.assertIn("无头:开", self.svc.get_status()["active_exec_text"])
        self.bm.in_game = True
        self._tick(dt(8, 0, 30))
        self._tick(dt(8, 1, 1))
        self.assertIn("duration_reached", self.cleared)
        self.assertEqual(self.svc.get_status()["active_exec_text"], "")

    def test_new_plan_replaces_runtime_and_disable_clears(self):
        self.st.schedule_enabled = True
        first = games_plan("first", "08:00", 3)
        first.update({"headless_mode": False})
        second = games_plan("second", "09:00", 2)
        second.update({"headless_mode": True, "ai_randomize_level": 3})
        self.st.schedule_plans = [first, second]
        self._tick(dt(8, 0))
        self.assertEqual(self.applied[-1]["id"], "first")
        self.bm.in_game = True
        self._tick(dt(9, 0))
        self.assertEqual(self.applied[-1]["id"], "second")
        self.assertEqual(self.applied[-1]["ai_randomize_level"], 3)
        self.st.schedule_enabled = False
        self._tick(dt(9, 1))
        self.assertIn("disabled", self.cleared)


if __name__ == "__main__":
    unittest.main(verbosity=2)
