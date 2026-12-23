"""Capture completed Mahjong Soul game results from the WebSocket protocol.

The game reports the settlement in two messages:

* ``.lq.NotifyGameEndResult`` (game flow): final table points per seat,
  including ``grading_score`` / ``gradingScore``.
* ``.lq.NotifyGameFinishRewardV2`` (lobby flow): rank/level before and after,
  including the level score change used for promotion/demotion.

No OCR is needed for these numeric values.  A settlement screenshot is saved
alongside the JSON when the browser is still available.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any


SCHEMA = "mjc.game_result.v1"


def _get(mapping: Any, *names: str, default=None):
    if not isinstance(mapping, dict):
        return default
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return default


def _int(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _level(raw: Any) -> dict:
    return {
        "id": _int(_get(raw, "id")),
        "score": _int(_get(raw, "score")),
    }


def _players_from_end_result(data: Any) -> list[dict]:
    result = _get(data, "result", default={})
    raw_players = _get(result, "players", "playerList", default=[])
    if not isinstance(raw_players, list):
        return []
    players = []
    for item in raw_players:
        seat = _int(_get(item, "seat"))
        total = _int(_get(item, "totalPoint", "total_point"))
        # In the real Majsoul settlement payload ``totalPoint`` is a zero-sum
        # internal adjustment (values like -35900), NOT the final table score
        # shown to players.  ``partPoint1`` carries the official final points
        # (e.g. 4100 in that same game).  Keep both, but always rank/display
        # using the official value.
        official = _int(_get(item, "partPoint1", "part_point_1"))
        final_score = official if official is not None else total
        if seat is None or final_score is None:
            continue
        players.append({
            "seat": seat,
            "final_score": final_score,
            "total_point": total if total is not None else 0,
            "part_point_1": _int(_get(item, "partPoint1", "part_point_1")),
            "part_point_2": _int(_get(item, "partPoint2", "part_point_2")),
            "grading_score": _int(_get(item, "gradingScore", "grading_score")),
            "gold": _int(_get(item, "gold")),
        })
    return players


class GameResultTracker:
    """Thread-safe observer for settlement messages and result files."""

    def __init__(self, output_dir: str | os.PathLike):
        self.output_dir = Path(output_dir)
        self._lock = threading.RLock()
        self._active: dict[str, Any] = {}
        self._latest: dict | None = None
        try:
            loaded = json.loads((self.output_dir / "latest.json").read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and loaded.get("schema") == SCHEMA:
                self._latest = loaded
        except Exception:  # pylint: disable=broad-except
            pass

    def begin_game(self, game_flow_id: str | None = None):
        """Start a fresh settlement accumulator for one game flow."""
        with self._lock:
            self._active = {
                "game_flow_id": game_flow_id,
                "started_at": time.time(),
                "end_result": None,
                "level_change": None,
                "level_change_source": None,
                "players": [],
                "finalized": False,
            }

    def observe(self, liqi_msg: dict | None):
        """Observe one decoded Liqi message; unrelated messages are ignored."""
        if not isinstance(liqi_msg, dict):
            return
        method = str(liqi_msg.get("method") or "")
        short = method.rsplit(".", 1)[-1]
        if short not in {
            "NotifyGameEndResult", "NotifyGameFinishReward",
            "NotifyGameFinishRewardV2", "NotifyAccountLevelChange",
        }:
            return
        data = liqi_msg.get("data")
        if not isinstance(data, dict):
            return
        with self._lock:
            if self._active.get("finalized"):
                return
            if short == "NotifyGameEndResult":
                players = _players_from_end_result(data)
                if players:
                    self._active["players"] = players
                    self._active["end_result"] = data
            elif short in ("NotifyGameFinishReward", "NotifyGameFinishRewardV2"):
                change = _get(data, "levelChange", "level_change")
                if isinstance(change, dict) and (
                    _get(change, "origin") is not None or _get(change, "final") is not None
                ):
                    self._active["level_change"] = {
                        "origin": _level(_get(change, "origin")),
                        "final": _level(_get(change, "final")),
                        "type": _int(_get(change, "type")),
                    }
                    self._active["level_change_source"] = short
            elif short == "NotifyAccountLevelChange":
                # Some protocol versions send this separate notification before
                # V2; V2 takes precedence if both are present.
                if self._active.get("level_change") is None:
                    self._active["level_change"] = {
                        "origin": _level(_get(data, "origin")),
                        "final": _level(_get(data, "final")),
                        "type": _int(_get(data, "type")),
                    }
                    self._active["level_change_source"] = short

    @staticmethod
    def _pick_self(players: list[dict], seat: int | None) -> dict | None:
        if seat is not None:
            for item in players:
                if item["seat"] == seat:
                    return item
            # Be tolerant of transports/versions that use 1-based seats.
            if 1 <= seat + 1 <= 4:
                for item in players:
                    if item["seat"] == seat + 1:
                        return item
        return None

    def finalize(
        self,
        *,
        seat: int | None,
        game_flow_id: str | None = None,
        screenshot: bytes | None = None,
        context: dict | None = None,
    ) -> dict | None:
        """Persist the current settlement once a completed game flow ends."""
        with self._lock:
            active = self._active
            if not active or active.get("finalized"):
                return self._latest
            players = [dict(p) for p in active.get("players") or []]
            if not players:
                # Protocol settlement was not observed; never fabricate a result.
                return None
            ordered = sorted(players, key=lambda p: (-p["final_score"], p["seat"]))
            for index, item in enumerate(ordered):
                item["rank"] = index + 1
            by_seat = {p["seat"]: p for p in ordered}
            self_entry = self._pick_self(ordered, seat)
            change = active.get("level_change") or {}
            origin = _level(change.get("origin"))
            final = _level(change.get("final"))
            level_delta = None
            if origin["score"] is not None and final["score"] is not None:
                level_delta = final["score"] - origin["score"]
            grading = self_entry.get("grading_score") if self_entry else None
            # gradingScore is the settlement's own PT delta.  If a transport
            # doesn't provide it, expose the raw level-score difference instead.
            rank_pt_delta = grading if grading is not None else level_delta
            result_id = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:8]
            context_snapshot = None
            if isinstance(context, dict):
                allowed = (
                    "model_type", "model_file", "ai_randomize_enabled",
                    "ai_randomize_level", "mode_id", "game_mode",
                )
                projected = {key: context[key] for key in allowed if key in context}
                context_snapshot = projected or None
            record = {
                "schema": SCHEMA,
                "result_id": result_id,
                "completed_at": time.time(),
                "game_flow_id": game_flow_id or active.get("game_flow_id"),
                "self": {
                    "seat": self_entry["seat"] if self_entry else seat,
                    "rank": self_entry["rank"] if self_entry else None,
                    "final_score": self_entry["final_score"] if self_entry else None,
                    "rank_pt_delta": rank_pt_delta,
                    "grading_score": grading,
                    "level_score_delta": level_delta,
                    "level_before": origin["id"],
                    "level_score_before": origin["score"],
                    "level_after": final["id"],
                    "level_score_after": final["score"],
                    "level_changed": bool(
                        origin["id"] is not None and final["id"] is not None
                        and origin["id"] != final["id"]
                    ),
                    "gold": self_entry.get("gold") if self_entry else None,
                },
                "players": ordered,
                "context": context_snapshot,
                "level_change_source": active.get("level_change_source"),
                "raw": {
                    "end_result": active.get("end_result"),
                    "level_change": change or None,
                },
                "screenshot": None,
            }
            if screenshot:
                try:
                    self.output_dir.mkdir(parents=True, exist_ok=True)
                    png = bytes(screenshot)
                    stable = self.output_dir / "latest.png"
                    archived = self.output_dir / f"result_{result_id}.png"
                    for path in (stable, archived):
                        tmp = path.with_suffix(path.suffix + ".tmp")
                        tmp.write_bytes(png)
                        os.replace(tmp, path)
                    record["screenshot"] = {
                        "latest_file": str(stable),
                        "archive_file": str(archived),
                        "bytes": len(png),
                        "sha256": hashlib.sha256(png).hexdigest(),
                    }
                except Exception:  # pylint: disable=broad-except
                    record["screenshot"] = None
            self.output_dir.mkdir(parents=True, exist_ok=True)
            self._atomic_write_json(self.output_dir / "latest.json", record)
            try:
                with (self.output_dir / "history.jsonl").open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            except Exception:  # pylint: disable=broad-except
                pass
            active["finalized"] = True
            self._latest = record
            return record

    @staticmethod
    def _atomic_write_json(path: Path, data: dict):
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def get_latest_result(self) -> dict | None:
        with self._lock:
            return json.loads(json.dumps(self._latest)) if self._latest else None

    def get_latest_summary(self) -> dict | None:
        """Small local-API payload; full raw protocol stays on disk."""
        result = self.get_latest_result()
        if not result:
            return None
        me = result.get("self") or {}
        shot = result.get("screenshot") or {}
        return {
            "schema": result.get("schema"),
            "result_id": result.get("result_id"),
            "completed_at": result.get("completed_at"),
            "rank": me.get("rank"),
            "final_score": me.get("final_score"),
            "rank_pt_delta": me.get("rank_pt_delta"),
            "grading_score": me.get("grading_score"),
            "level_before": me.get("level_before"),
            "level_score_before": me.get("level_score_before"),
            "level_after": me.get("level_after"),
            "level_score_after": me.get("level_score_after"),
            "level_changed": bool(me.get("level_changed")),
            "player_count": len(result.get("players") or []),
            "screenshot_file": shot.get("latest_file"),
            "result_file": str(self.output_dir / "latest.json"),
        }
