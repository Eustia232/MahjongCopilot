"""Automatic MAKA post-game screenshot worker: queueing, quota guard and UI markers."""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from common.maka_rating import MakaRatingWorker, SCHEMA


class FakeMakaWorker(MakaRatingWorker):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.capture_calls = []

    def _capture_with_playwright(self, result_id, context=None):
        self.capture_calls.append(result_id)
        with self._lock:
            quota = self._usage_click()
        shot = self.output_dir / (self._artifact_stem(result_id, context) + ".png")
        shot.write_bytes(b"\x89PNGfake")
        return self._write_result(
            result_id, status="screenshot_saved", quota=quota,
            context=context or {},
            screenshot_file=str(shot), screenshot_bytes=9,
        )


def wait_until(predicate, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class MakaRatingWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "maka_rating"
        self.stop = threading.Event()

    def _worker(self, **kwargs):
        defaults = dict(
            profile_dir=Path(self.tmp.name) / "unused_profile",
            output_dir=self.out,
            browser_running=lambda: False,
            stop_event=self.stop,
            enabled=lambda: True,
        )
        defaults.update(kwargs)
        return FakeMakaWorker(**defaults)

    def test_enqueue_dedupe_waits_browser_then_captures_once_and_persists(self):
        released = threading.Event()
        worker = self._worker(browser_running=lambda: not released.is_set())
        worker.start()
        self.assertTrue(worker.enqueue("game-1"))
        self.assertFalse(worker.enqueue("game-1"))
        time.sleep(0.35)
        self.assertEqual(worker.capture_calls, [])  # browser still owns profile
        released.set()
        self.assertTrue(wait_until(lambda: worker.get_latest_summary()["latest"] is not None))
        worker.stop_event.set()
        worker._wake.set()
        worker.join(2)
        latest = worker.get_latest_summary()["latest"]
        self.assertEqual(latest["schema"], SCHEMA)
        self.assertEqual(latest["result_id"], "game-1")
        self.assertEqual(latest["status"], "screenshot_saved")
        self.assertIsNone(latest["grade"])  # never guess/OCR the letter grade
        self.assertEqual(worker.capture_calls, ["game-1"])
        self.assertEqual(latest["quota"]["used"], 1)
        self.assertEqual(latest["quota"]["remaining_local"], 9)
        hist = (self.out / "history.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(hist), 1)
        self.assertTrue(Path(latest["screenshot_file"]).is_file())
        self.assertEqual(Path(latest["screenshot_file"]).read_bytes(), b"\x89PNGfake")

    def test_latest_pending_game_wins_when_multiple_finish_before_browser_releases(self):
        released = threading.Event()
        worker = self._worker(browser_running=lambda: not released.is_set())
        worker.start()
        worker.enqueue("older")
        worker.enqueue("newer")
        released.set()
        self.assertTrue(wait_until(lambda: worker.get_latest_summary()["latest"] is not None))
        worker.stop_event.set()
        worker._wake.set()
        worker.join(2)
        self.assertEqual(worker.capture_calls, ["newer"])

    def test_local_daily_limit_skips_without_launching_analysis(self):
        self.out.mkdir(parents=True)
        today = time.strftime("%Y-%m-%d")
        (self.out / "usage.json").write_text(
            json.dumps({"date": today, "used": 10}), encoding="utf-8")
        worker = self._worker()
        worker.start()
        worker.enqueue("game-over-limit")
        self.assertTrue(wait_until(lambda: worker.get_latest_summary()["latest"] is not None))
        worker.stop_event.set()
        worker._wake.set()
        worker.join(2)
        self.assertEqual(worker.capture_calls, [])
        latest = worker.get_latest_summary()["latest"]
        self.assertEqual(latest["status"], "daily_limit_reached")
        self.assertEqual(latest["quota"]["remaining_local"], 0)
        self.assertEqual(json.loads((self.out / "usage.json").read_text())["used"], 10)

    def test_disabled_setting_writes_disabled_and_consumes_nothing(self):
        worker = self._worker(enabled=lambda: False)
        worker.start()
        worker.enqueue("game-disabled")
        self.assertTrue(wait_until(lambda: worker.get_latest_summary()["latest"] is not None))
        worker.stop_event.set()
        worker._wake.set()
        worker.join(2)
        self.assertEqual(worker.capture_calls, [])
        latest = worker.get_latest_summary()["latest"]
        self.assertEqual(latest["status"], "disabled")
        self.assertEqual(latest["quota"]["used"], 0)

    def test_usage_resets_on_new_day_and_survives_reload(self):
        self.out.mkdir(parents=True)
        (self.out / "usage.json").write_text(
            json.dumps({"date": "2000-01-01", "used": 7}), encoding="utf-8")
        worker = self._worker(enabled=lambda: False)
        summary = worker.get_latest_summary()
        self.assertEqual(summary["today"], {
            "date": time.strftime("%Y-%m-%d"), "used": 0, "remaining_local": 10,
        })
        quota = worker._usage_click()
        self.assertEqual(quota["used"], 1)
        reloaded = self._worker(enabled=lambda: False)
        self.assertEqual(reloaded.get_latest_summary()["today"]["used"], 1)

    def test_capture_exception_is_recorded_as_error_and_does_not_crash_worker(self):
        class BrokenWorker(FakeMakaWorker):
            def _capture_with_playwright(self, result_id, context=None):
                self.capture_calls.append(result_id)
                raise RuntimeError("test failure")

        defaults = dict(profile_dir=Path(self.tmp.name) / "profile", output_dir=self.out,
                        browser_running=lambda: False, stop_event=self.stop, enabled=lambda: True)
        worker = BrokenWorker(**defaults)
        worker.start()
        worker.enqueue("game-broken")
        self.assertTrue(wait_until(lambda: worker.get_latest_summary()["latest"] is not None))
        latest = worker.get_latest_summary()["latest"]
        self.assertEqual(latest["status"], "error")
        self.assertIn("test failure", latest["error"])
        # The worker loop remains alive for the next completed game.
        worker.enqueue("game-next")
        self.assertTrue(wait_until(lambda: worker.get_latest_summary()["latest"]["result_id"] == "game-next"))
        worker.stop_event.set()
        worker._wake.set()
        worker.join(2)

    def test_settings_ui_and_frontend_notification_markers(self):
        from gui.web_ui import pending_settings
        st = SimpleNamespace(auto_maka_rating=False, delay_random_lower=1.0,
                             delay_random_upper=2.0)
        self.assertEqual(pending_settings(st, {"auto_maka_rating": True}),
                         {"auto_maka_rating": True})
        with self.assertRaises(Exception):
            pending_settings(st, {"auto_maka_rating": 1})
        html = open(os.path.join(ROOT, "gui", "web", "index.html"), encoding="utf-8").read()
        for marker in ('id="s-auto-maka"', "auto_maka_rating: document.getElementById('s-auto-maka').checked",
                       "后台生成 MAKA 评分截图（供 AI 评测）", 'id="last-result-card"',
                       "段位分变动（PT）", "不向用户展示等级"):
            self.assertIn(marker, html)
        self.assertNotIn("MAKA 评分截图已生成", html)
        self.assertNotIn("lastSeenMakaId", html)
        self.assertNotIn("data.last_maka_rating", html)

    def test_ai_evaluation_filename_sidecar_and_context(self):
        context = {
            "result_id": "20261222_140000_abcd1234",
            "completed_at": 1797919200.0,
            "model_file": "zc211_bplus1_S3_single.pth",
            "model_type": "Local",
            "ai_randomize_enabled": True,
            "ai_randomize_level": 3,
            "mode_id": 2, "game_mode": "MJ4P",
            "rank": 2, "final_score": 23600, "rank_pt_delta": 42,
            "purpose": "ai_evaluation_of_model_and_dumbness_policy",
        }
        stem = MakaRatingWorker._artifact_stem("20261222_140000_abcd1234", context)
        self.assertRegex(
            stem,
            r"^maka_\d{8}-\d{6}_zc211_bplus1_S3_single_dumb-L3_rank2_23600pt_pt\+42_abcd1234$")
        off = dict(context, ai_randomize_enabled=False, rank_pt_delta=-15)
        stem_off = MakaRatingWorker._artifact_stem("id_20261222_140000_deadbeef", off)
        self.assertIn("_dumb-off_rank2_23600pt_pt-15_deadbeef", stem_off)
        worker = self._worker()
        worker.start()
        worker.enqueue(context["result_id"], context)
        self.assertTrue(wait_until(lambda: worker.get_latest_summary()["latest"] is not None))
        worker.stop_event.set()
        worker._wake.set()
        worker.join(2)
        latest = worker.get_latest_summary()["latest"]
        self.assertEqual(latest["context"], context)
        png = Path(latest["screenshot_file"])
        sidecar = Path(latest["sidecar_file"])
        self.assertEqual(png.stem, stem)
        self.assertEqual(sidecar, png.with_suffix(".json"))
        meta = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertEqual(meta["context"], context)
        self.assertEqual(meta["result_id"], context["result_id"])
        self.assertIn("ai_evaluation_of_model_and_dumbness_policy",
                      json.dumps(meta, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
