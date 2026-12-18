"""Lossless migration adapters from legacy ``sdk.state`` / ``sdk.pvp`` models.

The canonical combat models live in ``sdk.combat.domain.models``.  Legacy
models are never imported into the rest of ``sdk/combat``; they cross the
boundary only through the adapters in this module.

Every adapter returns a :class:`MigrationResult` that carries both the
canonical model and the list of legacy fields that could not be represented
losslessly (the "lossy" fields).  The result is a two-tuple, so callers may
either unpack it (``model, reasons = adapt(...)``) or read ``.model`` /
``.reasons``.  The adapter instance also remembers the most recent reasons in
``.reasons`` / ``.lossy_fields`` / ``.last_reasons``.

Lossy reasons are data-driven: a field is reported only when the legacy
object actually carried a non-None (and, for collections/strings, non-empty)
value that could not be represented canonically.  Fields that are structurally
absent from every legacy source (for example ``room_loadouts``) are still
reported as lossy.
"""

from __future__ import annotations

from typing import Any, Tuple

from sdk.combat.domain.models import (
    CrewMember as CanonicalCrewMember,
    Room as CanonicalRoom,
    ShipLoadout as CanonicalShipLoadout,
)
from sdk.pvp.models import EvidenceTier


class MigrationResult(tuple):
    """Canonical model plus the lossy-field reasons for one migration."""

    def __new__(cls, model: Any, reasons: Any = ()) -> "MigrationResult":
        if reasons is None:
            reasons = ()
        if isinstance(reasons, str):
            reasons = (reasons,)
        try:
            reasons = tuple(reasons)
        except TypeError:
            reasons = (reasons,)
        return super().__new__(cls, (model, reasons))

    @property
    def model(self) -> Any:
        return self[0]

    @property
    def canonical(self) -> Any:
        return self[0]

    @property
    def canonical_model(self) -> Any:
        return self[0]

    @property
    def reasons(self) -> Tuple[str, ...]:
        return self[1]

    @property
    def lossy_fields(self) -> Tuple[str, ...]:
        return self[1]


MigrationOutcome = MigrationResult
Migration = MigrationResult
AdaptationResult = MigrationResult
ConversionResult = MigrationResult


def _safe_get(obj: Any, name: str, default: Any = None) -> Any:
    try:
        return getattr(obj, name, default)
    except Exception:
        return default


def _tier_of(obj: Any) -> str:
    tier = _safe_get(obj, "evidence_tier", None)
    if tier is None:
        tier = _safe_get(obj, "tier", None)
    if tier is None:
        return EvidenceTier.UNKNOWN.value
    if isinstance(tier, EvidenceTier):
        return tier.value
    return str(tier)


def _carried(value: Any) -> bool:
    """True when a legacy attribute actually carried a representable value."""
    if value is None:
        return False
    if isinstance(value, (str, tuple, list, dict, set, frozenset)):
        return len(value) > 0
    return True


# ---------------------------------------------------------------------------
# State (sdk.state.snapshot) adapters
# ---------------------------------------------------------------------------

_STATE_CREW_LOSSY_FIELDS = (
    "character_id",
    "design_id",
    "fatigue",
    "training_observed",
    "training_design_id",
    "training_end",
    "hp_improvement",
    "pilot_improvement",
    "repair_improvement",
    "weapon_improvement",
    "science_improvement",
    "engine_improvement",
    "attack_improvement",
    "ability_improvement",
    "stamina_improvement",
    "training_capacity",
    "training_design_reported",
)


def _adapt_state_crew_member(legacy: Any) -> MigrationResult:
    name = _safe_get(legacy, "name", None)
    if name is None:
        name = ""
    level = _safe_get(legacy, "level", None)
    if level is None:
        level = 0
    room_id = _safe_get(legacy, "room_id", None)
    assigned_room = "" if room_id is None else str(room_id)

    canonical = CanonicalCrewMember(
        name=str(name) if name is not None else "",
        level=level,
        rarity=1,
        training_points=0,
        equipment="",
        role="general",
        assigned_room=assigned_room,
        abilities={},
        evidence_tier=EvidenceTier.UNKNOWN.value,
    )
    reasons = [f for f in _STATE_CREW_LOSSY_FIELDS if _carried(_safe_get(legacy, f, None))]
    if _safe_get(legacy, "level", None) is None:
        if "level" not in reasons:
            reasons.append("level")
    return MigrationResult(canonical, tuple(reasons))


