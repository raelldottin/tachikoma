"""Combat migration tests (SPEC-16)."""

import os
import pathlib
import unittest

import sdk.combat.domain.models as combat_models
from sdk.combat.adapters.legacy_model_adapter import (
    LegacyModelAdapter,
    MigrationResult,
    adapt,
    adapt_state_crew_member,
    adapt_state_room,
    adapt_state_snapshot,
    adapt_pvp_crew_member,
    adapt_pvp_room,
)
from sdk.pvp.models import CrewMember as PvpCrewMember, CombatRoom as PvpCombatRoom
from sdk.state.snapshot import AccountSnapshot, CrewMember as StateCrewMember, Room as StateRoom


class TestCombatMigration(unittest.TestCase):
    # Verifies: S16-R18
    def test_single_crewmember_and_room_definitions_in_combat(self):
        root = pathlib.Path(os.path.abspath(__file__)).parents[1]
        combat_root = root / "sdk" / "combat"
        definitions = []
        for dirpath, _dirs, files in os.walk(combat_root):
            for filename in files:
                if not filename.endswith(".py"):
                    continue
                path = os.path.join(dirpath, filename)
                with open(path, encoding="utf-8") as handle:
                    text = handle.read()
                if "class CrewMember" in text:
                    definitions.append(("CrewMember", path))
                if "class Room(" in text or "class Room:" in text:
                    definitions.append(("Room", path))
        crew_defs = [p for n, p in definitions if n == "CrewMember"]
        room_defs = [p for n, p in definitions if n == "Room"]
        self.assertEqual(len(crew_defs), 1, crew_defs)
        self.assertEqual(len(room_defs), 1, room_defs)

    # Verifies: S16-R18
    def test_canonical_models_importable(self):
        self.assertTrue(hasattr(combat_models, "CrewMember"))
        self.assertTrue(hasattr(combat_models, "Room"))
        self.assertTrue(hasattr(combat_models, "RoomLoadout"))

    # Verifies: S16-R2
    def test_state_crew_member_conversion_preserves_shared_fields(self):
        legacy = StateCrewMember(character_id="c1", design_id="d1", name="Alice", level=5, fatigue=None, room_id="r1")
        result = adapt_state_crew_member(legacy)
        self.assertIsInstance(result, MigrationResult)
        model, reasons = result
        self.assertEqual(model.name, "Alice")
        self.assertEqual(model.level, 5)
        self.assertEqual(model.assigned_room, "r1")
        self.assertGreater(len(reasons), 0)

    # Verifies: S16-R18
    def test_state_crew_member_lossy_fields_are_recorded(self):
        legacy = StateCrewMember(character_id="c1", design_id="d1", name="Alice", level=5, fatigue=2, room_id=None)
        _model, reasons = adapt_state_crew_member(legacy)
        self.assertIn("fatigue", reasons)
        self.assertIn("character_id", reasons)

    # Verifies: S16-R18
    def test_pvp_crew_member_conversion_is_lossless(self):
        legacy = PvpCrewMember(name="Bob", level=3, rarity=2, training_points=4, abilities={"x": 1})
        model, reasons = adapt_pvp_crew_member(legacy)
        self.assertEqual(model.name, "Bob")
        self.assertEqual(model.level, 3)
        self.assertEqual(model.rarity, 2)
        self.assertEqual(model.training_points, 4)
        self.assertEqual(model.abilities, {"x": 1})
        self.assertEqual(reasons, ())

    # Verifies: S16-R18
    def test_state_room_conversion_preserves_shared_fields(self):
        legacy = StateRoom(room_id="r1", design_id="d1", status=None, level=2, row=3, column=4, design_name="Bridge", room_type="command")
        model, reasons = adapt_state_room(legacy)
        self.assertEqual(model.design_id, "d1")
        self.assertEqual(model.level, 2)
        self.assertEqual(model.position_row, 3)
        self.assertEqual(model.position_col, 4)
        self.assertEqual(model.name, "Bridge")
        self.assertEqual(model.category, "command")
        self.assertIn("room_id", reasons)
        self.assertNotIn("status", reasons)
        self.assertNotIn("capacity", reasons)

    # Verifies: S16-R18
    def test_pvp_room_conversion_is_lossless(self):
        legacy = PvpCombatRoom(design_id="d2", name="Reactor", category="power", level=4, power=10, hp=20, is_powered=True)
        model, reasons = adapt_pvp_room(legacy)
        self.assertEqual(model.design_id, "d2")
        self.assertEqual(model.name, "Reactor")
        self.assertEqual(model.power, 10)
        self.assertEqual(model.hp, 20)
        self.assertEqual(reasons, ())

    # Verifies: S16-R18
    def test_adapter_remembers_reasons_outside_report_context(self):
        adapter = LegacyModelAdapter()
        legacy = StateCrewMember(character_id="c1", design_id="d1", name="Alice", level=5, fatigue=1, room_id=None)
        adapter.adapt_state_crew_member(legacy)
        self.assertIn("fatigue", adapter.reasons)
        self.assertIn("fatigue", adapter.lossy_fields)
        self.assertIn("fatigue", adapter.last_reasons)

    # Verifies: S16-R18
    def test_generic_dispatch(self):
        legacy = StateCrewMember(character_id="c1", design_id="d1", name="Alice", level=5, fatigue=None, room_id=None)
        model, reasons = adapt(legacy)
        self.assertEqual(model.name, "Alice")
        self.assertGreater(len(reasons), 0)

    # Verifies: S16-R18
    def test_result_attribute_access(self):
        legacy = StateCrewMember(character_id="c1", design_id="d1", name="Alice", level=5, fatigue=None, room_id=None)
        result = adapt_state_crew_member(legacy)
        self.assertEqual(result.model.name, "Alice")
        self.assertEqual(result.canonical.name, "Alice")
        self.assertTrue(len(result.reasons) > 0)
        self.assertTrue(len(result.lossy_fields) > 0)


    # Verifies: S16-R18
    def test_state_snapshot_conversion(self):
        from datetime import datetime, timezone
        from sdk.state.snapshot import Resources
        crew = StateCrewMember(character_id="c1", design_id="d1", name="Alice", level=5, fatigue=2, room_id="r1")
        room = StateRoom(room_id="r1", design_id="d1", status="OK", level=2, row=3, column=4, design_name="Bridge", room_type="command", capacity=5)
        legacy = AccountSnapshot(
            account_alias="acct",
            observed_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
            source="capture",
            game_version="1.0",
            hull_level=3,
            trophies=100,
            resources=Resources(minerals=1, gas=2, starbux=3),
            crew=(crew,),
            rooms=(room,),
            research=(),
            inventory=(),
            completeness={},
            notes=("note1",),
            game_identity="gid",
            ship_design_id="s1",
            upgrade_ship_design_id="u1",
            courses=None,
        )
        model, reasons = adapt_state_snapshot(legacy)
        self.assertEqual(model.ship_design_id, "s1")
        self.assertEqual(model.hull_level, 3)
        self.assertEqual(model.trophies, 100)
        self.assertEqual(len(model.crew), 1)
        self.assertEqual(len(model.rooms), 1)
        self.assertEqual(model.room_loadouts, ())
        self.assertEqual(model.assumptions, ("note1",))
        self.assertIn("account_alias", reasons)
        self.assertIn("observed_at", reasons)
        self.assertIn("source", reasons)
        self.assertIn("game_version", reasons)
        self.assertIn("resources", reasons)
        self.assertIn("game_identity", reasons)
        self.assertIn("upgrade_ship_design_id", reasons)
        self.assertIn("room_loadouts", reasons)
        self.assertTrue(any(r.startswith("crew[0].") for r in reasons))
        self.assertTrue(any(r.startswith("rooms[0].") for r in reasons))

    # Verifies: S16-R18
    def test_lossy_reasons_are_data_driven(self):
        legacy = StateCrewMember(character_id="c1", design_id="d1", name="Alice", level=5, fatigue=None, room_id=None)
        _model, reasons = adapt_state_crew_member(legacy)
        self.assertNotIn("fatigue", reasons)

    # Verifies: S16-R18
    def test_no_catch_all_attributes(self):
        import sdk.combat.adapters.legacy_model_adapter as mod
        self.assertFalse(hasattr(mod, "nonexistent_xyz"))
        adapter = LegacyModelAdapter()
        self.assertFalse(hasattr(adapter, "nonexistent_xyz"))


if __name__ == "__main__":
    unittest.main()
