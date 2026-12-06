"""Offline fleet regressions for an explicit research lab-upgrade refusal.

The real ``Client`` and ``ClientSnapshotProvider`` run behind ``FakePss``.
No network traffic or live account access is used.
"""

import os
import tempfile
import unittest
from datetime import timezone
from pathlib import Path

import requests

from sdk.client import Client
from sdk.device import Device
from sdk.execution import ActionRunner
from sdk.journal import GameplayJournal, read_events
from sdk.policy import ActionRequest, DesignData, Plan, PolicyConfig
from sdk.scheduler import DailyScheduler, SchedulerConfig
from sdk.state import ClientSnapshotProvider
from tests.fakes.pss_server import FakePss, error_envelope
from tests.fakes.state import FAKE_PASSWORD, default_world
from tests.synthetic_fixtures import SYNTHETIC_EMAIL

RESEARCH_ID = "10"
LAB_REFUSAL_BODY = error_envelope("ResearchService", "AddResearch", "Please upgrade your lab room.")
ADD_RESEARCH_PATH = "/ResearchService/AddResearch"


class ResearchThenReward:
    """Plan a non-idempotent research request followed by a safe continuation."""

    name = "research-then-reward"

    def plan(self, snapshot, design, config):
        return Plan(
            self.name,
            snapshot.account_alias,
            snapshot.observed_at.isoformat(),
            (
                ActionRequest("add_research", {"research_design_id": RESEARCH_ID}, "research"),
                ActionRequest("collect_daily_reward", {}, "daily reward"),
            ),
            (),
        )


class RealClientResearchRefusalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tachikoma-research-refusal-")
        self.addCleanup(self.tmp.cleanup)
        cwd = os.getcwd()
        os.chdir(self.tmp.name)  # Device() reads and writes ./.device.
        self.addCleanup(os.chdir, cwd)
        self.dir = Path(self.tmp.name)
        world = default_world()
        world.typed_resource_items = True
        self.fake = FakePss(world)

    def stack(self):
        client = Client(
            Device(language="en"),
            {"allow_email_password_login": True, "checksum_key": "5343", "savy_checksum": "Savvy!s0d@"},
        )
        self.assertTrue(client.login(SYNTHETIC_EMAIL, FAKE_PASSWORD))

        def clock():
            return self.fake.clock.now.replace(tzinfo=timezone.utc)

        provider = ClientSnapshotProvider(client, "alpha", clock=clock)
        journal = GameplayJournal(self.dir / "alpha.log")
        runner = ActionRunner("alpha", client, provider, journal, clock=clock)
        scheduler = DailyScheduler(
            runner,
            ResearchThenReward(),
            DesignData(),
            PolicyConfig(),
            SchedulerConfig(),
            clock=clock,
        )
        return journal, runner, scheduler

    def research_requests(self):
        return [exchange for exchange in self.fake.exchanges if exchange.path == ADD_RESEARCH_PATH]

    def test_explicit_lab_refusal_is_definite_non_success_and_scheduler_continues(self):
        self.fake.fail(ADD_RESEARCH_PATH, body=LAB_REFUSAL_BODY)
        with self.fake.install():
            journal, runner, scheduler = self.stack()
            report = scheduler.run(execute=True)

        self.assertEqual(len(self.research_requests()), 1)
        self.assertEqual([r.design_id for r in self.fake.state.researches], ["1", "2", "3", "4"])
        [event] = [event for event in read_events(journal.path) if event.action_id == "add_research"]
        self.assertEqual((event.outcome, event.attempted, event.response_ok, event.error_class),
                         ("not-observed", True, False, None))
        self.assertEqual(event.reason, "server refused: lab upgrade required")
        journal_text = journal.path.read_text(encoding="utf-8")
        self.assertNotIn("Please upgrade your lab room.", journal_text)
        self.assertNotIn("LAB_UPGRADE_REQUIRED", journal_text)
        self.assertEqual([result.outcome for result in report.results], ["not-observed", "verified"])
        self.assertIsNone(report.stop_reason)
        self.assertEqual((self.fake.violations, self.fake.unknown), ([], []))

    def test_timeout_stays_uncertain_and_does_not_replay_research(self):
        self.fake.fail(ADD_RESEARCH_PATH, raises=requests.ReadTimeout, times=11)
        with self.fake.install():
            journal, runner, scheduler = self.stack()
            report = scheduler.run(execute=True)
            before_replay = len(self.research_requests())
            second = scheduler.run(execute=True)

        self.assertEqual(report.results[0].outcome, "unknown")
        self.assertIsNotNone(report.stop_reason)
        self.assertIn("add_research outcome uncertain", report.stop_reason)
        self.assertGreater(before_replay, 1)  # transport retries are separate from the runner's one call
        self.assertEqual(len(self.research_requests()), before_replay)
        self.assertEqual(second.results, ())
        second_stop = second.stop_reason
        self.assertTrue(second_stop is not None and second_stop.startswith("runner refused add_research"), second_stop)
        self.assertFalse(any(result.action_id == "add_research" and result.attempted for result in second.results))
        self.assertEqual(read_events(journal.path)[0].outcome, "unknown")

    def test_failed_follow_up_ship_read_stays_uncertain_even_after_explicit_refusal(self):
        self.fake.fail(ADD_RESEARCH_PATH, body=LAB_REFUSAL_BODY)
        self.fake.fail(
            "/ShipService/GetShipByUserId",
            status=404,
            times=1,
            when=lambda params: any(exchange.path == ADD_RESEARCH_PATH for exchange in self.fake.exchanges),
        )
        with self.fake.install():
            journal, runner, scheduler = self.stack()
            report = scheduler.run(execute=True)
            before_replay = len(self.research_requests())
            second = scheduler.run(execute=True)

        self.assertEqual(report.results[0].outcome, "unknown")
        self.assertIsNotNone(report.stop_reason)
        self.assertIn("add_research outcome uncertain", report.stop_reason)
        self.assertEqual(len(self.research_requests()), before_replay)
        self.assertEqual(second.results, ())
        second_stop = second.stop_reason
        self.assertTrue(second_stop is not None and second_stop.startswith("runner refused add_research"), second_stop)
        self.assertEqual(read_events(journal.path)[0].outcome, "unknown")
        self.assertEqual(self.fake.violations, [])

    def test_verified_research_start_still_works(self):
        with self.fake.install():
            journal, runner, scheduler = self.stack()
            report = scheduler.run(execute=True)

        self.assertEqual(len(self.research_requests()), 1)
        self.assertEqual([(r.design_id, r.state) for r in self.fake.state.researches],
                         [("1", "Completed"), ("2", "Completed"), ("3", "Completed"), ("4", "Completed"),
                          (RESEARCH_ID, "Researching")])
        self.assertEqual([result.outcome for result in report.results], ["verified", "verified"])
        self.assertEqual((self.fake.violations, self.fake.unknown), ([], []))


if __name__ == "__main__":
    unittest.main()
