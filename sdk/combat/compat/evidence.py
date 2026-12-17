"""Evidence-tier compatibility helpers for the combat engine (SPEC-16 S16-R3).

This module is the single place where combat code orders evidence tiers. It
reuses the canonical ``sdk.pvp.models.EvidenceTier`` enum instead of declaring
a parallel tier vocabulary, and exposes :func:`minimum_evidence_tier` so that
every consumer computes "weakest evidence actually used" the same way.

Tier ordering (weakest first):

    UNKNOWN < COMMUNITY < STATIC < CAPTURED < VERIFIED

No value is promoted to a higher tier here; the helpers only ever select the
minimum tier of the inputs that were actually used. Pure functions only: no
I/O, no network, no clock, no environment reads, no randomness.
"""

from __future__ import annotations

from typing import Any, Iterable

try:  # canonical evidence vocabulary lives in the PvP offline library
    from sdk.pvp.models import EvidenceTier
except Exception:  # pragma: no cover - defensive fallback for partial checkouts
    from enum import Enum

    class EvidenceTier(str, Enum):  # type: ignore[no-redef]
        """Fallback copy of ``sdk.pvp.models.EvidenceTier``."""

        VERIFIED = "VERIFIED"
        CAPTURED = "CAPTURED"
        STATIC = "STATIC"
        COMMUNITY = "COMMUNITY"
        UNKNOWN = "UNKNOWN"


# Weakest-to-strongest ordering. The numeric rank is the single source of truth
# for every comparison in this module.
TIER_RANK = {
    "UNKNOWN": 0,
    "COMMUNITY": 1,
    "STATIC": 2,
    "CAPTURED": 3,
    "VERIFIED": 4,
}

# Ordered tuple, weakest first, for callers that want to iterate tiers.
TIER_ORDER = (
    EvidenceTier.UNKNOWN,
    EvidenceTier.COMMUNITY,
    EvidenceTier.STATIC,
    EvidenceTier.CAPTURED,
    EvidenceTier.VERIFIED,
)

# Common aliases so sibling slices can share one vocabulary.
TIER_RANKS = TIER_RANK
EVIDENCE_TIER_RANK = TIER_RANK
EVIDENCE_TIER_RANKS = TIER_RANK
RANK = TIER_RANK
RANKS = TIER_RANK
EVIDENCE_TIER_ORDER = TIER_ORDER
TIER_ORDERING = TIER_ORDER
ORDER = TIER_ORDER

_TIER_BY_NAME = {tier.value: tier for tier in EvidenceTier}


def _tier_value(tier: Any) -> str:
    """Return the uppercase tier name for enums, strings, or tiered objects."""
    if tier is None:
        return EvidenceTier.UNKNOWN.value
    value = getattr(tier, "value", tier)
    if not isinstance(value, str):
        # Objects such as metrics/incomplete results that merely carry a tier.
        for attr in ("tier", "evidence_tier", "minimum_evidence_tier", "minimum_tier"):
            if hasattr(tier, attr):
                return _tier_value(getattr(tier, attr))
        value = str(value)
    return value.strip().upper()


def coerce_tier(tier: Any) -> EvidenceTier:
    """Normalize a tier-ish value to :class:`EvidenceTier` (default UNKNOWN).

    Unknown strings, ``None`` and unrecognized objects collapse to ``UNKNOWN``
    rather than being promoted to a stronger tier.
    """
    if isinstance(tier, EvidenceTier):
        return tier
    return _TIER_BY_NAME.get(_tier_value(tier), EvidenceTier.UNKNOWN)


# Aliases used by other slices / callers.
normalize_tier = coerce_tier
to_tier = coerce_tier
as_tier = coerce_tier


def tier_rank(tier: Any) -> int:
    """Numeric rank of a tier (UNKNOWN=0 ... VERIFIED=4)."""
    return TIER_RANK.get(_tier_value(tier), TIER_RANK["UNKNOWN"])


rank = tier_rank
get_rank = tier_rank
evidence_tier_rank = tier_rank


def _iter_tiers(tiers: Any, extra: tuple[Any, ...]) -> Iterable[Any]:
    if tiers is None and not extra:
        return ()
    if extra:
        # Called as minimum_evidence_tier(a, b, c, ...)
        return (tiers,) + extra
    if isinstance(tiers, (str, bytes, EvidenceTier)):
        return (tiers,)
    # A single tiered object (metric, incomplete result, ...) rather than a list.
    if not isinstance(tiers, Iterable):
        return (tiers,)
    if hasattr(tiers, "tier") or hasattr(tiers, "evidence_tier"):
        return (tiers,)
    return tiers


def minimum_evidence_tier(tiers: Any = None, *extra: Any, **kwargs: Any) -> EvidenceTier:
    """Return the weakest evidence tier among the inputs actually used.

    Accepts an iterable of tiers (enum members, strings, or objects exposing
    ``tier``/``evidence_tier``), a single tier, or tiers as varargs. Empty or
    missing input yields ``EvidenceTier.UNKNOWN`` so missing data always
    degrades the result (SPEC-16 S16-AC3).
    """
    if tiers is None:
        for key in ("tiers", "tier", "values", "items", "evidence_tiers", "inputs"):
            if key in kwargs:
                tiers = kwargs[key]
                break
    lowest = EvidenceTier.VERIFIED
    seen = False
    for tier in _iter_tiers(tiers, extra):
        seen = True
        candidate = coerce_tier(tier)
        if tier_rank(candidate) < tier_rank(lowest):
            lowest = candidate
    if not seen:
        return EvidenceTier.UNKNOWN
    return lowest


def maximum_evidence_tier(tiers: Any = None, *extra: Any, **kwargs: Any) -> EvidenceTier:
    """Return the strongest tier present (UNKNOWN when empty)."""
    if tiers is None:
        for key in ("tiers", "tier", "values", "items", "evidence_tiers", "inputs"):
            if key in kwargs:
                tiers = kwargs[key]
                break
    highest = EvidenceTier.UNKNOWN
    for tier in _iter_tiers(tiers, extra):
        candidate = coerce_tier(tier)
        if tier_rank(candidate) > tier_rank(highest):
            highest = candidate
    return highest


# Functional aliases.
_compute_minimum_evidence_tier = minimum_evidence_tier
min_tier = minimum_evidence_tier
weakest_tier = minimum_evidence_tier
lowest_tier = minimum_evidence_tier


__all__ = [
    "EvidenceTier",
    "TIER_RANK",
    "TIER_RANKS",
    "EVIDENCE_TIER_RANK",
    "EVIDENCE_TIER_RANKS",
    "RANK",
    "RANKS",
    "TIER_ORDER",
    "EVIDENCE_TIER_ORDER",
    "TIER_ORDERING",
    "ORDER",
    "coerce_tier",
    "normalize_tier",
    "to_tier",
    "as_tier",
    "tier_rank",
    "rank",
    "get_rank",
    "evidence_tier_rank",
    "minimum_evidence_tier",
    "maximum_evidence_tier",
    "min_tier",
    "weakest_tier",
    "lowest_tier",
]