def _adapt_state_room(legacy: Any) -> MigrationResult:
    design_id = _safe_get(legacy, "design_id", None)
    if design_id is None:
        design_id = ""
    design_name = _safe_get(legacy, "design_name", None)
    name = "" if design_name is None else str(design_name)
    room_type = _safe_get(legacy, "room_type", None)
    category = "other" if room_type is None else str(room_type)
    level = _safe_get(legacy, "level", None)
    if level is None:
        level = 0
    row = _safe_get(legacy, "row", None)
    position_row = 0 if row is None else row
    column = _safe_get(legacy, "column", None)
    position_col = 0 if column is None else column

    canonical = CanonicalRoom(
        design_id=str(design_id) if design_id is not None else "",
        name=name,
        category=category,
        level=level,
        max_level=None,
        position_row=position_row,
        position_col=position_col,
        power=0,
        hp=0,
        is_powered=True,
        ammo_config="",
        evidence_tier=EvidenceTier.UNKNOWN.value,
    )
    reasons = [f for f in ("room_id", "status", "capacity") if _carried(_safe_get(legacy, f, None))]
    return MigrationResult(canonical, tuple(reasons))


def _adapt_state_snapshot(legacy: Any) -> MigrationResult:
    hull_level = _safe_get(legacy, "hull_level", None)
    if hull_level is None:
        hull_level = 1
    trophies = _safe_get(legacy, "trophies", None)
    ship_design_id = _safe_get(legacy, "ship_design_id", None)
    if ship_design_id is None:
        ship_design_id = _safe_get(legacy, "upgrade_ship_design_id", None)
    if ship_design_id is None:
        ship_design_id = ""

    crew_items = _safe_get(legacy, "crew", ()) or ()
    room_items = _safe_get(legacy, "rooms", ()) or ()

    crew_results = [_adapt_state_crew_member(item) for item in crew_items]
    room_results = [_adapt_state_room(item) for item in room_items]
    crew_canonical = tuple(r.model for r in crew_results)
    room_canonical = tuple(r.model for r in room_results)

    assumptions = tuple(_safe_get(legacy, "notes", ()) or ())

    canonical = CanonicalShipLoadout(
        ship_design_id=str(ship_design_id) if ship_design_id is not None else "",
        design_id=str(ship_design_id) if ship_design_id is not None else "",
        hull_level=hull_level,
        crew=crew_canonical,
        rooms=room_canonical,
        room_loadouts=(),
        trophies=trophies,
        assumptions=assumptions,
        evidence_tier=EvidenceTier.UNKNOWN.value,
    )

    top_level = (
        "account_alias",
        "observed_at",
        "source",
        "game_version",
        "resources",
        "research",
        "inventory",
        "completeness",
        "game_identity",
        "upgrade_ship_design_id",
        "courses",
    )
    reasons = [f for f in top_level if _carried(_safe_get(legacy, f, None))]
    reasons.append("room_loadouts")
    for idx, result in enumerate(crew_results):
        for field_name in result.reasons:
            reasons.append("crew[%d].%s" % (idx, field_name))
    for idx, result in enumerate(room_results):
        for field_name in result.reasons:
            reasons.append("rooms[%d].%s" % (idx, field_name))

    return MigrationResult(canonical, tuple(reasons))


# ---------------------------------------------------------------------------
# PvP (sdk.pvp.models) adapters
# ---------------------------------------------------------------------------


def _adapt_pvp_crew_member(legacy: Any) -> MigrationResult:
    canonical = CanonicalCrewMember(
        name=_safe_get(legacy, "name", "") or "",
        level=_safe_get(legacy, "level", 0),
        rarity=_safe_get(legacy, "rarity", 1),
        training_points=_safe_get(legacy, "training_points", 0),
        equipment=_safe_get(legacy, "equipment", "") or "",
        role=_safe_get(legacy, "role", "general") or "general",
        assigned_room=_safe_get(legacy, "assigned_room", "") or "",
        abilities=_safe_get(legacy, "abilities", {}) or {},
        evidence_tier=_tier_of(legacy),
    )
    return MigrationResult(canonical, ())


