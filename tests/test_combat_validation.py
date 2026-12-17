"""Tests for fit validation (SPEC-16)."""
# Verifies: S16-R14
# Verifies: S16-R13

from __future__ import annotations

import unittest

from sdk.combat.domain.models import CrewMember, RoomLoadout, ShipLoadout
from sdk.combat.application.validate_fit import validate_fit, validate_fit_strict, FitValidationResult
from sdk.combat.domain.errors import FitValidationError


def _overloaded_ship():
    room = RoomLoadout(design_id="R1", reload_time_seconds=5.0, power_draw=20, crew_slots=1)
    crew = CrewMember(name="c1", level=5, rarity=3)
    return ShipLoadout(ship_design_id="S1", hull_level=5, crew=(crew,), room_loadouts=(room,), power_balance=10)


class FitValidationTests(unittest.TestCase):
    def test_overloaded_fit_returns_structured_error(self):
        ship = _overloaded_ship()
        result = validate_fit(ship)
        self.assertIsInstance(result, FitValidationResult)
        self.assertFalse(result.passed)
        self.assertTrue(result.errors)
        err = result.errors[0]
        self.assertIsInstance(err, FitValidationError)
        self.assertEqual(err.constraint, "power")
        self.assertIsNotNone(err.entity)

    def test_overloaded_fit_strict_raises(self):
        ship = _overloaded_ship()
        with self.assertRaises(FitValidationError) as ctx:
            validate_fit_strict(ship)
        self.assertEqual(ctx.exception.constraint, "power")
        self.assertIsNotNone(ctx.exception.entity)

    def test_valid_fit_passes(self):
        room = RoomLoadout(design_id="R1", reload_time_seconds=5.0, power_draw=2, crew_slots=1)
        crew = CrewMember(name="c1", level=5, rarity=3)
        ship = ShipLoadout(ship_design_id="S1", hull_level=5, crew=(crew,), room_loadouts=(room,), power_balance=10)
        result = validate_fit(ship)
        self.assertTrue(result.passed)
        self.assertFalse(result.errors)

    def test_crew_over_capacity(self):
        room = RoomLoadout(design_id="R1", reload_time_seconds=5.0, power_draw=2, crew_slots=1)
        crew = tuple(CrewMember(name=f"c{i}", level=5, rarity=3) for i in range(3))
        ship = ShipLoadout(ship_design_id="S1", hull_level=5, crew=crew, room_loadouts=(room,), power_balance=10)
        result = validate_fit(ship)
        self.assertFalse(result.passed)
        self.assertTrue(any(e.constraint == "crew" for e in result.errors))


if __name__ == "__main__":
    unittest.main()
