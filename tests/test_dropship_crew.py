"""The dropship's crew sold for minerals: bought once a day by the daily run, never the starbux (hero) crew.

The dropship offers LiveOps@CommonCrewId for its CharacterDesign@MineralCost; buying it is
UserService/CollectDailyReward2?dailyRewardStatus=CommonCrew&argument=<CommonCrewId>, and User@DailyRewardStatus is a
bit mask of what was taken today (game client enum DailyRewardStatus: Box 1, CommonCrew 2, HeroCrew 4, ...). The pure
rules live in sdk/dropship.py; the client step is Client.buyDropshipMineralCrew. No network: the client tests run
against tests/fakes/pss_server.py.
"""

import unittest
from unittest.mock import MagicMock

from sdk.client import Client
from sdk.dropship import BOX, COMMON_CREW, HERO_CREW, MineralCrewOffer, Skip, plan_mineral_crew, reward_taken
from tests.fakes.pss_server import FakePss
from tests.fakes.state import CharacterDesign, default_world
from tests.test_daily_run_offline_e2e import assert_every_step_ran, baseline, run_daily

DESIGN = {"@CharacterDesignId": "77", "@CharacterDesignName": "Dropship Recruit", "@MineralCost": "5000",
          "@GasCost": "0"}


def plan(common_crew_id="77", design=DESIGN, status="1", minerals=60000):
    return plan_mineral_crew(common_crew_id, design, status, minerals)


class RewardFlagTests(unittest.TestCase):
    def test_flags_match_the_game_client_enum(self):
        self.assertEqual((BOX, COMMON_CREW, HERO_CREW), (1, 2, 4))

    def test_each_flag_is_read_from_the_bit_mask(self):
        cases = {"0": (False, False), "1": (True, False), "2": (False, True), "3": (True, True),
                 "9": (True, False), "6": (False, True), "255": (True, True)}
        for status, (box, crew) in cases.items():
            with self.subTest(status=status):
                self.assertIs(reward_taken(status, BOX), box)
                self.assertIs(reward_taken(status, COMMON_CREW), crew)

    def test_an_unreadable_status_is_unknown_not_untaken(self):
        for status in (None, "", "Box", "-1", "1.5", " 1"):
            with self.subTest(status=status):
                self.assertIsNone(reward_taken(status, COMMON_CREW))


class PlanMineralCrewTests(unittest.TestCase):
    def test_offers_the_dropship_crew_when_affordable_and_not_yet_bought(self):
        self.assertEqual(plan(), MineralCrewOffer("77", "Dropship Recruit", 5000))

    def test_no_crew_on_the_dropship(self):
        for crew_id in (None, "", "0", "abc", "-3"):
            with self.subTest(crew_id=crew_id):
                self.assertEqual(plan(common_crew_id=crew_id), Skip("no crew is sold on the dropship today"))

    def test_already_bought_today(self):
        for status in ("2", "3", "7"):
            with self.subTest(status=status):
                self.assertEqual(plan(status=status), Skip("the dropship crew was already bought today"))

    def test_unknown_status_never_buys(self):
        self.assertEqual(plan(status=None), Skip("today's dropship status is unknown"))

    def test_the_box_or_hero_crew_being_taken_does_not_block_the_mineral_crew(self):
        for status in ("0", "1", "4", "5", "8"):
            with self.subTest(status=status):
                self.assertIsInstance(plan(status=status), MineralCrewOffer)

    def test_unknown_design(self):
        self.assertEqual(plan(design=None), Skip("the dropship crew's design is unknown"))

    def test_an_unknown_or_zero_mineral_cost_is_never_treated_as_free(self):
        for cost in (None, "", "lots", "-5", "0", "1.5"):
            with self.subTest(cost=cost):
                design = {k: v for k, v in DESIGN.items() if k != "@MineralCost"}
                if cost is not None:
                    design["@MineralCost"] = cost
                self.assertEqual(plan(design=design), Skip("the dropship crew has no mineral price"))

    def test_a_crew_that_also_costs_gas_is_not_bought(self):
        self.assertEqual(plan(design={**DESIGN, "@GasCost": "10"}), Skip("the dropship crew also costs gas"))

    def test_an_unreadable_gas_cost_is_not_bought_but_a_missing_one_is_zero(self):
        self.assertEqual(plan(design={**DESIGN, "@GasCost": "x"}), Skip("the dropship crew also costs gas"))
        design = {k: v for k, v in DESIGN.items() if k != "@GasCost"}
        self.assertEqual(plan(design=design), MineralCrewOffer("77", "Dropship Recruit", 5000))

    def test_minerals_must_be_strictly_above_the_price(self):
        self.assertEqual(plan(minerals=5001), MineralCrewOffer("77", "Dropship Recruit", 5000))
        for minerals in (5000, 4999, 0):
            with self.subTest(minerals=minerals):
                self.assertEqual(plan(minerals=minerals),
                                 Skip(f"not enough minerals: have {minerals}, need more than 5000"))

    def test_unknown_minerals_never_buy(self):
        for minerals in (None, "", "many"):
            with self.subTest(minerals=minerals):
                self.assertEqual(plan(minerals=minerals), Skip("the mineral total is unknown"))

    def test_minerals_may_be_given_as_text(self):
        self.assertEqual(plan(minerals="60000"), MineralCrewOffer("77", "Dropship Recruit", 5000))

    def test_a_design_without_a_name_is_still_bought_under_its_id(self):
        design = {k: v for k, v in DESIGN.items() if k != "@CharacterDesignName"}
        self.assertEqual(plan(design=design), MineralCrewOffer("77", "design 77", 5000))


