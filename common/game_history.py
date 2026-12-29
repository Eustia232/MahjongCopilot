"""Read-only, local-only query helpers for completed Mahjong Soul games.

The settlement JSONL remains the source of truth.  This module projects only
user-facing fields (never raw protocol payloads or account identifiers), joins
available MAKA screenshot evidence by ``result_id``, and validates screenshot
paths so the HTTP layer can serve archived local images safely.
"""

from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any


DEFAULT_PAGE_SIZE = 8
MAX_PAGE_SIZE = 50
RESULT_ID_RE = re.compile(r"^\d{8}_\d{6}_[0-9a-f]{8}$")
CONTEXT_KEYS = (
    "model_type", "model_file", "ai_randomize_enabled", "ai_randomize_level",
    "mode_id", "game_mode",
)


def _int(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _load_jsonl_by_id(path: Path, *, key: str = "result_id") -> dict[str, dict]:
    """Tolerate blank/corrupt lines; later rows replace earlier duplicates."""
    rows: dict[str, dict] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return rows
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(row, dict) and row.get(key):
            rows[str(row[key])] = row
    return rows


def _under(root: Path, raw_path: Any) -> Path | None:
    if not raw_path:
        return None
    try:
        root = root.resolve()
        candidate = Path(str(raw_path))
        if not candidate.is_absolute():
            candidate = root / candidate
        candidate = candidate.resolve()
        candidate.relative_to(root)
        if candidate.is_file() and candidate.suffix.lower() == ".png":
            return candidate
    except (OSError, ValueError):
        pass
    return None


def _context_from(row: dict, maka_row: dict | None) -> dict:
    context: dict[str, Any] = {}
    raw = row.get("context")
    if isinstance(raw, dict):
        context.update({k: raw[k] for k in CONTEXT_KEYS if k in raw})
    # Old records predate result-context snapshots; fill only missing model
    # metadata from the matching MAKA sidecar when one exists.
    if maka_row is not None:
        maka_ctx = maka_row.get("context")
        if isinstance(maka_ctx, dict):
            for key in CONTEXT_KEYS:
                if key not in context and key in maka_ctx:
                    context[key] = maka_ctx[key]
    if context.get("model_file"):
        context["model_name"] = Path(str(context["model_file"])).name
    enabled = context.get("ai_randomize_enabled")
    level = _int(context.get("ai_randomize_level"))
    if enabled is False:
        context["tier"] = 0
    elif enabled is True and level is not None:
        context["tier"] = level
    context.pop("model_file", None)
    return context


def _project(row: dict, maka_row: dict | None, *, game_dir: Path) -> dict | None:
    result_id = str(row.get("result_id") or "")
    me = row.get("self")
    if not RESULT_ID_RE.match(result_id) or not isinstance(me, dict):
        return None
    completed_at = row.get("completed_at")
    if not isinstance(completed_at, (int, float)):
        return None
    players = []
    raw_players = row.get("players")
    if isinstance(raw_players, list):
        for player in raw_players:
            if not isinstance(player, dict):
                continue
            score = _int(player.get("final_score"))
            if score is None:
                score = _int(player.get("part_point_1"))
            if score is None:
                score = _int(player.get("total_point"))
            players.append({
                "seat": _int(player.get("seat")),
                "rank": _int(player.get("rank")),
                "final_score": score,
                "grading_score": _int(player.get("grading_score")),
                "is_self": player.get("seat") == me.get("seat"),
            })
    players.sort(key=lambda p: (p["rank"] is None, p["rank"] or 99, p["seat"] or 99))

    settlement = row.get("screenshot") if isinstance(row.get("screenshot"), dict) else {}
    archived = _under(game_dir, settlement.get("archive_file"))
    if archived is None:
        archived = _under(game_dir, f"result_{result_id}.png")

    maka_status = None
    has_maka = False
    if isinstance(maka_row, dict):
        maka_status = maka_row.get("status")
        has_maka = maka_status == "screenshot_saved" and bool(_under(
            Path(str(maka_row.get("output_dir") or (game_dir.parent / "maka_rating"))),
            maka_row.get("screenshot_file"),
        ))
        # The worker's history row lives in maka_rating; the passed row gets
        # an internal output_dir resolved by query_game_history below.
    level_before = _int(me.get("level_before"))
    level_after = _int(me.get("level_after"))
    return {
        "result_id": result_id,
        "completed_at": float(completed_at),
        "date": time.strftime("%Y-%m-%d", time.localtime(float(completed_at))),
        "time": time.strftime("%H:%M", time.localtime(float(completed_at))),
        "rank": _int(me.get("rank")),
        "final_score": _int(me.get("final_score")),
        "rank_pt_delta": _int(me.get("rank_pt_delta")),
        "grading_score": _int(me.get("grading_score")),
        "level_before": level_before,
        "level_after": level_after,
        "level_changed": bool(me.get("level_changed")),
        "level_score_before": _int(me.get("level_score_before")),
        "level_score_after": _int(me.get("level_score_after")),
        "gold": _int(me.get("gold")),
        "player_count": len(players),
        "players": players,
        "context": _context_from(row, maka_row),
        "settlement_screenshot": archived is not None,
        "maka": {
            "status": maka_status,
            "screenshot": has_maka,
        },
    }


def _load_records(game_dir: Path, maka_dir: Path) -> tuple[list[dict], list[dict]]:
    game_rows = _load_jsonl_by_id(game_dir / "history.jsonl")
    # latest.json is the durable last result even if the append failed.
    try:
        latest = json.loads((game_dir / "latest.json").read_text(encoding="utf-8"))
        if isinstance(latest, dict) and latest.get("result_id"):
            game_rows[str(latest["result_id"])] = latest
    except (OSError, TypeError, ValueError):
        pass
    maka_rows = _load_jsonl_by_id(maka_dir / "history.jsonl")
    try:
        latest_maka = json.loads((maka_dir / "latest.json").read_text(encoding="utf-8"))
        if isinstance(latest_maka, dict) and latest_maka.get("result_id"):
            maka_rows[str(latest_maka["result_id"])] = latest_maka
    except (OSError, TypeError, ValueError):
        pass
    projected = []
    for result_id, row in game_rows.items():
        maka_row = maka_rows.get(result_id)
        if isinstance(maka_row, dict):
            maka_row = dict(maka_row)
            # Path validation only: never trust an arbitrary path stored in JSON.
            maka_row["output_dir"] = str(maka_dir)
        item = _project(row, maka_row, game_dir=game_dir)
        if item is not None:
            projected.append(item)
    projected.sort(key=lambda r: (-r["completed_at"], r["result_id"]))
    return projected, list(maka_rows.values())


def _haystack(item: dict) -> str:
    ctx = item.get("context") or {}
    rank = item.get("rank")
    score = item.get("final_score")
    pt = item.get("rank_pt_delta")
    tier = ctx.get("tier")
    pieces = [
        item["result_id"], item["date"], item["time"], str(rank),
        f"第{rank}名" if rank else "", f"{rank}位" if rank else "",
        f"{score}点" if score is not None else "", str(score),
        f"{pt:+d}pt" if pt is not None else "", str(pt),
        str(ctx.get("model_name") or ""), str(ctx.get("model_type") or ""),
        str(ctx.get("game_mode") or ""), f"降智{tier}" if tier is not None else "",
    ]
    return " ".join(str(p) for p in pieces if p).casefold()


def query_game_history(game_dir: str | Path, maka_dir: str | Path, query: str = "") -> dict:
    """Filter/paginate history and compute server-side filtered summary."""
    from urllib.parse import parse_qs

    game_dir = Path(game_dir)
    maka_dir = Path(maka_dir)
    qs = parse_qs(query or "", keep_blank_values=True)

    def first(key: str) -> str:
        values = qs.get(key)
        return str(values[0]).strip() if values else ""

    page = max(1, _int(first("page")) or 1)
    page_size = _int(first("page_size")) or DEFAULT_PAGE_SIZE
    page_size = max(1, min(page_size, MAX_PAGE_SIZE))
    keyword = first("q").casefold()[:120]
    rank_filter = _int(first("rank"))
    if rank_filter not in (1, 2, 3, 4):
        rank_filter = None
    tier_filter = _int(first("tier"))
    if tier_filter is not None and tier_filter < 0:
        tier_filter = None
    date_filter = first("date")
    if date_filter:
        try:
            datetime.strptime(date_filter, "%Y-%m-%d")
        except ValueError:
            date_filter = ""
    sort = first("sort") or "newest"
    if sort not in ("newest", "oldest", "pt_desc", "pt_asc"):
        sort = "newest"

    records, _maka_rows = _load_records(game_dir, maka_dir)
    all_count = len(records)
    facets_tiers = sorted({
        int((item.get("context") or {})["tier"])
        for item in records
        if (item.get("context") or {}).get("tier") is not None
    })
    facets_models = sorted({
        str((item.get("context") or {}).get("model_name"))
        for item in records
        if (item.get("context") or {}).get("model_name")
    })

    filtered = []
    for item in records:
        if rank_filter is not None and item.get("rank") != rank_filter:
            continue
        if tier_filter is not None and (item.get("context") or {}).get("tier") != tier_filter:
            continue
        if date_filter and item.get("date") != date_filter:
            continue
        if keyword and keyword not in _haystack(item):
            continue
        filtered.append(item)

    if sort == "oldest":
        filtered.sort(key=lambda r: (r["completed_at"], r["result_id"]))
    elif sort in ("pt_desc", "pt_asc"):
        reverse = sort == "pt_desc"
        filtered.sort(
            key=lambda r: (
                r.get("rank_pt_delta") is None,
                -(r.get("rank_pt_delta") or 0) if reverse else (r.get("rank_pt_delta") or 0),
                -r["completed_at"],
            )
        )
    total = len(filtered)
    total_pages = math.ceil(total / page_size) if total else 0
    if total_pages:
        page = min(page, total_pages)
    items = filtered[(page - 1) * page_size: page * page_size]

    ranks = [r["rank"] for r in filtered if isinstance(r.get("rank"), int)]
    pts = [r["rank_pt_delta"] for r in filtered if isinstance(r.get("rank_pt_delta"), int)]
    rank_counts = {str(i): 0 for i in range(1, 5)}
    for value in ranks:
        if str(value) in rank_counts:
            rank_counts[str(value)] += 1
    summary = {
        "count": total,
        "avg_rank": round(sum(ranks) / len(ranks), 2) if ranks else None,
        "best_rank": min(ranks) if ranks else None,
        "total_pt": sum(pts) if pts else 0,
        "avg_pt": round(sum(pts) / len(pts), 1) if pts else None,
        "rank_counts": rank_counts,
    }
    return {
        "ok": True,
        "total": total,
        "all_count": all_count,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "has_prev": page > 1,
        "has_next": page < total_pages,
        "filters": {
            "q": keyword, "rank": rank_filter, "tier": tier_filter,
            "date": date_filter, "sort": sort,
        },
        "facets": {"tiers": facets_tiers, "models": facets_models},
        "summary": summary,
        "items": items,
    }


def get_history_image_path(game_dir: str | Path, maka_dir: str | Path,
                           result_id: str, kind: str = "settlement") -> Path | None:
    """Resolve only whitelisted archived PNGs inside the two history dirs."""
    if not RESULT_ID_RE.match(result_id or ""):
        return None
    game_dir = Path(game_dir)
    maka_dir = Path(maka_dir)
    if kind == "settlement":
        try:
            latest = json.loads((game_dir / "latest.json").read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            latest = {}
        if isinstance(latest, dict) and latest.get("result_id") == result_id:
            shot = latest.get("screenshot") if isinstance(latest.get("screenshot"), dict) else {}
            path = _under(game_dir, shot.get("archive_file"))
            if path is not None:
                return path
        return _under(game_dir, f"result_{result_id}.png")
    if kind == "maka":
        rows = _load_jsonl_by_id(maka_dir / "history.jsonl")
        try:
            latest = json.loads((maka_dir / "latest.json").read_text(encoding="utf-8"))
            if isinstance(latest, dict) and latest.get("result_id"):
                rows[str(latest["result_id"])] = latest
        except (OSError, TypeError, ValueError):
            pass
        row = rows.get(result_id)
        if isinstance(row, dict) and row.get("status") == "screenshot_saved":
            return _under(maka_dir, row.get("screenshot_file"))
    return None
