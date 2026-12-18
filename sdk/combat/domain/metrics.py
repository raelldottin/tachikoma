"""Deterministic combat metric calculation helpers (SPEC-16).

Pure functions only. Reuses existing formula modules (game_formulas, ship_layout,
crew_leveling, pvp) rather than reimplementing them.
"""
from __future__ import annotations

from typing import Any, Mapping, Tuple

try:
    from sdk.pvp.models import EvidenceTier as _EvidenceTier
except Exception:  # pragma: no cover
    from enum import Enum

    class _EvidenceTier(str, Enum):  # type: ignore
        VERIFIED = "VERIFIED"
        CAPTURED = "CAPTURED"
        STATIC = "STATIC"
        COMMUNITY = "COMMUNITY"
        UNKNOWN = "UNKNOWN"

try:
    from sdk.combat.domain.models import Unit as _Unit
except Exception:  # pragma: no cover
    class _Unit:  # type: ignore
        SECONDS = "seconds"
        GRID_UNITS = "grid units"
        TROPHIES = "trophies"
        COUNT = "count"
        LEVEL = "level"
        POWER = "power"
        HP = "hp"
        PERCENT = "percent"

try:
    from sdk.combat.domain.errors import IncompleteMetric as _IncompleteMetric
except Exception:  # pragma: no cover
    class _IncompleteMetric:  # type: ignore
        def __init__(self, *a, **k):
            self.metric_name = k.get("metric_name", k.get("name", ""))
            self.missing_inputs = k.get("missing_inputs", ())
            self.reason = k.get("reason", "")
            self.value = None
            self.unit = k.get("unit")
            self.evidence_tier = k.get("evidence_tier", "UNKNOWN")

try:
    from sdk.combat.reporting.combat_report import CombatMetric as _ReportCombatMetric
except Exception:  # pragma: no cover
    try:
        from sdk.combat.domain.models import CombatMetric as _ReportCombatMetric
    except Exception:  # pragma: no cover
        from dataclasses import dataclass

        @dataclass
        class _ReportCombatMetric:  # type: ignore
            name: str = ""
            value: Any = None
            unit: Any = None
            tier: Any = None
            heuristic: bool = False
            label: Any = None
            missing_inputs: Tuple[str, ...] = ()

EvidenceTier = _EvidenceTier
Unit = _Unit
IncompleteMetric = _IncompleteMetric
CombatMetric = _ReportCombatMetric

import sdk.game_formulas as game_formulas
import sdk.crew_leveling as crew_leveling  # noqa: F401

TIER_RANK = {"UNKNOWN": 0, "COMMUNITY": 1, "STATIC": 2, "CAPTURED": 3, "VERIFIED": 4}


def _tier_value(tier: Any) -> str:
    try:
        return str(getattr(tier, "value", tier))
    except Exception:
        return str(tier)


def _rank(tier: Any) -> int:
    return TIER_RANK.get(_tier_value(tier).upper(), 0)


def _incomplete(name: str, missing: Any, reason: str, unit: Any = None, tier: Any = None) -> Any:
    tier = tier if tier is not None else EvidenceTier.UNKNOWN
    try:
        return IncompleteMetric(metric_name=name, missing_inputs=missing, reason=reason, unit=unit, evidence_tier=tier)
    except Exception:
        try:
            return IncompleteMetric(name=name, missing=missing, reason=reason, unit=unit, tier=tier)
        except Exception:
            return IncompleteMetric()


def _metric(name: str, value: Any, unit: Any, tier: Any, *, heuristic: bool = False, label: Any = None) -> Any:
    try:
        m = CombatMetric(name=name, value=value, unit=unit, tier=tier, heuristic=heuristic, label=label)
    except TypeError:
        m = CombatMetric(name=name, value=value, unit=unit, tier=tier)
    for attr, val in (("heuristic", heuristic), ("label", label)):
        try:
            setattr(m, attr, val)
        except Exception:
            pass
    return m


