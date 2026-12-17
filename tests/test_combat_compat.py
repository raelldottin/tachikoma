"""Compatibility / evidence-tier tests for the combat engine (SPEC-16)."""

import unittest

from sdk.combat.adapters.compat_ledger_adapter import CompatLedgerAdapter
from sdk.combat.compat.evidence import (
    EvidenceTier,
    TIER_ORDER,
    TIER_RANK,
    coerce_tier,
    minimum_evidence_tier,
    tier_rank,
)
from sdk.pvp.models import EvidenceTier as CanonicalEvidenceTier


class TestCombatCompatEvidence(unittest.TestCase):
    # Verifies: S16-R3
    def test_tier_ordering(self):
        self.assertEqual(tier_rank("UNKNOWN"), 0)
        self.assertEqual(tier_rank("COMMUNITY"), 1)
        self.assertEqual(tier_rank("STATIC"), 2)
        self.assertEqual(tier_rank("CAPTURED"), 3)
        self.assertEqual(tier_rank("VERIFIED"), 4)
        self.assertEqual(
            [t.value for t in TIER_ORDER],
            ["UNKNOWN", "COMMUNITY", "STATIC", "CAPTURED", "VERIFIED"],
        )

    # Verifies: S16-R3
    def test_minimum_evidence_tier_lowest(self):
        self.assertEqual(
            minimum_evidence_tier([EvidenceTier.VERIFIED, EvidenceTier.COMMUNITY]),
            EvidenceTier.COMMUNITY,
        )
        self.assertEqual(
            minimum_evidence_tier(EvidenceTier.CAPTURED, EvidenceTier.VERIFIED),
            EvidenceTier.CAPTURED,
        )
        self.assertEqual(minimum_evidence_tier([]), EvidenceTier.UNKNOWN)
        self.assertEqual(minimum_evidence_tier(None), EvidenceTier.UNKNOWN)

    # Verifies: S16-R3
    def test_minimum_evidence_tier_strings(self):
        self.assertEqual(
            minimum_evidence_tier(["VERIFIED", "static"]), EvidenceTier.STATIC
        )

    # Verifies: S16-R3
    def test_coerce_unknown_default(self):
        self.assertEqual(coerce_tier(None), EvidenceTier.UNKNOWN)
        self.assertEqual(coerce_tier("nope"), EvidenceTier.UNKNOWN)

    # Verifies: S16-R3
    def test_canonical_evidence_tier_reused(self):
        self.assertIs(EvidenceTier, CanonicalEvidenceTier)


class TestCombatCompatLedger(unittest.TestCase):
    # Verifies: S16-R18
    def test_adapter_exposes_ledger(self):
        adapter = CompatLedgerAdapter()
        self.assertTrue(hasattr(adapter, "ledger"))
        self.assertTrue(hasattr(adapter, "entries"))
        # Should not raise.
        list(adapter)

    # Verifies: S16-R11
    def test_adapter_check_compatibility(self):
        adapter = CompatLedgerAdapter(target_version="1.0")
        report = adapter.check_compatibility("1.0")
        self.assertIsNotNone(report)

    # Verifies: S16-R9
    def test_adapter_entries_for_client_method(self):
        adapter = CompatLedgerAdapter()
        result = adapter.entries_for_client_method("no-such-method")
        self.assertEqual(tuple(result), ())

    # Verifies: S16-R18
    def test_record_deprecation(self):
        adapter = CompatLedgerAdapter()
        rec = adapter.record_deprecation(
            legacy="CrewMember", canonical="sdk.combat.domain.models.CrewMember",
            owning_slice="COMBAT-015", reason="legacy definition",
        )
        self.assertIsNotNone(rec)
        self.assertTrue(len(adapter.deprecations) >= 1)


if __name__ == "__main__":
    unittest.main()
