"""Automatic post-game rank score and PT capture from decoded Liqi messages."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from common.game_result import GameResultTracker
from bot_manager import BotManager


def end_msg(players):
    return {
        "method": ".lq.NotifyGameEndResult",
        "data": {"result": {"players": players}},
    }


def reward_v2(origin=(14, 2800), final=(14, 2920), typ=0):
    return {
        "method": ".lq.NotifyGameFinishRewardV2",
        "data": {
            "modeId": 2,
            "levelChange": {
                "origin": {"id": origin[0], "score": origin[1]},
                "final": {"id": final[0], "score": final[1]},
                "type": typ,
            },
        },
    }


class GameResultTrackerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "game_results"
        self.tracker = GameResultTracker(self.out)
        self.tracker.begin_game("pw-game")

    def _finish(self, *, screenshot=b"\x89PNG\r\n\x1a\nfake", seat=2):
        self.tracker.observe(end_msg([
            {"seat": 1, "totalPoint": 31000, "partPoint1": 41000, "partPoint2": 0,
             "gradingScore": 80, "gold": 10},
            {"seat": 3, "totalPoint": -2000, "partPoint1": 8000, "gradingScore": -100, "gold": 0},
            {"seat": 2, "totalPoint": 0, "partPoint1": 30000, "partPoint2": 6,
             "gradingScore": 42, "gold": 5},
            {"seat": 0, "totalPoint": 11000, "partPoint1": 21000, "gradingScore": -22, "gold": 0},
        ]))
        self.tracker.observe(reward_v2())
        return self.tracker.finalize(seat=seat, game_flow_id="pw-game", screenshot=screenshot)

    def test_rank_score_and_pt_are_mapped_without_ocr(self):
        rec = self._finish()
        self.assertEqual(rec["schema"], "mjc.game_result.v1")
        self.assertEqual([p["rank"] for p in rec["players"]], [1, 2, 3, 4])
        self.assertEqual([p["final_score"] for p in rec["players"]],
                         [41000, 30000, 21000, 8000])
        # Internal zero-sum adjustment is retained only as raw detail.
        self.assertEqual([p["total_point"] for p in rec["players"]],
                         [31000, 0, 11000, -2000])
        me = rec["self"]
        self.assertEqual((me["seat"], me["rank"], me["final_score"]), (2, 2, 30000))
        self.assertEqual(me["rank_pt_delta"], 42)       # gradingScore PT delta
        self.assertEqual(me["grading_score"], 42)
        self.assertEqual(me["level_score_delta"], 120)  # V2 final-origin score
        self.assertEqual((me["level_before"], me["level_after"]), (14, 14))
        self.assertFalse(me["level_changed"])
        self.assertEqual((me["level_score_before"], me["level_score_after"]), (2800, 2920))
        self.assertEqual(me["gold"], 5)
        self.assertEqual(rec["level_change_source"], "NotifyGameFinishRewardV2")

    def test_promotion_preserves_raw_levels_and_reports_level_change(self):
        self.tracker.observe(end_msg([{"seat": 0, "totalPoint": 30000, "gradingScore": 75}]))
        self.tracker.observe(reward_v2(origin=(14, 2980), final=(15, 20), typ=1))
        rec = self.tracker.finalize(seat=0, screenshot=None)
        me = rec["self"]
        self.assertEqual((me["level_before"], me["level_after"]), (14, 15))
        self.assertEqual((me["level_score_before"], me["level_score_after"]), (2980, 20))
        self.assertTrue(me["level_changed"])
        self.assertEqual(me["level_score_delta"], -2960)  # raw arithmetic, not PT!
        self.assertEqual(me["rank_pt_delta"], 75)

    def test_real_shape_uses_official_part_point_not_negative_internal_total(self):
        # Exact shape observed in the 2026-12-22 16:22 game. Official list:
        # 39100 / 30100 / 26700 / 4100. totalPoint values sum to zero and are
        # internal settlement adjustments, not table scores.
        self.tracker.observe(end_msg([
            {"seat": 2, "totalPoint": 29100, "partPoint1": 39100, "gradingScore": 50},
            {"seat": 0, "totalPoint": 10100, "partPoint1": 30100, "gradingScore": 21},
            {"seat": 1, "totalPoint": -3300, "partPoint1": 26700, "gradingScore": -3},
            {"seat": 3, "totalPoint": -35900, "partPoint1": 4100, "gradingScore": -65},
        ]))
        rec = self.tracker.finalize(seat=3, screenshot=None)
        self.assertEqual([p["final_score"] for p in rec["players"]],
                         [39100, 30100, 26700, 4100])
        self.assertEqual(rec["self"]["final_score"], 4100)
        self.assertEqual(rec["self"]["rank"], 4)
        self.assertEqual(rec["self"]["rank_pt_delta"], -65)
        self.assertEqual([p["total_point"] for p in rec["players"]],
                         [29100, 10100, -3300, -35900])

    def test_missing_grading_score_falls_back_to_level_delta(self):
        self.tracker.observe(end_msg([{"seat": 0, "totalPoint": 25000}]))
        self.tracker.observe(reward_v2(origin=(10, 100), final=(10, 145)))
        rec = self.tracker.finalize(seat=0, screenshot=None)
        self.assertIsNone(rec["self"]["grading_score"])
        self.assertEqual(rec["self"]["rank_pt_delta"], 45)

    def test_notify_account_level_change_fallback_and_v2_precedence(self):
        self.tracker.observe(end_msg([{"seat": 1, "totalPoint": 12345, "gradingScore": 7}]))
        self.tracker.observe({
            "method": ".lq.NotifyAccountLevelChange",
            "data": {"origin": {"id": 5, "score": 500}, "final": {"id": 5, "score": 530}, "type": 0},
        })
        self.tracker.observe(reward_v2(origin=(5, 100), final=(5, 150)))
        rec = self.tracker.finalize(seat=1, screenshot=None)
        self.assertEqual(rec["level_change_source"], "NotifyGameFinishRewardV2")
        self.assertEqual(rec["self"]["level_score_after"], 150)
        self.assertEqual(rec["self"]["rank_pt_delta"], 7)

    def test_incomplete_or_unrelated_messages_never_fabricate_result(self):
        self.tracker.observe({"method": ".lq.NotifyGameEndResult", "data": {}})
        self.tracker.observe({"method": ".lq.Lobby.oauth2Login", "data": {}})
        self.tracker.observe(None)
        self.assertIsNone(self.tracker.finalize(seat=1, screenshot=None))
        self.assertFalse((self.out / "latest.json").exists())

    def test_files_history_screenshot_and_duplicate_finalize(self):
        rec = self._finish()
        latest = json.loads((self.out / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["result_id"], rec["result_id"])
        hist = (self.out / "history.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(hist), 1)
        self.assertEqual(json.loads(hist[0])["self"]["rank"], 2)
        png = b"\x89PNG\r\n\x1a\nfake"
        self.assertEqual((self.out / "latest.png").read_bytes(), png)
        shot = rec["screenshot"]
        self.assertEqual(shot["bytes"], len(png))
        self.assertEqual(Path(shot["archive_file"]).read_bytes(), png)
        self.assertEqual(shot["latest_file"], str(self.out / "latest.png"))
        # Flow-end callback must not append the same settlement twice.
        again = self.tracker.finalize(seat=2, screenshot=None)
        self.assertEqual(again["result_id"], rec["result_id"])
        self.assertEqual(len((self.out / "history.jsonl").read_text(encoding="utf-8").splitlines()), 1)

    def test_summary_is_safe_and_reloads_from_disk(self):
        rec = self._finish()
        summary = self.tracker.get_latest_summary()
        self.assertEqual(summary["rank"], 2)
        self.assertEqual(summary["final_score"], 30000)
        self.assertEqual(summary["rank_pt_delta"], 42)
        self.assertEqual(summary["screenshot_file"], str(self.out / "latest.png"))
        self.assertNotIn("raw", summary)
        self.assertNotIn("players", summary)
        reloaded = GameResultTracker(self.out).get_latest_summary()
        self.assertEqual(reloaded["result_id"], rec["result_id"])

    def test_new_game_resets_accumulator_but_keeps_latest(self):
        first = self._finish()
        self.tracker.begin_game("pw-next")
        self.tracker.observe(end_msg([{"seat": 0, "totalPoint": 10000, "gradingScore": -55}]))
        second = self.tracker.finalize(seat=0, game_flow_id="pw-next", screenshot=None)
        self.assertNotEqual(second["result_id"], first["result_id"])
        self.assertEqual(second["self"]["rank_pt_delta"], -55)
        self.assertEqual(len((self.out / "history.jsonl").read_text(encoding="utf-8").splitlines()), 2)

    def test_result_snapshot_records_whitelisted_model_and_tier_context(self):
        self.tracker.observe(end_msg([{"seat": 1, "totalPoint": 22222, "gradingScore": 33}]))
        rec = self.tracker.finalize(
            seat=1, screenshot=None,
            context={
                "model_type": "Local", "model_file": "zc211_test.pth",
                "ai_randomize_enabled": True, "ai_randomize_level": 3,
                "mode_id": 5, "game_mode": "MJ4P",
                "secret": "must-not-be-copied",
            },
        )
        self.assertEqual(rec["context"], {
            "model_type": "Local", "model_file": "zc211_test.pth",
            "ai_randomize_enabled": True, "ai_randomize_level": 3,
            "mode_id": 5, "game_mode": "MJ4P",
        })
        self.assertNotIn("secret", rec["context"])
        # Snapshot survives reload for future history filtering even when the
        # user changes settings before querying.
        self.assertEqual(GameResultTracker(self.out).get_latest_result()["context"]["ai_randomize_level"], 3)

    def test_bot_manager_wires_finalize_and_browser_screenshot(self):
        bm = BotManager.__new__(BotManager)
        bm.browser = SimpleNamespace(is_running=lambda: True, screen_shot=lambda: b"\x89PNGshot")
        bm.game_result_tracker = self.tracker
        bm.game_flow_id = "pw-game"
        self.tracker.observe(end_msg([{"seat": 1, "totalPoint": 22222, "gradingScore": 33}]))
        self.tracker.observe(reward_v2())
        bm._capture_completed_game_result(SimpleNamespace(seat=1))
        summary = bm.get_latest_game_result_summary()
        self.assertEqual(summary["rank"], 1)
        self.assertEqual(summary["final_score"], 22222)
        self.assertEqual(summary["rank_pt_delta"], 33)
        self.assertEqual((self.out / "latest.png").read_bytes(), b"\x89PNGshot")

    def test_completion_enqueues_ai_evaluation_context_model_tier_and_score(self):
        queued = []
        class WorkerStub:
            def enqueue(self, result_id, context=None):
                queued.append((result_id, context))
                return True
        bm = BotManager.__new__(BotManager)
        bm.browser = SimpleNamespace(is_running=lambda: True, screen_shot=lambda: None)
        bm.game_result_tracker = self.tracker
        bm.maka_rating_worker = WorkerStub()
        bm.game_flow_id = "pw-game"
        bm.st = SimpleNamespace(
            auto_maka_rating=True, model_type="Local",
            model_file="zc211_bplus1_S3_single.pth",
            ai_randomize_enabled=True, ai_randomize_level=4,
        )
        self.tracker.observe(end_msg([{"seat": 1, "totalPoint": 22222, "gradingScore": 33}]))
        self.tracker.observe(reward_v2())
        bm._capture_completed_game_result(SimpleNamespace(
            seat=1, mode_id=2, game_mode=SimpleNamespace(name="MJ4P")))
        self.assertEqual(len(queued), 1)
        rid, ctx = queued[0]
        self.assertEqual(rid, self.tracker.get_latest_result()["result_id"])
        self.assertEqual(ctx["model_file"], "zc211_bplus1_S3_single.pth")
        self.assertTrue(ctx["ai_randomize_enabled"])
        self.assertEqual(ctx["ai_randomize_level"], 4)
        self.assertEqual((ctx["rank"], ctx["final_score"], ctx["rank_pt_delta"]),
                         (1, 22222, 33))
        self.assertEqual((ctx["mode_id"], ctx["game_mode"]), (2, "MJ4P"))
        self.assertEqual(ctx["purpose"], "ai_evaluation_of_model_and_dumbness_policy")

    def test_frontend_exposes_local_result_toast(self):
        html = open(os.path.join(ROOT, "gui", "web", "index.html"), encoding="utf-8").read()
        self.assertIn("data.last_game_result", html)
        self.assertIn("对局结算：", html)
        self.assertIn("lastSeenGameResultId", html)
        self.assertIn("段位分", html)
        self.assertIn('id="last-result-card"', html)
        self.assertIn("段位分变动（PT）", html)
        self.assertIn("result-pt", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
