# -*- coding: utf-8 -*-
"""Unit tests for the local incremental log tail used by /api/logs."""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.log_helper import LogHelper  # noqa: E402
from gui.web_ui import (  # noqa: E402
    LOG_TAIL_DEFAULT_BYTES,
    read_log_stream_query,
)


class LogStreamTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._old_log = LogHelper.log_file_name
        self.log = self.tmp / "majsoul_copilot_test.log"
        LogHelper.log_file_name = str(self.log)

    def tearDown(self):
        LogHelper.log_file_name = self._old_log
        self._tmp.cleanup()

    def test_tail_and_incremental_complete_lines(self):
        self.log.write_bytes("".join(f"line {i} 中文日志 ⚙\n" for i in range(120)).encode("utf-8"))
        r = read_log_stream_query("tail=900")
        self.assertTrue(r["ok"] and r["reset"])
        self.assertEqual(r["name"], self.log.name)
        self.assertEqual(r["offset"], self.log.stat().st_size)
        self.assertTrue(r["data"].endswith("中文日志 ⚙\n"))
        self.assertLess(r["data"].count("\n"), 120)  # tail did cut older lines

        # A partial UTF-8 line (no newline yet) is withheld, keeping the offset.
        with self.log.open("ab") as fh:
            fh.write("末尾半行".encode("utf-8"))
        partial = read_log_stream_query(f"offset={r['offset']}&name={r['name']}")
        self.assertEqual(partial["data"], "")
        self.assertEqual(partial["offset"], r["offset"])
        self.assertFalse(partial["reset"])

        # Once the newline arrives the whole line is delivered exactly once.
        with self.log.open("ab") as fh:
            fh.write("完成 ✅\n".encode("utf-8"))
        line = read_log_stream_query(f"offset={partial['offset']}&name={partial['name']}")
        self.assertEqual(line["data"], "末尾半行完成 ✅\n")
        self.assertEqual(line["offset"], self.log.stat().st_size)
        self.assertFalse(line["reset"])
        nothing = read_log_stream_query(f"offset={line['offset']}&name={line['name']}")
        self.assertEqual(nothing["data"], "")
        self.assertEqual(nothing["offset"], line["offset"])

    def test_empty_and_missing_logs(self):
        r = read_log_stream_query("offset=0&name=")
        self.assertTrue(r["ok"] and r["missing"])
        self.assertEqual(r["data"], "")
        self.assertEqual(r["size"], 0)

        self.log.write_bytes(b"")
        r2 = read_log_stream_query("tail=4096")
        self.assertTrue(r2["ok"])
        self.assertFalse(r2["missing"])
        self.assertEqual(r2["data"], "")
        self.assertEqual(r2["offset"], 0)

    def test_new_log_file_forces_tail_reset(self):
        self.log.write_bytes(b"old line one\nold line two\n")
        first = read_log_stream_query("tail=4096")
        self.assertTrue(first["reset"])
        # Simulate a process restart: LogHelper points at a brand new log.
        new_log = self.tmp / "majsoul_copilot_new.log"
        new_log.write_bytes(b"new A\nnew B\n")
        LogHelper.log_file_name = str(new_log)
        r = read_log_stream_query(f"offset={first['offset']}&name={first['name']}")
        self.assertTrue(r["reset"])
        self.assertEqual(r["name"], new_log.name)
        self.assertEqual(r["data"], "new A\nnew B\n")
        self.assertEqual(r["offset"], new_log.stat().st_size)

    def test_bad_query_values_are_clamped(self):
        self.log.write_bytes(b"hello\n")
        r = read_log_stream_query("offset=abc&tail=nope")
        self.assertTrue(r["ok"])
        self.assertIn("hello", r["data"])
        r2 = read_log_stream_query("offset=-5&tail=99999999")
        self.assertTrue(r2["reset"])
        self.assertLessEqual(len(r2["data"].encode("utf-8")), max(LOG_TAIL_DEFAULT_BYTES, 6))


if __name__ == "__main__":
    unittest.main(verbosity=2)