def normalize_ship(ship: Any) -> Any:
    try:
        from sdk.combat.domain.models import ShipLoadout
    except Exception:
        return ship
    if isinstance(ship, ShipLoadout):
        return ship
    if isinstance(ship, Mapping):
        allowed = {
            "ship_design_id", "design_id", "hull_level", "hull", "crew", "rooms", "room_loadouts",
            "trophies", "trophy_count", "power_balance", "assumptions", "unknowns", "evidence_tier", "tier",
        }
        kwargs = {k: v for k, v in ship.items() if k in allowed}
        try:
            return ShipLoadout(**kwargs)
        except Exception:
            return ship
    return ship


def normalize_scenario(scenario: Any) -> Any:
    try:
        from sdk.combat.domain.models import CombatScenario
    except Exception:
        return scenario
    if isinstance(scenario, CombatScenario):
        return scenario
    if isinstance(scenario, Mapping):
        allowed = {
            "name", "scenario_name", "target_profile", "enemy_damage_profile", "enemy_profile", "armor",
            "enemy_armor", "dodge", "enemy_dodge", "boarding_pressure", "requested_metrics",
            "metrics_requested", "assumptions", "unknowns", "evidence_tier", "tier",
        }
        kwargs = {k: v for k, v in scenario.items() if k in allowed}
        try:
            return CombatScenario(**kwargs)
        except Exception:
            return scenario
    return scenario


def _room_id(room: Any) -> Any:
    return getattr(room, "design_id", None) or getattr(room, "room_design_id", None) or getattr(room, "name", None) or "room"


def room_reload_metric(room: Any, crew_stat: Any = None, current_power: Any = None) -> Any:
    rid = _room_id(room)
    full_name = f"room_reload:{rid}"
    reload_time = getattr(room, "reload_time", None)
    if reload_time is None:
        reload_time = getattr(room, "reload_time_seconds", None)
    if reload_time is None:
        return _incomplete(full_name, ("reload_time",), "missing reload time",
                           unit=getattr(Unit, "SECONDS", "seconds"),
                           tier=getattr(room, "evidence_tier", EvidenceTier.UNKNOWN))
    cs = 0 if crew_stat is None else crew_stat
    max_power = getattr(room, "power_draw", None)
    if max_power is None:
        max_power = getattr(room, "power", 0)
    if current_power is None:
        current_power = getattr(room, "power", None)
        if current_power is None or current_power == 0:
            current_power = max_power
    tier = getattr(room, "evidence_tier", EvidenceTier.UNKNOWN)
    try:
        if current_power is not None and max_power is not None and float(current_power) != 0:
            value = game_formulas.room_reload(float(reload_time), float(cs), float(max_power), float(current_power))
        else:
            value = game_formulas.room_reload_boosted(float(reload_time), float(cs))
    except Exception:
        value = game_formulas.room_reload_boosted(float(reload_time), float(cs))
    return _metric(full_name, value, getattr(Unit, "SECONDS", "seconds"), tier)


def cadence_metric(room: Any) -> Any:
    rid = _room_id(room)
    reload_time = getattr(room, "reload_time", None)
    if reload_time is None:
        reload_time = getattr(room, "reload_time_seconds", None)
    if reload_time is None:
        return _incomplete(f"cadence:{rid}", ("reload_time",), "missing reload time",
                           unit=getattr(Unit, "SECONDS", "seconds"),
                           tier=getattr(room, "evidence_tier", EvidenceTier.UNKNOWN))
    return _metric(f"cadence:{rid}", reload_time, getattr(Unit, "SECONDS", "seconds"),
                   EvidenceTier.COMMUNITY, heuristic=True, label="reload-only cadence is community (COMMUNITY)")


def damage_reduction_metric(armor: Any, tier: Any = None) -> Any:
    if armor is None:
        return _incomplete("damage_reduction", ("armor",), "missing armor",
                           unit=getattr(Unit, "PERCENT", "percent"),
                           tier=tier if tier is not None else EvidenceTier.UNKNOWN)
    tier = tier if tier is not None else EvidenceTier.COMMUNITY
    value = game_formulas.damage_reduction(float(armor))
    return _metric("damage_reduction", value, getattr(Unit, "PERCENT", "percent"), tier)