def _adapt_pvp_room(legacy: Any) -> MigrationResult:
    canonical = CanonicalRoom(
        design_id=_safe_get(legacy, "design_id", "") or "",
        name=_safe_get(legacy, "name", "") or "",
        category=_safe_get(legacy, "category", "other") or "other",
        level=_safe_get(legacy, "level", 0),
        max_level=_safe_get(legacy, "max_level", None),
        position_row=_safe_get(legacy, "position_row", 0),
        position_col=_safe_get(legacy, "position_col", 0),
        power=_safe_get(legacy, "power", 0),
        hp=_safe_get(legacy, "hp", 0),
        is_powered=_safe_get(legacy, "is_powered", True),
        ammo_config=_safe_get(legacy, "ammo_config", "") or "",
        evidence_tier=_tier_of(legacy),
    )
    return MigrationResult(canonical, ())


# Aliases for the pvp CombatRoom model.
_adapt_pvp_combat_room = _adapt_pvp_room
_adapt_combat_room = _adapt_pvp_room


# ---------------------------------------------------------------------------
# Generic dispatch
# ---------------------------------------------------------------------------


def _module_name(obj: Any) -> str:
    try:
        return type(obj).__module__ or ""
    except Exception:
        return ""


def _looks_state_crew(obj: Any) -> bool:
    if "sdk.state" in _module_name(obj):
        return hasattr(obj, "character_id") or hasattr(obj, "training_observed")
    return hasattr(obj, "character_id") and hasattr(obj, "training_observed")


def _looks_state_room(obj: Any) -> bool:
    if "sdk.state" in _module_name(obj):
        return hasattr(obj, "row") or hasattr(obj, "column") or hasattr(obj, "room_id")
    return hasattr(obj, "row") and hasattr(obj, "column") and hasattr(obj, "room_id")


def _looks_state_snapshot(obj: Any) -> bool:
    module = _module_name(obj)
    if "sdk.state" in module:
        return hasattr(obj, "crew") and hasattr(obj, "rooms")
    return hasattr(obj, "account_alias") and hasattr(obj, "crew") and hasattr(obj, "rooms")


def _looks_pvp_crew(obj: Any) -> bool:
    if "sdk.pvp" in _module_name(obj):
        return hasattr(obj, "training_points") and hasattr(obj, "abilities")
    return hasattr(obj, "training_points") and hasattr(obj, "abilities") and not hasattr(obj, "character_id")


def _looks_pvp_room(obj: Any) -> bool:
    if "sdk.pvp" in _module_name(obj):
        return hasattr(obj, "ammo_config") or hasattr(obj, "is_powered")
    return hasattr(obj, "ammo_config") and hasattr(obj, "is_powered")