def dropship_world(*, cost=5000, minerals=60000, status="1", gas_cost=None, crew_id="77"):
    world = default_world()
    world.character_designs.append(CharacterDesign("77", "Dropship Recruit", mineral_cost=cost, gas_cost=gas_cost))
    world.dropship_common_crew_id = crew_id
    world.resources.mineral = minerals
    world.account.daily_reward_status = status
    return world


def buys(daily):
    return [e for e in daily.fake.exchanges
            if e.path == "/UserService/CollectDailyReward2" and "CommonCrew" in str(e.params.get("dailyRewardStatus"))]


class DailyRunDropshipCrewTests(unittest.TestCase):
    def test_the_default_world_sends_nothing_for_the_dropship_crew(self):
        daily = baseline()
        self.assertEqual(daily.paths_by_step().get("buyDropshipMineralCrew"), ())

    def test_the_daily_run_buys_the_mineral_crew_once(self):
        fake = FakePss(dropship_world())
        daily = run_daily(fake)
        self.assertEqual(daily.code, 0, daily.log[-2000:])
        self.assertEqual(fake.violations, [])
        # The price is on the design: this step reads the designs (upgradeCharacters then reuses them).
        self.assertEqual(daily.paths_by_step()["buyDropshipMineralCrew"],
                         ("GET /CharacterService/ListAllCharacterDesigns2", "POST /UserService/CollectDailyReward2"))
        self.assertNotIn("GET /CharacterService/ListAllCharacterDesigns2", daily.paths_by_step()["upgradeCharacters"])
        self.assertEqual([dict(e.params) for e in buys(daily)][0]["argument"], "77")
        self.assertIn("Dropship Recruit", [c.name for c in fake.state.characters])
        self.assertEqual(int(fake.state.account.daily_reward_status) & 2, 2)
        self.assertIn("Bought Dropship Recruit from the dropship for 5000 minerals.", daily.log)
        assert_every_step_ran(self, daily)

    def test_a_second_run_the_same_day_buys_nothing(self):
        fake = FakePss(dropship_world())
        run_daily(fake)
        second = run_daily(fake)
        self.assertEqual(second.code, 0, second.log[-2000:])
        self.assertEqual(second.paths_by_step()["buyDropshipMineralCrew"], ())
        self.assertEqual(fake.violations, [])
        self.assertIn("the dropship crew was already bought today", second.log)

    def test_not_enough_minerals_sends_nothing(self):
        fake = FakePss(dropship_world(cost=10 ** 9))
        daily = run_daily(fake)
        self.assertEqual(daily.code, 0, daily.log[-2000:])
        self.assertEqual(buys(daily), [])
        self.assertIn("not enough minerals", daily.log)
        self.assertNotIn("Dropship Recruit", [c.name for c in fake.state.characters])

    def test_a_gas_priced_crew_sends_nothing(self):
        fake = FakePss(dropship_world(gas_cost=50))
        daily = run_daily(fake)
        self.assertEqual(daily.code, 0, daily.log[-2000:])
        self.assertEqual(buys(daily), [])
        self.assertIn("the dropship crew also costs gas", daily.log)

    def test_never_buys_the_hero_crew(self):
        fake = FakePss(dropship_world())
        daily = run_daily(fake)
        self.assertFalse([e for e in daily.fake.exchanges
                          if "HeroCrew" in str(e.params.get("dailyRewardStatus"))])

    def test_box_taken_with_the_crew_bought_is_not_collected_again(self):
        # Regression: collectDailyReward compared @DailyRewardStatus with "1", so a status of 3 (box and crew taken)
        # sent the box collect again and got "You already collected this reward."
        fake = FakePss(dropship_world(status="3"))
        daily = run_daily(fake)
        self.assertEqual(daily.code, 0, daily.log[-2000:])
        self.assertEqual(daily.paths_by_step()["collectDailyReward"], ())
        self.assertEqual(daily.paths_by_step()["buyDropshipMineralCrew"], ())
        self.assertEqual(fake.violations, [])

    def test_a_refused_purchase_never_fails_the_run(self):
        fake = FakePss(dropship_world())
        fake.state.dropship_refuses = True
        daily = run_daily(fake)
        self.assertEqual(daily.code, 0, daily.log[-2000:])
        self.assertEqual(len(buys(daily)), 1)
        self.assertIn("The dropship crew was not bought: the server refused the request.", daily.log)
        self.assertNotIn("Dropship Recruit", [c.name for c in fake.state.characters])


