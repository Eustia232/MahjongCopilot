"""Flexible daily auto-play schedules for MahjongCopilot.

The schedule is a list of independent daily plans.  Every plan has its own
start clock time, optional weekdays and its own stop rule:

* ``games``    -- play N completed games, then stop;
* ``duration`` -- play for N minutes, then stop (optionally draining the game
                  in progress first);
* ``until``    -- stop at an absolute local clock time, optionally crossing
                  midnight.

The module is UI-independent: the Web UI edits ``schedule_plans`` through the
normal settings API and reads ``SchedulerService.get_status()`` for display.
The service also keeps the entry watchdog, diagnostics and event log that are
used when a browser gets stuck on a lobby popup.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
from collections import deque
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

from common.log_helper import LOGGER
from common import utils


# ---------------------------------------------------------------------------
# Public constants
# ---------------------------------------------------------------------------
PHASE_OFF = "off"
PHASE_STARTING = "starting"
PHASE_ON = "on"
PHASE_WAITING = "waiting_entry"
PHASE_DRAINING = "draining"
PHASE_ERROR = "error"

PHASE_LABELS = {
    PHASE_OFF: "待机",
    PHASE_STARTING: "启动中",
    PHASE_ON: "托管中",
    PHASE_WAITING: "等待进入",
    PHASE_DRAINING: "等待本局结束",
    PHASE_ERROR: "异常",
}

PLAN_GAMES = "games"
PLAN_DURATION = "duration"
PLAN_UNTIL = "until"
PLAN_MODES = (PLAN_GAMES, PLAN_DURATION, PLAN_UNTIL)

ALL_DAYS = (0, 1, 2, 3, 4, 5, 6)  # Monday=0 ... Sunday=6 (datetime.weekday)
WEEKDAY_LABELS = ("一", "二", "三", "四", "五", "六", "日")

MAX_PLANS = 24
MAX_GAMES = 999
MAX_DURATION_MINUTES = 24 * 60
CATCH_UP_WINDOW_S = 300.0  # launch a just-triggered plan if we wake within 5 min

_PLAN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class PlanValidationError(ValueError):
    """Raised when a schedule plan is malformed."""


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------
def valid_hhmm(value: Any) -> bool:
    """Return True if *value* is a strict 24h ``HH:MM`` string."""
    if not isinstance(value, str) or len(value) != 5 or value[2] != ":":
        return False
    hh, mm = value[:2], value[3:]
    if not (hh.isdigit() and mm.isdigit()):
        return False
    return 0 <= int(hh) <= 23 and 0 <= int(mm) <= 59


def parse_hhmm(value: Any) -> Optional[clock_time]:
    if not valid_hhmm(value):
        return None
    return clock_time(hour=int(value[:2]), minute=int(value[3:]))


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _err(label: str, message: str) -> str:
    return f"{label}：{message}" if label else message


def _normalize_days(raw: Any, label: str = "") -> list[int]:
    if raw is None:
        return list(ALL_DAYS)
    if not isinstance(raw, (list, tuple)) or not raw:
        raise PlanValidationError(_err(label, "重复日期不能为空"))
    days: set[int] = set()
    for item in raw:
        if not _is_int(item) or not 0 <= item <= 6:
            raise PlanValidationError(_err(label, "重复日期格式无效"))
        days.add(item)
    return sorted(days)


def normalize_plan(raw: Any, label: str = "") -> dict[str, Any]:
    """Validate one plan and return its canonical dictionary form.

    Only fields relevant to the chosen mode are kept, which keeps the saved
    settings tidy and makes change detection reliable.
    """
    if not isinstance(raw, dict):
        raise PlanValidationError(_err(label, "计划格式无效"))

    plan_id = raw.get("id")
    if plan_id is None or plan_id == "":
        plan_id = "p_" + secrets.token_hex(4)
    if not isinstance(plan_id, str) or not _PLAN_ID_RE.match(plan_id.strip()):
        raise PlanValidationError(_err(label, "计划标识无效"))
    plan_id = plan_id.strip()

    start = raw.get("time")
    if not isinstance(start, str):
        raise PlanValidationError(_err(label, "开始时间格式应为 HH:MM"))
    start = start.strip()
    if not valid_hhmm(start):
        raise PlanValidationError(_err(label, "开始时间格式应为 HH:MM"))

    mode = raw.get("mode")
    if mode not in PLAN_MODES:
        raise PlanValidationError(_err(label, "未知的结束条件"))

    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise PlanValidationError(_err(label, "启用状态格式无效"))

    days = _normalize_days(raw.get("days", list(ALL_DAYS)), label)

    finish_raw = raw.get("finish_game", True)
    if not isinstance(finish_raw, bool):
        raise PlanValidationError(_err(label, "到点处理方式格式无效"))

    plan: dict[str, Any] = {"id": plan_id, "time": start, "mode": mode}

    if mode == PLAN_GAMES:
        games = raw.get("games")
        if not _is_int(games) or not 1 <= games <= MAX_GAMES:
            raise PlanValidationError(_err(label, f"打满局数必须是 1–{MAX_GAMES} 的整数"))
        plan["games"] = games
        plan["finish_game"] = True  # always stop after the Nth completed game
    elif mode == PLAN_DURATION:
        minutes = raw.get("duration_minutes")
        if not _is_int(minutes) or not 1 <= minutes <= MAX_DURATION_MINUTES:
            raise PlanValidationError(
                _err(label, f"时长必须是 1–{MAX_DURATION_MINUTES} 分钟的整数")
            )
        plan["duration_minutes"] = minutes
        plan["finish_game"] = finish_raw
    else:  # PLAN_UNTIL
        end = raw.get("end_time")
        if not isinstance(end, str):
            raise PlanValidationError(_err(label, "结束时间格式应为 HH:MM"))
        end = end.strip()
        if not valid_hhmm(end):
            raise PlanValidationError(_err(label, "结束时间格式应为 HH:MM"))
        if end == start:
            raise PlanValidationError(_err(label, "结束时间不能与开始时间相同"))
        plan["end_time"] = end
        plan["finish_game"] = finish_raw

    plan["days"] = days
    plan["enabled"] = enabled

    # Optional per-plan execution profile overrides.  Absent/empty means
    # "follow the manual/default setting"; only explicit values are persisted.
    for key in ("headless_mode", "hardware_headless", "auto_maka_rating"):
        if key in raw and raw[key] not in (None, ""):
            if not isinstance(raw[key], bool):
                raise PlanValidationError(_err(label, f"{key} 格式无效"))
            plan[key] = raw[key]
    for key in ("model_file", "model_file_3p"):
        if key in raw and raw[key] not in (None, ""):
            value = raw[key]
            if not isinstance(value, str):
                raise PlanValidationError(_err(label, f"{key} 格式无效"))
            name = value.strip()
            if (not name or "/" in name or "\\" in name or Path(name).name != name
                    or name in (".", "..")):
                raise PlanValidationError(_err(label, f"{key} 必须是本地模型文件名"))
            plan[key] = name
    if "ai_randomize_level" in raw and raw["ai_randomize_level"] not in (None, ""):
        level = raw["ai_randomize_level"]
        if not _is_int(level) or not 0 <= level <= 5:
            raise PlanValidationError(_err(label, "AI 变笨档位必须是 0–5 的整数"))
        plan["ai_randomize_level"] = level
    return plan


def validate_plans(raw_plans: Any) -> list[str]:
    """Return a list of human-readable validation errors (empty == valid)."""
    if not isinstance(raw_plans, list):
        return ["计划列表格式无效"]
    if len(raw_plans) > MAX_PLANS:
        return [f"计划数量不能超过 {MAX_PLANS} 个"]

    errors: list[str] = []
    normalized: list[tuple[int, dict[str, Any]]] = []
    for idx, raw in enumerate(raw_plans):
        label = f"计划 {idx + 1}"
        try:
            normalized.append((idx, normalize_plan(raw, label=label)))
        except PlanValidationError as exc:
            errors.append(str(exc))

    seen_ids: dict[str, int] = {}
    for idx, plan in normalized:
        first = seen_ids.get(plan["id"])
        if first is not None:
            errors.append(f"计划 {idx + 1} 与计划 {first + 1} 的标识重复")
        else:
            seen_ids[plan["id"]] = idx

    for a, (idx_a, plan_a) in enumerate(normalized):
        if not plan_a["enabled"]:
            continue
        for idx_b, plan_b in normalized[a + 1:]:
            if not plan_b["enabled"]:
                continue
            if plan_a["time"] != plan_b["time"]:
                continue
            if set(plan_a["days"]).intersection(plan_b["days"]):
                errors.append(
                    f"计划 {idx_a + 1} 与计划 {idx_b + 1} 的开始时间重复（{plan_a['time']}）"
                )
    return errors


def normalize_plans(raw_plans: Any) -> list[dict[str, Any]]:
    """Validate and canonicalize a whole plan list, raising on any error."""
    if not isinstance(raw_plans, list):
        raise PlanValidationError("计划列表格式无效")
    errors = validate_plans(raw_plans)
    if errors:
        raise PlanValidationError("；".join(errors))
    return [normalize_plan(raw) for raw in raw_plans]


# ---------------------------------------------------------------------------
# Human-readable plan text
# ---------------------------------------------------------------------------
def format_duration(minutes: Any) -> str:
    total = max(0, int(minutes or 0))
    hours, mins = divmod(total, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours} 小时")
    if mins:
        parts.append(f"{mins} 分钟")
    return " ".join(parts) if parts else "0 分钟"


def _until_crosses_midnight(plan: dict[str, Any]) -> bool:
    return str(plan.get("end_time", "")) <= str(plan.get("time", ""))


def plan_short_text(plan: dict[str, Any]) -> str:
    mode = plan.get("mode")
    if mode == PLAN_GAMES:
        return f"打 {plan.get('games', 0)} 局"
    if mode == PLAN_DURATION:
        return f"玩 {format_duration(plan.get('duration_minutes', 0))}"
    if mode == PLAN_UNTIL:
        return f"到{'次日 ' if _until_crosses_midnight(plan) else ' '}{plan.get('end_time', '--:--')}"
    return ""


def plan_rule_text(plan: dict[str, Any]) -> str:
    mode = plan.get("mode")
    if mode == PLAN_GAMES:
        return f"打满 {plan.get('games', 0)} 局后结束"
    if mode == PLAN_DURATION:
        return f"玩满 {format_duration(plan.get('duration_minutes', 0))}后结束"
    if mode == PLAN_UNTIL:
        return f"打到{'次日 ' if _until_crosses_midnight(plan) else ' '}{plan.get('end_time', '--:--')} 结束"
    return ""


def plan_exec_text(plan: dict[str, Any]) -> str:
    """Human-readable summary of optional execution-profile overrides."""
    parts: list[str] = []
    if "headless_mode" in plan:
        parts.append("无头:" + ("开" if plan["headless_mode"] else "关"))
    if "hardware_headless" in plan:
        parts.append("硬件无头:" + ("开" if plan["hardware_headless"] else "关"))
    if "model_file" in plan:
        parts.append("4P模型:" + str(plan["model_file"]))
    if "model_file_3p" in plan:
        parts.append("3P模型:" + str(plan["model_file_3p"]))
    if "ai_randomize_level" in plan:
        level = int(plan["ai_randomize_level"])
        parts.append("变笨:" + ("关" if level == 0 else str(level)))
    if "auto_maka_rating" in plan:
        parts.append("MAKA:" + ("开" if plan["auto_maka_rating"] else "关"))
    return " · ".join(parts)


def plan_days_text(days: Any) -> str:
    values = sorted(int(d) for d in (days or []))
    if values == list(ALL_DAYS):
        return "每天"
    if values == [0, 1, 2, 3, 4]:
        return "工作日"
    if values == [5, 6]:
        return "周末"
    return "周" + "、".join(WEEKDAY_LABELS[d] for d in values if 0 <= d <= 6)


# ---------------------------------------------------------------------------
# Occurrence + deadline arithmetic (local wall clock, timezone of ``now``)
# ---------------------------------------------------------------------------
def _at(now: datetime, day, hhmm: str) -> datetime:
    parsed = parse_hhmm(hhmm)
    assert parsed is not None
    return datetime.combine(day, parsed, tzinfo=now.tzinfo)


def plan_latest_occurrence(plan: dict[str, Any], now: datetime) -> Optional[datetime]:
    """Latest scheduled start of *plan* at or before *now*."""
    days = set(plan.get("days") or ())
    start = plan.get("time")
    if not days or not valid_hhmm(start):
        return None
    for offset in range(0, 8):
        day = now.date() - timedelta(days=offset)
        if day.weekday() not in days:
            continue
        candidate = _at(now, day, start)
        if candidate <= now:
            return candidate
    return None


def plan_next_occurrence(plan: dict[str, Any], now: datetime, inclusive: bool = False) -> Optional[datetime]:
    """Earliest scheduled start of *plan* after *now* (or at *now* if inclusive)."""
    days = set(plan.get("days") or ())
    start = plan.get("time")
    if not days or not valid_hhmm(start):
        return None
    for offset in range(0, 8):
        day = now.date() + timedelta(days=offset)
        if day.weekday() not in days:
            continue
        candidate = _at(now, day, start)
        if candidate > now or (inclusive and candidate == now):
            return candidate
    return None


def plan_deadline(plan: dict[str, Any], occurrence: datetime, started_at: datetime) -> Optional[datetime]:
    """Return the wall-clock deadline for time-bounded plans (None for games)."""
    mode = plan.get("mode")
    if mode == PLAN_DURATION:
        return started_at + timedelta(minutes=int(plan.get("duration_minutes", 0)))
    if mode == PLAN_UNTIL:
        end_t = parse_hhmm(plan.get("end_time"))
        if end_t is None:
            return None
        end_dt = datetime.combine(occurrence.date(), end_t, tzinfo=occurrence.tzinfo)
        if end_dt <= occurrence:
            end_dt += timedelta(days=1)
        return end_dt
    return None


def _fmt_dt(dt: Optional[datetime]) -> str:
    return dt.strftime("%m-%d %H:%M") if dt else "--"


def _fmt_remain(dt: Optional[datetime], now: datetime) -> str:
    if not dt:
        return ""
    sec = int(max(0, (dt - now).total_seconds()))
    hours, rem = divmod(sec, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h{mins:02d}m"
    if mins > 0:
        return f"{mins}m"
    return f"{secs}s"


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat(timespec="seconds") if dt else None


def _exc_str(exc: Any) -> Optional[str]:
    if exc is None:
        return None
    try:
        return f"{type(exc).__name__}: {exc}"
    except Exception:  # pylint: disable=broad-except
        return str(exc)


# ---------------------------------------------------------------------------
# Background scheduler service
# ---------------------------------------------------------------------------
class SchedulerService:
    """Background service implementing per-plan start/stop + entry watchdog."""

    TICK_INTERVAL = 0.5
    ENTRY_TIMEOUT_S = 60.0
    RETRY_BACKOFFS_S = (15.0, 30.0, 60.0)
    DIAG_PERIODIC_INTERVAL_S = 900.0
    DIAG_HISTORY_KEEP = 40
    CATCH_UP_WINDOW_S = CATCH_UP_WINDOW_S

    def __init__(self, bm: Any, setting: Any, clock: Optional[Callable[[], datetime]] = None) -> None:
        self.bm = bm
        self.st = setting
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now().astimezone())
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._state_lock = threading.RLock()
        self._events: deque[dict] = deque(maxlen=300)
        self._seen_occurrences: dict[str, str] = {}
        self._initialized = False
        self._last_config_error: Optional[tuple] = None
        self._reset_runtime()

    # ------------------------------------------------------------------ runtime
    def _reset_runtime(self) -> None:
        self._phase = PHASE_OFF
        self._session_active = False
        self._active_plan_id: Optional[str] = None
        self._active_plan: Optional[dict[str, Any]] = None
        self._active_plan_index: Optional[int] = None
        self._active_occurrence: Optional[datetime] = None
        self._session_started_at: Optional[datetime] = None
        self._games_done = 0
        self._entry_retries = 0
        self._next_retry_at: Optional[datetime] = None
        self._last_progress_at: Optional[datetime] = None
        self._prev_in_game = False
        self._last_diag_at: Optional[datetime] = None
        self._last_diag_reason: Optional[str] = None
        self._last_stop_reason: Optional[str] = None
        self._last_result: Optional[dict[str, Any]] = None
        self._error_msg: Optional[str] = None
        self._error_kind: Optional[str] = None
        self._entry_actions_started = False
        self._recovery_count = 0
        self._last_recovery_action: Optional[str] = None
        self._last_transition = ""

    # ----------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="SchedulerThread", daemon=True)
        self._thread.start()

    def stop(self, join_thread: bool = True) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if join_thread and self._thread:
            self._thread.join(timeout=3.0)
        self._thread = None

    def notify(self) -> None:
        """Wake the service early (after a settings change or game event)."""
        self._wake_event.set()

    # ------------------------------------------------- runtime profile hooks
    def _start_browser_for_session(self) -> None:
        """Start browser in scheduler context (compatible with light doubles)."""
        start = getattr(self.bm, "start_browser", None)
        if not callable(start):
            return
        try:
            start(source="scheduler")
        except TypeError:
            # Lightweight fakes/tests define start_browser() without kwargs.
            start()

    def _apply_plan_runtime(self, plan: dict[str, Any]) -> None:
        apply = getattr(self.bm, "apply_schedule_runtime", None)
        if callable(apply):
            try:
                apply(plan)
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.warning("Scheduler apply runtime overrides failed: %s", exc)

    def _clear_plan_runtime(self, reason: str) -> None:
        clear = getattr(self.bm, "clear_schedule_runtime", None)
        if callable(clear):
            try:
                clear(reason)
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.warning("Scheduler clear runtime overrides failed: %s", exc)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._tick(self._clock())
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.error("Scheduler tick error: %s", exc, exc_info=True)
            self._wake_event.wait(self.TICK_INTERVAL)
            self._wake_event.clear()

    # ----------------------------------------------------------------- logging
    def _log_root(self) -> Path:
        try:
            return Path(utils.sub_folder(utils.Folder.LOG))
        except Exception:  # pylint: disable=broad-except
            return Path("log")

    def _log_event(self, kind: str, **fields: Any) -> None:
        rec: dict[str, Any] = {"ts": self._clock().isoformat(timespec="seconds"), "kind": kind}
        rec.update(fields)
        with self._state_lock:
            self._events.append(rec)
            try:
                path = self._log_root() / "scheduler_events.jsonl"
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.debug("Failed to write scheduler event log: %s", exc)
        try:
            brief = json.dumps(fields, ensure_ascii=False, default=str)
            if len(brief) > 350:
                brief = brief[:350] + "…"
            LOGGER.info("[scheduler] %s %s", kind, brief)
        except Exception:  # pylint: disable=broad-except
            pass

    def _set_phase(self, new_phase: str, reason: str) -> None:
        if new_phase == self._phase:
            return
        old = self._phase
        self._phase = new_phase
        self._last_transition = f"{old}->{new_phase} ({reason})"
        self._log_event("transition", old=old, new=new_phase, reason=reason)

    # ----------------------------------------------------------------- main tick
    def _tick(self, now: datetime) -> None:
        with self._state_lock:
            self._tick_locked(now)

    def _collect_fresh_occurrences(
        self, now: datetime, plans: list[dict[str, Any]]
    ) -> list[tuple[dict[str, Any], datetime]]:
        """Track each plan's current occurrence and return the ones due now.

        Occurrences are remembered even while the master switch or the plan is
        disabled, so re-enabling later never unexpectedly fires a stale plan.
        A small catch-up window covers process restarts and brief sleep/wake.
        """
        fresh: list[tuple[dict[str, Any], datetime]] = []
        for plan in plans:
            occurrence = plan_latest_occurrence(plan, now)
            if occurrence is None:
                continue
            key = occurrence.isoformat(timespec="seconds")
            if self._seen_occurrences.get(plan["id"]) == key:
                continue
            self._seen_occurrences[plan["id"]] = key
            if not plan["enabled"]:
                continue
            age = (now - occurrence).total_seconds()
            if age < 0 or age > self.CATCH_UP_WINDOW_S:
                continue
            fresh.append((plan, occurrence))
        fresh.sort(key=lambda item: item[1])
        return fresh

    def _tick_locked(self, now: datetime) -> None:
        enabled = bool(getattr(self.st, "schedule_enabled", False))
        raw_plans = getattr(self.st, "schedule_plans", [])
        errors = validate_plans(raw_plans)
        plans = [] if errors else normalize_plans(raw_plans)
        self._initialized = True

        fresh = self._collect_fresh_occurrences(now, plans)

        if not enabled:
            self._last_config_error = None
            self._handle_disabled(now)
            return

        if errors:
            err_tuple = tuple(errors)
            if self._last_config_error != err_tuple:
                self._log_event("config_invalid", errors=errors)
                self._last_config_error = err_tuple
            if self._session_active or self._active_plan_id:
                self._release_session("config_invalid")
            self._error_msg = "定时配置无效: " + "；".join(errors)
            self._error_kind = "config"
            if self._phase != PHASE_ERROR:
                self._set_phase(PHASE_ERROR, "invalid_config")
            return
        self._last_config_error = None

        if self._phase == PHASE_ERROR and not self._session_active and self._error_kind == "config":
            self._error_msg = None
            self._error_kind = None
            self._phase = PHASE_OFF
            self._last_transition = "->off (config_fixed)"

        # A new occurrence always opens its own fresh session.  If an older
        # session is still playing or draining, the new plan takes over and
        # cancels any deferred browser shutdown.
        if fresh:
            if len(fresh) > 1:
                self._log_event(
                    "missed_triggers_coalesced",
                    count=len(fresh),
                    chosen=fresh[-1][0]["id"],
                    occurrences=[occ.isoformat(timespec="seconds") for _, occ in fresh],
                )
            plan, occurrence = fresh[-1]
            idx = next((i for i, p in enumerate(plans) if p["id"] == plan["id"]), 0)
            self._begin_session(now, plan, idx, occurrence, supersedes=self._session_active)
            return

        if not self._session_active:
            if self._phase in (PHASE_STARTING, PHASE_ON, PHASE_WAITING, PHASE_DRAINING):
                self._phase = PHASE_OFF
            return

        plan = next((p for p in plans if p["id"] == self._active_plan_id), None)
        if plan is None or not plan["enabled"]:
            self._release_session("plan_disabled_or_removed")
            return

        # Keep the live definition so editing e.g. the target games mid-session
        # takes effect without restarting the browser.
        self._active_plan = plan
        self._active_plan_index = plans.index(plan)

        if self._phase == PHASE_DRAINING:
            self._check_drain_done(now)
            return
        self._service_active_session(now, plan)

    # ----------------------------------------------------------------- actions
    def _handle_disabled(self, now: datetime) -> None:
        had_state = bool(self._session_active or self._active_plan_id or self._phase != PHASE_OFF)
        if had_state:
            self._clear_plan_runtime("disabled")
        if getattr(self.bm, "pending_browser_shutdown", False):
            try:
                self.bm.cancel_browser_shutdown()
                self._log_event("schedule_disabled_cancel_drain")
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.debug("cancel pending shutdown failed: %s", exc)
        if had_state:
            self._log_event("schedule_disabled", previous_phase=self._phase,
                            active_plan_id=self._active_plan_id)
        try:
            self.bm.release_session_forces("scheduler")
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.debug("release scheduler forces on disable failed: %s", exc)
        self._session_active = False
        self._active_plan_id = None
        self._active_plan = None
        self._active_plan_index = None
        self._active_occurrence = None
        self._entry_retries = 0
        self._next_retry_at = None
        self._error_msg = None
        self._error_kind = None
        self._recovery_count = 0
        self._last_recovery_action = None
        if self._phase != PHASE_OFF:
            self._phase = PHASE_OFF
            self._last_transition = "->off (disabled)"

    def _release_session(self, reason: str) -> None:
        """Stop scheduling control without touching the user's manual run."""
        self._clear_plan_runtime(reason)
        pending_cancelled = False
        if getattr(self.bm, "pending_browser_shutdown", False):
            try:
                self.bm.cancel_browser_shutdown()
                pending_cancelled = True
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.debug("cancel pending shutdown on release failed: %s", exc)
        self._log_event("session_released", reason=reason, plan_id=self._active_plan_id,
                        pending_cancelled=pending_cancelled)
        try:
            self.bm.release_session_forces("scheduler")
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.debug("release scheduler forces failed: %s", exc)
        self._session_active = False
        self._active_plan_id = None
        self._active_plan = None
        self._active_plan_index = None
        self._active_occurrence = None
        self._next_retry_at = None
        self._entry_retries = 0
        self._error_msg = None
        self._error_kind = None
        self._recovery_count = 0
        self._last_recovery_action = None
        if self._phase != PHASE_OFF:
            self._phase = PHASE_OFF
            self._last_transition = f"->off ({reason})"

    def _begin_session(
        self,
        now: datetime,
        plan: dict[str, Any],
        idx: int,
        occurrence: datetime,
        supersedes: bool = False,
    ) -> None:
        if supersedes:
            self._log_event(
                "session_superseded",
                old_plan_id=self._active_plan_id,
                new_plan_id=plan["id"],
                old_games_done=self._games_done,
            )
        self._session_active = True
        self._active_plan_id = plan["id"]
        self._active_plan = dict(plan)
        self._active_plan_index = idx
        self._active_occurrence = occurrence
        self._apply_plan_runtime(plan)
        self._session_started_at = now
        self._games_done = 0
        self._entry_retries = 0
        self._next_retry_at = None
        self._last_progress_at = now
        self._last_diag_at = None
        self._last_diag_reason = None
        self._last_stop_reason = None
        self._error_msg = None
        self._error_kind = None
        self._entry_actions_started = False
        self._recovery_count = 0
        self._last_recovery_action = None
        try:
            self._prev_in_game = bool(self.bm.is_in_game())
        except Exception:  # pylint: disable=broad-except
            self._prev_in_game = False
        self._log_event(
            "session_start",
            plan_id=plan["id"],
            plan_index=idx + 1,
            plan_time=plan["time"],
            mode=plan["mode"],
            rule=plan_rule_text(plan),
            occurrence=_iso(occurrence),
            supersedes=bool(supersedes),
        )
        try:
            self.bm.cancel_browser_shutdown()
        except Exception:  # pylint: disable=broad-except
            pass
        if self._core_ready():
            self._entry_actions_started = True
            self._start_or_enable()
        else:
            self._log_event("waiting_core_ready")
        try:
            in_game = bool(self.bm.is_in_game())
        except Exception:  # pylint: disable=broad-except
            in_game = False
        self._set_phase(PHASE_ON if in_game else PHASE_STARTING, "session_start")

    def _start_or_enable(self) -> None:
        """Ensure browser runs; hard-bind automation/auto-join for this plan.

        Runtime force flags are owned by :class:`BotManager`; the saved
        ``enable_automation`` and ``auto_join_game`` settings are not read or
        written, so their UI toggle state never changes.
        """
        try:
            self.bm.acquire_session_forces("scheduler")
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.error("Scheduler acquire_session_forces failed: %s", exc, exc_info=True)
        try:
            if not self.bm.browser.is_running():
                self._start_browser_for_session()
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.error("Scheduler start_browser failed: %s", exc, exc_info=True)
            self._error_msg = f"启动浏览器失败: {exc}"

    def _core_ready(self) -> bool:
        """True once BotManager has started MITM and created the local bot."""
        bm = self.bm
        mitm = getattr(bm, "mitm_server", None)
        if mitm is not None:
            try:
                if not mitm.is_running():
                    return False
            except Exception:  # pylint: disable=broad-except
                return False
            if getattr(bm, "bot", None) is None or bool(getattr(bm, "is_loading_bot", False)):
                return False
        return True

    def _session_deadline(self, plan: Optional[dict[str, Any]]) -> Optional[datetime]:
        if plan is None or self._active_occurrence is None or self._session_started_at is None:
            return None
        return plan_deadline(plan, self._active_occurrence, self._session_started_at)

    def _service_active_session(self, now: datetime, plan: dict[str, Any]) -> None:
        bm = self.bm
        # Wait until BotManager has MITM + bot ready before launching actions.
        if not self._entry_actions_started:
            if not self._core_ready():
                return
            self._entry_actions_started = True
            self._last_progress_at = now
            self._log_event("core_ready_start")
            self._start_or_enable()
            try:
                in_game = bool(bm.is_in_game())
            except Exception:  # pylint: disable=broad-except
                in_game = False
            if in_game:
                self._set_phase(PHASE_ON, "already_in_game")
            return

        mode = plan["mode"]
        if mode == PLAN_GAMES:
            if self._games_done >= int(plan["games"]):
                self._stop_session(now, plan, reason="games_done")
                return
        else:
            deadline = self._session_deadline(plan)
            if deadline is not None and now >= deadline:
                reason = "duration_reached" if mode == PLAN_DURATION else "until_reached"
                self._stop_session(now, plan, reason=reason)
                return

        # ---- entry / progress watchdog -----------------------------------
        try:
            in_game = bool(bm.is_in_game())
        except Exception:  # pylint: disable=broad-except
            in_game = False
        syncing = False
        try:
            syncing = bool(bm.is_game_syncing())
        except Exception:  # pylint: disable=broad-except
            pass

        if in_game:
            self._last_progress_at = now
            self._prev_in_game = True
            if self._phase in (PHASE_STARTING, PHASE_WAITING):
                self._entry_retries = 0
                self._next_retry_at = None
                self._error_msg = None
                self._set_phase(PHASE_ON, "entered_game")
            return

        if self._prev_in_game:
            # Just left a finished game; next join attempt starts timing now.
            self._prev_in_game = False
            self._last_progress_at = now
            if self._phase == PHASE_ON:
                self._set_phase(PHASE_STARTING, "game_ended_waiting_next")
        if syncing:
            self._last_progress_at = now

        # browser died unexpectedly while a plan is active -> relaunch
        try:
            browser_running = bool(bm.browser.is_running())
        except Exception:  # pylint: disable=broad-except
            browser_running = False
        if not browser_running:
            client_type = None
            try:
                client_type = bm.get_game_client_type()
            except Exception:  # pylint: disable=broad-except
                pass
            if client_type is None or getattr(client_type, "name", "") != "PROXY":
                LOGGER.warning("Scheduler: browser not running during active plan; restarting")
                self._log_event("browser_restart", reason="browser_not_running",
                                plan_id=plan["id"])
                try:
                    self._start_browser_for_session()
                except Exception as exc:  # pylint: disable=broad-except
                    LOGGER.error("Scheduler restart browser failed: %s", exc, exc_info=True)

        if self._last_progress_at is None:
            self._last_progress_at = now
        idle_s = max(0.0, (now - self._last_progress_at).total_seconds())

        if self._phase in (PHASE_STARTING, PHASE_ON):
            if idle_s >= self.ENTRY_TIMEOUT_S:
                self._entry_retries = 0
                self._next_retry_at = now + timedelta(seconds=self.RETRY_BACKOFFS_S[0])
                self._set_phase(PHASE_WAITING, "entry_timeout")
                self._log_event("entry_stuck", idle_s=round(idle_s, 1),
                                retries_limit=len(self.RETRY_BACKOFFS_S))
                self.capture_diagnostics(reason="entry_stuck")
            return

        if self._phase == PHASE_WAITING:
            if self._next_retry_at is not None and now >= self._next_retry_at:
                if self._entry_retries >= len(self.RETRY_BACKOFFS_S):
                    self._enter_entry_error(now)
                    return
                self._entry_retries += 1
                attempt = self._entry_retries
                last_attempt = attempt >= len(self.RETRY_BACKOFFS_S)
                action = "none"
                recover = getattr(self.bm, "recover_stuck_entry", None)
                if callable(recover):
                    try:
                        action = str(recover(attempt, last_attempt=last_attempt) or "none")
                    except Exception as exc:  # pylint: disable=broad-except
                        action = "recovery_failed"
                        LOGGER.error("Scheduler entry recovery failed: %s", exc, exc_info=True)
                elif not browser_running:
                    # Compatibility fallback for lightweight BotManager doubles.
                    self._start_browser_for_session()
                    action = "start_browser"
                self._recovery_count += 1
                self._last_recovery_action = action
                self._log_event("entry_retry", attempt=attempt,
                                max_attempts=len(self.RETRY_BACKOFFS_S),
                                idle_s=round(idle_s, 1),
                                recovery=action)
                self.capture_diagnostics(reason=f"entry_retry_{attempt}")
                if attempt < len(self.RETRY_BACKOFFS_S):
                    delay = self.RETRY_BACKOFFS_S[attempt]
                else:
                    delay = 15.0
                if action in ("restart_browser", "start_browser"):
                    # A cold browser start normally needs tens of seconds to
                    # log in and establish the game websocket.  Do not turn a
                    # just-launched recovery browser into an immediate error.
                    delay = max(delay, self.ENTRY_TIMEOUT_S + 15.0)
                self._next_retry_at = now + timedelta(seconds=delay)
            if (self._phase == PHASE_WAITING and self._last_diag_at is not None
                    and (now - self._last_diag_at).total_seconds() >= self.DIAG_PERIODIC_INTERVAL_S):
                self._log_event("entry_stuck_periodic", idle_s=round(idle_s, 1),
                                retries=self._entry_retries)
                self.capture_diagnostics(reason="periodic_stuck")

    def _enter_entry_error(self, now: datetime) -> None:
        idle_s = 0.0
        if self._last_progress_at is not None:
            idle_s = max(0.0, (now - self._last_progress_at).total_seconds())
        plan = self._active_plan or {}
        self._clear_plan_runtime("entry_error")
        idx = self._active_plan_index
        if plan:
            self._last_result = {
                "plan_id": plan.get("id"),
                "plan_index": (idx + 1) if idx is not None else None,
                "plan_label": f"计划 {idx + 1}" if idx is not None else "",
                "mode": plan.get("mode"),
                "rule_text": plan_rule_text(plan),
                "started_at": _iso(self._session_started_at),
                "ended_at": _iso(now),
                "games_done": int(self._games_done),
                "reason": "entry_error",
            }
        self._session_active = False
        self._active_plan_id = None
        self._active_plan = None
        self._active_plan_index = None
        self._active_occurrence = None
        self._next_retry_at = None
        self._error_msg = (f"定时开启后未能进入对局（等待 {int(idle_s)} 秒，"
                           f"已重试 {len(self.RETRY_BACKOFFS_S)} 次）")
        self._error_kind = "entry"
        self._last_stop_reason = "entry_error"
        self._set_phase(PHASE_ERROR, "entry_retries_exhausted")
        self._log_event("entry_error", idle_s=round(idle_s, 1),
                        attempts=len(self.RETRY_BACKOFFS_S))
        try:
            self.bm.release_session_forces("scheduler")
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.debug("release scheduler forces during error failed: %s", exc)
        # Keep the browser open on purpose so a human / AI inspector can look.
        self.capture_diagnostics(reason="entry_error")

    def _stop_session(self, now: datetime, plan: dict[str, Any], reason: str) -> None:
        self._last_stop_reason = reason
        in_game = False
        try:
            in_game = bool(self.bm.is_in_game())
        except Exception:  # pylint: disable=broad-except
            pass
        finish_current = bool(plan.get("finish_game", True)) and plan.get("mode") != PLAN_GAMES
        self._log_event(
            "stop_requested",
            reason=reason,
            plan_id=plan.get("id"),
            plan_index=(self._active_plan_index + 1) if self._active_plan_index is not None else None,
            mode=plan.get("mode"),
            in_game=in_game,
            finish_current=finish_current,
            games_done=int(self._games_done),
            deadline=_iso(self._session_deadline(plan)),
        )
        try:
            # Stop joining another game, but keep forced autoplay while the
            # current game is being drained.
            self.bm.release_session_forces("scheduler", automation=False, autojoin=True)
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.warning("Scheduler release autojoin force failed: %s", exc)

        if finish_current and in_game:
            self._set_phase(PHASE_DRAINING, reason)
            try:
                self.bm.request_browser_shutdown()
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.error("Scheduler request_browser_shutdown failed: %s", exc, exc_info=True)
                self._finish_stop_now(now, plan, reason)
        else:
            # Game-count plans intentionally stop after the final completed
            # game; immediate mode also never waits for another game.
            self._finish_stop_now(now, plan, reason)

    def _finish_stop_now(self, now: datetime, plan: Optional[dict[str, Any]], reason: str) -> None:
        plan = plan or {}
        self._clear_plan_runtime(reason)
        idx = self._active_plan_index
        self._last_result = {
            "plan_id": plan.get("id"),
            "plan_index": (idx + 1) if idx is not None else None,
            "plan_label": f"计划 {idx + 1}" if idx is not None else "",
            "mode": plan.get("mode"),
            "rule_text": plan_rule_text(plan) if plan else "",
            "started_at": _iso(self._session_started_at),
            "ended_at": _iso(now),
            "games_done": int(self._games_done),
            "reason": reason,
        }
        try:
            self.bm.release_session_forces("scheduler")
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.debug("release scheduler forces stop failed: %s", exc)
        try:
            self.bm.cancel_browser_shutdown()
        except Exception:  # pylint: disable=broad-except
            pass
        try:
            if hasattr(self.bm, "force_shutdown_browser"):
                self.bm.force_shutdown_browser()
            elif self.bm.browser.is_running():
                self.bm.browser.stop(True)
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.warning("Scheduler force browser shutdown failed: %s", exc)
        self._session_active = False
        self._active_plan_id = None
        self._active_plan = None
        self._active_plan_index = None
        self._active_occurrence = None
        self._prev_in_game = False
        self._next_retry_at = None
        self._entry_retries = 0
        self._set_phase(PHASE_OFF, reason)
        self._log_event("session_stopped", reason=reason, plan_id=plan.get("id"),
                        games_done=int(self._games_done))

    def _check_drain_done(self, now: datetime) -> None:
        if not self._session_active:
            return
        try:
            in_game = bool(self.bm.is_in_game())
            pending = bool(getattr(self.bm, "pending_browser_shutdown", False))
        except Exception:  # pylint: disable=broad-except
            in_game, pending = False, False
        if not in_game and not pending:
            plan = self._active_plan or {}
            self._log_event("drain_done", plan_id=plan.get("id"), games_done=int(self._games_done))
            self._finish_stop_now(now, plan, self._last_stop_reason or "drained")

    # ----------------------------------------------------------------- notifications
    def note_game_finished(self) -> None:
        with self._state_lock:
            if not self._session_active:
                return
            self._games_done += 1
            target = None
            if self._active_plan and self._active_plan.get("mode") == PLAN_GAMES:
                target = self._active_plan.get("games")
            self._log_event("game_finished", plan_id=self._active_plan_id,
                            games_done=self._games_done, target=target)
        self._wake_event.set()

    # ----------------------------------------------------------------- status
    def get_status(self) -> dict:
        with self._state_lock:
            return self._status_locked(self._clock())

    def _status_locked(self, now: datetime) -> dict[str, Any]:
        enabled = bool(getattr(self.st, "schedule_enabled", False))
        raw_plans = getattr(self.st, "schedule_plans", [])
        errors = validate_plans(raw_plans)
        plans: list[dict[str, Any]] = [] if errors else normalize_plans(raw_plans)

        active_plan: Optional[dict[str, Any]] = None
        active_idx: Optional[int] = None
        if enabled and self._session_active and self._active_plan_id:
            for i, plan in enumerate(plans):
                if plan["id"] == self._active_plan_id:
                    active_plan = plan
                    active_idx = i
                    break

        phase = self._phase if enabled else PHASE_OFF
        deadline = self._session_deadline(active_plan) if active_plan else None

        next_entries: list[tuple[datetime, int, dict[str, Any]]] = []
        per_plan_next: dict[str, Optional[datetime]] = {}
        for i, plan in enumerate(plans):
            nxt = plan_next_occurrence(plan, now) if plan["enabled"] else None
            per_plan_next[plan["id"]] = nxt
            if nxt is not None:
                next_entries.append((nxt, i, plan))
        next_entries.sort(key=lambda item: item[0])
        next_tuple = next_entries[0] if next_entries else None

        # infer manual overrides (actual flags vs scheduled active plan)
        manual_missing: list[str] = []
        if enabled and active_plan and phase in (PHASE_STARTING, PHASE_ON):
            try:
                if not self.bm.browser.is_running():
                    manual_missing.append("浏览器")
                # Sessions hard-bind both controls; inspect effective runtime
                # state rather than the user's saved toggle fields.
                auto_ok = (self.bm.is_automation_effectively_enabled()
                           if hasattr(self.bm, "is_automation_effectively_enabled")
                           else True)
                join_ok = (self.bm.is_autojoin_effectively_enabled()
                           if hasattr(self.bm, "is_autojoin_effectively_enabled")
                           else True)
                if not auto_ok:
                    manual_missing.append("自动打牌")
                if not join_ok:
                    manual_missing.append("自动续局")
            except Exception:  # pylint: disable=broad-except
                pass

        summary = self._make_summary(enabled, errors, phase, active_plan, active_idx,
                                     manual_missing, plans)
        next_text = self._make_next_text(enabled, errors, phase, active_plan, deadline,
                                         next_tuple, now)

        enriched: list[dict[str, Any]] = []
        for i, plan in enumerate(plans):
            item = dict(plan)
            item["days"] = list(plan.get("days", []))
            item["label"] = f"计划 {i + 1}"
            item["rule_text"] = plan_rule_text(plan)
            item["short_text"] = plan_short_text(plan)
            item["exec_text"] = plan_exec_text(plan)
            item["days_text"] = plan_days_text(plan.get("days", []))
            item["next_at"] = _iso(per_plan_next.get(plan["id"]))
            item["is_active"] = bool(active_plan is not None and plan["id"] == active_plan["id"])
            item["is_next"] = bool(
                next_tuple is not None and plan["id"] == next_tuple[2]["id"] and not item["is_active"]
            )
            enriched.append(item)

        next_label = f"计划 {next_tuple[1] + 1}" if next_tuple else ""
        active_label = f"计划 {active_idx + 1}" if active_idx is not None else ""
        max_games = 0
        max_hours = 0.0
        stop_policy = None
        if active_plan:
            if active_plan["mode"] == PLAN_GAMES:
                max_games = int(active_plan["games"])
                stop_policy = "immediate"
            else:
                if active_plan["mode"] == PLAN_DURATION:
                    max_hours = round(int(active_plan["duration_minutes"]) / 60.0, 4)
                stop_policy = "finish_game" if active_plan.get("finish_game", True) else "immediate"

        return {
            "enabled": enabled,
            "valid": not errors,
            "errors": errors,
            "plans": enriched,
            "plan_count": len(plans),
            "enabled_plan_count": sum(1 for p in plans if p["enabled"]),
            "phase": phase,
            "phase_label": PHASE_LABELS.get(phase, phase),
            "session_active": bool(active_plan is not None),
            "active_plan_id": active_plan["id"] if active_plan else None,
            "active_plan_index": active_idx,
            "active_plan_number": (active_idx + 1) if active_idx is not None else None,
            "active_plan_label": active_label,
            "active_plan": dict(active_plan) if active_plan else None,
            "active_rule_text": plan_rule_text(active_plan) if active_plan else "",
            "active_exec_text": plan_exec_text(active_plan) if active_plan else "",
            "session_started_at": _iso(self._session_started_at) if active_plan else None,
            "deadline_at": _iso(deadline) if active_plan else None,
            "games_done": int(self._games_done),
            "games_target": max_games if active_plan and active_plan["mode"] == PLAN_GAMES else 0,
            "max_games": max_games,
            "max_hours": max_hours,
            "stop_policy": stop_policy,
            "window_on": bool(active_plan is not None),
            "next_on_at": _iso(next_tuple[0]) if next_tuple else None,
            "next_plan_id": next_tuple[2]["id"] if next_tuple else None,
            "next_plan_label": next_label,
            "next_plan_text": plan_short_text(next_tuple[2]) if next_tuple else "",
            "next_boundary_at": _iso(deadline if deadline is not None else (next_tuple[0] if next_tuple else None)),
            "next_off_at": _iso(deadline) if active_plan and deadline is not None else None,
            "entry_retries": int(self._entry_retries),
            "max_retries": len(self.RETRY_BACKOFFS_S),
            "retry_at": _iso(self._next_retry_at) if phase == PHASE_WAITING else None,
            "recovery_count": int(self._recovery_count),
            "last_recovery_action": self._last_recovery_action,
            "last_progress_at": _iso(self._last_progress_at) if active_plan else None,
            "last_stop_reason": self._last_stop_reason,
            "last_transition": self._last_transition,
            "error": self._error_msg if phase == PHASE_ERROR else None,
            "error_kind": self._error_kind if phase == PHASE_ERROR else None,
            "last_diag_at": _iso(self._last_diag_at),
            "last_diag_reason": self._last_diag_reason,
            "manual_override": bool(manual_missing),
            "manual_missing": manual_missing,
            "last_result": dict(self._last_result) if self._last_result else None,
            "summary": summary,
            "next_text": next_text,
            "diag_dir": str(self._log_root() / "diag"),
            "events_file": str(self._log_root() / "scheduler_events.jsonl"),
        }

    def _make_summary(
        self,
        enabled: bool,
        errors: list[str],
        phase: str,
        active_plan: Optional[dict[str, Any]],
        active_idx: Optional[int],
        manual_missing: list[str],
        plans: list[dict[str, Any]],
    ) -> str:
        if not enabled:
            return "定时：未启用"
        if errors:
            return "定时：配置无效（" + "；".join(errors) + "）"
        label = f"计划 {active_idx + 1}" if active_idx is not None else "本场"
        if phase == PHASE_DRAINING:
            return f"定时：{label}已到停止条件，等待本局结束再关"
        if phase == PHASE_WAITING:
            return (f"定时：等待进入对局（已重试 {self._entry_retries}/"
                    f"{len(self.RETRY_BACKOFFS_S)}）")
        if phase == PHASE_ERROR:
            return "定时：异常 - " + (self._error_msg or "未知错误")
        if self._session_active and active_plan and phase in (PHASE_STARTING, PHASE_ON):
            if active_plan["mode"] == PLAN_GAMES:
                progress = f"已打 {self._games_done}/{active_plan['games']} 局"
            else:
                progress = f"已打 {self._games_done} 局"
            text = f"定时：托管中 · {label}（{plan_short_text(active_plan)}） · {progress}"
            exec_text = plan_exec_text(active_plan)
            if exec_text:
                text += f" · {exec_text}"
            if manual_missing:
                text += f" · 手动关闭: {'/'.join(manual_missing)}"
            return text
        enabled_plans = [p for p in plans if p["enabled"]]
        if not enabled_plans:
            return "定时：已启用，暂无启用的计划"
        return f"定时：待机 · {len(enabled_plans)} 个计划"

    def _make_next_text(
        self,
        enabled: bool,
        errors: list[str],
        phase: str,
        active_plan: Optional[dict[str, Any]],
        deadline: Optional[datetime],
        next_tuple: Optional[tuple[datetime, int, dict[str, Any]]],
        now: datetime,
    ) -> str:
        if not enabled or errors:
            return ""
        if self._session_active and active_plan:
            if phase == PHASE_DRAINING:
                if next_tuple:
                    nxt, idx, plan = next_tuple
                    return (f"等待本局结束 · 下次 {_fmt_dt(nxt)} · 计划 {idx + 1} "
                            f"{plan_short_text(plan)}（{_fmt_remain(nxt, now)}后）")
                return "等待本局结束"
            parts: list[str] = []
            if phase == PHASE_WAITING:
                parts.append("等待进入对局")
            if active_plan["mode"] == PLAN_GAMES:
                left = max(0, int(active_plan["games"]) - self._games_done)
                parts.append(f"已打 {self._games_done}/{active_plan['games']} 局" +
                             (f"，还差 {left} 局" if left else "，即将结束"))
            elif deadline is not None:
                parts.append(f"本场 {_fmt_dt(deadline)} 结束（剩 {_fmt_remain(deadline, now)}）")
            if parts:
                return " · ".join(parts)
        if next_tuple:
            nxt, idx, plan = next_tuple
            return (f"下次 {_fmt_dt(nxt)} · 计划 {idx + 1} {plan_short_text(plan)}"
                    f"（{_fmt_remain(nxt, now)}后）")
        return ""

    # ----------------------------------------------------------------- diagnostics
    def latest_screenshot_path(self) -> Optional[Path]:
        p = self._log_root() / "diag" / "latest.png"
        return p if p.is_file() else None

    def _automation_task_info(self) -> dict:
        info: dict[str, Any] = {"running": False, "name": None, "desc": None}
        auto = getattr(self.bm, "automation", None)
        if auto is None:
            return info
        try:
            info["running"] = bool(auto.is_running_execution())
            if info["running"]:
                name, desc = auto.running_task_info()
                info["name"] = name
                info["desc"] = desc
        except Exception as exc:  # pylint: disable=broad-except
            info["error"] = str(exc)
        return info

    def _build_diag(self, reason: str, now: datetime) -> tuple[dict, Optional[bytes]]:
        bm = self.bm
        page_info: Optional[dict] = None
        png: Optional[bytes] = None
        browser = getattr(bm, "browser", None)
        try:
            if browser is not None and browser.is_running():
                cap = None
                if hasattr(browser, "capture_diagnostics"):
                    cap = browser.capture_diagnostics()
                if isinstance(cap, dict):
                    png = cap.pop("screenshot", None)
                    page_info = cap
        except Exception as exc:  # pylint: disable=broad-except
            page_info = {"error": f"{type(exc).__name__}: {exc}"}

        runtime = {
            "in_game": bool(bm.is_in_game()),
            "browser_running": bool(browser.is_running()) if browser is not None else False,
            "client_type": None,
            "bot_created": bool(bm.is_bot_created()),
            "bot_loading": bool(getattr(bm, "is_loading_bot", False)),
            "bot_info": getattr(getattr(bm, "bot", None), "info_str", "") or "",
            "model_file": str(getattr(self.st, "model_file", "")),
            "enable_automation": bool(getattr(self.st, "enable_automation", False)),
            "auto_join_game": bool(getattr(self.st, "auto_join_game", False)),
            "auto_join_level": getattr(self.st, "auto_join_level", None),
            "auto_join_mode": str(getattr(self.st, "auto_join_mode", "")),
            "syncing": False,
            "calculating": False,
            "automation_task": self._automation_task_info(),
            "pending_browser_shutdown": bool(getattr(bm, "pending_browser_shutdown", False)),
            "game_exception": None,
            "main_thread_exception": _exc_str(getattr(bm, "main_thread_exception", None)),
        }
        try:
            ct = bm.get_game_client_type()
            runtime["client_type"] = getattr(ct, "name", None) if ct else None
        except Exception:  # pylint: disable=broad-except
            pass
        try:
            runtime["syncing"] = bool(bm.is_game_syncing())
            runtime["calculating"] = bool(bm.is_bot_calculating())
        except Exception:  # pylint: disable=broad-except
            pass
        try:
            runtime["game_exception"] = _exc_str(bm.get_game_error())
        except Exception as exc:  # pylint: disable=broad-except
            runtime["game_exception"] = str(exc)

        status = self._status_locked(now)
        snap: dict[str, Any] = {
            "schema": "mjc.diagnose.v1",
            "generated_at": now.isoformat(timespec="seconds"),
            "reason": reason,
            "summary": status.get("summary", ""),
            "next_text": status.get("next_text", ""),
            "schedule": status,
            "runtime": runtime,
            "page": page_info,
            "recent_events": list(self._events)[-30:],
            "artifacts": {
                "screenshot_url": "/api/diagnose/screenshot",
                "latest_json": str(self._log_root() / "diag" / "latest.json"),
                "events_jsonl": str(self._log_root() / "scheduler_events.jsonl"),
            },
        }
        return snap, png

    def capture_diagnostics(self, reason: str = "on_demand") -> dict:
        """Capture page screenshot + DOM hints + state, persist latest & history."""
        with self._state_lock:
            now = self._clock()
            try:
                snap, png = self._build_diag(reason, now)
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.warning("Diagnostics capture failed: %s", exc, exc_info=True)
                snap = {"schema": "mjc.diagnose.v1", "generated_at": now.isoformat(timespec="seconds"),
                        "reason": reason, "error": f"{type(exc).__name__}: {exc}"}
                png = None

            diag_dir = self._log_root() / "diag"
            try:
                diag_dir.mkdir(parents=True, exist_ok=True)
                ts = now.strftime("%Y%m%d_%H%M%S")
                screenshot_info: Optional[dict] = None
                if png:
                    latest_png = diag_dir / "latest.png"
                    hist_png = diag_dir / f"snap_{ts}.png"
                    tmp_png = diag_dir / "latest.png.tmp"
                    tmp_png.write_bytes(png)
                    os.replace(tmp_png, latest_png)
                    hist_png.write_bytes(png)
                    screenshot_info = {
                        "file": str(latest_png),
                        "history": str(hist_png),
                        "bytes": len(png),
                        "captured_at": now.isoformat(timespec="seconds"),
                        "url": "/api/diagnose/screenshot",
                    }
                snap["screenshot"] = screenshot_info
                snap.setdefault("artifacts", {})
                snap["artifacts"].update({
                    "latest_png": str(diag_dir / "latest.png"),
                    "latest_json": str(diag_dir / "latest.json"),
                })
                for name, payload in (("latest.json", snap), (f"snap_{ts}.json", snap)):
                    target = diag_dir / name
                    tmp = diag_dir / (name + ".tmp")
                    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                                   encoding="utf-8")
                    os.replace(tmp, target)
                self._prune_diag(diag_dir)
                self._last_diag_at = now
                self._last_diag_reason = reason
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.warning("Failed to persist diagnostics: %s", exc, exc_info=True)
                snap.setdefault("artifacts", {})
                snap["artifacts"]["persist_error"] = str(exc)
            return snap

    def _prune_diag(self, diag_dir: Path) -> None:
        try:
            files = sorted(diag_dir.glob("snap_*.json"), key=lambda p: p.stat().st_mtime)
            for old in files[:-self.DIAG_HISTORY_KEEP]:
                old.unlink(missing_ok=True)
                old.with_suffix(".png").unlink(missing_ok=True)
        except Exception:  # pylint: disable=broad-except
            pass