def dodge_evasion_metric(dodge: Any, tier: Any = None) -> Any:
    if dodge is None:
        return _incomplete("dodge_evasion", ("dodge",), "missing dodge",
                           unit=getattr(Unit, "PERCENT", "percent"),
                           tier=tier if tier is not None else EvidenceTier.UNKNOWN)
    tier = tier if tier is not None else EvidenceTier.COMMUNITY
    value = game_formulas.dodge_evasion(float(dodge))
    return _metric("dodge_evasion", value, getattr(Unit, "PERCENT", "percent"), tier)


def effective_damage_metric(base_damage: Any, armor: Any, tier: Any = None) -> Any:
    if base_damage is None or armor is None:
        missing = tuple(x for x, v in (("base_damage", base_damage), ("armor", armor)) if v is None)
        return _incomplete("effective_damage", missing, "missing inputs", unit=getattr(Unit, "HP", "hp"),
                           tier=tier if tier is not None else EvidenceTier.UNKNOWN)
    tier = tier if tier is not None else EvidenceTier.COMMUNITY
    value = game_formulas.effective_damage(float(base_damage), float(armor))
    return _metric("effective_damage", value, getattr(Unit, "HP", "hp"), tier)


def escape_chance_metric(mod: Any, pilot_stat: Any, tier: Any = None) -> Any:
    if mod is None or pilot_stat is None:
        missing = tuple(x for x, v in (("mod", mod), ("pilot_stat", pilot_stat)) if v is None)
        return _incomplete("escape_chance", missing, "missing inputs", unit=getattr(Unit, "PERCENT", "percent"),
                           tier=tier if tier is not None else EvidenceTier.UNKNOWN)
    tier = tier if tier is not None else EvidenceTier.COMMUNITY
    value = game_formulas.escape_chance(float(mod), float(pilot_stat))
    return _metric("escape_chance", value, getattr(Unit, "PERCENT", "percent"), tier)


def fire_damage_reduced_metric(base_fire_damage: Any, sprinkler_stat: Any, tier: Any = None) -> Any:
    if base_fire_damage is None or sprinkler_stat is None:
        missing = tuple(x for x, v in (("base_fire_damage", base_fire_damage), ("sprinkler_stat", sprinkler_stat)) if v is None)
        return _incomplete("fire_damage_reduced", missing, "missing inputs", unit=getattr(Unit, "HP", "hp"),
                           tier=tier if tier is not None else EvidenceTier.UNKNOWN)
    tier = tier if tier is not None else EvidenceTier.COMMUNITY
    value = game_formulas.fire_damage_reduced(float(base_fire_damage), float(sprinkler_stat))
    return _metric("fire_damage_reduced", value, getattr(Unit, "HP", "hp"), tier)


def trophy_gain_metric(loser_trophies: Any, winner_trophies: Any, tier: Any = None) -> Any:
    if loser_trophies is None or winner_trophies is None:
        missing = tuple(x for x, v in (("loser_trophies", loser_trophies), ("winner_trophies", winner_trophies)) if v is None)
        return _incomplete("trophy_gain", missing, "missing inputs", unit=getattr(Unit, "TROPHIES", "trophies"),
                           tier=tier if tier is not None else EvidenceTier.UNKNOWN)
    tier = tier if tier is not None else EvidenceTier.COMMUNITY
    value = game_formulas.trophy_gain(int(loser_trophies), int(winner_trophies))
    return _metric("trophy_gain", value, getattr(Unit, "TROPHIES", "trophies"), tier)


def crew_stat_at_level_metric(level: Any, level_1_value: Any, max_value: Any, tier: Any = None) -> Any:
    if level is None or level_1_value is None or max_value is None:
        missing = tuple(x for x, v in (("level", level), ("level_1_value", level_1_value), ("max_value", max_value)) if v is None)
        return _incomplete("crew_stat_at_level", missing, "missing inputs", unit=getattr(Unit, "COUNT", "count"),
                           tier=tier if tier is not None else EvidenceTier.UNKNOWN)
    tier = tier if tier is not None else EvidenceTier.COMMUNITY
    value = game_formulas.crew_stat_at_level(int(level), float(level_1_value), float(max_value))
    return _metric("crew_stat_at_level", value, getattr(Unit, "COUNT", "count"), tier)


