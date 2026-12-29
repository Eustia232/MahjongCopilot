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
