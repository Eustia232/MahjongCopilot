import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from common.game_history import get_history_image_path, query_game_history


def make_record(rid, ts, rank, score, pt, *, level_before=180, level_after=None,
                context=None, players=None):
    if level_after is None:
        level_after = level_before + pt
    return {
        "schema": "mjc.game_result.v1",
        "result_id": rid,
        "completed_at": ts,
        "self": {
            "seat": 2, "rank": rank, "final_score": score, "rank_pt_delta": pt,
            "grading_score": pt, "level_score_before": level_before,
            "level_score_after": level_after, "level_changed": False,
        },
        "players": players or [
            {"seat": 0, "rank": 1, "final_score": 40000, "grading_score": 50},
            {"seat": 2, "rank": rank, "final_score": score, "grading_score": pt},
        ],
        "context": context,
        "raw": {"secret": "should-never-be-returned"},
        "screenshot": {"archive_file": "__ARCHIVE__", "bytes": 10},
    }


class GameHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.game_dir = root / "game_results"
        self.maka_dir = root / "maka_rating"
        self.game_dir.mkdir()
        self.maka_dir.mkdir()
        self.t1 = 1797967584.0  # 2026-12-23 local; only relative ordering asserted
        self.t0 = self.t1 - 3600
        self.maka_png = self.maka_dir / "maka_abc.png"
        self.maka_png.write_bytes(b"\x89PNG\r\n\x1a\nMAKA")
        self.archive = self.game_dir / "result_20261223_032624_d68aeb36.png"
        self.archive.write_bytes(b"\x89PNG\r\n\x1a\nRESULT")
        self.old_archive = self.game_dir / "result_20261222_162243_3a0d4918.png"
        self.old_archive.write_bytes(b"\x89PNG\r\n\x1a\nOLD")
        newer = make_record(
            "20261223_032624_d68aeb36", self.t1, 3, 17000, -13,
            context={"model_type": "Local", "model_file": r"D:\models\zc211_bplus1.pth",
                     "ai_randomize_enabled": True, "ai_randomize_level": 3,
                     "game_mode": "MJ4P"},
        )
        older = make_record(
            "20261222_162243_3a0d4918", self.t0, 4, 4100, -65,
        )
        records = [older, newer]
        for rec in records:
            rec["screenshot"]["archive_file"] = str(
                self.game_dir / f"result_{rec['result_id']}.png")
        (self.game_dir / "history.jsonl").write_text(
            "\nnot-json\n" + "\n".join(json.dumps(r) for r in records) + "\n",
            encoding="utf-8")
        (self.game_dir / "latest.json").write_text(json.dumps(newer), encoding="utf-8")
        (self.maka_dir / "history.jsonl").write_text(
            json.dumps({"result_id": older["result_id"], "status": "screenshot_saved",
                        "screenshot_file": str(self.maka_png),
                        "context": {"model_file": r"D:\models\zc211_old.pth",
                                    "ai_randomize_enabled": False,
                                    "ai_randomize_level": 0}}) + "\n",
            encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def query(self, **params):
        from urllib.parse import urlencode
        return query_game_history(self.game_dir, self.maka_dir, urlencode(params))

    def test_newest_first_projection_joins_old_maka_without_raw_or_paths(self):
        payload = self.query()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["total"], 2)
        self.assertEqual(payload["all_count"], 2)
        self.assertEqual([r["result_id"] for r in payload["items"]],
                         ["20261223_032624_d68aeb36", "20261222_162243_3a0d4918"])
        newest, older = payload["items"]
        self.assertEqual(newest["rank"], 3)
        self.assertEqual(newest["final_score"], 17000)
        self.assertEqual(newest["rank_pt_delta"], -13)
        self.assertEqual(newest["context"]["model_name"], "zc211_bplus1.pth")
        self.assertEqual(newest["context"]["tier"], 3)
        self.assertTrue(newest["settlement_screenshot"])
        self.assertFalse(newest["maka"]["screenshot"])
        self.assertTrue(older["settlement_screenshot"])
        self.assertTrue(older["maka"]["screenshot"])
        self.assertEqual(older["context"]["model_name"], "zc211_old.pth")
        self.assertEqual(older["context"]["tier"], 0)
        text = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("should-never-be-returned", text)
        self.assertNotIn(r"D:\\models", text)
        self.assertNotIn("archive_file", text)
        self.assertEqual(payload["summary"]["count"], 2)
        self.assertEqual(payload["summary"]["total_pt"], -78)
        self.assertEqual(payload["summary"]["avg_rank"], 3.5)
        self.assertEqual(payload["summary"]["rank_counts"], {"1": 0, "2": 0, "3": 1, "4": 1})
        self.assertEqual(payload["facets"]["tiers"], [0, 3])

    def test_filters_rank_date_tier_query_and_sort(self):
        self.assertEqual([r["rank"] for r in self.query(rank=4)["items"]], [4])
        self.assertEqual([r["rank"] for r in self.query(tier=3)["items"]], [3])
        self.assertEqual([r["rank"] for r in self.query(tier=0)["items"]], [4])
        day = self.query()["items"][0]["date"]
        self.assertIn(day, self.query(date=day)["items"][0]["date"])
        self.assertEqual(self.query(date="2024-01-01")["total"], 0)
        self.assertEqual(self.query(q="4100")["items"][0]["rank"], 4)
        self.assertEqual(self.query(q="zc211_old")["items"][0]["rank"], 4)
        self.assertEqual(self.query(q="-65pt")["items"][0]["rank"], 4)
        self.assertEqual(self.query(q="不存在")["total"], 0)
        self.assertEqual([r["rank"] for r in self.query(sort="oldest")["items"]], [4, 3])
        self.assertEqual([r["rank"] for r in self.query(sort="pt_desc")["items"]], [3, 4])
        self.assertEqual([r["rank"] for r in self.query(sort="pt_asc")["items"]], [4, 3])
        self.assertEqual(self.query(page=99, page_size=1)["page"], 2)
        self.assertEqual(self.query(page=1, page_size=1)["total_pages"], 2)
        self.assertEqual(self.query(page=0, page_size=999)["page_size"], 50)

    def test_corrupt_latest_and_missing_files_are_tolerated(self):
        (self.game_dir / "latest.json").write_text("not-json", encoding="utf-8")
        self.archive.unlink()
        payload = self.query()
        self.assertEqual(payload["total"], 2)  # still available in JSONL
        self.assertFalse(payload["items"][0]["settlement_screenshot"])
        self.assertEqual(self.query(rank="bad")["filters"]["rank"], None)
        self.assertEqual(self.query(date="bad")["filters"]["date"], "")

    def test_image_paths_only_whitelisted_ids_and_contained_png(self):
        self.assertEqual(
            get_history_image_path(self.game_dir, self.maka_dir,
                                   "20261223_032624_d68aeb36", "settlement"),
            self.archive.resolve())
        self.assertEqual(
            get_history_image_path(self.game_dir, self.maka_dir,
                                   "20261222_162243_3a0d4918", "maka"),
            self.maka_png.resolve())
        self.assertIsNone(get_history_image_path(
            self.game_dir, self.maka_dir, "../evil", "settlement"))
        self.assertEqual(get_history_image_path(
            self.game_dir, self.maka_dir, "20261222_162243_3a0d4918", "settlement"),
            self.old_archive.resolve())
        # A JSON path pointing outside its image root is rejected.
        outside = self.game_dir.parent / "outside.png"
        outside.write_bytes(b"PNG")
        (self.maka_dir / "latest.json").write_text(json.dumps({
            "result_id": "20261222_162243_3a0d4918", "status": "screenshot_saved",
            "screenshot_file": str(outside)}), encoding="utf-8")
        self.assertIsNone(get_history_image_path(
            self.game_dir, self.maka_dir, "20261222_162243_3a0d4918", "maka"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
