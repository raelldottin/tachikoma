"""Tests for evidence tier propagation (SPEC-16)."""
# Verifies: S16-R3
# Verifies: S16-R4

from __future__ import annotations

import unittest

from sdk.combat.domain.models import CrewMember, RoomLoadout, ShipLoadout, CombatScenario
from sdk.combat.application.calculate_combat import calculate_combat
from sdk.combat.domain.errors import IncompleteMetric
from sdk.pvp.models import EvidenceTier


class CombatEvidenceTests(unittest.TestCase):
    def test_incomplete_metric_for_missing_input(self):
        room = RoomLoadout(design_id="R1", power_draw=2, crew_slots=1, evidence_tier="STATIC")
        crew = CrewMember(name="c1", level=5, rarity=3, evidence_tier="STATIC")
        ship = ShipLoadout(ship_design_id="S1", hull_level=5, crew=(crew,), room_loadouts=(room,),
                          power_balance=10, evidence_tier="STATIC")
        scenario = CombatScenario(name="t", armor=10, dodge=5, evidence_tier="STATIC")
        report = calculate_combat(ship, scenario)
        inc = [m for m in report.metrics if isinstance(m, IncompleteMetric)]
        self.assertTrue(inc)
        for m in inc:
            self.assertIsNone(m.value)
            self.assertTrue(getattr(m, "missing_inputs", None))
            self.assertTrue(getattr(m, "reason", ""))
        self.assertEqual(report.minimum_evidence_tier, EvidenceTier.UNKNOWN)

    def test_cadence_community_tier(self):
        room = RoomLoadout(design_id="R1", reload_time_seconds=5.0, power_draw=2, crew_slots=1,
                           evidence_tier="VERIFIED")
        crew = CrewMember(name="c1", level=5, rarity=3, evidence_tier="VERIFIED")
        ship = ShipLoadout(ship_design_id="S1", hull_level=5, crew=(crew,), room_loadouts=(room,),
                          power_balance=10, evidence_tier="VERIFIED")
        scenario = CombatScenario(name="t", armor=10, dodge=5, evidence_tier="VERIFIED")
        report = calculate_combat(ship, scenario)
        cadence = [m for m in report.metrics if str(getattr(m, "name", "")).startswith("cadence")][0]
        self.assertEqual(cadence.tier, EvidenceTier.COMMUNITY)
        self.assertTrue(getattr(cadence, "heuristic", False))

    def test_report_to_dict_contains_no_secret_values(self):
        room = RoomLoadout(design_id="R1", reload_time_seconds=5.0, power_draw=2, crew_slots=1)
        crew = CrewMember(name="c1", level=5, rarity=3)
        ship = ShipLoadout(ship_design_id="S1", hull_level=5, crew=(crew,), room_loadouts=(room,),
                          power_balance=10)
        scenario = CombatScenario(name="t", armor=10, dodge=5)
        report = calculate_combat(ship, scenario)
        d = report.to_dict()
        for k in ("accessToken", "refreshToken", "password", "deviceKey", "apiKey"):
            self.assertNotIn(k, d)


if __name__ == "__main__":
    unittest.main()