def _build_profile_from_ship(ship: Any) -> Any:
    try:
        from sdk.pvp.models import AccountProgressionProfile, CrewMember as PvpCrewMember, CombatRoom as PvpCombatRoom
    except Exception:
        return None
    crew = []
    for c in getattr(ship, "crew", ()) or ():
        try:
            crew.append(PvpCrewMember(
                name=getattr(c, "name", "") or "crew", level=getattr(c, "level", 0) or 0,
                rarity=getattr(c, "rarity", 1) or 1, training_points=getattr(c, "training_points", 0) or 0,
                equipment=getattr(c, "equipment", "") or "", role=getattr(c, "role", "general") or "general",
                assigned_room=getattr(c, "assigned_room", "") or "",
                abilities=dict(getattr(c, "abilities", {}) or {}),
                evidence_tier=_tier_value(getattr(c, "evidence_tier", EvidenceTier.UNKNOWN)),
            ))
        except Exception:
            continue
    rooms = []
    for r in (getattr(ship, "room_loadouts", ()) or getattr(ship, "rooms", ()) or ()):
        try:
            rooms.append(PvpCombatRoom(
                design_id=getattr(r, "design_id", None) or getattr(r, "room_design_id", None) or getattr(r, "name", "") or "room",
                name=getattr(r, "name", None) or getattr(r, "design_id", None) or "room",
                category=getattr(r, "category", "other") or "other", level=getattr(r, "level", 0) or 0,
                max_level=getattr(r, "max_level", None), position_row=getattr(r, "position_row", 0) or 0,
                position_col=getattr(r, "position_col", 0) or 0,
                power=getattr(r, "power", None) if getattr(r, "power", None) is not None else getattr(r, "power_draw", 0) or 0,
                hp=getattr(r, "hp", 0) or 0, is_powered=getattr(r, "is_powered", True),
                ammo_config=getattr(r, "ammo_config", "") or "",
                evidence_tier=_tier_value(getattr(r, "evidence_tier", EvidenceTier.UNKNOWN)),
            ))
        except Exception:
            continue
    try:
        return AccountProgressionProfile(
            pseudonym="synthetic", hull_level=getattr(ship, "hull_level", None) or 1,
            trophies=getattr(ship, "trophies", None), crew=tuple(crew), rooms=tuple(rooms), armor_coverage=None,
            power_balance=getattr(ship, "power_balance", None),
            assumptions=tuple(getattr(ship, "assumptions", ()) or ()),
            unknowns=tuple(getattr(ship, "unknowns", ()) or ()),
            evidence_tier=_tier_value(getattr(ship, "evidence_tier", EvidenceTier.UNKNOWN)),
        )
    except Exception:
        return None


def calculate_combat_metrics(ship: Any = None, scenario: Any = None, **kwargs: Any) -> list:
    ship = normalize_ship(ship)
    scenario = normalize_scenario(scenario) if scenario is not None else None
    metrics: list = []
    rooms = list(getattr(ship, "room_loadouts", ()) or getattr(ship, "rooms", ()) or ())
    for room in rooms:
        metrics.append(room_reload_metric(room))
        metrics.append(cadence_metric(room))
    if scenario is not None:
        armor = getattr(scenario, "armor", None)
        if armor is None:
            armor = getattr(scenario, "enemy_armor", None)
        if armor is not None:
            metrics.append(damage_reduction_metric(armor, tier=getattr(scenario, "evidence_tier", None)))
        dodge = getattr(scenario, "dodge", None)
        if dodge is None:
            dodge = getattr(scenario, "enemy_dodge", None)
        if dodge is not None:
            metrics.append(dodge_evasion_metric(dodge, tier=getattr(scenario, "evidence_tier", None)))
    profile = kwargs.get("profile", None)
    if profile is None and (getattr(ship, "crew", ()) or rooms):
        profile = _build_profile_from_ship(ship)
    if profile is not None:
        try:
            import sdk.pvp.scoring as scoring
        except Exception:
            scoring = None
        if scoring is not None:
            for fn_name in ("native_weapon_targeting", "native_repair_healing", "boarding_anti_boarding",
                            "crew_role_assignment", "armor_power_repair_coverage"):
                fn = getattr(scoring, fn_name, None)
                if fn is None:
                    continue
                try:
                    result = fn(profile)
                except Exception:
                    continue
                tier = getattr(result, "evidence_tier", EvidenceTier.COMMUNITY)
                score = getattr(result, "score", None)
                if score is None:
                    continue
                label = f"{fn_name} is heuristic coverage score"
                metrics.append(_metric(fn_name, score, getattr(Unit, "PERCENT", "percent"), tier,
                                       heuristic=True, label=label))
            try:
                r = scoring.hull_upgrade_readiness(profile)
                if getattr(r, "score", None) is not None:
                    metrics.append(_metric("hull_upgrade_readiness", getattr(r, "score", None),
                                           getattr(Unit, "PERCENT", "percent"), EvidenceTier.COMMUNITY,
                                           heuristic=True, label="hull_upgrade_readiness is heuristic coverage score"))
            except Exception:
                pass
    return metrics


