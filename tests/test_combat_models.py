"""Canonical combat model tests (SPEC-16)."""

import unittest

from sdk.combat.domain.errors import FitValidationError, IncompleteMetric, IncompleteResult
from sdk.combat.domain.models import (
    CombatMetric,
    CombatReport,
    CombatScenario,
    CrewAssignment,
    CrewMember,
    Room,
    RoomLoadout,
    ShipLoadout,
    Unit,
)
from sdk.pvp.models import EvidenceTier, PvpInputError


class TestCombatModels(unittest.TestCase):
    # Verifies: S16-R2
    def test_one_crewmember_and_room_definition(self):
        import sdk.combat.domain.models as m

        self.assertTrue(hasattr(m, "CrewMember"))
        self.assertTrue(hasattr(m, "Room"))

    # Verifies: S16-R5
    def test_room_reload_and_cooldown_separate(self):
        room = RoomLoadout(reload_time_seconds=5.0, cooldown_time_seconds=1.0)
        self.assertEqual(room.reload_time_seconds, 5.0)
        self.assertEqual(room.cooldown_time_seconds, 1.0)
        self.assertEqual(room.reload_time, 5.0)
        self.assertEqual(room.cooldown_time, 1.0)

    # Verifies: S16-R13
    def test_scenario_profiles_differ(self):
        a = CombatScenario(name="a", armor=10.0, boarding_pressure=1.0, assumptions=("x",))
        b = CombatScenario(name="b", armor=20.0, boarding_pressure=2.0, assumptions=("y",))
        self.assertNotEqual(a.assumptions, b.assumptions)
        self.assertNotEqual(a.armor, b.armor)

    # Verifies: S16-R15
    def test_explicit_units(self):
        self.assertEqual(Unit.SECONDS.value, "seconds")
        self.assertEqual(Unit.GRID.value, "grid units")
        self.assertEqual(Unit.TROPHIES.value, "trophies")
        metric = CombatMetric(name="t", value=1.0, unit=Unit.SECONDS.value)
        self.assertEqual(metric.unit, "seconds")

    # Verifies: S16-R4
    def test_incomplete_metric_has_no_value(self):
        inc = IncompleteMetric(metric_name="m", missing_inputs=("x",), reason="missing")
        self.assertIsNone(inc.value)
        self.assertEqual(inc.metric_name, "m")
        self.assertEqual(inc.missing_inputs, ("x",))
        self.assertEqual(inc.reason, "missing")

    # Verifies: S16-R4
    def test_incomplete_result_has_no_value(self):
        inc = IncompleteResult(missing_inputs=("x",), reason="missing")
        self.assertIsNone(inc.value)

    # Verifies: S16-R19
    def test_secret_rejection_in_crew(self):
        with self.assertRaises(PvpInputError):
            CrewMember(name="c", level=1, rarity=1, abilities={"password": "x"})

    def test_fit_validation_error_structured(self):
        err = FitValidationError(constraint="power", entity="room1", reason="overloaded")
        self.assertEqual(err.constraint, "power")
        self.assertEqual(err.entity, "room1")


if __name__ == "__main__":
    unittest.main()
