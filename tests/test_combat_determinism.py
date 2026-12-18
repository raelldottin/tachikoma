"""Determinism tests for combat reports (SPEC-16)."""
# Verifies: S16-R6
# Verifies: S16-R7

from __future__ import annotations

import unittest

from sdk.combat.domain.models import CrewMember, RoomLoadout, ShipLoadout, CombatScenario
from sdk.combat.application.calculate_combat import calculate_combat


def _inputs():
    room = RoomLoadout(design_id="R1", reload_time_seconds=5.0, cooldown_time_seconds=1.0,
                       power_draw=2, crew_slots=1, evidence_tier="STATIC")
    crew = CrewMember(name="c1", level=5, rarity=3, evidence_tier="STATIC")
    ship = ShipLoadout(ship_design_id="S1", hull_level=5, crew=(crew,), room_loadouts=(room,),
                      power_balance=10, evidence_tier="STATIC")
    scenario = CombatScenario(name="t", armor=10, dodge=5, evidence_tier="STATIC")
    return ship, scenario


class CombatDeterminismTests(unittest.TestCase):
    def test_identical_inputs_produce_identical_hash(self):
        ship, scenario = _inputs()
        r1 = calculate_combat(ship, scenario)
        r2 = calculate_combat(ship, scenario)
        self.assertEqual(r1.stable_hash(), r2.stable_hash())
        self.assertEqual(r1.to_dict(), r2.to_dict())

    def test_different_inputs_produce_different_hash(self):
        ship, scenario = _inputs()
        r1 = calculate_combat(ship, scenario)
        scenario2 = CombatScenario(name="t2", armor=20, dodge=5, evidence_tier="STATIC")
        r2 = calculate_combat(ship, scenario2)
        self.assertNotEqual(r1.stable_hash(), r2.stable_hash())

    def test_report_json_deterministic(self):
        ship, scenario = _inputs()
        r1 = calculate_combat(ship, scenario)
        r2 = calculate_combat(ship, scenario)
        self.assertEqual(r1.to_json(), r2.to_json())


if __name__ == "__main__":
    unittest.main()
