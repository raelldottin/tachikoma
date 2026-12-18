"""Deterministic combat report calculation (SPEC-16).

Pure application-layer entry point: assembles metrics from existing formula
modules, validates fits, and produces a CombatReport. No I/O, network, clock,
RNG, or environment access.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional

try:
    from sdk.pvp.models import EvidenceTier
except Exception:  # pragma: no cover
    from enum import Enum

    class EvidenceTier(str, Enum):  # type: ignore
        VERIFIED = "VERIFIED"
        CAPTURED = "CAPTURED"
        STATIC = "STATIC"
        COMMUNITY = "COMMUNITY"
        UNKNOWN = "UNKNOWN"

from sdk.combat.domain.errors import FitValidationError, IncompleteMetric
from sdk.combat.domain.metrics import (
    TIER_RANK,
    _build_profile_from_ship,
    _metric,
    _rank,
    _room_id,
    _tier_value,
    cadence_metric,
    calculate_combat_metrics,
    damage_reduction_metric,
    dodge_evasion_metric,
    normalize_scenario,
    normalize_ship,
    room_reload_metric,
)

try:
    from sdk.combat.reporting.combat_report import CombatReport, CombatMetric
except Exception:  # pragma: no cover
    from sdk.combat.domain.models import CombatReport, CombatMetric

try:
    from sdk.combat.domain.models import ShipLoadout, CombatScenario, Unit
except Exception:  # pragma: no cover
    ShipLoadout = None  # type: ignore
    CombatScenario = None  # type: ignore
    Unit = None  # type: ignore


def _version_fields(snapshot: Any = None, kwargs: Optional[Mapping[str, Any]] = None) -> dict:
    kwargs = kwargs or {}
    out = {
        "engine_version": kwargs.get("engine_version"),
        "data_snapshot_id": kwargs.get("data_snapshot_id"),
        "game_version": kwargs.get("game_version"),
        "schema_version": kwargs.get("schema_version"),
    }
    if snapshot is not None:
        for k in out:
            if out[k] is None:
                out[k] = getattr(snapshot, k, None)
        if out["data_snapshot_id"] is None:
            out["data_snapshot_id"] = getattr(snapshot, "snapshot_id", None)
    return {k: (v if v is not None else "") for k, v in out.items()}


def _gather_unknowns(ship: Any, scenario: Any, metrics: Any) -> list:
    unknowns: list = []
    for u in (getattr(ship, "unknowns", ()) or ()):
        if u not in unknowns:
            unknowns.append(u)
    if scenario is not None:
        for u in (getattr(scenario, "unknowns", ()) or ()):
            if u not in unknowns:
                unknowns.append(u)
    for m in metrics:
        if isinstance(m, IncompleteMetric):
            for mi in getattr(m, "missing_inputs", ()) or ():
                if mi not in unknowns:
                    unknowns.append(mi)
            if m.reason and m.reason not in unknowns:
                unknowns.append(m.reason)
    return unknowns


def _gather_assumptions(ship: Any, scenario: Any) -> list:
    assumptions: list = []
    for a in (getattr(ship, "assumptions", ()) or ()):
        if a not in assumptions:
            assumptions.append(a)
    if scenario is not None:
        for a in (getattr(scenario, "assumptions", ()) or ()):
            if a not in assumptions:
                assumptions.append(a)
    return assumptions


def _minimum_tier(metrics: Any, ship: Any, scenario: Any) -> Any:
    # If any metric is incomplete, the minimum tier is UNKNOWN.
    for m in metrics:
        if isinstance(m, IncompleteMetric):
            return EvidenceTier.UNKNOWN
    tiers = [getattr(ship, "evidence_tier", EvidenceTier.UNKNOWN)]
    if scenario is not None:
        tiers.append(getattr(scenario, "evidence_tier", EvidenceTier.UNKNOWN))
    for m in metrics:
        if getattr(m, "heuristic", False):
            continue
        t = getattr(m, "evidence_tier", getattr(m, "tier", EvidenceTier.UNKNOWN))
        tiers.append(t)
    if not tiers:
        return EvidenceTier.UNKNOWN
    min_t = min(tiers, key=_rank)
    try:
        return EvidenceTier(_tier_value(min_t).upper())
    except Exception:
        return _tier_value(min_t)


def calculate_combat(ship: Any = None, scenario: Any = None, *, snapshot: Any = None,
                     profile: Any = None, **kwargs: Any) -> Any:
    """Produce a deterministic CombatReport from ship/scenario inputs."""
    ship = normalize_ship(ship)
    scenario = normalize_scenario(scenario) if scenario is not None else None
    if snapshot is None:
        snapshot = kwargs.get("data_snapshot", kwargs.get("snapshot_id", None))
    versions = _version_fields(snapshot, kwargs)

    # Fit validation: raise structured errors for overloaded fits when requested.
    if kwargs.get("validate_fit", False):
        from sdk.combat.application.validate_fit import validate_fit
        result = validate_fit(ship, scenario, **kwargs)
        if getattr(result, "errors", None):
            raise result.errors[0]

    metrics = calculate_combat_metrics(ship, scenario, profile=profile, **kwargs)
    unknowns = _gather_unknowns(ship, scenario, metrics)
    assumptions = _gather_assumptions(ship, scenario)
    heuristic_labels = []
    for m in metrics:
        label = getattr(m, "label", None)
        if label and label not in heuristic_labels:
            heuristic_labels.append(label)
    reasons = []
    for m in metrics:
        if isinstance(m, IncompleteMetric):
            if m.reason not in reasons:
                reasons.append(m.reason)
    min_tier = _minimum_tier(metrics, ship, scenario)

    report = CombatReport(
        engine_version=versions["engine_version"],
        data_snapshot_id=versions["data_snapshot_id"],
        game_version=versions["game_version"],
        schema_version=versions["schema_version"],
        metrics=metrics,
        unknowns=tuple(unknowns),
        assumptions=tuple(assumptions),
        reasons=tuple(reasons),
        minimum_evidence_tier=min_tier,
        heuristic_labels=tuple(heuristic_labels),
    )
    return report


# Convenience aliases / class wrapper.
calculate = calculate_combat
run = calculate_combat
compute = calculate_combat
evaluate = calculate_combat
calculate_report = calculate_combat
calculate_combat_report = calculate_combat
build_report = calculate_combat
generate_report = calculate_combat
compute_report = calculate_combat


class CombatCalculator:
    def __init__(self, snapshot: Any = None, **kwargs: Any):
        self.snapshot = snapshot
        self.kwargs = dict(kwargs)

    def calculate(self, ship: Any = None, scenario: Any = None, **kwargs: Any) -> Any:
        merged = dict(self.kwargs)
        merged.update(kwargs)
        if self.snapshot is not None and merged.get("snapshot") is None:
            merged["snapshot"] = self.snapshot
        return calculate_combat(ship, scenario, **merged)

    __call__ = calculate
    run = calculate
    compute = calculate
    evaluate = calculate


Calculator = CombatCalculator
CombatEngine = CombatCalculator


__all__ = [
    "calculate_combat", "calculate", "run", "compute", "evaluate",
    "calculate_report", "calculate_combat_report", "build_report", "generate_report", "compute_report",
    "CombatCalculator", "Calculator", "CombatEngine",
]
