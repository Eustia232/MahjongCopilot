# -*- coding: utf-8 -*-
"""Controlled discard mistakes for the automated player.

The model returns deterministic top-1 reactions together with a softmax
distribution over all legal actions.  This module deliberately weakens only
ordinary discards, by moving a tier-controlled amount of probability mass
away from the model's top tile toward lower-ranked legal tiles.

Design goals:
* one enable flag and five bounded tiers;
* no hard confidence switch between competing formulas;
* smooth transition from deterministic top-1 at very high confidence;
* never select tiles outside the legal ``meta_options`` or below a quality
  floor, and never deliberately pick the worst option;
* pure/deterministic under an injected RNG so every tier is easy to test.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import random
from typing import Any, Iterable, Optional

from common.mj_helper import MJAI_TILES_SORTED


DEFAULT_TIER = 2
MIN_TIER = 1
MAX_TIER = 5

# Top-1 probability at/above which the model's choice is always preserved.
HIGH_CONFIDENCE = 0.90
# Below this the confidence gate is fully open; between the two bounds it
# follows a smoothstep so there is no cliff at an arbitrary threshold.
FULL_NOISE_CONFIDENCE = 0.80
# Ignore tiny-probability tail options during exploration.
MIN_CANDIDATE_PROB = 0.02


@dataclass(frozen=True)
class TierSpec:
    """Bounds and strength of one user-facing randomization tier."""

    label: str
    noise_share: float       # Maximum mass moved away from deterministic top-1
    temperature: float       # Flattening applied to model probabilities inside noise
    candidate_cap: int       # Only this many highest-probability legal discards


TIER_SPECS: dict[int, TierSpec] = {
    1: TierSpec("轻微", 0.10, 1.15, 3),
    2: TierSpec("轻度", 0.20, 1.35, 4),
    3: TierSpec("标准", 0.35, 1.65, 5),
    4: TierSpec("较强", 0.55, 2.10, 6),
    5: TierSpec("明显", 0.80, 2.80, 6),
}


@dataclass(frozen=True)
class DiscardDecision:
    """Result and diagnostics for one controlled discard decision."""

    chosen: Optional[str]
    top: Optional[str]
    tier: int
    top_probability: float = 0.0
    chosen_probability: float = 0.0
    sampled_probability: float = 0.0
    effective_noise: float = 0.0
    effective_temperature: float = 1.0
    confidence_gate: float = 0.0
    candidate_count: int = 0
    reason: str = "no_candidates"

    @property
    def changed(self) -> bool:
        """True when the sampled tile differs from the model's top option."""
        return self.chosen is not None and self.top is not None and self.chosen != self.top


def clamp_tier(level: Any) -> int:
    """Coerce a persisted setting to a valid tier (1..5)."""
    try:
        value = int(level)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_TIER
    if isinstance(level, bool):
        return DEFAULT_TIER
    return max(MIN_TIER, min(MAX_TIER, value))


def _normalize_options(options: Any) -> list[tuple[str, float]]:
    """Validate and sort ``meta_options`` into descending (tile, probability)."""
    if not isinstance(options, (list, tuple)):
        return []
    parsed: list[tuple[str, float]] = []
    for item in options:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        code, raw_prob = item
        if code not in MJAI_TILES_SORTED:
            continue
        try:
            prob = float(raw_prob)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(prob) or prob <= 0.0:
            continue
        parsed.append((str(code), prob))
    # meta_options is normally sorted already; sorting here makes this pure
    # helper safe for callers/tests that provide a different order.
    parsed.sort(key=lambda pair: pair[1], reverse=True)
    return parsed


def _confidence_gate(top_probability: float) -> float:
    """Smooth 0..1 gate: 0 at >=90% confidence, 1 at <=80%."""
    if top_probability >= HIGH_CONFIDENCE:
        return 0.0
    if top_probability <= FULL_NOISE_CONFIDENCE:
        return 1.0
    u = (HIGH_CONFIDENCE - top_probability) / (HIGH_CONFIDENCE - FULL_NOISE_CONFIDENCE)
    u = max(0.0, min(1.0, u))
    return u * u * (3.0 - 2.0 * u)


def choose_discard(
    options: Iterable[Any],
    tier: Any = DEFAULT_TIER,
    rng: Optional[random.Random] = None,
) -> DiscardDecision:
    """Choose a legal discard with confidence-gated, tier-controlled noise.

    At a sufficiently confident position the top tile is returned unchanged.
    Otherwise a fraction ``effective_noise`` of the probability mass is moved
    from the top tile to a flattened version of the model distribution over
    the retained top legal candidates.  A higher tier increases both how much
    mass can move and how flat that exploration distribution is.
    """
    level = clamp_tier(tier)
    spec = TIER_SPECS[level]
    parsed = _normalize_options(options)
    if not parsed:
        return DiscardDecision(None, None, level, reason="no_candidates")

    top_code, top_prob = parsed[0]
    gate = _confidence_gate(top_prob)
    if gate <= 0.0:
        return DiscardDecision(
            top_code, top_code, level,
            top_probability=top_prob, chosen_probability=top_prob,
            sampled_probability=1.0, confidence_gate=0.0,
            candidate_count=1, reason="high_confidence",
        )

    # Consider only the tier's top-K legal discards and retain candidates at
    # or above the quality floor.  The top option is always retained.
    candidates = parsed[:spec.candidate_cap]
    candidates = [pair for pair in candidates
                  if pair[1] >= MIN_CANDIDATE_PROB or pair[0] == top_code]
    if len(candidates) < 2:
        return DiscardDecision(
            top_code, top_code, level,
            top_probability=top_prob, chosen_probability=top_prob,
            sampled_probability=1.0, confidence_gate=gate,
            candidate_count=len(candidates), reason="single_candidate",
        )

    effective_noise = spec.noise_share * gate
    effective_temp = 1.0 + (spec.temperature - 1.0) * gate
    if effective_noise <= 0.0:
        return DiscardDecision(
            top_code, top_code, level,
            top_probability=top_prob, chosen_probability=top_prob,
            sampled_probability=1.0, confidence_gate=gate,
            candidate_count=len(candidates), reason="zero_noise",
        )

    # Flatten the model's conditional distribution inside the retained pool.
    total_p = sum(prob for _, prob in candidates)
    exponent = 1.0 / effective_temp if effective_temp > 0.0 else 0.0
    weights = [max(prob / total_p, 1e-12) ** exponent for _, prob in candidates]
    total_w = sum(weights)
    flattened = [weight / total_w for weight in weights]

    generator = rng if rng is not None else random
    draw = float(generator.random())
    if draw < 1.0 - effective_noise:
        chosen_index = 0
    else:
        conditional = (draw - (1.0 - effective_noise)) / effective_noise
        cumulative = 0.0
        chosen_index = len(candidates) - 1
        for index, prob in enumerate(flattened):
            cumulative += prob
            if conditional < cumulative:
                chosen_index = index
                break

    chosen_code, chosen_prob = candidates[chosen_index]
    sampled_prob = effective_noise * flattened[chosen_index]
    if chosen_index == 0:
        sampled_prob += 1.0 - effective_noise

    return DiscardDecision(
        chosen=chosen_code,
        top=top_code,
        tier=level,
        top_probability=top_prob,
        chosen_probability=chosen_prob,
        sampled_probability=sampled_prob,
        effective_noise=effective_noise,
        effective_temperature=effective_temp,
        confidence_gate=gate,
        candidate_count=len(candidates),
        reason="explore" if chosen_index != 0 else "keep_top",
    )