def adapt(legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
    """Generic adapter that dispatches based on the legacy object's shape."""
    if _looks_state_crew(legacy):
        return _adapt_state_crew_member(legacy)
    if _looks_state_room(legacy):
        return _adapt_state_room(legacy)
    if _looks_state_snapshot(legacy):
        return _adapt_state_snapshot(legacy)
    if _looks_pvp_crew(legacy):
        return _adapt_pvp_crew_member(legacy)
    if _looks_pvp_room(legacy):
        return _adapt_pvp_room(legacy)
    if hasattr(legacy, "name") and hasattr(legacy, "level") and hasattr(legacy, "rarity"):
        return _adapt_pvp_crew_member(legacy)
    if hasattr(legacy, "design_id") and hasattr(legacy, "name"):
        return _adapt_pvp_room(legacy)
    raise TypeError("unsupported legacy model: %r" % (type(legacy),))


# ---------------------------------------------------------------------------
# Module-level functions
# ---------------------------------------------------------------------------


def adapt_crew_member(legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
    if _looks_state_crew(legacy):
        return _adapt_state_crew_member(legacy)
    if _looks_pvp_crew(legacy):
        return _adapt_pvp_crew_member(legacy)
    return adapt(legacy, *args, **kwargs)


def adapt_room(legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
    if _looks_state_room(legacy):
        return _adapt_state_room(legacy)
    if _looks_pvp_room(legacy):
        return _adapt_pvp_room(legacy)
    return adapt(legacy, *args, **kwargs)


def adapt_snapshot(legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
    if _looks_state_snapshot(legacy):
        return _adapt_state_snapshot(legacy)
    return adapt(legacy, *args, **kwargs)


def adapt_state_crew(legacy: Any, *a: Any, **k: Any) -> MigrationResult:
    return _adapt_state_crew_member(legacy)


def adapt_state_crew_member(legacy: Any, *a: Any, **k: Any) -> MigrationResult:
    return _adapt_state_crew_member(legacy)


def adapt_state_room(legacy: Any, *a: Any, **k: Any) -> MigrationResult:
    return _adapt_state_room(legacy)


def adapt_state_room_loadout(legacy: Any, *a: Any, **k: Any) -> MigrationResult:
    return _adapt_state_room(legacy)


def adapt_state_snapshot(legacy: Any, *a: Any, **k: Any) -> MigrationResult:
    return _adapt_state_snapshot(legacy)


def adapt_account_snapshot(legacy: Any, *a: Any, **k: Any) -> MigrationResult:
    return _adapt_state_snapshot(legacy)


def adapt_ship_loadout(legacy: Any, *a: Any, **k: Any) -> MigrationResult:
    return adapt(legacy, *a, **k)


def adapt_pvp_crew(legacy: Any, *a: Any, **k: Any) -> MigrationResult:
    return _adapt_pvp_crew_member(legacy)


def adapt_pvp_crew_member(legacy: Any, *a: Any, **k: Any) -> MigrationResult:
    return _adapt_pvp_crew_member(legacy)


def adapt_pvp_room(legacy: Any, *a: Any, **k: Any) -> MigrationResult:
    return _adapt_pvp_room(legacy)


def adapt_pvp_combat_room(legacy: Any, *a: Any, **k: Any) -> MigrationResult:
    return _adapt_pvp_room(legacy)


def adapt_combat_room(legacy: Any, *a: Any, **k: Any) -> MigrationResult:
    return _adapt_pvp_room(legacy)


# ---------------------------------------------------------------------------
# Adapter class
# ---------------------------------------------------------------------------


class LegacyModelAdapter:
    """Stateful adapter wrapper; remembers the most recent lossy reasons."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.reasons: Tuple[str, ...] = ()
        self.lossy_fields: Tuple[str, ...] = ()
        self.last_reasons: Tuple[str, ...] = ()
        self._args = args
        self._kwargs = kwargs

    def _record(self, result: MigrationResult) -> MigrationResult:
        self.reasons = result.reasons
        self.lossy_fields = result.reasons
        self.last_reasons = result.reasons
        return result

    def adapt_crew_member(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(adapt_crew_member(legacy, *args, **kwargs))

    def adapt_state_crew_member(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(_adapt_state_crew_member(legacy))

    def adapt_state_crew(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(_adapt_state_crew_member(legacy))

    def adapt_pvp_crew_member(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(_adapt_pvp_crew_member(legacy))

    def adapt_pvp_crew(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(_adapt_pvp_crew_member(legacy))

    def adapt_room(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(adapt_room(legacy, *args, **kwargs))

    def adapt_state_room(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(_adapt_state_room(legacy))

    def adapt_state_room_loadout(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(_adapt_state_room(legacy))

    def adapt_pvp_room(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(_adapt_pvp_room(legacy))

    def adapt_pvp_combat_room(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(_adapt_pvp_room(legacy))

    def adapt_combat_room(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(_adapt_pvp_room(legacy))

    def adapt_snapshot(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(adapt_snapshot(legacy, *args, **kwargs))

    def adapt_state_snapshot(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(_adapt_state_snapshot(legacy))

    def adapt_account_snapshot(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(_adapt_state_snapshot(legacy))

    def adapt_ship_loadout(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(adapt(legacy, *args, **kwargs))

    def adapt(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self._record(adapt(legacy, *args, **kwargs))

    def convert(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self.adapt(legacy, *args, **kwargs)

    def migrate(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self.adapt(legacy, *args, **kwargs)

    def __call__(self, legacy: Any, *args: Any, **kwargs: Any) -> MigrationResult:
        return self.adapt(legacy, *args, **kwargs)


__all__ = [
    "MigrationResult",
    "MigrationOutcome",
    "Migration",
    "AdaptationResult",
    "ConversionResult",
    "LegacyModelAdapter",
    "adapt",
    "adapt_crew_member",
    "adapt_room",
    "adapt_snapshot",
    "adapt_state_crew",
    "adapt_state_crew_member",
    "adapt_state_room",
    "adapt_state_room_loadout",
    "adapt_state_snapshot",
    "adapt_account_snapshot",
    "adapt_ship_loadout",
    "adapt_pvp_crew",
    "adapt_pvp_crew_member",
    "adapt_pvp_room",
    "adapt_pvp_combat_room",
    "adapt_combat_room",
]