"""Tests for combat report rendering (SPEC-16 S16-R3, R6, R13, R15)."""

import json
import unittest

from sdk.combat.reporting.combat_report import (
    CombatReport,
    CombatMetric,
    EvidenceTier,
    UNIT_SECONDS,
    UNIT_GRID_UNITS,
    UNIT_TROPHIES,
)
from sdk.combat.adapters.report_renderer import ReportRenderer


class CombatReportTests(unittest.TestCase):
    # Verifies: S16-R6
    def test_version_fields_present_and_distinct_snapshot_id(self):
        report = CombatReport(
            engine_version="eng-1",
            data_snapshot_id="snap-42",
            game_version="1.0",
            schema_version="1",
        )
        d = report.to_dict()
        self.assertEqual(d["engine_version"], "eng-1")
        self.assertEqual(d["data_snapshot_id"], "snap-42")
        self.assertEqual(d["game_version"], "1.0")
        self.assertEqual(d["schema_version"], "1")
        self.assertEqual(d["ENGINE_VERSION"], "eng-1")
        self.assertEqual(d["DATA_SNAPSHOT_ID"], "snap-42")

    # Verifies: S16-R15
    def test_serialized_units_for_time_distance_trophy(self):
        report = CombatReport(
            engine_version="e",
            data_snapshot_id="s",
            game_version="g",
            schema_version="1",
            metrics=[
                CombatMetric(name="reload", value=5.0, unit=UNIT_SECONDS, tier=EvidenceTier.VERIFIED),
                CombatMetric(name="range", value=3, unit=UNIT_GRID_UNITS, tier=EvidenceTier.COMMUNITY),
                CombatMetric(name="trophies", value=1200, unit=UNIT_TROPHIES, tier=EvidenceTier.CAPTURED),
            ],
        )
        text = report.to_json()
        d = json.loads(text)
        for m in d["metrics"]:
            self.assertIn("unit", m)
            self.assertTrue(m["unit"])
        self.assertIn("seconds", text)
        self.assertIn("grid units", text)
        self.assertIn("trophies", text)
        rendered = ReportRenderer().render(report)
        self.assertIn("seconds", rendered)

    # Verifies: S16-R3
    def test_minimum_evidence_tier_computed_as_lowest(self):
        report = CombatReport(
            engine_version="e",
            data_snapshot_id="s",
            game_version="g",
            schema_version="1",
            metrics=[
                CombatMetric(name="a", value=1, unit="seconds", tier=EvidenceTier.VERIFIED),
                CombatMetric(name="b", value=2, unit="seconds", tier=EvidenceTier.COMMUNITY),
            ],
        )
        self.assertEqual(report.minimum_evidence_tier, EvidenceTier.COMMUNITY)
        report2 = CombatReport(
            engine_version="e",
            data_snapshot_id="s",
            game_version="g",
            schema_version="1",
            metrics=[CombatMetric(name="x", value=None, unit="seconds")],
        )
        self.assertEqual(report2.minimum_evidence_tier, EvidenceTier.UNKNOWN)

    # Verifies: S16-R13
    def test_assumptions_listed(self):
        report = CombatReport(
            engine_version="e",
            data_snapshot_id="s",
            game_version="g",
            schema_version="1",
            assumptions=["enemy armor 100", "dodge 0.1"],
        )
        d = report.to_dict()
        self.assertIn("enemy armor 100", d["assumptions"])
        rendered = ReportRenderer().render(report)
        self.assertIn("enemy armor 100", rendered)

    # Verifies: S16-R3
    def test_unknowns_reasons_heuristic_labels_carried(self):
        report = CombatReport(
            engine_version="e",
            data_snapshot_id="s",
            game_version="g",
            schema_version="1",
            unknowns=["min_trophies_for_hull"],
            reasons=["reload-only cadence is community"],
            heuristic_labels=["native_weapon_targeting is heuristic coverage score"],
        )
        d = report.to_dict()
        self.assertIn("min_trophies_for_hull", d["unknowns"])
        self.assertIn("reload-only cadence is community", d["reasons"])
        self.assertTrue(any("heuristic" in h for h in d["heuristic_labels"]))

    # Verifies: S16-R15
    def test_incomplete_metric_has_no_value_and_unit(self):
        m = CombatMetric(name="missing", value=None, unit=UNIT_SECONDS, tier=EvidenceTier.UNKNOWN)
        self.assertIsNone(m.value)
        self.assertEqual(m.unit, UNIT_SECONDS)
        self.assertTrue(m.is_incomplete)

    # Verifies: S16-R6
    def test_deterministic_hash_equal(self):
        r1 = CombatReport(engine_version="e", data_snapshot_id="s", game_version="g",
                          schema_version="1", metrics=[CombatMetric(name="a", value=1, unit="seconds")])
        r2 = CombatReport(engine_version="e", data_snapshot_id="s", game_version="g",
                          schema_version="1", metrics=[CombatMetric(name="a", value=1, unit="seconds")])
        self.assertEqual(r1.stable_hash(), r2.stable_hash())

    # Verifies: S16-R15
    def test_secret_keys_rejected(self):
        from sdk.combat.reporting.combat_report import reject_secret_keys
        with self.assertRaises(Exception):
            reject_secret_keys({"token": "abc"})

    # Verifies: S16-R3
    def test_renderer_machine_readable(self):
        report = CombatReport(engine_version="e", data_snapshot_id="s", game_version="g", schema_version="1",
                             metrics=[CombatMetric(name="a", value=1, unit=UNIT_SECONDS)])
        out = ReportRenderer().render_json(report)
        parsed = json.loads(out)
        self.assertIn("metrics", parsed)
        self.assertEqual(parsed["metrics"][0]["unit"], UNIT_SECONDS)


if __name__ == "__main__":
    unittest.main()
