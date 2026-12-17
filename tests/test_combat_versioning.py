"""Versioning and fingerprint tests for combat snapshots.

# Verifies: S16-R3
# Verifies: S16-R5
# Verifies: S16-R6
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from sdk.combat.adapters.static_snapshot_loader import (
    CombatDataSnapshot,
    DataFingerprintError,
    StaticSnapshotLoader,
    compute_fingerprint,
)


class TestCombatVersioning(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.versions = {
            "data_version": "1.0.0",
            "engine_version": "0.1.0",
            "game_version": "1.0+settings.1",
            "schema_version": "1",
        }
        self.good_fp = compute_fingerprint(
            self.versions["data_version"],
            self.versions["engine_version"],
            self.versions["game_version"],
            self.versions["schema_version"],
        )
        snapshot = {
            "snapshot_id": "snap-001",
            **self.versions,
            "fingerprint": self.good_fp,
            "rooms": [
                {
                    "design_id": "railgun",
                    "reload_time_s": 5.0,
                    "cooldown_time_s": 1.0,
                }
            ],
        }
        (self.data_dir / "good.json").write_text(json.dumps(snapshot), encoding="utf-8")
        bad = dict(snapshot)
        bad["snapshot_id"] = "snap-bad"
        bad["fingerprint"] = "0" * 64
        (self.data_dir / "bad.json").write_text(json.dumps(bad), encoding="utf-8")
        wrong_ver = dict(snapshot)
        wrong_ver["snapshot_id"] = "snap-wrongver"
        wrong_ver["data_version"] = "2.0.0"
        wrong_ver["fingerprint"] = self.good_fp
        (self.data_dir / "wrongver.json").write_text(json.dumps(wrong_ver), encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_fingerprint_is_lowercase_sha256_of_canonical_versions(self) -> None:
        expected = hashlib.sha256(
            json.dumps(self.versions, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        self.assertEqual(self.good_fp, expected)
        self.assertEqual(self.good_fp, self.good_fp.lower())
        self.assertEqual(len(self.good_fp), 64)

    def test_matching_snapshot_loads_and_versions_present(self) -> None:
        loader = StaticSnapshotLoader(self.data_dir)
        snap = loader.load("good")
        self.assertIsInstance(snap, CombatDataSnapshot)
        self.assertEqual(snap.snapshot_id, "snap-001")
        self.assertEqual(snap.data_version, "1.0.0")
        self.assertEqual(snap.engine_version, "0.1.0")
        self.assertEqual(snap.game_version, "1.0+settings.1")
        self.assertEqual(snap.schema_version, "1")
        self.assertEqual(snap.fingerprint, self.good_fp)
        self.assertEqual(snap.data_snapshot_id, "snap-001")
        self.assertNotEqual(snap.data_snapshot_id, snap.fingerprint)

    def test_mismatched_fingerprint_raises_and_not_used(self) -> None:
        loader = StaticSnapshotLoader(self.data_dir)
        with self.assertRaises(DataFingerprintError):
            loader.load("bad")
        with self.assertRaises(DataFingerprintError):
            loader.load("wrongver")

    def test_explicit_expected_fingerprint_mismatch_raises(self) -> None:
        loader = StaticSnapshotLoader(self.data_dir)
        with self.assertRaises(DataFingerprintError):
            loader.load("good", expected_fingerprint="f" * 64)

    def test_reload_and_cooldown_remain_separate(self) -> None:
        loader = StaticSnapshotLoader(self.data_dir)
        snap = loader.load("good")
        room = snap.rooms[0]
        self.assertEqual(room["reload_time_s"], 5.0)
        self.assertEqual(room["cooldown_time_s"], 1.0)
        self.assertNotEqual(room["reload_time_s"], room["cooldown_time_s"])

    def test_matching_snapshot_loads_via_alias_methods(self) -> None:
        loader = StaticSnapshotLoader(self.data_dir)
        for method_name in ("load_snapshot", "load_by_id", "get", "fetch", "read"):
            method = getattr(loader, method_name)
            snap = method("good")
            self.assertEqual(snap.fingerprint, self.good_fp)


if __name__ == "__main__":
    unittest.main()
