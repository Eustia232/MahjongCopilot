"""Runtime execution profiles for scheduled sessions vs manual runs.

Manual runs read the persisted values in ``Settings``.  A schedule plan may
carry a small set of optional per-plan overrides (model choice, AI weakening
level, headless mode, hardware acceleration, MAKA auto-rating).  While that
plan's session is active, ``BotManager`` installs them as a runtime-only
overlay on ``Settings`` so consumers (browser launcher, bot factory, discard
randomizer, MAKA worker) automatically pick the scheduled configuration.
The overlay is never written to ``settings.json`` and is cleared as soon as
the scheduled session ends.
"""

from __future__ import annotations

from typing import Any

from common.log_helper import LOGGER

MODEL_OVERRIDE_KEYS = frozenset({"model_file", "model_file_3p"})

BOOL_OVERRIDE_KEYS = ("headless_mode", "hardware_headless", "auto_maka_rating")

SCHEDULE_OVERRIDE_KEYS = (
    "model_file",
    "model_file_3p",
    "ai_randomize_level",
    "headless_mode",
    "hardware_headless",
    "auto_maka_rating",
)


def normalize_scheduled_settings(raw: Any) -> dict:
    """Validate per-profile scheduled-execution overrides (manual stays separate)."""
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        raise ValueError("定时任务设置格式无效")
    allowed = {"model_file", "model_file_3p", "headless_mode", "hardware_headless",
               "auto_maka_rating", "ai_randomize_enabled", "ai_randomize_level"}
    unknown = sorted(k for k in raw if k not in allowed)
    if unknown:
        raise ValueError("定时任务设置包含未知字段: " + ",".join(unknown))
    out: dict[str, Any] = {}
    for key in ("model_file", "model_file_3p"):
        value = raw.get(key)
        if value in (None, ""):
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} 格式无效")
        name = value.strip()
        if "/" in name or "\\" in name or name in (".", ".."):
            raise ValueError(f"{key} 必须是本地模型文件名")
        out[key] = name
    for key in BOOL_OVERRIDE_KEYS:
        if key in raw and raw[key] is not None:
            if not isinstance(raw[key], bool):
                raise ValueError(f"{key} 格式无效")
            out[key] = raw[key]
    if "ai_randomize_enabled" in raw and raw["ai_randomize_enabled"] is not None:
        if not isinstance(raw["ai_randomize_enabled"], bool):
            raise ValueError("ai_randomize_enabled 格式无效")
        out["ai_randomize_enabled"] = raw["ai_randomize_enabled"]
    if "ai_randomize_level" in raw and raw["ai_randomize_level"] is not None:
        level = raw["ai_randomize_level"]
        if not isinstance(level, int) or isinstance(level, bool) or not 1 <= level <= 5:
            raise ValueError("ai_randomize_level 必须是 1–5 的整数")
        out["ai_randomize_level"] = level
    if out.get("ai_randomize_enabled") and "ai_randomize_level" not in out:
        out["ai_randomize_level"] = 2
    return out


def resolve_runtime_overrides(raw: Any, *, available_models: dict[str, str] | None = None) -> dict:
    """Turn validated per-profile scheduled settings into runtime reads overrides."""
    normalized = normalize_scheduled_settings(raw)
    categories = available_models
    if categories is None and any(k in normalized for k in MODEL_OVERRIDE_KEYS):
        categories = _available_model_categories()
    categories = categories or {}
    overrides: dict[str, Any] = {}
    for key, expected in (("model_file", "4p"), ("model_file_3p", "3p")):
        value = normalized.get(key)
        if not value:
            continue
        if categories.get(value) != expected:
            LOGGER.warning("Scheduled profile model override ignored (%s=%r, expected %s model)", key, value, expected)
            continue
        overrides[key] = value
    if "ai_randomize_enabled" in normalized:
        overrides["ai_randomize_enabled"] = normalized["ai_randomize_enabled"]
        if normalized["ai_randomize_enabled"]:
            overrides["ai_randomize_level"] = int(normalized.get("ai_randomize_level", 2))
    for key in BOOL_OVERRIDE_KEYS:
        if key in normalized:
            overrides[key] = normalized[key]
    return overrides


def _available_model_categories() -> dict[str, str]:
    """Return ``{filename: category}`` for the shared local model folder."""
    try:
        from common.settings import local_model_files, model_category
        return {p.name: model_category(p) for p in local_model_files()}
    except Exception as exc:  # pylint: disable=broad-except
        LOGGER.warning("Failed to enumerate local models for plan overrides: %s", exc)
        return {}


def plan_runtime_overrides(plan: Any, *, available_models: dict[str, str] | None = None) -> dict:
    """Translate optional plan fields into runtime Settings overrides.

    Invalid or missing model selections are ignored with a warning so a
    scheduled run falls back to the manual model instead of failing to start.
    """
    if not isinstance(plan, dict):
        return {}
    overrides: dict[str, Any] = {}
    categories = available_models
    if categories is None and any(k in plan for k in MODEL_OVERRIDE_KEYS):
        categories = _available_model_categories()
    if categories is None:
        categories = {}

    for key, expected in (("model_file", "4p"), ("model_file_3p", "3p")):
        value = plan.get(key)
        if not isinstance(value, str) or not value:
            continue
        actual = categories.get(value)
        if actual != expected:
            LOGGER.warning(
                "Scheduled plan model override ignored (%s=%r, expected %s model, available=%s)",
                key, value, expected, actual,
            )
            continue
        overrides[key] = value

    level = plan.get("ai_randomize_level")
    if isinstance(level, int) and not isinstance(level, bool) and 0 <= level <= 5:
        overrides["ai_randomize_enabled"] = level > 0
        overrides["ai_randomize_level"] = level if level > 0 else 2

    for key in BOOL_OVERRIDE_KEYS:
        if isinstance(plan.get(key), bool):
            overrides[key] = plan[key]
    return overrides
