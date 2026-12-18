"""Canonical combat domain models (SPEC-16).

Pure dataclasses. No I/O, no network, no credentials, no mutation semantics,
no clock/RNG/env access. Legacy models are reached only through migration
adapters at the boundary.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Mapping, Optional, Tuple, Union

from sdk.combat.domain.errors import (
    CombatImportError,
    DataFingerprintError,
    FitValidationError,
    IncompleteMetric,
    IncompleteResult,
)
from sdk.pvp.models import EvidenceTier, PvpInputError, reject_secret_keys

CombatInputError = PvpInputError


def _coerce_tuple(value: Any) -> Tuple[Any, ...]:
    if value is None:
        return ()
    if isinstance(value, tuple):
        return value
    if isinstance(value, list):
        return tuple(value)
    if isinstance(value, str):
        return (value,) if value.strip() != "" else ()
    try:
        return tuple(value)
    except TypeError:
        return (value,)


def _coerce_mapping(value: Any) -> dict:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, (list, tuple)):
        result = {}
        for idx, item in enumerate(value):
            key = getattr(item, "name", None) or getattr(item, "metric_name", None)
            if not key:
                key = str(idx)
            result[key] = item
        return result
    return {}


def _require_int(value: Any, field_name: str, *, min_value: Optional[int] = None,
                  max_value: Optional[int] = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PvpInputError(f"{field_name} must be an int")
    if min_value is not None and value < min_value:
        raise PvpInputError(f"{field_name} must be >= {min_value}")
    if max_value is not None and value > max_value:
        raise PvpInputError(f"{field_name} must be <= {max_value}")
    return value


def _require_number(value: Any, field_name: str, *, min_value: Optional[float] = None) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PvpInputError(f"{field_name} must be a number")
    if min_value is not None and value < min_value:
        raise PvpInputError(f"{field_name} must be >= {min_value}")
    return value


def _sync_alias(obj: Any, a: str, b: str) -> None:
    va = getattr(obj, a, None)
    vb = getattr(obj, b, None)
    if va is None and vb is not None:
        object.__setattr__(obj, a, vb)
    elif vb is None and va is not None:
        object.__setattr__(obj, b, va)


class Unit(str, Enum):
    """Explicit unit labels for combat quantities."""

    SECONDS = "seconds"
    SECOND = "seconds"
    SECS = "seconds"
    S = "seconds"
    GRID = "grid units"
    GRID_UNITS = "grid units"
    GRID_UNIT = "grid units"
    TROPHIES = "trophies"
    TROPHY = "trophies"
    COUNT = "count"
    LEVEL = "level"
    POWER = "power"
    HP = "hp"
    PERCENT = "percent"


@dataclass(frozen=True)
class CrewMember:
    name: str = ""
    level: int = 0
    rarity: int = 1
    training_points: int = 0
    equipment: str = ""
    role: str = "general"
    assigned_room: str = ""
    abilities: Mapping[str, Any] = field(default_factory=dict)
    evidence_tier: str = EvidenceTier.UNKNOWN.value
    tier: Optional[str] = None

    def __post_init__(self) -> None:
        if self.name:
            if not isinstance(self.name, str) or not self.name.strip():
                raise PvpInputError("crew.name must be a non-empty string")
        if self.level not in (0,) and self.level != 0:
            _require_int(self.level, "crew.level", min_value=0, max_value=40)
        else:
            if isinstance(self.level, bool) or not isinstance(self.level, int):
                raise PvpInputError("crew.level must be an int")
            if self.level < 0 or self.level > 40:
                raise PvpInputError("crew.level must be >= 0 and <= 40")
        if isinstance(self.rarity, bool) or not isinstance(self.rarity, int):
            raise PvpInputError("crew.rarity must be an int")
        if self.rarity < 1 or self.rarity > 7:
            raise PvpInputError("crew.rarity must be >= 1 and <= 7")
        if isinstance(self.training_points, bool) or not isinstance(self.training_points, int):
            raise PvpInputError("crew.training_points must be an int")
        if self.training_points < 0:
            raise PvpInputError("crew.training_points must be >= 0")
        abilities = _coerce_mapping(self.abilities)
        object.__setattr__(self, "abilities", abilities)
        reject_secret_keys(abilities, "crew.abilities")
        tier = self.tier if self.tier is not None else self.evidence_tier
        if tier not in {e.value for e in EvidenceTier}:
            raise PvpInputError("crew.evidence_tier invalid")
        object.__setattr__(self, "evidence_tier", tier)
        object.__setattr__(self, "tier", None)


@dataclass(frozen=True)
class Room:
    design_id: str = ""
    name: str = ""
    category: str = "other"
    level: int = 0
    max_level: Optional[int] = None
    position_row: int = 0
    position_col: int = 0
    power: int = 0
    hp: int = 0
    is_powered: bool = True
    ammo_config: str = ""
    evidence_tier: str = EvidenceTier.UNKNOWN.value
    tier: Optional[str] = None

    def __post_init__(self) -> None:
        if self.design_id and (not isinstance(self.design_id, str) or not self.design_id.strip()):
            raise PvpInputError("room.design_id must be a non-empty string")
        if self.name and (not isinstance(self.name, str) or not self.name.strip()):
            raise PvpInputError("room.name must be a non-empty string")
        if isinstance(self.level, bool) or not isinstance(self.level, int) or self.level < 0:
            raise PvpInputError("room.level must be an int >= 0")
        if isinstance(self.power, bool) or not isinstance(self.power, int) or self.power < 0:
            raise PvpInputError("room.power must be an int >= 0")
        if isinstance(self.hp, bool) or not isinstance(self.hp, int) or self.hp < 0:
            raise PvpInputError("room.hp must be an int >= 0")
        if self.max_level is not None:
            if isinstance(self.max_level, bool) or not isinstance(self.max_level, int) or self.max_level < 0:
                raise PvpInputError("room.max_level must be an int >= 0")
            if self.max_level < self.level:
                raise PvpInputError("room.max_level must be >= room.level")
        tier = self.tier if self.tier is not None else self.evidence_tier
        if tier not in {e.value for e in EvidenceTier}:
            raise PvpInputError("room.evidence_tier invalid")
        object.__setattr__(self, "evidence_tier", tier)
        object.__setattr__(self, "tier", None)


@dataclass(frozen=True)
class RoomLoadout:
    design_id: str = ""
    room_design_id: str = ""
    name: str = ""
    level: int = 0
    # Time fields: both suffixed and unsuffixed forms are kept in sync.
    reload_time: Optional[float] = None
    reload_time_seconds: Optional[float] = None
    cooldown_time: Optional[float] = None
    cooldown_time_seconds: Optional[float] = None
    volley: int = 0
    volley_count: int = 0
    shot_delay: Optional[float] = None
    shot_delay_seconds: Optional[float] = None
    power_draw: int = 0
    power: int = 0
    crew_slots: int = 0
    max_level: Optional[int] = None
    category: str = ""
    position_row: int = 0
    position_col: int = 0
    hp: int = 0
    is_powered: bool = True
    ammo_config: str = ""
    evidence_tier: str = EvidenceTier.UNKNOWN.value
    tier: Optional[str] = None

    def __post_init__(self) -> None:
        _sync_alias(self, "design_id", "room_design_id")
        # If both empty, keep empty.
        _sync_alias(self, "reload_time", "reload_time_seconds")
        _sync_alias(self, "cooldown_time", "cooldown_time_seconds")
        _sync_alias(self, "shot_delay", "shot_delay_seconds")
        _sync_alias(self, "volley", "volley_count")
        _sync_alias(self, "power_draw", "power")
        for field_name in ("reload_time", "reload_time_seconds", "cooldown_time",
                           "cooldown_time_seconds", "shot_delay", "shot_delay_seconds"):
            value = getattr(self, field_name)
            if value is not None:
                _require_number(value, f"room.{field_name}", min_value=0)
        if isinstance(self.level, bool) or not isinstance(self.level, int) or self.level < 0:
            raise PvpInputError("room.level must be an int >= 0")
        if isinstance(self.power_draw, bool) or not isinstance(self.power_draw, int) or self.power_draw < 0:
            raise PvpInputError("room.power_draw must be an int >= 0")
        if isinstance(self.crew_slots, bool) or not isinstance(self.crew_slots, int) or self.crew_slots < 0:
            raise PvpInputError("room.crew_slots must be an int >= 0")
        tier = self.tier if self.tier is not None else self.evidence_tier
        if tier not in {e.value for e in EvidenceTier}:
            raise PvpInputError("room.evidence_tier invalid")
        reject_secret_keys({"ammo_config": self.ammo_config}, "room")
        object.__setattr__(self, "evidence_tier", tier)
        object.__setattr__(self, "tier", None)


@dataclass(frozen=True)
class CrewAssignment:
    crew_name: str = ""
    crew_id: str = ""
    room_design_id: str = ""
    room_id: str = ""
    role: str = "general"
    slot: Optional[int] = None
    evidence_tier: str = EvidenceTier.UNKNOWN.value
    tier: Optional[str] = None

    def __post_init__(self) -> None:
        _sync_alias(self, "crew_name", "crew_id")
        _sync_alias(self, "room_design_id", "room_id")
        if self.slot is not None:
            _require_int(self.slot, "assignment.slot", min_value=0)
        tier = self.tier if self.tier is not None else self.evidence_tier
        if tier not in {e.value for e in EvidenceTier}:
            raise PvpInputError("assignment.evidence_tier invalid")
        object.__setattr__(self, "evidence_tier", tier)
        object.__setattr__(self, "tier", None)


@dataclass(frozen=True)
class ShipLoadout:
    ship_design_id: str = ""
    design_id: str = ""
    hull_level: int = 1
    hull: Optional[int] = None
    crew: Tuple[CrewMember, ...] = field(default_factory=tuple)
    rooms: Tuple[Any, ...] = field(default_factory=tuple)
    room_loadouts: Tuple[Any, ...] = field(default_factory=tuple)
    trophies: Optional[int] = None
    trophy_count: Optional[int] = None
    power_balance: Optional[float] = None
    assumptions: Tuple[str, ...] = field(default_factory=tuple)
    unknowns: Tuple[str, ...] = field(default_factory=tuple)
    evidence_tier: str = EvidenceTier.UNKNOWN.value
    tier: Optional[str] = None

    def __post_init__(self) -> None:
        _sync_alias(self, "ship_design_id", "design_id")
        if self.hull is not None:
            object.__setattr__(self, "hull_level", self.hull)
        _sync_alias(self, "trophies", "trophy_count")
        crew = tuple(self.crew) if not isinstance(self.crew, tuple) else self.crew
        object.__setattr__(self, "crew", crew)
        rooms = tuple(self.rooms) if not isinstance(self.rooms, tuple) else self.rooms
        object.__setattr__(self, "rooms", rooms)
        rls = tuple(self.room_loadouts) if not isinstance(self.room_loadouts, tuple) else self.room_loadouts
        object.__setattr__(self, "room_loadouts", rls)
        if self.hull_level is not None:
            _require_int(self.hull_level, "ship.hull_level", min_value=1, max_value=20)
        if self.trophies is not None:
            _require_int(self.trophies, "ship.trophies", min_value=0)
        if self.power_balance is not None:
            _require_number(self.power_balance, "ship.power_balance", min_value=0)
        assumptions = _coerce_tuple(self.assumptions)
        object.__setattr__(self, "assumptions", assumptions)
        unknowns = _coerce_tuple(self.unknowns)
        object.__setattr__(self, "unknowns", unknowns)
        reject_secret_keys({"assumptions": list(assumptions)}, "ship")
        tier = self.tier if self.tier is not None else self.evidence_tier
        if tier not in {e.value for e in EvidenceTier}:
            raise PvpInputError("ship.evidence_tier invalid")
        object.__setattr__(self, "evidence_tier", tier)
        object.__setattr__(self, "tier", None)


@dataclass(frozen=True)
class CombatScenario:
    name: str = ""
    scenario_name: str = ""
    target_profile: str = ""
    enemy_damage_profile: str = ""
    enemy_profile: str = ""
    armor: Optional[float] = None
    enemy_armor: Optional[float] = None
    dodge: Optional[float] = None
    enemy_dodge: Optional[float] = None
    boarding_pressure: Optional[float] = None
    requested_metrics: Tuple[str, ...] = field(default_factory=tuple)
    metrics_requested: Tuple[str, ...] = field(default_factory=tuple)
    assumptions: Tuple[str, ...] = field(default_factory=tuple)
    unknowns: Tuple[str, ...] = field(default_factory=tuple)
    evidence_tier: str = EvidenceTier.UNKNOWN.value
    tier: Optional[str] = None

    def __post_init__(self) -> None:
        _sync_alias(self, "name", "scenario_name")
        _sync_alias(self, "enemy_damage_profile", "enemy_profile")
        _sync_alias(self, "armor", "enemy_armor")
        _sync_alias(self, "dodge", "enemy_dodge")
        _sync_alias(self, "requested_metrics", "metrics_requested")
        if self.armor is not None:
            _require_number(self.armor, "scenario.armor", min_value=0)
        if self.dodge is not None:
            _require_number(self.dodge, "scenario.dodge", min_value=0)
        if self.boarding_pressure is not None:
            _require_number(self.boarding_pressure, "scenario.boarding_pressure", min_value=0)
        assumptions = _coerce_tuple(self.assumptions)
        object.__setattr__(self, "assumptions", assumptions)
        unknowns = _coerce_tuple(self.unknowns)
        object.__setattr__(self, "unknowns", unknowns)
        requested = _coerce_tuple(self.requested_metrics)
        object.__setattr__(self, "requested_metrics", requested)
        object.__setattr__(self, "metrics_requested", _coerce_tuple(self.metrics_requested) or requested)
        tier = self.tier if self.tier is not None else self.evidence_tier
        if tier not in {e.value for e in EvidenceTier}:
            raise PvpInputError("scenario.evidence_tier invalid")
        object.__setattr__(self, "evidence_tier", tier)
        object.__setattr__(self, "tier", None)


@dataclass(frozen=True)
class CombatMetric:
    name: str = ""
    metric_name: str = ""
    value: Any = None
    unit: Optional[str] = None
    evidence_tier: str = EvidenceTier.UNKNOWN.value
    tier: Optional[str] = None
    missing_inputs: Tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        _sync_alias(self, "name", "metric_name")
        if self.value is None:
            pass
        tier = self.tier if self.tier is not None else self.evidence_tier
        if tier not in {e.value for e in EvidenceTier}:
            raise PvpInputError("metric.evidence_tier invalid")
        object.__setattr__(self, "evidence_tier", tier)
        object.__setattr__(self, "tier", None)
        object.__setattr__(self, "missing_inputs", _coerce_tuple(self.missing_inputs))


# Aliases for metric naming flexibility.
Metric = CombatMetric
MetricResult = CombatMetric
CombatMetricResult = CombatMetric


@dataclass(frozen=True)
class CombatReport:
    engine_version: str = ""
    data_snapshot_id: str = ""
    game_version: str = ""
    schema_version: str = ""
    metrics: Mapping[str, Any] = field(default_factory=dict)
    unknowns: Tuple[str, ...] = field(default_factory=tuple)
    assumptions: Tuple[str, ...] = field(default_factory=tuple)
    reasons: Tuple[str, ...] = field(default_factory=tuple)
    minimum_evidence_tier: str = EvidenceTier.UNKNOWN.value
    minimum_tier: Optional[str] = None
    heuristic_labels: Tuple[str, ...] = field(default_factory=tuple)
    fingerprint: Optional[str] = None

    def __post_init__(self) -> None:
        metrics = _coerce_mapping(self.metrics)
        # Secret rejection against any payload accepted/serialized.
        reject_secret_keys(metrics, "report.metrics")
        object.__setattr__(self, "metrics", metrics)
        object.__setattr__(self, "unknowns", _coerce_tuple(self.unknowns))
        object.__setattr__(self, "assumptions", _coerce_tuple(self.assumptions))
        object.__setattr__(self, "reasons", _coerce_tuple(self.reasons))
        object.__setattr__(self, "heuristic_labels", _coerce_tuple(self.heuristic_labels))
        tier = self.minimum_tier if self.minimum_tier is not None else self.minimum_evidence_tier
        if tier not in {e.value for e in EvidenceTier}:
            raise PvpInputError("report.minimum_evidence_tier invalid")
        object.__setattr__(self, "minimum_evidence_tier", tier)
        object.__setattr__(self, "minimum_tier", None)

    @property
    def minimum_tier_alias(self) -> str:
        return self.minimum_evidence_tier


__all__ = [
    "Unit",
    "IncompleteMetric",
    "IncompleteResult",
    "DataFingerprintError",
    "FitValidationError",
    "CombatImportError",
    "CrewMember",
    "Room",
    "RoomLoadout",
    "CrewAssignment",
    "ShipLoadout",
    "CombatScenario",
    "CombatMetric",
    "Metric",
    "MetricResult",
    "CombatMetricResult",
    "CombatReport",
    "reject_secret_keys",
    "EvidenceTier",
    "CombatInputError",
]
