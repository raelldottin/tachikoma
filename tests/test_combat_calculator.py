"""Tests for combat metric calculation (SPEC-16)."""
# Verifies: S16-R3
# Verifies: S16-R9
# Verifies: S16-R10
# Verifies: S16-R14

from __future__ import annotations

import unittest

from sdk.combat.domain.models import CrewMember, RoomLoadout, ShipLoadout, CombatScenario, Unit
from sdk.combat.application.calculate_combat import calculate_combat
from sdk.combat.domain.errors import IncompleteMetric


def _make_ship(**ship_kwargs):
    room = RoomLoadout(
        design_id="R1",
        reload_time_seconds=5.0,
        cooldown_time_seconds=1.0,
        power_draw=2,
        crew_slots=1,
        evidence_tier="STATIC",
    )
    crew = CrewMember(name="c1", level=5, rarity=3, evidence_tier="STATIC")
    kwargs = dict(ship_design_id="S1", hull_level=5, crew=(crew,), room_loadouts=(room,),
                  power_balance=10, evidence_tier="STATIC")
    kwargs.update(ship_kwargs)
    return ShipLoadout(**kwargs)


class CombatCalculatorTests(unittest.TestCase):
    def test_room_reload_and_cooldown_separate(self):
        ship = _make_ship()
        scenario = CombatScenario(name="t", armor=10, dodge=5, evidence_tier="STATIC")
        report = calculate_combat(ship, scenario)
        room_reload = [m for m in report.metrics if str(m.name).startswith("room_reload")][0]
        self.assertIsNotNone(room_reload.value)
        self.assertEqual(getattr(room_reload, "unit"), Unit.SECONDS)
        self.assertEqual(ship.room_loadouts[0].cooldown_time_seconds, 1.0)
        self.assertEqual(ship.room_loadouts[0].reload_time_seconds, 5.0)

    def test_minimum_evidence_tier_propagates(self):
        ship = _make_ship()
        scenario = CombatScenario(name="t", armor=10, dodge=5, evidence_tier="COMMUNITY")
        report = calculate_combat(ship, scenario)
        self.assertTrue(str(report.minimum_evidence_tier).endswith("COMMUNITY"))

    def test_heuristic_labels_present(self):
        ship = _make_ship()
        scenario = CombatScenario(name="t", armor=10, dodge=5, evidence_tier="STATIC")
        report = calculate_combat(ship, scenario)
        self.assertTrue(report.heuristic_labels)
        self.assertTrue(any("heuristic" in str(h).lower() or "community" in str(h).lower()
                            for h in report.heuristic_labels))

    def test_delegates_to_game_formulas(self):
        import sdk.game_formulas as gf
        ship = _make_ship()
        scenario = CombatScenario(name="t", armor=10, dodge=5, evidence_tier="STATIC")
        report = calculate_combat(ship, scenario)
        room_reload = [m for m in report.metrics if str(m.name).startswith("room_reload")][0]
        expected = gf.room_reload(5.0, 0, 2, 2)
        self.assertAlmostEqual(room_reload.value, expected)

    def test_missing_required_input_incomplete(self):
        room = RoomLoadout(design_id="R2", power_draw=2, crew_slots=1, evidence_tier="STATIC")
        crew = CrewMember(name="c1", level=5, rarity=3, evidence_tier="STATIC")
        ship = ShipLoadout(ship_design_id="S1", hull_level=5, crew=(crew,), room_loadouts=(room,),
                          power_balance=10, evidence_tier="STATIC")
        scenario = CombatScenario(name="t", armor=10, dodge=5, evidence_tier="STATIC")
        report = calculate_combat(ship, scenario)
        inc = [m for m in report.metrics if isinstance(m, IncompleteMetric)]
        self.assertTrue(inc, "expected an IncompleteMetric for missing reload time")
        self.assertTrue(all(getattr(m, "value", None) is None for m in inc))
        self.assertTrue(str(report.minimum_evidence_tier).endswith("UNKNOWN"))

    def test_version_fields_present(self):
        ship = _make_ship()
        scenario = CombatScenario(name="t", armor=10, dodge=5, evidence_tier="STATIC")
        report = calculate_combat(ship, scenario, engine_version="1.0", game_version="V1",
                                  schema_version="1", data_snapshot_id="snap-1")
        d = report.to_dict()
        self.assertEqual(d["engine_version"], "1.0")
        self.assertEqual(d["game_version"], "V1")
        self.assertEqual(d["schema_version"], "1")
        self.assertEqual(d["data_snapshot_id"], "snap-1")
        self.assertEqual(d["ENGINE_VERSION"], "1.0")

    def test_report_hash_deterministic(self):
        ship = _make_ship()
        scenario = CombatScenario(name="t", armor=10, dodge=5, evidence_tier="STATIC")
        r1 = calculate_combat(ship, scenario)
        r2 = calculate_combat(ship, scenario)
        self.assertEqual(r1.stable_hash(), r2.stable_hash())
        self.assertEqual(hash(r1), hash(r2))


if __name__ == "__main__":
    unittest.main()