calculate_metrics = calculate_combat_metrics
compute_metrics = calculate_combat_metrics
build_metrics = calculate_combat_metrics
calculate_metric_list = calculate_combat_metrics
metrics_for = calculate_combat_metrics


def calculate_metric(name: str, *args: Any, **kwargs: Any) -> Any:
    name = str(name).lower().replace("-", "_").replace(" ", "_")
    if name in ("room_reload", "reload"):
        room = kwargs.get("room", args[0] if args else None)
        return room_reload_metric(room, kwargs.get("crew_stat"), kwargs.get("current_power"))
    if name == "cadence":
        room = kwargs.get("room", args[0] if args else None)
        return cadence_metric(room)
    if name == "damage_reduction":
        return damage_reduction_metric(kwargs.get("armor", args[0] if args else None), kwargs.get("tier"))
    if name == "dodge_evasion":
        return dodge_evasion_metric(kwargs.get("dodge", args[0] if args else None), kwargs.get("tier"))
    if name == "effective_damage":
        return effective_damage_metric(kwargs.get("base_damage", args[0] if len(args) > 0 else None),
                                       kwargs.get("armor", args[1] if len(args) > 1 else None), kwargs.get("tier"))
    if name == "escape_chance":
        return escape_chance_metric(kwargs.get("mod", args[0] if len(args) > 0 else None),
                                    kwargs.get("pilot_stat", args[1] if len(args) > 1 else None), kwargs.get("tier"))
    if name == "fire_damage_reduced":
        return fire_damage_reduced_metric(kwargs.get("base_fire_damage", args[0] if len(args) > 0 else None),
                                          kwargs.get("sprinkler_stat", args[1] if len(args) > 1 else None), kwargs.get("tier"))
    if name == "trophy_gain":
        return trophy_gain_metric(kwargs.get("loser_trophies", args[0] if len(args) > 0 else None),
                                  kwargs.get("winner_trophies", args[1] if len(args) > 1 else None), kwargs.get("tier"))
    if name == "crew_stat_at_level":
        return crew_stat_at_level_metric(kwargs.get("level", args[0] if len(args) > 0 else None),
                                         kwargs.get("level_1_value", args[1] if len(args) > 1 else None),
                                         kwargs.get("max_value", args[2] if len(args) > 2 else None), kwargs.get("tier"))
    fn = globals().get(name)
    if callable(fn):
        try:
            return fn(*args, **kwargs)
        except Exception:
            pass
    return None


__all__ = [
    "EvidenceTier", "Unit", "IncompleteMetric", "CombatMetric", "normalize_ship", "normalize_scenario",
    "room_reload_metric", "cadence_metric", "damage_reduction_metric", "dodge_evasion_metric",
    "effective_damage_metric", "escape_chance_metric", "fire_damage_reduced_metric", "trophy_gain_metric",
    "crew_stat_at_level_metric", "calculate_combat_metrics", "calculate_metrics", "compute_metrics",
    "build_metrics", "calculate_metric", "TIER_RANK", "_rank",
]
