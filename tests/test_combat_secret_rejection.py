"""Combat secret rejection tests (SPEC-16)."""

import unittest

from sdk.combat.domain.errors import reject_secret_keys
from sdk.combat.domain.models import CombatReport, CrewMember
from sdk.pvp.models import PvpInputError


class TestCombatSecretRejection(unittest.TestCase):
    # Verifies: S16-R19
    def test_crew_member_rejects_secret(self):
        with self.assertRaises(PvpInputError):
            CrewMember(name="c", level=1, rarity=1, abilities={"token": "secret"})

    # Verifies: S16-R19
    def test_report_rejects_secret_metric(self):
        with self.assertRaises(PvpInputError):
            CombatReport(metrics={"password": "secret"})

    # Verifies: S16-R19
    def test_reject_secret_keys_direct(self):
        with self.assertRaises(PvpInputError):
            reject_secret_keys({"nested": {"device_key": "x"}})


if __name__ == "__main__":
    unittest.main()