def stub_client(status="1", minerals="60000", reply='<UserService><CollectDailyReward><User DailyRewardStatus="3"/>'
                                                     '</CollectDailyReward></UserService>'):
    """A Client whose reads are already loaded and whose request() returns ``reply``; no network."""
    client = Client.__new__(Client)
    client.info = {"@Name": "TestCaptain", "@DailyRewardStatus": status}
    client.todayLiveOps = {"LiveOpsService": {"GetTodayLiveOps": {"LiveOps": {"@CommonCrewId": "77"}}}}
    client.allCharacterDesigns = {"CharacterService": {"ListAllCharacterDesigns": {"CharacterDesigns": {
        "CharacterDesign": [DESIGN]}}}}
    client.mineralTotal = minerals
    client.baseUrl = "https://api.example.invalid"
    client.accessToken = "token-redacted"
    client.user = MagicMock(isAuthorized=True)
    client.request = MagicMock(return_value=MagicMock(text=reply))
    return client


class ClientStepTests(unittest.TestCase):
    def test_a_purchase_records_the_crew_bit_and_spends_the_minerals_for_the_rest_of_the_run(self):
        client = stub_client()
        self.assertTrue(client.buyDropshipMineralCrew())
        self.assertEqual(client.info["@DailyRewardStatus"], "3")
        self.assertEqual(client.mineralTotal, "55000")
        self.assertTrue(client.buyDropshipMineralCrew())
        self.assertEqual(client.request.call_count, 1)

    def test_the_request_names_the_mineral_crew_and_its_id(self):
        client = stub_client()
        client.buyDropshipMineralCrew()
        url = client.request.call_args.args[0]
        self.assertIn("/UserService/CollectDailyReward2?dailyRewardStatus=CommonCrew&argument=77&", url)
        self.assertEqual(client.request.call_args.args[1], "POST")

    def test_a_refusal_returns_false_and_changes_nothing(self):
        client = stub_client(reply='<CollectDailyReward errorMessage="An error occurred."/>')
        self.assertFalse(client.buyDropshipMineralCrew())
        self.assertEqual((client.info["@DailyRewardStatus"], client.mineralTotal), ("1", "60000"))

    def test_no_reply_returns_false(self):
        client = stub_client()
        client.request.return_value = None
        self.assertFalse(client.buyDropshipMineralCrew())

    def test_an_error_is_logged_redacted_and_returns_false(self):
        client = stub_client()
        client.request.side_effect = RuntimeError("boom accessToken=abc123")
        with self.assertLogs(level="ERROR") as logs:
            self.assertFalse(client.buyDropshipMineralCrew())
        self.assertFalse(any("abc123" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
