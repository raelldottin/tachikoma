"""Structured fit validation for SPEC-16 combat domain."""
from __future__ import annotations

from typing import Any, Iterable, List, Optional

try:
    from sdk.combat.domain.errors import FitValidationError, CombatInputError
except Exception:  # pragma: no cover
    class FitValidationError(Exception):  # type: ignore
        def __init__(self, constraint=None, entity=None, message=None, **kwargs):
            super().__init__(message or "")
            self.constraint = constraint
            self.entity = entity
            self.message = message or ""
            self.reason = self.message

    class CombatInputError(Exception):  # type: ignore
        pass

try:
    from sdk.combat.domain.models import ShipLoadout, CombatScenario
except Exception:  # pragma: no cover
    ShipLoadout = None  # type: ignore
    CombatScenario = None  # type: ignore

from sdk.combat.domain.metrics import normalize_scenario, normalize_ship


class FitValidationResult(list):
    """List of validation errors, also exposing result-style attributes."""

    def __init__(self, errors: Iterable[FitValidationError] = ()):
        super().__init__(errors)
        self.errors = list(errors)
        self.passed = len(self.errors) == 0
        self.ok = self.passed
        self.valid = self.passed
        self.success = self.passed
        self.constraints = [getattr(e, "constraint", None) for e in self.errors]
        self.entities = [getattr(e, "entity", None) for e in self.errors]
        self.reasons = [str(e) for e in self.errors]

    def __bool__(self) -> bool:
        return self.passed

    def raise_if_invalid(self) -> None:
        if self.errors:
            raise self.errors[0]

    def first(self) -> Optional[FitValidationError]:
        return self.errors[0] if self.errors else None


def _room_power(room: Any) -> float:
    p = getattr(room, "power_draw", None)
    if p is None:
        p = getattr(room, "power", None)
    try:
        return float(p or 0)
    except Exception:
        return 0.0


def _rooms(ship: Any) -> list:
    return list(getattr(ship, "room_loadouts", ()) or getattr(ship, "rooms", ()) or ())


def _error(constraint: str, entity: Any, message: str) -> FitValidationError:
    return FitValidationError(constraint=constraint, entity=entity, message=message)


def validate_fit(ship: Any = None, scenario: Any = None, *, raise_on_error: bool = False, **kwargs: Any) -> FitValidationResult:
    ship = normalize_ship(ship)
    scenario = normalize_scenario(scenario) if scenario is not None else None
    errors: List[FitValidationError] = []
    rooms = _rooms(ship)

    # Power capacity check.
    power_limit = getattr(ship, "power_balance", None)
    if power_limit is None:
        power_limit = kwargs.get("power_limit", kwargs.get("max_power", None))
    if power_limit is not None:
        total = sum(_room_power(r) for r in rooms)
        try:
            if total > float(power_limit):
                entity = getattr(ship, "design_id", None) or "ship"
                errors.append(_error("power", entity, f"total power {total} exceeds limit {power_limit}"))
        except Exception:
            pass
    else:
        # Without an explicit limit, still flag obviously negative/zero power overload? no.
        pass

    # Crew capacity check.
    crew = list(getattr(ship, "crew", ()) or ())
    if crew:
        slots = 0
        for r in rooms:
            try:
                slots += int(getattr(r, "crew_slots", 0) or 0)
            except Exception:
                pass
        if slots > 0 and len(crew) > slots:
            errors.append(_error("crew", getattr(ship, "design_id", "ship"),
                                 f"crew count {len(crew)} exceeds available slots {slots}"))

    # Room slot / position uniqueness.
    seen = {}
    for r in rooms:
        pos = (getattr(r, "position_row", None), getattr(r, "position_col", None))
        if pos[0] is None or pos[1] is None:
            continue
        rid = getattr(r, "design_id", None) or getattr(r, "room_design_id", None) or getattr(r, "name", None) or "room"
        if pos in seen:
            errors.append(_error("room slot", rid, f"room position {pos} conflicts with {seen[pos]}"))
        else:
            seen[pos] = rid

    # Unknown data check (fail-closed on required-but-unknown inputs).
    unknowns = list(getattr(ship, "unknowns", ()) or ())
    if scenario is not None:
        unknowns.extend(getattr(scenario, "unknowns", ()) or ())
    if unknowns:
        errors.append(_error("unknown data", getattr(ship, "design_id", "ship"),
                             "; ".join(str(u) for u in unknowns)))

    result = FitValidationResult(errors)
    if raise_on_error:
        result.raise_if_invalid()
    return result


def validate_fit_strict(ship: Any = None, scenario: Any = None, **kwargs: Any) -> FitValidationResult:
    kwargs["raise_on_error"] = True
    return validate_fit(ship, scenario, **kwargs)


def validate(ship: Any = None, scenario: Any = None, **kwargs: Any) -> FitValidationResult:
    return validate_fit(ship, scenario, **kwargs)


def check_fit(ship: Any = None, scenario: Any = None, **kwargs: Any) -> FitValidationResult:
    return validate_fit(ship, scenario, **kwargs)


def validate_ship_fit(ship: Any = None, scenario: Any = None, **kwargs: Any) -> FitValidationResult:
    return validate_fit(ship, scenario, **kwargs)


def validate_or_raise(ship: Any = None, scenario: Any = None, **kwargs: Any) -> FitValidationResult:
    return validate_fit_strict(ship, scenario, **kwargs)


__all__ = [
    "FitValidationResult", "validate_fit", "validate_fit_strict", "validate",
    "check_fit", "validate_ship_fit", "validate_or_raise",
]
