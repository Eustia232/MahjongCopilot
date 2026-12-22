"""Automatic MAKA rating screenshot after a completed game frees the browser.

MAKA is a canvas UI inside the game client, so there is no stable DOM selector
or documented RPC in the bundled protocol.  This worker reuses the same
persistent Edge profile in hardware new-headless mode, opens 牌谱 → newest
record → MAKA → 开始分析, and saves the resulting rating screen as a PNG.
It deliberately does not guess a grade: screenshots are evidence for review.

Daily quota is consumed only when 开始分析 is clicked.  A local date/count guard
is kept as a safety ceiling; it cannot see analyses the user performs manually.
"""

from __future__ import annotations

import json
import os
import queue
import re
import tempfile
import threading
import time
from pathlib import Path

from common.log_helper import LOGGER


SCHEMA = "mjc.maka_rating.v1"
VIEWPORT = {"width": 1280, "height": 720}
# Coordinates established against the current game client at 1280x720.
NAV_REPLAY = (936, 665)
LATEST_ROW_MAKA = (1032, 159)
REPORT_PRIMARY_BUTTON = (624, 490)


class MakaRatingWorker(threading.Thread):
    """One-at-a-time background screenshot worker with a daily local ceiling."""

    def __init__(
        self,
        profile_dir: str | os.PathLike,
        output_dir: str | os.PathLike,
        browser_running,
        stop_event: threading.Event | None = None,
        enabled=lambda: True,
        daily_limit: int = 10,
    ):
        super().__init__(name="MakaRatingWorker", daemon=True)
        self.profile_dir = str(profile_dir)
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.browser_running = browser_running
        self.stop_event = stop_event or threading.Event()
        self.enabled = enabled
        self.daily_limit = max(0, int(daily_limit))
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._pending_id: str | None = None
        self._pending_context: dict = {}
        self._seen_ids: set[str] = set()
        self._usage_path = self.output_dir / "usage.json"
        self._usage = self._load_usage()
        self._latest = self._load_latest()

    # --------------------------------------------------------------- persistence
    def _load_usage(self) -> dict:
        today = time.strftime("%Y-%m-%d")
        try:
            data = json.loads(self._usage_path.read_text(encoding="utf-8"))
            if data.get("date") == today:
                return {"date": today, "used": int(data.get("used", 0))}
        except Exception:  # pylint: disable=broad-except
            pass
        return {"date": today, "used": 0}

    def _save_usage(self):
        self._atomic_json(self._usage_path, self._usage)

    def _load_latest(self):
        try:
            data = json.loads((self.output_dir / "latest.json").read_text(encoding="utf-8"))
            return data if isinstance(data, dict) and data.get("schema") == SCHEMA else None
        except Exception:  # pylint: disable=broad-except
            return None

    @staticmethod
    def _atomic_json(path: Path, data: dict):
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _daily_snapshot(self) -> dict:
        today = time.strftime("%Y-%m-%d")
        if self._usage.get("date") != today:
            self._usage = {"date": today, "used": 0}
        used = int(self._usage.get("used", 0))
        return {"date": today, "used": used, "remaining_local": max(0, self.daily_limit - used)}

    # --------------------------------------------------------------------- queue
    def enqueue(self, result_id: str, context: dict | None = None):
        """Queue newest completed game plus model/tier/settlement context."""
        with self._lock:
            if not result_id or result_id in self._seen_ids:
                return False
            self._pending_id = result_id
            self._pending_context = dict(context or {})
            self._seen_ids.add(result_id)
        self._wake.set()
        return True

    def _take_pending(self) -> tuple[str | None, dict]:
        with self._lock:
            result_id = self._pending_id
            context = dict(self._pending_context)
            self._pending_id = None
            self._pending_context = {}
            return result_id, context

    def run(self):
        while not self.stop_event.is_set():
            if not self._wake.wait(0.25):
                continue
            self._wake.clear()
            # Let a quick-stop/scheduled shutdown finish and release profile locks.
            while not self.stop_event.is_set() and self.browser_running():
                time.sleep(0.25)
            if self.stop_event.is_set():
                break
            time.sleep(0.6)
            result_id, context = self._take_pending()
            if not result_id:
                continue
            if not self.enabled():
                self._latest = self._write_result(
                    result_id, status="disabled", context=context)
                continue
            with self._lock:
                quota = self._daily_snapshot()
            if quota["used"] >= self.daily_limit:
                self._latest = self._write_result(
                    result_id, status="daily_limit_reached", quota=quota,
                    context=context)
                continue
            try:
                record = self._capture_with_playwright(result_id, context)
            except Exception as exc:  # pylint: disable=broad-except
                record = self._write_result(
                    result_id, status="error", context=context,
                    error=f"{type(exc).__name__}: {exc}",
                )
            self._latest = record
            LOGGER.info("MAKA auto rating %s: %s", result_id, record.get("status"))

    # ------------------------------------------------------------------ capture
    def _find_browser(self):
        try:
            from game.browser import GameBrowser
            return GameBrowser._find_hardware_browser()
        except Exception:  # pylint: disable=broad-except
            return None

    def _usage_click(self):
        """Reserve/record one analysis click; caller holds the lock."""
        quota = self._daily_snapshot()
        if quota["used"] >= self.daily_limit:
            return None
        self._usage["used"] = quota["used"] + 1
        self._save_usage()
        return {"date": self._usage["date"], "used": self._usage["used"],
                "remaining_local": max(0, self.daily_limit - self._usage["used"])}

    @staticmethod
    def _artifact_stem(result_id: str, context: dict | None = None) -> str:
        """AI-evaluation-friendly filename with model, tier and settlement."""
        context = context or {}
        completed = context.get("completed_at")
        try:
            stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(float(completed)))
        except (TypeError, ValueError, OverflowError, OSError):
            stamp = time.strftime("%Y%m%d-%H%M%S")
        raw_model = str(context.get("model_file") or "unknown-model")
        model = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(raw_model).stem).strip("-_.")[:42] or "unknown-model"
        if context.get("ai_randomize_enabled") is False:
            ai_tag = "dumb-off"
        else:
            level = context.get("ai_randomize_level")
            ai_tag = f"dumb-L{level}" if isinstance(level, int) and not isinstance(level, bool) else "dumb-Lx"
        rank = context.get("rank")
        rank_tag = f"rank{rank}" if isinstance(rank, int) and not isinstance(rank, bool) else "rankx"
        score = context.get("final_score")
        score_tag = f"{score}pt" if isinstance(score, int) and not isinstance(score, bool) else "scorex"
        delta = context.get("rank_pt_delta")
        pt_tag = f"pt{delta:+d}" if isinstance(delta, int) and not isinstance(delta, bool) else "ptx"
        short_id = re.sub(r"[^A-Za-z0-9]+", "", result_id)[-8:] or "result"
        return f"maka_{stamp}_{model}_{ai_tag}_{rank_tag}_{score_tag}_{pt_tag}_{short_id}"

    def _capture_with_playwright(self, result_id: str, context: dict | None = None) -> dict:
        from playwright.sync_api import sync_playwright

        executable = self._find_browser()
        if not executable:
            return self._write_result(
                result_id, status="unsupported", context=context,
                error="no installed Edge/Chrome")
        args = [
            "--headless=new", "--no-sandbox", "--ignore-certificate-errors",
            "--enable-gpu", "--ignore-gpu-blocklist", "--use-angle=d3d11",
            "--disable-background-timer-throttling", "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding", "--no-first-run",
            "--disable-features=msEdgeFirstRunExperience",
        ]
        debug_dir = self.output_dir / "stages"
        debug_dir.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as playwright:
            browser_context = playwright.chromium.launch_persistent_context(
                self.profile_dir,
                headless=False,
                executable_path=executable,
                viewport=VIEWPORT,
                ignore_https_errors=True,
                args=args,
            )
            page = browser_context.pages[0] if browser_context.pages else browser_context.new_page()
            try:
                page.goto("https://game.maj-soul.com/1/", wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(28000)
                page.mouse.click(*NAV_REPLAY)
                page.wait_for_timeout(4500)
                page.mouse.click(*LATEST_ROW_MAKA)
                page.wait_for_timeout(6500)
                # This PNG also documents the quota counter before consuming one.
                page.screenshot(path=str(debug_dir / f"{result_id}_before.png"), timeout=15000)
                with self._lock:
                    quota = self._usage_click()
                if quota is None:
                    record = self._write_result(
                        result_id, status="daily_limit_reached", context=context)
                    return record
                # Increment before clicking: the click itself consumes server quota.
                page.mouse.click(*REPORT_PRIMARY_BUTTON)
                page.wait_for_timeout(22000)
                png_path = self.output_dir / (
                    self._artifact_stem(result_id, context) + ".png")
                page.screenshot(path=str(png_path), timeout=15000)
            finally:
                try:
                    browser_context.close()
                except Exception:  # pylint: disable=broad-except
                    pass
        png = png_path.read_bytes()
        return self._write_result(
            result_id,
            status="screenshot_saved",
            quota=quota,
            context=context or {},
            screenshot_file=str(png_path),
            screenshot_bytes=len(png),
        )

    def _write_result(
        self, result_id: str, *, status: str, **extra,
    ) -> dict:
        with self._lock:
            quota = extra.pop("quota", self._daily_snapshot())
            record = {
                "schema": SCHEMA,
                "result_id": result_id,
                "captured_at": time.time(),
                "status": status,
                "grade": None,
                "rating_text": None,
                "note": "MAKA rating screenshot saved; grade is intentionally not guessed by OCR.",
                "quota": quota,
                **extra,
            }
            sidecar = None
            screenshot_file = record.get("screenshot_file")
            if screenshot_file:
                sidecar_path = Path(screenshot_file).with_suffix(".json")
                record["sidecar_file"] = str(sidecar_path)
                sidecar = sidecar_path
            self._atomic_json(self.output_dir / "latest.json", record)
            if sidecar is not None:
                self._atomic_json(sidecar, record)
            with (self.output_dir / "history.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            return record

    def get_latest_summary(self):
        with self._lock:
            latest = json.loads(json.dumps(self._latest)) if self._latest else None
            quota = self._daily_snapshot()
        if latest is not None:
            latest["quota"] = quota
        return {
            "latest": latest,
            "today": quota,
            "enabled": bool(self.enabled()),
            "daily_limit": self.daily_limit,
        }
