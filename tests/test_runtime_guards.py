#!/usr/bin/env python3
"""Deterministic unit test coverage for runtime response-shape guards,

SMTP pre-validation, exit semantics aggregation, and nonfatal gameplay execution.
"""

import contextlib
import inspect
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qsl, urlsplit
from xml.sax.saxutils import quoteattr

import requests

from sdk.client import (
    BOOST_AMOUNT_TOO_LOW,
    DAILY_REWARD_ALREADY_COLLECTED,
    EXPECTED_REFUSALS,
    FREE_STARBUX_REFUSED,
    LAB_ROOM_TYPES,
    MARKER_NOT_AT_STAR_SYSTEM,
    ROOM_UPGRADE_BLOCKERS,
    SHIP_UPGRADE_REQUIRED,
    Client,
    _extract_collection,
    _lab_first_order,
    expected_refusal,
)
from sdk.device import Device
from tests.synthetic_fixtures import SYNTHETIC_ACCESS_TOKEN

# The client steps run.main() calls on a default run (no --run-battle, SMTP off), in the order it calls them.
RUN_MAIN_STEPS = (
    "heartbeat",
    "purchaseScorchedPodIfAffordable",
    "grabFlyingStarbux",
    "collectTaskReward",
    "getCrewInfo",
    "upgradeResearches",
    "upgradeRooms",
    "collectDailyReward",
    "collectAvailableMarkers",
    "collectMiningDronesWithTravel",
    "listActiveMarketplaceMessages",
    "getMessages",
    "infoBux",
    "manageTraining",
    "analyzeShipLayout",
    "getResourceTotals",
    "upgradeCharacters",
)
# Read from run.main(): the steps whose False return value fails the run (exit 1), and the steps whose exception
# fails it. Any other outcome is logged and the run carries on to exit 0; no outcome stops the later steps.
FATAL_ON_FALSE = frozenset(
    {
        "getCrewInfo",
        "upgradeResearches",
        "upgradeRooms",
        "collectDailyReward",
        "listActiveMarketplaceMessages",
        "getMessages",
        "manageTraining",
        "upgradeCharacters",
    }
)
FATAL_ON_RAISE = FATAL_ON_FALSE | {"purchaseScorchedPodIfAffordable", "collectTaskReward"}


def recording_client(outcomes=None, **attributes):
    """A logged-in fake client whose run.main() steps record their names in client.step_calls.

    outcomes maps a step name to its return value, or to an exception instance the step raises; every other
    step returns True. _automation_done is False so the once-per-account steps run, as on a real first pass.
    The fake is specced on Client, so run.main() calling a method Client lacks raises AttributeError.
    """
    outcomes = outcomes or {}
    client = MagicMock(
        spec=Client, _automation_done=False, freeStarbuxToday=10, freeStarbuxMax=10, info={"@Name": "TestCaptain"}
    )
    client.configure_mock(**attributes)
    client.login.return_value = True
    client.step_calls = []

    def step(name):
        def call(*args, **kwargs):
            client.step_calls.append(name)
            outcome = outcomes.get(name, True)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        return MagicMock(side_effect=call)

    for name in RUN_MAIN_STEPS:
        setattr(client, name, step(name))
    return client


def run_main(client, argv=("run.py",)):
    """Run run.main() against client with a mocked Device and return its exit code."""
    import run

    with patch("run.Client", return_value=client), patch("run.Device"), patch.object(sys, "argv", list(argv)):
        try:
            run.main()
        except SystemExit as exit_request:
            return exit_request.code
    raise AssertionError("run.main() returned without calling sys.exit")


class TestExtractCollectionHelper(unittest.TestCase):
    """Test unit behavior of private helper _extract_collection."""

    def test_extract_from_top_level_list(self):
        data = {"RoomDesign": [{"@RoomDesignId": "1"}, {"@RoomDesignId": "2"}]}
        res = _extract_collection(data, "RoomDesign")
        self.assertEqual(len(res), 2)
        self.assertEqual(res[0]["@RoomDesignId"], "1")

    def test_extract_from_top_level_dict(self):
        data = {"RoomDesign": {"@RoomDesignId": "1"}}
        res = _extract_collection(data, "RoomDesign")
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["@RoomDesignId"], "1")

    def test_extract_from_nested_dict(self):
        data = {
            "RoomService": {
                "ListRoomDesigns": {
                    "RoomDesigns": {
                        "RoomDesign": [{"@RoomDesignId": "10"}]
                    }
                }
            }
        }
        res = _extract_collection(data, "RoomDesign")
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["@RoomDesignId"], "10")

    def test_extract_missing_or_invalid(self):
        self.assertEqual(_extract_collection(None, "RoomDesign"), [])
        self.assertEqual(_extract_collection({}, "RoomDesign"), [])
        self.assertEqual(_extract_collection("not_a_dict", "RoomDesign"), [])
        self.assertEqual(_extract_collection({"errorMessage": "fail"}, "RoomDesign"), [])


class TestRoomDesignShapeGuards(unittest.TestCase):
    """Test room design response shape handling (R3)."""

    def setUp(self):
        self.device = MagicMock(spec=Device)  # type: ignore
        self.device.languageKey = "en"
        self.client = Client(device=self.device)

    def test_room_designs_missing(self):
        self.client.listRoomDesigns2 = MagicMock(return_value=True)  # type: ignore
        self.client.roomDesigns = None
        with patch("logging.info") as mock_info:
            res = self.client.upgradeRooms()
            self.assertFalse(res)
            mock_info.assert_any_call("Room design data unavailable; skipping room upgrades.")

    def test_room_designs_empty_collection(self):
        self.client.listRoomDesigns2 = MagicMock(return_value=True)  # type: ignore
        self.client.roomDesigns = {"RoomDesign": []}
        with patch("logging.info") as mock_info:
            res = self.client.upgradeRooms()
            self.assertTrue(res)
            mock_info.assert_any_call("Room design data unavailable; skipping room upgrades.")

    def test_room_designs_single_dict(self):
        self.client.listRoomDesigns2 = MagicMock(return_value=True)  # type: ignore
        self.client.roomDesigns = {
            "RoomDesign": {
                "@RoomDesignId": "101",
                "@RoomName": "Engine",
                "@UpgradeFromRoomDesignId": "100",
                "@PriceString": "mineral:100",
            }
        }
        self.client.listUpgradingRooms = MagicMock()  # type: ignore
        self.client.getShipByUserId = MagicMock()  # type: ignore
        self.client.shipByUserId = {
            "ShipService": {
                "GetShipByUserId": {
                    "Ship": {
                        "Rooms": {
                            "Room": [
                                {
                                    "@RoomId": "1",
                                    "@RoomStatus": "Normal",
                                    "@RoomDesignId": "100",
                                }
                            ]
                        }
                    }
                }
            }
        }
        self.client.mineralTotal = 500
        self.client.request = MagicMock(return_value=MagicMock(text="<UpgradeRoom2/>"))  # type: ignore
        self.client.collectAllResources = MagicMock()  # type: ignore

        res = self.client.upgradeRooms()
        self.assertTrue(res)

    def test_room_designs_list_of_dicts(self):
        self.client.listRoomDesigns2 = MagicMock(return_value=True)  # type: ignore
        self.client.roomDesigns = {
            "RoomDesign": [
                {
                    "@RoomDesignId": "101",
                    "@RoomName": "Engine",
                    "@UpgradeFromRoomDesignId": "100",
                    "@PriceString": "mineral:100",
                }
            ]
        }
        self.client.listUpgradingRooms = MagicMock()  # type: ignore
        self.client.getShipByUserId = MagicMock()  # type: ignore
        self.client.shipByUserId = {
            "ShipService": {
                "GetShipByUserId": {
                    "Ship": {
                        "Rooms": {
                            "Room": {
                                "@RoomId": "1",
                                "@RoomStatus": "Normal",
                                "@RoomDesignId": "100",
                            }
                        }
                    }
                }
            }
        }
        self.client.mineralTotal = 500
        self.client.request = MagicMock(return_value=MagicMock(text="<UpgradeRoom2/>"))  # type: ignore
        self.client.collectAllResources = MagicMock()  # type: ignore

        res = self.client.upgradeRooms()
        self.assertTrue(res)

    def test_room_designs_endpoint_error(self):
        self.client.listRoomDesigns2 = MagicMock(return_value=True)  # type: ignore
        self.client.roomDesigns = {"errorMessage": "Server error"}
        with patch("logging.info") as mock_info:
            res = self.client.upgradeRooms()
            self.assertFalse(res)
            mock_info.assert_any_call("Room design data unavailable; skipping room upgrades.")

    def test_room_designs_invalid_schema(self):
        self.client.listRoomDesigns2 = MagicMock(return_value=True)  # type: ignore
        self.client.roomDesigns = "invalid_string_response"
        with patch("logging.info") as mock_info:
            res = self.client.upgradeRooms()
            self.assertFalse(res)
            mock_info.assert_any_call("Room design data unavailable; skipping room upgrades.")

    def test_room_upgrade_exception_message(self):
        self.client.listRoomDesigns2 = MagicMock(side_effect=RuntimeError("unexpected crash"))  # type: ignore
        with patch("logging.exception") as mock_log_exc:
            res = self.client.upgradeRooms()
            self.assertFalse(res)
            mock_log_exc.assert_called_once_with("Unable to upgrade rooms.", exc_info=True)

    def test_list_upgrading_rooms_safe_with_single_dict_or_missing(self):
        upgrading_shield = {
            "ShipService": {
                "GetShipByUserId": {
                    "Ship": {
                        "Rooms": {
                            "Room": {"@RoomId": "1", "@RoomStatus": "Upgrading", "@RoomDesignId": "101"}
                        }
                    }
                }
            }
        }
        shield_design = {"RoomDesign": {"@RoomDesignId": "101", "@RoomName": "Shield"}}
        self.client.info = {"@Name": "TestCaptain"}
        self.client.getShipByUserId = MagicMock()  # type: ignore

        # A single Room record and a single RoomDesign record (dicts, not lists) are still matched and reported.
        self.client.shipByUserId = upgrading_shield
        self.client.roomDesigns = shield_design
        with self.assertLogs(level="INFO") as logs:
            self.client.listUpgradingRooms()
        self.assertEqual(logs.output, ["INFO:root:[TestCaptain] Shield is currently being upgraded."])

        # Missing ship data, room designs or rooms: nothing is reported and nothing raises.
        missing = {
            "ship": (None, shield_design),
            "room designs": (upgrading_shield, None),
            "rooms": ({"ShipService": {"GetShipByUserId": {"Ship": {}}}}, shield_design),
        }
        for case, (ship, designs) in missing.items():
            with self.subTest(missing=case):
                self.client.shipByUserId = ship
                self.client.roomDesigns = designs
                with self.assertNoLogs(level="INFO"):
                    self.client.listUpgradingRooms()


class TestShipReadEmptyContainers(unittest.TestCase):
    """Regression: a new ship's empty <Researches/> or <Rooms/> crashed getShipByUserId (found in the G1 capture run)."""

    def setUp(self):
        self.device = MagicMock(spec=Device)  # type: ignore
        self.device.languageKey = "en"
        self.client = Client(device=self.device)
        self.client.accessToken = "token"
        self.client.user = MagicMock(id="1")

    def read(self, ship_xml):
        body = ("<ShipService><GetShipByUserId>" + ship_xml + "</GetShipByUserId></ShipService>").encode()
        response = MagicMock(content=body, text=body.decode())
        with patch.object(self.client, "request", return_value=response):
            return self.client.getShipByUserId()

    def test_empty_research_and_rooms_are_empty_lists(self):
        self.assertTrue(self.read('<Ship ShipId="9"><Rooms/><Researches/></Ship>'))
        self.assertEqual(self.client.rooms, [])
        self.assertEqual(self.client.researches, [])

    def test_missing_containers_are_empty_lists(self):
        self.assertTrue(self.read('<Ship ShipId="9"></Ship>'))
        self.assertEqual((self.client.rooms, self.client.researches), ([], []))

    def test_present_records_keep_their_shape(self):
        self.assertTrue(self.read('<Ship ShipId="9"><Rooms><Room RoomId="1"/></Rooms>'
                                  '<Researches><Research ResearchDesignId="5"/><Research ResearchDesignId="6"/>'
                                  '</Researches></Ship>'))
        self.assertEqual(self.client.rooms, {"@RoomId": "1"})  # a single room stays a dict, as before
        self.assertEqual([r["@ResearchDesignId"] for r in self.client.researches], ["5", "6"])


class TestTargetedRoomUpgrade(unittest.TestCase):
    """Regression: upgradeRooms delegates each UpgradeRoom2 request to upgradeRoom unchanged."""

    def setUp(self):
        self.device = MagicMock(spec=Device)  # type: ignore
        self.device.languageKey = "en"
        self.client = Client(device=self.device)
        self.client.accessToken = "00000000-1111-2222-3333-444444444444"
        self.client.info = {"@Name": ""}
        self.client.listRoomDesigns2 = MagicMock(return_value=True)  # type: ignore
        self.client.roomDesigns = {
            "RoomDesign": [
                {"@RoomDesignId": "100", "@RoomName": "Engine"},
                {"@RoomDesignId": "101", "@RoomName": "Engine II", "@UpgradeFromRoomDesignId": "100",
                 "@PriceString": "mineral:100"},
                {"@RoomDesignId": "200", "@RoomName": "Shield"},
                {"@RoomDesignId": "201", "@RoomName": "Shield II", "@UpgradeFromRoomDesignId": "200",
                 "@PriceString": "gas:900"},
            ]
        }
        self.client.listUpgradingRooms = MagicMock()  # type: ignore
        self.client.getShipByUserId = MagicMock()  # type: ignore
        self.client.shipByUserId = {"Ship": {"Rooms": {"Room": [
            {"@RoomId": "1", "@RoomStatus": "Normal", "@RoomDesignId": "100"},
            {"@RoomId": "2", "@RoomStatus": "Normal", "@RoomDesignId": "200"},
            {"@RoomId": "3", "@RoomStatus": "Upgrading", "@RoomDesignId": "100"},
        ]}}}
        self.client.mineralTotal = 500
        self.client.gasTotal = 500
        self.client.collectAllResources = MagicMock()  # type: ignore

    def test_upgrade_room_issues_one_upgraderoom2_request(self):
        self.client.request = MagicMock(return_value="raw")  # type: ignore
        self.assertEqual(self.client.upgradeRoom("7", "71"), "raw")
        url, method = self.client.request.call_args.args
        self.assertEqual(method, "POST")
        self.assertIn("RoomService/UpgradeRoom2?roomId=7&upgradeRoomDesignId=71&", url)

    def test_upgrade_ship_issues_one_upgradeship_request(self):
        self.client.request = MagicMock(return_value="raw")  # type: ignore
        self.assertEqual(self.client.upgradeShip("2"), "raw")
        url, method = self.client.request.call_args.args
        self.assertEqual(method, "POST")
        self.assertIn("ShipService/UpgradeShip?shipDesignId=2&", url)

    def test_upgrade_rooms_selection_is_unchanged(self):
        self.client.request = MagicMock(return_value=MagicMock(text="<UpgradeRoom2/>"))  # type: ignore
        with patch.object(self.client, "upgradeRoom", wraps=self.client.upgradeRoom) as targeted:
            self.assertTrue(self.client.upgradeRooms())
        # Room 2 is unaffordable (gas 900 > 500) and room 3 is already upgrading.
        targeted.assert_called_once_with("1", "101")
        self.assertEqual(self.client.request.call_count, 1)
        self.client.collectAllResources.assert_called_once()

    def test_a_rejected_upgrade_is_not_resent(self):
        # The ship never shows the upgrade (an unrecognised refusal): the loop must still end, asking once per room.
        self.client.gasTotal = 5000
        self.client.request = MagicMock(return_value=MagicMock(text='<UpgradeRoom2 errorMessage="Ship level too low."/>'))  # type: ignore
        with patch.object(self.client, "upgradeRoom", wraps=self.client.upgradeRoom) as targeted:
            self.assertTrue(self.client.upgradeRooms())
        self.assertEqual(sorted(call.args for call in targeted.call_args_list), [("1", "101"), ("2", "201")])
        self.assertEqual(self.client.listUpgradingRooms.call_count, 2)

    def test_a_collection_can_fund_another_upgrade(self):
        self.client.request = MagicMock(return_value=MagicMock(text="<UpgradeRoom2/>"))  # type: ignore
        self.client.collectAllResources = MagicMock(side_effect=lambda: setattr(self.client, "gasTotal", 1000))  # type: ignore
        with patch.object(self.client, "upgradeRoom", wraps=self.client.upgradeRoom) as targeted:
            self.assertTrue(self.client.upgradeRooms())
        self.assertEqual([call.args for call in targeted.call_args_list], [("1", "101"), ("2", "201")])

    def test_upgrade_rooms_stops_at_a_blocker(self):
        for blocker in ROOM_UPGRADE_BLOCKERS:
            with self.subTest(blocker=blocker):
                self.setUp()
                self.client.gasTotal = 5000
                self.client.request = MagicMock(return_value=MagicMock(text=blocker))  # type: ignore
                with patch.object(self.client, "upgradeRoom", wraps=self.client.upgradeRoom) as targeted:
                    self.assertTrue(self.client.upgradeRooms())
                targeted.assert_called_once_with("1", "101")
                self.assertTrue(self.client.max_room_upgrades)
                self.client.collectAllResources.assert_not_called()

    def test_a_ship_upgrade_that_does_not_help_still_ends_the_loop(self):
        # The hull upgrade reports success but the room is still refused: one hull upgrade per run, then stop.
        self.client.request = MagicMock(return_value=MagicMock(text=SHIP_UPGRADE_REQUIRED))  # type: ignore
        self.client._tryUpgradeShip = MagicMock(return_value=True)  # type: ignore
        with patch.object(self.client, "upgradeRoom", wraps=self.client.upgradeRoom) as targeted:
            self.assertTrue(self.client.upgradeRooms())
        self.assertEqual([call.args for call in targeted.call_args_list], [("1", "101"), ("1", "101")])
        self.client._tryUpgradeShip.assert_called_once()
        self.assertTrue(self.client.max_room_upgrades)

    def test_upgrade_rooms_triggers_ship_upgrade_when_minerals_sufficient(self):
        self.client.gasTotal = 5000
        self.client.mineralTotal = 5000  # Enough for ship upgrade
        # Set up room designs with ship upgrade cost
        self.client.roomDesigns = {
            "RoomDesign": [
                {"@RoomDesignId": "100", "@RoomName": "Engine"},
                {"@RoomDesignId": "101", "@RoomName": "Engine II", "@UpgradeFromRoomDesignId": "100",
                 "@PriceString": "mineral:100"},
            ]
        }
        # Set up ship designs with next hull level
        self.client.shipDesigns = {
            "ShipDesign": [
                {"@ShipDesignId": "1", "@ShipLevel": "1", "@MineralCost": "0"},
                {"@ShipDesignId": "2", "@ShipLevel": "2", "@MineralCost": "1000"},
            ]
        }
        # Initial ship data (level 1)
        ship_data_first = {
            "ShipService": {
                "GetShipByUserId": {
                    "Ship": {
                        "@ShipId": "SHIP-A",
                        "@ShipDesignId": "1",
                        "@ShipLevel": "1",
                        "@MineralCost": "0",
                        "Rooms": {"Room": [{"@RoomId": "1", "@RoomDesignId": "100", "@RoomStatus": "Normal"}]}
                    }
                }
            }
        }
        # Ship data after ship upgrade but before room upgrade (room still Normal, ship level 2)
        ship_data_after_ship_upgrade = {
            "ShipService": {
                "GetShipByUserId": {
                    "Ship": {
                        "@ShipId": "SHIP-A",
                        "@ShipDesignId": "2",
                        "@ShipLevel": "2",
                        "@MineralCost": "1000",
                        "Rooms": {"Room": [{"@RoomId": "1", "@RoomDesignId": "100", "@RoomStatus": "Normal"}]}
                    }
                }
            }
        }
        # Ship data after room upgrade (room now Upgrading)
        ship_data_after_room_upgrade = {
            "ShipService": {
                "GetShipByUserId": {
                    "Ship": {
                        "@ShipId": "SHIP-A",
                        "@ShipDesignId": "2",
                        "@ShipLevel": "2",
                        "@MineralCost": "1000",
                        "Rooms": {"Room": [{"@RoomId": "1", "@RoomDesignId": "101", "@RoomStatus": "Upgrading"}]}
                    }
                }
            }
        }
        call_count = 0

        def mock_get_ship():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                self.client.shipByUserId = ship_data_first
            elif call_count == 2:
                self.client.shipByUserId = ship_data_after_ship_upgrade
            else:
                self.client.shipByUserId = ship_data_after_room_upgrade

        self.client.getShipByUserId = mock_get_ship
        self.client.listAllDesigns4 = MagicMock(return_value=True)  # type: ignore
        # Mock _tryUpgradeShip to return True (successful ship upgrade)
        self.client._tryUpgradeShip = MagicMock(return_value=True)  # type: ignore
        # Mock upgradeRoom to return ship upgrade required on first call, success on second
        upgrade_room_mock = MagicMock(side_effect=[
            MagicMock(text="You need to upgrade your ship first."),
            MagicMock(text="<RoomService><UpgradeRoom2><Room @RoomId=\"1\" @RoomDesignId=\"101\" @RoomStatus=\"Upgrading\"/></UpgradeRoom2></RoomService>"),
        ])
        self.client.upgradeRoom = upgrade_room_mock  # type: ignore
        self.assertTrue(self.client.upgradeRooms())
        # upgradeRoom should be called twice: once fails with ship upgrade required, once succeeds after ship upgrade
        self.assertEqual(upgrade_room_mock.call_count, 2)
        upgrade_room_mock.assert_any_call("1", "101")
        self.client._tryUpgradeShip.assert_called_once()


def _lab_designs(lab_type="Laboratory", lab_price="gas:500"):
    """Bridge 1 -> 2 (mineral:100) and the lab "Science Bay" 10 -> 11 (``lab_price``), typed like ListRoomDesigns2."""
    return [
        {"@RoomDesignId": "1", "@RoomName": "Bridge", "@RoomType": "Bridge", "@UpgradeFromRoomDesignId": "0"},
        {"@RoomDesignId": "2", "@RoomName": "Bridge Lv2", "@RoomType": "Bridge", "@UpgradeFromRoomDesignId": "1",
         "@PriceString": "mineral:100"},
        {"@RoomDesignId": "10", "@RoomName": "Science Bay", "@RoomType": lab_type, "@UpgradeFromRoomDesignId": "0"},
        {"@RoomDesignId": "11", "@RoomName": "Science Bay Lv2", "@RoomType": lab_type,
         "@UpgradeFromRoomDesignId": "10", "@PriceString": lab_price},
    ]


def _room(room_id, design_id, status="Normal"):
    return {"@RoomId": room_id, "@RoomStatus": status, "@RoomDesignId": design_id}


class TestLabFirstRoomOrder(unittest.TestCase):
    """_lab_first_order: the first affordable, idle lab (by RoomType, never by name) moves to the front."""

    GAS, MINERAL = 1000, 100  # different on purpose: a swapped total changes the outcome

    def setUp(self):
        self.bridge = _room("1", "1")
        self.lab = _room("2", "10")
        self.rooms = [self.bridge, self.lab]

    def order(self, rooms=None, designs=None, gas=GAS, mineral=MINERAL, skip=()):
        rooms = self.rooms if rooms is None else rooms
        return _lab_first_order(rooms, _lab_designs() if designs is None else designs, gas, mineral, skip)

    def assert_unmoved(self, result, rooms=None):
        rooms = self.rooms if rooms is None else rooms
        self.assertEqual(result, (rooms, None))

    def test_lab_typed_room_moves_to_the_front(self):
        self.assertEqual(self.order(), ([self.lab, self.bridge], "Science Bay"))
        self.assertEqual(self.rooms, [self.bridge, self.lab])  # the input keeps its order

    def test_room_named_laboratory_with_another_type_is_not_moved(self):
        designs = _lab_designs(lab_type="Storage")
        designs[2]["@RoomName"], designs[3]["@RoomName"] = "Laboratory", "Laboratory Lv2"
        self.assert_unmoved(self.order(designs=designs))

    def test_research_room_type_counts_as_a_lab(self):
        self.assertIn("Research", LAB_ROOM_TYPES)
        for lab_type in ("Laboratory", "Research"):
            with self.subTest(lab_type=lab_type):
                self.assertEqual(self.order(designs=_lab_designs(lab_type=lab_type)),
                                 ([self.lab, self.bridge], "Science Bay"))

    def test_upgrading_lab_is_not_moved(self):
        rooms = [self.bridge, _room("2", "10", status="Upgrading")]
        self.assert_unmoved(self.order(rooms=rooms), rooms)

    def test_lab_price_must_be_gas_or_mineral_strictly_below_its_total(self):
        for price in ("gas:999", "mineral:99"):
            with self.subTest(moved=price):
                self.assertEqual(self.order(designs=_lab_designs(lab_price=price)),
                                 ([self.lab, self.bridge], "Science Bay"))
        for price in ("gas:1000", "gas:1001", "mineral:100", "mineral:500", "starbux:1", "", "gas", "gas:abc",
                      "mineral:1,500", "gas:0", "gas:-5", None):
            with self.subTest(unmoved=price):
                designs = _lab_designs(lab_price=price)
                if price is None:
                    del designs[3]["@PriceString"]
                self.assert_unmoved(self.order(designs=designs))

    def test_no_upgrade_design_or_upgrade_to_zero_is_not_moved(self):
        cases = {"no upgrade row": _lab_designs()[:3]}
        for upgrade_id in ("0", ""):
            designs = _lab_designs()
            designs[3]["@RoomDesignId"] = upgrade_id
            cases[f"upgrade id {upgrade_id!r}"] = designs
        for label, designs in cases.items():
            with self.subTest(label):
                self.assert_unmoved(self.order(designs=designs))

    def test_room_without_a_design_id_is_never_a_lab(self):
        # Without the guard None matches a lab design with no id, and the upgrade row with no UpgradeFrom id.
        designs = [
            {"@RoomDesignId": "11", "@RoomName": "Lab Lv2", "@RoomType": "Laboratory", "@PriceString": "gas:500"},
            {"@RoomName": "Ghost Lab", "@RoomType": "Laboratory"},
        ]
        rooms = [self.bridge, {"@RoomId": "9", "@RoomStatus": "Normal"}]
        self.assert_unmoved(self.order(rooms=rooms, designs=designs), rooms)

    def test_first_qualifying_lab_in_ship_order_moves_and_the_rest_keep_their_order(self):
        bridge_a, lab_a, bridge_b, lab_b = _room("9", "1"), _room("5", "10"), _room("7", "1"), _room("3", "10")
        rooms = [bridge_a, lab_a, bridge_b, lab_b]
        with self.subTest("both labs qualify"):
            self.assertEqual(self.order(rooms=rooms), ([lab_a, bridge_a, bridge_b, lab_b], "Science Bay"))
        with self.subTest("the first lab is upgrading"):
            lab_a["@RoomStatus"] = "Upgrading"
            self.assertEqual(self.order(rooms=rooms), ([lab_b, bridge_a, lab_a, bridge_b], "Science Bay"))

    def test_missing_or_non_text_room_type_is_tolerated(self):
        for room_type in (None, {}, "  ", 7, "laboratory"):
            with self.subTest(unmoved=room_type):
                designs = _lab_designs()
                if room_type is None:
                    del designs[2]["@RoomType"]
                else:
                    designs[2]["@RoomType"] = room_type
                self.assert_unmoved(self.order(designs=designs))
        with self.subTest(moved=" Laboratory "):
            self.assertEqual(self.order(designs=_lab_designs(lab_type=" Laboratory ")),
                             ([self.lab, self.bridge], "Science Bay"))

    def test_requested_lab_is_not_moved_again(self):
        self.assert_unmoved(self.order(skip={"2"}))

    def test_unparseable_totals_move_nothing(self):
        for gas in ("x", None):
            with self.subTest(gas=gas):
                self.assert_unmoved(self.order(gas=gas))
        with self.subTest(mineral=None):
            self.assert_unmoved(self.order(designs=_lab_designs(lab_price="mineral:50"), mineral=None))

    def test_nothing_qualifies_returns_the_rooms_in_their_order(self):
        rooms = [self.bridge, _room("3", "1")]
        result, name = self.order(rooms=rooms)
        self.assertEqual((result, name), (rooms, None))
        self.assertIsNot(result, rooms)  # a new list: the caller's list is never handed back to be mutated

    def test_next_design_is_the_one_upgrading_from_the_lab_not_the_next_id(self):
        with self.subTest("the upgrade row has an unrelated id; design id + 1 is a starbux room"):
            designs = _lab_designs()
            designs[3]["@RoomDesignId"] = "57"
            designs.append({"@RoomDesignId": "11", "@RoomName": "Vent", "@RoomType": "Storage",
                            "@UpgradeFromRoomDesignId": "0", "@PriceString": "starbux:5"})
            self.assertEqual(self.order(designs=designs), ([self.lab, self.bridge], "Science Bay"))
        with self.subTest("the real upgrade is priced out; design id + 1 is cheap"):
            designs = _lab_designs(lab_price="gas:5000")
            designs[3]["@RoomDesignId"] = "57"
            designs.append({"@RoomDesignId": "11", "@RoomName": "Vent", "@RoomType": "Storage",
                            "@UpgradeFromRoomDesignId": "0", "@PriceString": "gas:5"})
            self.assert_unmoved(self.order(designs=designs))

    def test_the_first_row_upgrading_from_the_lab_prices_it(self):
        # Two rows upgrade from the lab's design: the first one in row order is its next design, never the last.
        extra = {"@RoomDesignId": "12", "@RoomName": "Science Bay Lv2b", "@RoomType": "Laboratory",
                 "@UpgradeFromRoomDesignId": "10"}
        with self.subTest("the first row is affordable, a later one is not"):
            designs = _lab_designs()
            designs.append({**extra, "@PriceString": "gas:5000"})
            self.assertEqual(self.order(designs=designs), ([self.lab, self.bridge], "Science Bay"))
        with self.subTest("the first row is priced out, a later one is cheap"):
            designs = _lab_designs(lab_price="gas:5000")
            designs.append({**extra, "@PriceString": "gas:5"})
            self.assert_unmoved(self.order(designs=designs))

    def test_a_lab_without_a_room_status_is_idle_as_the_upgrade_loop_treats_it(self):
        # upgradeRooms' loop skips only an "Upgrading" room, so a lab with no (or another) status still upgrades there
        # and must still be put first.
        for status in (None, "Ready"):
            with self.subTest(status=status):
                lab = {"@RoomId": "2", "@RoomDesignId": "10"}
                if status is not None:
                    lab["@RoomStatus"] = status
                self.assertEqual(self.order(rooms=[self.bridge, lab]), ([lab, self.bridge], "Science Bay"))

    def test_a_price_amount_must_be_plain_digits(self):
        # int() alone would accept all of these.
        for price in ("gas:+400", "gas: 400", "gas:400 ", "gas:4_00"):
            with self.subTest(unmoved=price):
                self.assert_unmoved(self.order(designs=_lab_designs(lab_price=price)))

    def test_a_lab_that_cannot_upgrade_does_not_hide_a_later_one_that_can(self):
        # The first lab (design 10) cannot upgrade now; a second lab at another level (12 -> 13, gas:500) can and is the
        # one moved. A scan that gave up at the first lab would move nothing.
        second_level = [
            {"@RoomDesignId": "12", "@RoomName": "Science Bay Lv3", "@RoomType": "Laboratory",
             "@UpgradeFromRoomDesignId": "0"},
            {"@RoomDesignId": "13", "@RoomName": "Science Bay Lv4", "@RoomType": "Laboratory",
             "@UpgradeFromRoomDesignId": "12", "@PriceString": "gas:500"},
        ]
        first_lab_cases = (
            ("its next level is priced out", _lab_designs(lab_price="gas:5000")),
            ("it has no next level", [d for d in _lab_designs() if d["@RoomDesignId"] != "11"]),
        )
        second_lab = _room("3", "12")
        for label, designs in first_lab_cases:
            with self.subTest(label):
                self.assertEqual(self.order(rooms=[self.bridge, self.lab, second_lab], designs=designs + second_level),
                                 ([second_lab, self.bridge, self.lab], "Science Bay Lv3"))


LAB_FIRST_LINE = "[SyntheticCaptain] Research needs a lab upgrade: trying Science Bay first."
LAB_REFUSAL = '<AddResearch errorMessage="Please upgrade your lab room."/>'
LAB_NONE_LINE = "[SyntheticCaptain] No lab room can upgrade now; rooms keep ship order."


class TestLabFirstRoomUpgrade(unittest.TestCase):
    """upgradeResearches records a lab refusal; the next upgradeRooms sends the lab upgrade before earlier rooms."""

    def setUp(self):
        self.device = MagicMock(spec=Device)
        self.device.languageKey = "en"
        self.client = Client(device=self.device)
        self.client.accessToken = "00000000-1111-2222-3333-444444444444"
        self.client.info = {"@Name": "SyntheticCaptain"}
        self.client.listRoomDesigns2 = MagicMock(return_value=True)
        self.client.roomDesigns = {"RoomDesign": [
            {"@RoomDesignId": "100", "@RoomName": "Engine", "@RoomType": "Engine"},
            {"@RoomDesignId": "101", "@RoomName": "Engine II", "@RoomType": "Engine",
             "@UpgradeFromRoomDesignId": "100", "@PriceString": "mineral:100"},
            {"@RoomDesignId": "200", "@RoomName": "Shield", "@RoomType": "Shield"},
            {"@RoomDesignId": "201", "@RoomName": "Shield II", "@RoomType": "Shield",
             "@UpgradeFromRoomDesignId": "200", "@PriceString": "gas:900"},
            {"@RoomDesignId": "300", "@RoomName": "Science Bay", "@RoomType": "Laboratory"},
            {"@RoomDesignId": "301", "@RoomName": "Science Bay II", "@RoomType": "Laboratory",
             "@UpgradeFromRoomDesignId": "300", "@PriceString": "gas:400"},
        ]}
        self.client.listUpgradingRooms = MagicMock()
        self.client.getShipByUserId = MagicMock()
        self.client.shipByUserId = {"Ship": {"Rooms": {"Room": [
            {"@RoomId": "1", "@RoomStatus": "Normal", "@RoomDesignId": "100"},
            {"@RoomId": "2", "@RoomStatus": "Normal", "@RoomDesignId": "200"},
            {"@RoomId": "3", "@RoomStatus": "Upgrading", "@RoomDesignId": "100"},
            {"@RoomId": "4", "@RoomStatus": "Normal", "@RoomDesignId": "300"},
        ]}}}
        self.client.mineralTotal = 500
        self.client.gasTotal = 500
        self.client.collectAllResources = MagicMock()

    def upgrade_rooms(self, reply="<UpgradeRoom2/>"):
        """upgradeRooms' result, its upgradeRoom calls and its INFO lines."""
        self.client.request = MagicMock(return_value=MagicMock(text=reply))
        with patch.object(self.client, "upgradeRoom", wraps=self.client.upgradeRoom) as targeted, \
                patch("logging.info") as info:
            result = self.client.upgradeRooms()
        return result, [c.args for c in targeted.call_args_list], [c.args[0] for c in info.call_args_list]

    def upgrade_researches(self, replies):
        """upgradeResearches over research designs 3 and 9 (both affordable, separate lines) with these replies."""
        self.client.listAllResearches = MagicMock()
        self.client.listAllResearchDesigns2 = MagicMock()
        self.client.allResearches = {"Research": []}
        self.client.allResearchDesigns = {"ResearchDesign": [  # type: ignore
            {"@ResearchDesignId": "3", "@RootResearchDesignId": "1", "@GasCost": "50", "@StarbuxCost": "0",
             "@ResearchName": "Advanced Training Lv3"},
            {"@ResearchDesignId": "9", "@RootResearchDesignId": "9", "@GasCost": "50", "@StarbuxCost": "0",
             "@ResearchName": "Gas Crafting"},
        ]}
        self.client.gasTotal = 1000
        self.client.request = MagicMock(
            side_effect=lambda url, method, data=None: MagicMock(
                text=replies[url.split("researchDesignId=")[1].split("&")[0]]))
        return self.client.upgradeResearches()

    def test_upgrade_researches_sets_the_flag_on_a_lab_refusal_and_resets_it_each_call(self):
        self.assertFalse(Client(device=self.device).labUpgradeRequired)
        cases = (
            # (label, flag before, replies, result, flag after)
            ("lab refusal, then a start", False, {"3": LAB_REFUSAL, "9": "<AddResearch/>"}, True, True),
            ("no lab refusal", True, {"3": "<AddResearch/>", "9": "<AddResearch/>"}, True, False),
            ("a refused first attempt", True, {"3": '<AddResearch errorMessage="x"/>', "9": "<AddResearch/>"},
             False, False),
            ("lab refusal, then a refused first start", False,
             {"3": LAB_REFUSAL, "9": '<AddResearch errorMessage="x"/>'}, False, True),
        )
        for label, before, replies, result, after in cases:
            with self.subTest(label):
                self.client.labUpgradeRequired = before
                self.assertEqual(self.upgrade_researches(replies), result)
                self.assertIs(self.client.labUpgradeRequired, after)
        with self.subTest("a start, then a lab refusal"):
            self.client._freeResearchSlots = MagicMock(return_value=2)  # type: ignore
            self.client.labUpgradeRequired = False
            self.assertIs(self.upgrade_researches({"3": "<AddResearch/>", "9": LAB_REFUSAL}), True)
            self.assertEqual(self.client.request.call_count, 2)  # type: ignore
            self.assertIs(self.client.labUpgradeRequired, True)

    def test_two_lab_refusals_leave_the_flag_set(self):
        # Every lab refusal sets the flag; a second one must not clear it again.
        self.client._freeResearchSlots = MagicMock(return_value=2)
        self.client.labUpgradeRequired = False
        self.assertIs(self.upgrade_researches({"3": LAB_REFUSAL, "9": LAB_REFUSAL}), True)
        self.assertEqual(self.client.request.call_count, 2)
        self.assertIs(self.client.labUpgradeRequired, True)

    def test_upgrade_researches_resets_the_flag_before_reading_the_research_lists(self):
        # A read that fails (here, raises) must not leave the last run's lab refusal for upgradeRooms to act on.
        self.client.listAllResearches = MagicMock(side_effect=RuntimeError("unparseable reply"))
        self.client.listAllResearchDesigns2 = MagicMock()
        self.client.labUpgradeRequired = True
        with contextlib.suppress(RuntimeError):
            self.client.upgradeResearches()
        self.client.listAllResearches.assert_called_once_with()
        self.assertIs(self.client.labUpgradeRequired, False)

    def test_lab_first_collects_once_before_the_first_pass_only(self):
        # One collect prices the lab before pass 1, then one after each upgrade; pass 2 (which requests nothing) does
        # not collect again.
        self.client.labUpgradeRequired = True
        _, calls, _ = self.upgrade_rooms()
        self.assertEqual(calls, [("4", "301"), ("1", "101")])
        self.assertEqual(self.client.listUpgradingRooms.call_count, 2)  # type: ignore
        self.assertEqual(self.client.collectAllResources.call_count, 3)  # type: ignore

    def test_flag_set_sends_the_lab_upgrade_before_earlier_rooms(self):
        self.client.labUpgradeRequired = True
        result, calls, lines = self.upgrade_rooms()
        self.assertTrue(result)
        self.assertEqual(calls, [("4", "301"), ("1", "101")])
        self.assertEqual(lines.count(LAB_FIRST_LINE), 1)
        self.assertLess(lines.index(LAB_FIRST_LINE),
                        lines.index("[SyntheticCaptain] Upgrading Science Bay to Science Bay II."))

    def test_flag_clear_keeps_ship_order(self):
        result, calls, lines = self.upgrade_rooms()
        self.assertTrue(result)
        self.assertEqual(calls, [("1", "101"), ("4", "301")])
        self.assertFalse([line for line in lines if "lab upgrade" in line])

    def test_upgrade_rooms_consumes_the_flag(self):
        with self.subTest("a run"):
            self.client.labUpgradeRequired = True
            self.upgrade_rooms()
            self.assertIs(self.client.labUpgradeRequired, False)
            _, calls, lines = self.upgrade_rooms()  # the next call (a later battle loop) uses ship order again
            self.assertEqual(calls, [("1", "101"), ("4", "301")])
            self.assertNotIn(LAB_FIRST_LINE, lines)
        with self.subTest("no room designs"):
            self.client.roomDesigns = {}
            self.client.labUpgradeRequired = True
            self.assertEqual(self.upgrade_rooms()[:2], (True, []))
            self.assertIs(self.client.labUpgradeRequired, False)

    def test_lab_first_still_stops_at_a_blocker(self):
        self.client.labUpgradeRequired = True
        result, calls, _ = self.upgrade_rooms(reply=ROOM_UPGRADE_BLOCKERS[0])
        self.assertTrue(result)
        self.assertEqual(calls, [("4", "301")])
        self.assertTrue(self.client.max_room_upgrades)
        self.client.collectAllResources.assert_called_once_with()  # type: ignore  # the one before the first pass

    def test_lab_goes_first_again_after_a_ship_upgrade_restart(self):
        self.client.labUpgradeRequired = True
        self.client._tryUpgradeShip = MagicMock(return_value=True)  # type: ignore
        replies = iter([SHIP_UPGRADE_REQUIRED])
        self.client.request = MagicMock(side_effect=lambda *a, **k: MagicMock(text=next(replies, "<UpgradeRoom2/>")))
        with patch.object(self.client, "upgradeRoom", wraps=self.client.upgradeRoom) as targeted, \
                patch("logging.info") as info:
            self.assertTrue(self.client.upgradeRooms())
        self.assertEqual([c.args for c in targeted.call_args_list], [("4", "301"), ("4", "301"), ("1", "101")])
        self.assertEqual([c.args[0] for c in info.call_args_list].count(LAB_FIRST_LINE), 2)
        self.client._tryUpgradeShip.assert_called_once()  # type: ignore

    def test_each_pass_reorders_with_the_totals_after_the_last_collect(self):
        # Pass 1: only the Engine (mineral:100) is affordable. Its collect (the second, after the one before the first
        # pass) raises gas to 1000, so pass 2 tries the lab (gas:400) before the Shield (gas:900), though the Shield
        # comes first in ship order.
        self.client.gasTotal = 300
        gas = iter([300, 1000])
        self.client.collectAllResources = MagicMock(
            side_effect=lambda: setattr(self.client, "gasTotal", next(gas, 1000)))
        self.client.labUpgradeRequired = True
        _, calls, lines = self.upgrade_rooms()
        self.assertEqual(calls, [("1", "101"), ("4", "301"), ("2", "201")])
        self.assertEqual(lines.count(LAB_FIRST_LINE), 1)

    def upgrade_rooms_by_room(self, replies):
        """upgradeRooms with UpgradeRoom2 replying ``replies[roomId]`` (default success): result, calls, INFO lines."""
        def reply(url, *_args, **_kwargs):
            return MagicMock(text=replies.get(url.split("roomId=")[1].split("&")[0], "<UpgradeRoom2/>"))
        self.client.request = MagicMock(side_effect=reply)
        with patch.object(self.client, "upgradeRoom", wraps=self.client.upgradeRoom) as targeted, \
                patch("logging.info") as info:
            result = self.client.upgradeRooms()
        return result, [c.args for c in targeted.call_args_list], [c.args[0] for c in info.call_args_list]

    def test_a_lab_that_needs_a_hull_upgrade_falls_back_to_ship_order(self):
        # The lab needs a hull upgrade the run cannot make. Room work must not end before the rooms ahead of the lab
        # in ship order (room 1) are tried, and must stop at the lab as today's order does (room 5 is not tried).
        self.client.shipByUserId["Ship"]["Rooms"]["Room"].append(
            {"@RoomId": "5", "@RoomStatus": "Normal", "@RoomDesignId": "100"})
        self.client._tryUpgradeShip = MagicMock(return_value=False)  # type: ignore
        self.client.labUpgradeRequired = True
        result, calls, lines = self.upgrade_rooms_by_room({"4": SHIP_UPGRADE_REQUIRED})
        self.assertTrue(result)
        self.assertEqual(calls, [("4", "301"), ("1", "101")])
        self.assertTrue(self.client.max_room_upgrades)
        self.client._tryUpgradeShip.assert_called_once()  # type: ignore
        self.assertIn(f"[SyntheticCaptain] Blocker encountered: {SHIP_UPGRADE_REQUIRED}", lines)

    def test_a_lab_still_hull_gated_after_the_hull_upgrade_falls_back_too(self):
        # The hull upgrade succeeds, but the lab still needs a higher hull after the restart. With the one hull upgrade
        # per run already made, the lab falls back to ship order the same way.
        self.client._tryUpgradeShip = MagicMock(return_value=True)  # type: ignore
        replies = iter([SHIP_UPGRADE_REQUIRED, SHIP_UPGRADE_REQUIRED])  # the lab, before and after the hull upgrade
        self.client.request = MagicMock(side_effect=lambda *a, **k: MagicMock(text=next(replies, "<UpgradeRoom2/>")))
        self.client.labUpgradeRequired = True
        with patch.object(self.client, "upgradeRoom", wraps=self.client.upgradeRoom) as targeted:
            self.assertTrue(self.client.upgradeRooms())
        self.assertEqual([c.args for c in targeted.call_args_list], [("4", "301"), ("4", "301"), ("1", "101")])
        self.assertTrue(self.client.max_room_upgrades)

    def test_lab_is_priced_on_totals_refreshed_after_research(self):
        # upgradeResearches does not collect after its last start, so gasTotal can still count gas research spent.
        self.client.gasTotal = 1000  # stale
        self.client.roomDesigns["RoomDesign"][5]["@PriceString"] = "gas:800"
        self.client.collectAllResources = MagicMock(side_effect=lambda: setattr(self.client, "gasTotal", 500))
        self.client.labUpgradeRequired = True
        _, calls, lines = self.upgrade_rooms()
        self.assertEqual(calls, [("1", "101")])
        self.assertNotIn(LAB_FIRST_LINE, lines)
        self.assertIn(LAB_NONE_LINE, lines)

    def test_a_lab_the_loop_cannot_request_adds_no_pass(self):
        # R1: the lab's upgrade row (301) comes before its own row (300), so the loop never requests it even when it
        # is moved first. Its collects must not start new passes: two passes, as without the lab, and no lab request.
        designs = self.client.roomDesigns["RoomDesign"]
        designs[4], designs[5] = designs[5], designs[4]
        self.client.shipByUserId["Ship"]["Rooms"]["Room"].append(
            {"@RoomId": "5", "@RoomStatus": "Normal", "@RoomDesignId": "100"})
        self.client.labUpgradeRequired = True
        _, calls, lines = self.upgrade_rooms()
        self.assertEqual(calls, [("1", "101"), ("5", "101")])
        self.assertEqual(self.client.listUpgradingRooms.call_count, 2)  # type: ignore
        self.assertEqual(lines.count(LAB_FIRST_LINE), 2)  # one per pass: "trying", not "sent"

    def test_lab_priced_at_its_total_is_not_moved_but_keeps_today_rule(self):
        self.client.roomDesigns["RoomDesign"][5]["@PriceString"] = "gas:500"  # == gasTotal
        self.client.labUpgradeRequired = True
        _, calls, lines = self.upgrade_rooms()
        self.assertEqual(calls, [("1", "101"), ("4", "301")])  # today's loop still asks for it in its turn
        self.assertNotIn(LAB_FIRST_LINE, lines)

    def test_a_refusal_after_a_start_that_is_not_the_lab_leaves_the_flag_clear(self):
        self.client._freeResearchSlots = MagicMock(return_value=2)
        self.client.labUpgradeRequired = True
        self.assertIs(self.upgrade_researches({"3": "<AddResearch/>", "9": '<AddResearch errorMessage="x"/>'}), True)
        self.assertEqual(self.client.request.call_count, 2)
        self.assertIs(self.client.labUpgradeRequired, False)

    def test_flag_clear_adds_no_pass_for_an_affordable_lab(self):
        # Without the flag a collect that leaves a lab affordable is not a reason to start a new pass.
        _, calls, _ = self.upgrade_rooms()
        self.assertEqual(calls, [("1", "101"), ("4", "301")])
        self.assertEqual(self.client.listUpgradingRooms.call_count, 2)  # type: ignore

    def test_a_collect_that_leaves_the_lab_unaffordable_adds_no_pass(self):
        # Lab first, but the lab (gas:9999) never qualifies: one pass upgrades rooms 1 and 5, a second finds nothing.
        self.client.roomDesigns["RoomDesign"][5]["@PriceString"] = "gas:9999"
        self.client.shipByUserId["Ship"]["Rooms"]["Room"].append(
            {"@RoomId": "5", "@RoomStatus": "Normal", "@RoomDesignId": "100"})
        self.client.labUpgradeRequired = True
        _, calls, lines = self.upgrade_rooms()
        self.assertEqual(calls, [("1", "101"), ("5", "101")])
        self.assertEqual(self.client.listUpgradingRooms.call_count, 2)  # type: ignore
        self.assertEqual(lines.count(LAB_NONE_LINE), 1)

    def test_a_lab_already_requested_starts_no_later_pass(self):
        # Pass 1 sends the lab (4) first, then rooms 1 and 5; room 5's collect funds both Shields (2, 6). Pass 2 sends
        # them in ship order. The lab, requested in pass 1, is still affordable but must not restart pass 2: three
        # passes in all.
        self.client.shipByUserId = {"Ship": {"Rooms": {"Room": [
            _room("1", "100"), _room("2", "200"), _room("6", "200"), _room("3", "100", status="Upgrading"),
            _room("4", "300"), _room("5", "100")]}}}
        gas = iter([500, 500, 500, 1000])  # before pass 1, then after rooms 4, 1 and 5
        self.client.collectAllResources = MagicMock(
            side_effect=lambda: setattr(self.client, "gasTotal", next(gas, 1000)))
        self.client.labUpgradeRequired = True
        _, calls, _ = self.upgrade_rooms()
        self.assertEqual(calls, [("4", "301"), ("1", "101"), ("5", "101"), ("2", "201"), ("6", "201")])
        self.assertEqual(self.client.listUpgradingRooms.call_count, 3)  # type: ignore

    def test_without_room_designs_the_flag_collects_nothing(self):
        # The lab pre-collect prices the lab; with no room designs no room is priced, so nothing is collected.
        cases = (("an empty collection", {}, True), ("an error reply", {"errorMessage": "x"}, False),
                 ("nothing listed", None, False))
        for label, designs, result in cases:
            with self.subTest(label):
                self.client.roomDesigns = designs
                self.client.collectAllResources = MagicMock()
                self.client.labUpgradeRequired = True
                self.assertEqual(self.upgrade_rooms()[:2], (result, []))
                self.client.collectAllResources.assert_not_called()
                self.assertIs(self.client.labUpgradeRequired, False)

    def test_a_qualifying_lab_without_a_name_still_counts_as_put_first(self):
        # Whether the lab was put first is _lab_first_order's verdict, not its name's truthiness. An unnamed lab is
        # moved first but never requested (the loop needs a room name), so its collects must not restart the pass and
        # the "no lab" line must not appear: two passes, as for a named lab the loop cannot request.
        del self.client.roomDesigns["RoomDesign"][4]["@RoomName"]
        self.client.shipByUserId["Ship"]["Rooms"]["Room"].append(_room("5", "100"))
        self.client.labUpgradeRequired = True
        _, calls, lines = self.upgrade_rooms()
        self.assertEqual(calls, [("1", "101"), ("5", "101")])
        self.assertEqual(self.client.listUpgradingRooms.call_count, 2)  # type: ignore
        self.assertNotIn(LAB_NONE_LINE, lines)

    def test_a_hull_refusal_without_a_moved_lab_stops_at_once(self):
        # Room 1's hull refusal, with no hull upgrade, stops room work in the same pass as before lab first: it is not
        # the lab fallback (no second pass, no lab line), whether the flag is clear or set with no lab to move.
        fallback_line = "[SyntheticCaptain] The lab needs a ship upgrade first; rooms keep ship order."
        for label, flag in (("flag clear", False), ("flag set, lab priced out", True)):
            with self.subTest(label):
                self.client.roomDesigns["RoomDesign"][5]["@PriceString"] = "gas:9999"
                self.client.listUpgradingRooms = MagicMock()
                self.client._tryUpgradeShip = MagicMock(return_value=False)
                self.client.labUpgradeRequired = flag
                result, calls, lines = self.upgrade_rooms_by_room({"1": SHIP_UPGRADE_REQUIRED})
                self.assertTrue(result)
                self.assertEqual(calls, [("1", "101")])
                self.assertEqual(self.client.listUpgradingRooms.call_count, 1)
                self.assertNotIn(fallback_line, lines)

    def test_after_the_hull_fallback_a_second_lab_is_not_put_first(self):
        # The hull-blocked lab sends room work back to ship order for the rest of the run: a second affordable lab
        # (room 7, after the first) is not moved ahead, and work stops at the first lab.
        self.client.shipByUserId["Ship"]["Rooms"]["Room"].append(
            {"@RoomId": "7", "@RoomStatus": "Normal", "@RoomDesignId": "300"})
        self.client._tryUpgradeShip = MagicMock(return_value=False)
        self.client.labUpgradeRequired = True
        result, calls, _ = self.upgrade_rooms_by_room({"4": SHIP_UPGRADE_REQUIRED})
        self.assertTrue(result)
        self.assertEqual(calls, [("4", "301"), ("1", "101")])
        self.assertTrue(self.client.max_room_upgrades)

    def test_a_lab_put_first_is_not_reported_missing_on_a_later_pass(self):
        # Pass 1 puts the lab first and sends it; pass 2 (the lab now requested) must not claim no lab could upgrade.
        self.client.labUpgradeRequired = True
        _, calls, lines = self.upgrade_rooms()
        self.assertEqual(calls, [("4", "301"), ("1", "101")])
        self.assertEqual(self.client.listUpgradingRooms.call_count, 2)  # type: ignore
        self.assertNotIn(LAB_NONE_LINE, lines)

    def test_an_unnamed_lab_put_first_logs_no_trying_line(self):
        # An unnamed lab is put first but has no name to report: no "trying  first." line with a blank name.
        del self.client.roomDesigns["RoomDesign"][4]["@RoomName"]
        self.client.labUpgradeRequired = True
        _, _, lines = self.upgrade_rooms()
        self.assertFalse([line for line in lines if "Research needs a lab upgrade" in line])

    def test_a_collect_that_makes_an_unnamed_lab_qualify_restarts_the_pass(self):
        # Mid-pass, "the lab now qualifies" is _lab_first_order's verdict, not its name's truthiness. Ship order: the
        # Shield (gas:900), Engine 1, the unnamed lab (gas:400), Engine 5. Gas is 300 until Engine 1's collect raises
        # it to 1000; the lab then qualifies, so a new pass starts and sends the Shield before Engine 5.
        del self.client.roomDesigns["RoomDesign"][4]["@RoomName"]
        self.client.shipByUserId = {"Ship": {"Rooms": {"Room": [
            _room("2", "200"), _room("1", "100"), _room("4", "300"), _room("5", "100")]}}}
        self.client.gasTotal = 300
        gas = iter([300, 1000])  # before pass 1, then after Engine 1
        self.client.collectAllResources = MagicMock(
            side_effect=lambda: setattr(self.client, "gasTotal", next(gas, 1000)))
        self.client.labUpgradeRequired = True
        _, calls, _ = self.upgrade_rooms()
        self.assertEqual(calls, [("1", "101"), ("2", "201"), ("5", "101")])
        self.assertEqual(self.client.listUpgradingRooms.call_count, 3)  # type: ignore

    def test_the_hull_fallback_says_why_rooms_keep_ship_order(self):
        fallback_line = "[SyntheticCaptain] The lab needs a ship upgrade first; rooms keep ship order."
        self.client._tryUpgradeShip = MagicMock(return_value=False)
        self.client.labUpgradeRequired = True
        _, calls, lines = self.upgrade_rooms_by_room({"4": SHIP_UPGRADE_REQUIRED})
        self.assertEqual(calls, [("4", "301"), ("1", "101")])
        self.assertEqual(lines.count(fallback_line), 1)
        self.assertLess(lines.index(fallback_line), lines.index("[SyntheticCaptain] Upgrading Engine to Engine II."))

    def test_a_room_design_read_that_raises_still_consumes_the_flag(self):
        # The flag is one run's request: a design read that raises must not leave it for a later upgradeRooms call.
        del self.client.roomDesigns
        self.client.listRoomDesigns2 = MagicMock(side_effect=RuntimeError("unparseable reply"))
        self.client.labUpgradeRequired = True
        with patch("logging.exception"):
            self.assertIs(self.client.upgradeRooms(), False)
        self.client.listRoomDesigns2.assert_called_once_with()
        self.assertIs(self.client.labUpgradeRequired, False)
        self.client.collectAllResources.assert_not_called()  # type: ignore

    def test_after_the_hull_fallback_a_hull_refusal_ahead_of_the_lab_tries_no_second_hull_upgrade(self):
        # At most one hull upgrade per run: after the lab's fallback, room 1's own hull refusal stops room work without
        # a second UpgradeShip attempt.
        self.client._tryUpgradeShip = MagicMock(return_value=False)
        self.client.labUpgradeRequired = True
        result, calls, lines = self.upgrade_rooms_by_room({"4": SHIP_UPGRADE_REQUIRED, "1": SHIP_UPGRADE_REQUIRED})
        self.assertTrue(result)
        self.assertEqual(calls, [("4", "301"), ("1", "101")])
        self.client._tryUpgradeShip.assert_called_once()
        self.assertTrue(self.client.max_room_upgrades)
        self.assertIn(f"[SyntheticCaptain] Blocker encountered: {SHIP_UPGRADE_REQUIRED}", lines)

    def test_room_designs_read_in_this_call_still_collect_once_before_the_first_pass(self):
        # The lab pre-collect runs once whether the designs were cached or are read now: one before pass 1, then one
        # after each of the two upgrades.
        designs = self.client.roomDesigns
        del self.client.roomDesigns
        self.client.listRoomDesigns2 = MagicMock(side_effect=lambda: setattr(self.client, "roomDesigns", designs))
        self.client.labUpgradeRequired = True
        _, calls, _ = self.upgrade_rooms()
        self.assertEqual(calls, [("4", "301"), ("1", "101")])
        self.client.listRoomDesigns2.assert_called_once_with()
        self.assertEqual(self.client.collectAllResources.call_count, 3)  # type: ignore

    def test_a_sent_lab_is_not_sent_again_on_a_later_pass(self):
        # Each room is requested at most once per run, the lab too. The mocked ship never shows the lab Upgrading, so a
        # lab let back in for another pass would be sent again and the passes would not end (bounded here at 5).
        passes = []

        def read_ship():
            passes.append(1)
            if len(passes) > 5:
                raise RuntimeError("too many passes")

        self.client.listUpgradingRooms = MagicMock(side_effect=read_ship)
        self.client.labUpgradeRequired = True
        with patch("logging.exception"):
            result, calls, _ = self.upgrade_rooms()
        self.assertIs(result, True)
        self.assertEqual(calls, [("4", "301"), ("1", "101")])
        self.assertEqual(len(passes), 2)


def _ship_reply(design_id="20", level="2", upgrade_design_id="0"):
    """A GetShipByUserId reply in the live shape (see tests/fixtures/live_sanitized/rooms/buy_room2.json)."""
    body = (
        '<ShipService><GetShipByUserId><Ship ShipId="SHIP-A" ShipDesignId="{}" ShipLevel="{}" '
        'UpgradeShipDesignId="{}" UpgradeStartDate="2026-10-19T19:15:13" OriginalRaceId="2">'
        '<Rooms><Room RoomId="1" RoomDesignId="100" RoomStatus="Normal"/></Rooms></Ship>'
        "</GetShipByUserId></ShipService>"
    ).format(design_id, level, upgrade_design_id).encode()
    return MagicMock(content=body, text=body.decode(), status_code=200)


class TestShipUpgrade(unittest.TestCase):
    """Regression: the hull upgrade picks the ship's race, and only a ship read counts it as done."""

    # Two races, one hull design per race per level; the ship is the race-2 level-2 hull (design 20).
    SHIP_DESIGNS = {"ShipDesign": [
        {"@ShipDesignId": "10", "@ShipLevel": "1", "@RaceId": "2", "@MineralCost": "0"},
        {"@ShipDesignId": "20", "@ShipLevel": "2", "@RaceId": "2", "@MineralCost": "1000"},
        {"@ShipDesignId": "31", "@ShipLevel": "3", "@RaceId": "1", "@MineralCost": "4000"},
        {"@ShipDesignId": "32", "@ShipLevel": "3", "@RaceId": "2", "@MineralCost": "5000"},
        {"@ShipDesignId": "41", "@ShipLevel": "4", "@RaceId": "2", "@MineralCost": "9000"},
    ]}

    def setUp(self):
        self.device = MagicMock(spec=Device)  # type: ignore
        self.device.languageKey = "en"
        self.client = Client(device=self.device)
        self.client.accessToken = "00000000-1111-2222-3333-444444444444"
        self.client.user = MagicMock(id="1")
        self.client.info = {"@Name": ""}
        self.client.shipDesigns = {"ShipDesign": [dict(d) for d in self.SHIP_DESIGNS["ShipDesign"]]}
        self.client.listAllDesigns4 = MagicMock(return_value=True)  # type: ignore
        self.client.mineralTotal = 6000
        self.client.shipByUserId = None
        self.sent = []
        self.upgrade_reply = MagicMock(content=b"<ShipService><UpgradeShip/></ShipService>",
                                       text="<ShipService><UpgradeShip/></ShipService>", status_code=200)
        self.ship_after = _ship_reply()

        def fake_request(url, method, data=None):
            self.sent.append((method, url))
            if "GetShipByUserId" in url:
                ship = _ship_reply() if not any("UpgradeShip?" in u for _, u in self.sent) else self.ship_after
                return ship
            if "UpgradeShip?" in url:
                return self.upgrade_reply
            raise AssertionError(f"unexpected request {url.split('?')[0]}")

        self.client.request = MagicMock(side_effect=fake_request)  # type: ignore

    def upgrade_requests(self):
        return [(method, url) for method, url in self.sent if "UpgradeShip?" in url]

    # nextHullDesign

    def test_next_hull_is_the_one_of_the_ships_race(self):
        self.client.getShipByUserId()
        self.assertEqual(self.client.nextHullDesign()["@ShipDesignId"], "32")  # not 31, the first level-3 record

    def test_a_single_design_record_is_read_without_error(self):
        self.client.getShipByUserId()
        self.client.shipDesigns = {"ShipDesign": {"@ShipDesignId": "20", "@ShipLevel": "2", "@RaceId": "2"}}
        self.assertIsNone(self.client.nextHullDesign())  # no level-3 design at all

    def test_ambiguous_next_hull_is_not_picked(self):
        self.client.getShipByUserId()
        self.client.shipDesigns["ShipDesign"].append(
            {"@ShipDesignId": "33", "@ShipLevel": "3", "@RaceId": "2", "@MineralCost": "5000"})
        with self.assertLogs(level="INFO") as logs:
            self.assertIsNone(self.client.nextHullDesign())
        self.assertIn("2 level 3 hull designs for race 2", "\n".join(logs.output))

    def test_unknown_race_is_not_guessed(self):
        self.client.getShipByUserId()
        del self.client.shipDesigns["ShipDesign"][1]["@RaceId"]
        with self.assertLogs(level="INFO") as logs:
            self.assertIsNone(self.client.nextHullDesign())
        self.assertIn("race of the ship's design 20 is unknown", "\n".join(logs.output))

    def test_missing_current_design_is_not_guessed(self):
        self.client.getShipByUserId()
        del self.client.shipDesigns["ShipDesign"][1]
        self.assertIsNone(self.client.nextHullDesign())

    def test_no_ship_no_pick(self):
        self.assertIsNone(self.client.nextHullDesign())

    def test_ship_level_that_disagrees_with_its_design_is_not_guessed(self):
        self.client.shipByUserId = {"ShipService": {"GetShipByUserId": {"Ship": {
            "@ShipDesignId": "20", "@ShipLevel": "3", "@UpgradeShipDesignId": "0"}}}}
        self.assertIsNone(self.client.nextHullDesign())  # not design 41, a two-level jump

    def test_other_ship_types_of_the_same_race_and_level_are_ignored(self):
        self.client.getShipByUserId()
        for design in self.client.shipDesigns["ShipDesign"]:
            design["@ShipType"] = "Player"
        self.client.shipDesigns["ShipDesign"].append(
            {"@ShipDesignId": "90", "@ShipLevel": "3", "@RaceId": "2", "@ShipType": "Ai", "@MineralCost": "0"})
        self.assertEqual(self.client.nextHullDesign()["@ShipDesignId"], "32")

    # upgradeShip

    def test_upgrade_ship_is_a_post_with_design_and_client_time(self):
        self.assertIs(self.client.upgradeShip("32"), self.upgrade_reply)
        (method, url), = self.sent
        self.assertEqual(method, "POST")
        path, _, query = url.partition("?")
        self.assertTrue(path.endswith("/ShipService/UpgradeShip"))
        params = dict(part.split("=", 1) for part in query.split("&"))
        self.assertEqual(params["shipDesignId"], "32")
        self.assertRegex(params["clientDateTime"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        self.assertIn("accessToken", params)

    def test_upgrade_ship_keeps_a_sanitized_reply_summary(self):
        body = b'<ShipService><UpgradeShip errorMessage="Not enough minerals."/></ShipService>'
        self.upgrade_reply = MagicMock(content=body, text=body.decode(), status_code=200)
        self.client.upgradeShip("32")
        summary = self.client.upgradeShipReply
        self.assertEqual(summary["http_status"], 200)
        self.assertEqual(summary["elements"][:2], ["ShipService", "UpgradeShip"])
        self.assertEqual(summary["messages"], [{"attribute": "errorMessage", "text": "Not enough minerals."}])
        self.assertNotIn("success_shape", summary)

    # _tryUpgradeShip

    def test_upgrade_started_counts(self):
        self.ship_after = _ship_reply(upgrade_design_id="32")
        self.assertTrue(self.client._tryUpgradeShip())
        self.assertEqual(len(self.upgrade_requests()), 1)
        self.assertIn("shipDesignId=32&", self.upgrade_requests()[0][1])

    def test_instant_upgrade_counts(self):
        self.ship_after = _ship_reply(design_id="32", level="3")
        self.assertTrue(self.client._tryUpgradeShip())

    def test_success_looking_reply_with_unchanged_ship_does_not_count(self):
        # The #275 defect: any reply without errorMessage counted as an upgrade.
        with self.assertLogs(level="WARNING") as logs:
            self.assertFalse(self.client._tryUpgradeShip())
        self.assertEqual(len(self.upgrade_requests()), 1)
        self.assertIn("Ship not upgraded to hull design 32", "\n".join(logs.output))
        self.assertIn("'elements': ['ShipService', 'UpgradeShip']", "\n".join(logs.output))
        self.assertNotIn(self.client.accessToken, "\n".join(logs.output))  # the reply summary, never the URL
        self.assertEqual(self.sent[-1][1].split("?")[0].rsplit("/", 1)[-1], "GetShipByUserId")

    def test_an_upgrade_to_another_design_does_not_count(self):
        self.ship_after = _ship_reply(upgrade_design_id="31")
        self.assertFalse(self.client._tryUpgradeShip())

    def test_unreadable_ship_after_request_does_not_count(self):
        self.ship_after = MagicMock(content=b"<ShipService/>", text="<ShipService/>", status_code=200)
        self.assertFalse(self.client._tryUpgradeShip())
        self.assertEqual(len(self.upgrade_requests()), 1)

    def test_insufficient_minerals_sends_nothing(self):
        self.client.mineralTotal = 4999
        self.assertFalse(self.client._tryUpgradeShip())
        self.assertEqual(self.upgrade_requests(), [])

    def test_wrong_race_cost_is_not_used(self):
        # Enough for race 1's level-3 hull (4000) but not race 2's (5000): nothing is sent.
        self.client.mineralTotal = 4500
        self.assertFalse(self.client._tryUpgradeShip())
        self.assertEqual(self.upgrade_requests(), [])

    def test_ambiguous_or_unknown_race_sends_nothing(self):
        del self.client.shipDesigns["ShipDesign"][1]["@RaceId"]
        self.assertFalse(self.client._tryUpgradeShip())
        self.assertEqual(self.upgrade_requests(), [])

    def test_designs_without_ship_designs_are_reloaded(self):
        self.client.shipDesigns = {"errorMessage": "stale"}
        self.assertFalse(self.client._tryUpgradeShip())
        self.client.listAllDesigns4.assert_called_once()
        self.assertEqual(self.upgrade_requests(), [])

    def test_unparseable_cost_sends_nothing(self):
        for cost in ("-1", "", "5,000"):
            with self.subTest(cost=cost):
                self.sent.clear()
                self.client.shipDesigns["ShipDesign"][3]["@MineralCost"] = cost
                self.assertFalse(self.client._tryUpgradeShip())
                self.assertEqual(self.upgrade_requests(), [])

    def test_hull_upgrade_already_under_way_sends_nothing(self):
        self.client.shipByUserId = {"ShipService": {"GetShipByUserId": {"Ship": {
            "@ShipDesignId": "20", "@ShipLevel": "2", "@UpgradeShipDesignId": "32"}}}}
        self.assertFalse(self.client._tryUpgradeShip())
        self.assertEqual(self.upgrade_requests(), [])

    # upgradeRooms with the real _tryUpgradeShip

    def room_setup(self):
        self.client.roomDesigns = {"RoomDesign": [
            {"@RoomDesignId": "100", "@RoomName": "Engine"},
            {"@RoomDesignId": "101", "@RoomName": "Engine II", "@UpgradeFromRoomDesignId": "100",
             "@PriceString": "mineral:100"},
        ]}
        self.client.collectAllResources = MagicMock()  # type: ignore
        self.client.upgradeRoom = MagicMock(return_value=MagicMock(text=SHIP_UPGRADE_REQUIRED))  # type: ignore

    def test_upgrade_rooms_stops_when_the_hull_upgrade_is_not_confirmed(self):
        self.room_setup()
        self.assertTrue(self.client.upgradeRooms())
        self.assertEqual(len(self.upgrade_requests()), 1)
        self.client.upgradeRoom.assert_called_once_with("1", "101")  # no rescan
        self.assertTrue(self.client.max_room_upgrades)

    def test_upgrade_rooms_rescans_once_after_a_confirmed_hull_upgrade(self):
        self.room_setup()
        self.ship_after = _ship_reply(upgrade_design_id="32")
        self.assertTrue(self.client.upgradeRooms())
        self.assertEqual(len(self.upgrade_requests()), 1)  # one hull attempt per run
        self.assertEqual(self.client.upgradeRoom.call_count, 2)
        self.assertTrue(self.client.max_room_upgrades)


class TestResearchOutcomeClassification(unittest.TestCase):
    """Test research lab upgrade skip vs failure classification (R4)."""

    def setUp(self):
        self.device = MagicMock(spec=Device)  # type: ignore
        self.client = Client(device=self.device)
        self.client.accessToken = "synthetic_token"

    def test_add_research_lab_upgrade_required_logged_as_skip(self):
        mock_resp = MagicMock()  # type: ignore
        mock_resp.text = '<AddResearch errorMessage="Please upgrade your lab room."/>'
        self.client.request = MagicMock(return_value=mock_resp)  # type: ignore

        with patch("logging.info") as mock_info, patch("logging.error") as mock_error:
            res = self.client.addResearch("42")
            self.assertEqual(res, "LAB_UPGRADE_REQUIRED")
            mock_info.assert_called_once_with("Skipped research design 42: lab upgrade required.")
            mock_error.assert_not_called()

    def lab_skip_line(self, design_id, designs):
        """The INFO line addResearch logs for a lab-gated design, given the loaded research designs."""
        mock_resp = MagicMock()  # type: ignore
        mock_resp.text = '<AddResearch errorMessage="Please upgrade your lab room."/>'
        self.client.request = MagicMock(return_value=mock_resp)  # type: ignore
        self.client.allResearchDesigns = designs
        with patch("logging.info") as mock_info:
            self.assertEqual(self.client.addResearch(design_id), "LAB_UPGRADE_REQUIRED")
        mock_info.assert_called_once()
        return mock_info.call_args.args[0]

    def test_lab_skip_names_the_research_and_the_lab_level_it_needs(self):
        designs = {"ResearchDesign": [
            {"@ResearchDesignId": "2", "@ResearchName": "Advanced Training Lv2", "@RequiredLabLevel": "1"},
            {"@ResearchDesignId": "3", "@ResearchName": "Advanced Training Lv3", "@RequiredLabLevel": "3"},
        ]}
        self.assertEqual(self.lab_skip_line("3", designs),
                         "Skipped research Advanced Training Lv3 (design 3): lab upgrade required (lab level 3).")

    def test_lab_skip_reads_a_single_design_record(self):
        designs = {"ResearchDesign": {"@ResearchDesignId": "3", "@ResearchName": "Shield Lv2",
                                      "@RequiredLabLevel": "2"}}
        self.assertEqual(self.lab_skip_line("3", designs),
                         "Skipped research Shield Lv2 (design 3): lab upgrade required (lab level 2).")

    def test_lab_skip_trims_the_research_name(self):
        designs = {"ResearchDesign": [{"@ResearchDesignId": "3", "@ResearchName": " Shield Lv2 "}]}
        self.assertEqual(self.lab_skip_line("3", designs),
                         "Skipped research Shield Lv2 (design 3): lab upgrade required.")

    def test_lab_skip_matches_an_integer_design_id(self):
        designs = {"ResearchDesign": [{"@ResearchDesignId": "3", "@ResearchName": "Shield Lv2"}]}
        self.assertEqual(self.lab_skip_line(3, designs),
                         "Skipped research Shield Lv2 (design 3): lab upgrade required.")

    def test_lab_skip_without_a_lab_level_omits_it(self):
        for level in (None, "", "0", "x"):
            with self.subTest(level=level):
                design = {"@ResearchDesignId": "3", "@ResearchName": "Shield Lv2"}
                if level is not None:
                    design["@RequiredLabLevel"] = level
                self.assertEqual(self.lab_skip_line("3", {"ResearchDesign": [design]}),
                                 "Skipped research Shield Lv2 (design 3): lab upgrade required.")

    def test_lab_skip_falls_back_to_the_design_id_when_the_name_is_unknown(self):
        cases = {
            "no designs loaded": None,
            "other designs only": {"ResearchDesign": [{"@ResearchDesignId": "4", "@ResearchName": "Shield Lv3"}]},
            "blank name": {"ResearchDesign": [{"@ResearchDesignId": "3", "@ResearchName": "  "}]},
            "no name": {"ResearchDesign": [{"@ResearchDesignId": "3"}]},
        }
        for label, designs in cases.items():
            with self.subTest(label):
                self.assertEqual(self.lab_skip_line("3", designs),
                                 "Skipped research design 3: lab upgrade required.")

    def test_lab_skip_without_a_name_still_states_the_lab_level(self):
        designs = {"ResearchDesign": [{"@ResearchDesignId": "3", "@RequiredLabLevel": "3"}]}
        self.assertEqual(self.lab_skip_line("3", designs),
                         "Skipped research design 3: lab upgrade required (lab level 3).")

    def test_upgrade_researches_logs_the_lab_gated_research_by_name(self):
        """End to end through upgradeResearches: the skipped design is logged by name; the next line still starts."""
        self.client.info = {"@Name": "SyntheticCaptain"}
        self.client.listAllResearches = MagicMock()  # type: ignore
        self.client.listAllResearchDesigns2 = MagicMock()  # type: ignore
        self.client.allResearches = {"Research": []}
        self.client.allResearchDesigns = {"ResearchDesign": [
            {"@ResearchDesignId": "3", "@RootResearchDesignId": "1", "@GasCost": "50", "@StarbuxCost": "0",
             "@ResearchName": "Advanced Training Lv3", "@RequiredLabLevel": "3"},
            {"@ResearchDesignId": "9", "@RootResearchDesignId": "9", "@GasCost": "50", "@StarbuxCost": "0",
             "@ResearchName": "Gas Crafting"},
        ]}
        self.client.collectAllResources = MagicMock()  # type: ignore
        self.client.gasTotal = 1000
        replies = {"3": '<AddResearch errorMessage="Please upgrade your lab room."/>', "9": "<AddResearch/>"}
        self.client.request = MagicMock(  # type: ignore
            side_effect=lambda url, method, data=None: MagicMock(
                text=replies[url.split("researchDesignId=")[1].split("&")[0]]))
        with patch("logging.info") as mock_info:
            self.assertTrue(self.client.upgradeResearches())
        lines = [c.args[0] for c in mock_info.call_args_list]
        self.assertIn("Skipped research Advanced Training Lv3 (design 3): lab upgrade required (lab level 3).", lines)
        self.assertIn("[SyntheticCaptain] Beginning research for Gas Crafting", lines)

    def test_upgrade_researches_lab_upgrade_skip_continues(self):
        self.client.listAllResearches = MagicMock()  # type: ignore
        self.client.listAllResearchDesigns2 = MagicMock()  # type: ignore
        self.client.allResearches = {"Research": []}
        self.client.allResearchDesigns = {
            "ResearchDesign": [
                {
                    "@ResearchDesignId": "101",
                    "@RootResearchDesignId": "100",
                    "@GasCost": "50",
                    "@StarbuxCost": "0",
                    "@ResearchName": "Gas Crafting",
                },
                {
                    "@ResearchDesignId": "102",
                    "@RootResearchDesignId": "200",
                    "@GasCost": "50",
                    "@StarbuxCost": "0",
                    "@ResearchName": "Armor Crafting",
                },
            ]
        }
        self.client.collectAllResources = MagicMock()  # type: ignore
        self.client.gasTotal = 1000

        # First research returns lab upgrade required, second succeeds
        def mock_add_research(design_id):
            if design_id == "101":
                return "LAB_UPGRADE_REQUIRED"
            return True

        self.client.addResearch = MagicMock(side_effect=mock_add_research)  # type: ignore

        res = self.client.upgradeResearches()
        self.assertTrue(res)
        self.assertEqual(self.client.addResearch.call_count, 2)

    def test_add_research_unexpected_endpoint_error(self):
        mock_resp = MagicMock()  # type: ignore
        mock_resp.text = '<AddResearch errorMessage="Database connection failed"/>'
        self.client.request = MagicMock(return_value=mock_resp)  # type: ignore

        res = self.client.addResearch("42")
        self.assertFalse(res)

    def test_upgrade_researches_unexpected_failure_returns_false(self):
        self.client.listAllResearches = MagicMock()  # type: ignore
        self.client.listAllResearchDesigns2 = MagicMock()  # type: ignore
        self.client.allResearches = {"Research": []}
        self.client.allResearchDesigns = {
            "ResearchDesign": {
                "@ResearchDesignId": "101",
                "@RootResearchDesignId": "100",
                "@GasCost": "50",
                "@StarbuxCost": "0",
                "@ResearchName": "Gas Crafting",
            }
        }
        self.client.collectAllResources = MagicMock()  # type: ignore
        self.client.gasTotal = 1000
        self.client.addResearch = MagicMock(return_value=False)  # type: ignore

        res = self.client.upgradeResearches()
        self.assertFalse(res)


# The endpoints manageTraining (sdk/execution/training.py through the Client) reads, through
# Client.getLatestVersion3, listAllCharactersOfUser, getShipByUserId (rooms and researches),
# listAllCharacterDesigns2, listAllTrainingDesigns2, listRoomDesigns2 and listAllResearchDesigns2, and the two it posts
# to. It no longer reads listRoomsViaAccessToken or ListAllResearches. TestTrainingShapeGuards exercises those methods
# through these endpoints, never by name.
SETTINGS = "/SettingService/GetLatestVersion3"
CHARACTERS = "/CharacterService/ListAllCharactersOfUser"
CHARACTER_DESIGNS = "/CharacterService/ListAllCharacterDesigns2"
SHIP = "/ShipService/GetShipByUserId"
ROOMS = "/RoomService/ListRoomsViaAccessToken"
ROOM_DESIGNS = "/RoomService/ListRoomDesigns2"
TRAINING_DESIGNS = "/TrainingService/ListAllTrainingDesigns2"
RESEARCHES = "/ResearchService/ListAllResearches"
RESEARCH_DESIGNS = "/ResearchService/ListAllResearchDesigns2"
FINISH_TRAINING = "/TrainingService/FinishTraining"
ADD_TRAINING = "/TrainingService/AddTraining"


def _elements(tag, records):
    """<tag .../> elements for records whose keys are xmltodict attribute names, such as "@CharacterId"."""
    return "".join(
        f"<{tag} " + " ".join(f"{key[1:]}={quoteattr(value)}" for key, value in record.items()) + "/>"
        for record in records
    )


def _reply(service, method, collection, tag, records):
    """A <service><method><collection>records</collection></method></service> list reply."""
    return f"<{service}><{method}><{collection}>{_elements(tag, records)}</{collection}></{method}></{service}>"


def _error_reply(path):
    """The errorMessage reply a list endpoint sends: its service and method elements carry the message."""
    service, method = path.strip("/").split("/")
    method = "GetLatestSetting" if path == SETTINGS else method.rstrip("0123456789")
    return f'<{service}><{method} errorMessage="Internal server error"/></{service}>'


class TrainingRequestRecorder:
    """Stands in for Client.request: answers each endpoint from replies (path -> XML body) and records every
    request, so a test checks the POSTs that were sent, whatever reads came before them.

    ``after_post`` maps a POST path to replies that replace the current ones once that POST was sent, so a read after
    a FinishTraining can show the collected training.
    """

    ADD_REPLY = "<TrainingService><AddTraining/></TrainingService>"

    def __init__(self, replies, after_post=None):
        self.replies = {ADD_TRAINING: self.ADD_REPLY, **replies}
        self.after_post = dict(after_post or {})
        self.calls = []

    def __call__(self, url, method, data=None):
        parts = urlsplit(url)
        self.calls.append((method, parts.path, dict(parse_qsl(parts.query))))
        text = self.replies.get(parts.path, "<Unexpected/>")
        if method == "POST":
            self.replies.update(self.after_post.pop(parts.path, {}))
        return SimpleNamespace(text=text, content=text.encode("utf-8"), status_code=200)

    def posts(self):
        """Every POST sent, as (path, query), with the clock-dependent trainingStartDate left out."""
        return [
            (path, {key: value for key, value in params.items() if key != "trainingStartDate"})
            for method, path, params in self.calls
            if method == "POST"
        ]

    def paths(self):
        return [path for _, path, _ in self.calls]


STAT_NAMES = ("Hp", "Pilot", "Repair", "Weapon", "Science", "Engine", "Attack", "Ability", "Stamina")


def _crew(character_id, name, room_id, end="", design="0", fatigue="10", character_design="1", **improvements):
    """One ListAllCharactersOfUser Character record; improvements are stat names without the Improvement suffix."""
    record = {
        "@CharacterId": character_id,
        "@CharacterName": name,
        "@CharacterDesignId": character_design,
        "@RoomId": room_id,
        "@TrainingDesignId": design,
        "@TrainingEndDate": end,
        "@Fatigue": fatigue,
    }
    for stat in STAT_NAMES:
        record[f"@{stat}Improvement"] = str(improvements.get(stat, 0))
    return record


def _characters_reply(characters):
    return _reply("CharacterService", "ListAllCharactersOfUser", "Characters", "Character", characters)


# Research design id -> live-shaped course name (tests/fixtures/training/live_research_designs.xml): the strategy
# gates need Fitness or Education course 101 (primary T1), 201 (T2) and 203 (T3).
FITNESS_DESIGNS = {"7": "Fitness 101", "8": "Fitness 201", "9": "Fitness 203"}


def _training_ship_reply(*completed):
    """GetShipByUserId with rooms 500 (Academy), 600 (Bridge), 700 (GYM) and the given research designs done."""
    rooms = _elements("Room", [{"@RoomId": room, "@RoomDesignId": design}
                               for room, design in (("500", "50"), ("600", "60"), ("700", "70"))])
    research = _elements("Research", [{"@ResearchDesignId": design, "@ResearchState": "Completed"}
                                      for design in completed])
    return (f'<ShipService><GetShipByUserId><Ship ShipId="1"><Rooms>{rooms}</Rooms><Researches>{research}'
            "</Researches></Ship></GetShipByUserId></ShipService>")


def _research_designs_reply():
    designs = [{"@ResearchDesignId": design_id, "@ResearchName": name, "@RootResearchDesignId": "7"}
               for design_id, name in FITNESS_DESIGNS.items()]
    return _reply("ResearchService", "ListAllResearchDesigns", "ResearchDesigns", "ResearchDesign", designs)


def _training_designs_reply(designs):
    return _reply("TrainingService", "ListAllTrainingDesigns", "TrainingDesigns", "TrainingDesign", designs)


def _finish_reply(record):
    return f"<TrainingService><FinishTraining>{_elements('Character', [record])}</FinishTraining></TrainingService>"


class TestTrainingShapeGuards(unittest.TestCase):
    """Client.manageTraining against game data served through Client.request: the POSTs it sends (only an
    AddTraining for an idle eligible crew member, a FinishTraining for an ended training) and its return value.

    TrainingRequestRecorder is the only seam: it answers the endpoints with XML built from ROSTER and the tests assert
    only on POSTs (and the log), so how and when the data is read may change. Every crew member has a training
    capacity of 100, so a stat total is also the training percentage.
    """

    ROSTER = (
        # Weapons role in its primary room (Academy) at 40%: primary T1, gated on Fitness 101.
        _crew("101", "Delish", "500", Weapon=40),
        # Engines role in its secondary room (Academy) at 72% with an idle placeholder end: S-T1, ungated.
        _crew("102", "Galactic Sprite", "500", end="2020-01-01T00:00:00", Engine=72),
        # Weapons role still training: no request.
        _crew("103", "Galactic Succubus", "500", end="2999-01-01T00:00:00", design="11", Weapon=40),
        # Not in a training room: skipped.
        _crew("104", "Mistycball", "600", Science=40),
        # In a training room but in no role: no request.
        _crew("105", "Random Recruit", "700", Hp=40),
        # Weapons role at 80% in the Academy: S-T2 wants the gym, so it is told to move, no request.
        _crew("106", "Galactic Snow Maiden", "500", Weapon=80),
        # Engines role at 72% in its secondary room but still training: no request.
        _crew("107", "The Conjoint Archon", "500", end="2999-01-01T00:00:00", design="21", Engine=72),
        # Shields role past 71% but not in a training room: skipped.
        _crew("108", "C.P.U.", "600", Science=80),
    )
    TRAINING = (
        {"@TrainingDesignId": "11", "@TrainingName": "Read Expert Weapon Theory"},
        {"@TrainingDesignId": "12", "@TrainingName": "Weapons Summit"},
        {"@TrainingDesignId": "21", "@TrainingName": "Study Expert Engineering Manual"},
        {"@TrainingDesignId": "22", "@TrainingName": "Engineering Summit"},
        {"@TrainingDesignId": "31", "@TrainingName": "Bench Press"},
    )

    def setUp(self):
        self.recorder = TrainingRequestRecorder(
            {
                SETTINGS: (
                    '<SettingService><GetLatestSetting><Setting CharacterDesignVersion="7" RoomDesignVersion="2" '
                    'TrainingDesignVersion="3" ResearchDesignVersion="5"/></GetLatestSetting></SettingService>'
                ),
                CHARACTERS: _characters_reply(self.ROSTER),
                CHARACTER_DESIGNS: _reply(
                    "CharacterService",
                    "ListAllCharacterDesigns",
                    "CharacterDesigns",
                    "CharacterDesign",
                    [
                        {"@CharacterDesignId": "1", "@TrainingCapacity": "100", "@Rarity": "Common"},
                        {"@CharacterDesignId": "2", "@TrainingCapacity": "200", "@Rarity": "Common"},
                    ],
                ),
                SHIP: _training_ship_reply("7"),
                ROOM_DESIGNS: _reply(
                    "RoomService",
                    "ListRoomDesigns",
                    "RoomDesigns",
                    "RoomDesign",
                    [
                        {"@RoomDesignId": "50", "@RoomName": "Academy"},
                        {"@RoomDesignId": "60", "@RoomName": "Bridge"},
                        {"@RoomDesignId": "70", "@RoomName": "GYM"},
                    ],
                ),
                TRAINING_DESIGNS: _training_designs_reply(self.TRAINING),
                RESEARCH_DESIGNS: _research_designs_reply(),
            }
        )
        self.client = self.new_client()

    def new_client(self):
        device = MagicMock(spec=Device)
        device.languageKey = "en"
        client = Client(device=device)
        client.accessToken = SYNTHETIC_ACCESS_TOKEN
        client.info = {"@Name": "TestCaptain"}
        client.user = SimpleNamespace(id=7, isAuthorized=True)
        client.request = self.recorder
        return client

    def add_post(self, character_id, training_design_id):
        return (ADD_TRAINING, {"trainingDesignId": training_design_id, "characterId": character_id,
                               "accessToken": SYNTHETIC_ACCESS_TOKEN})

    def finish_post(self, character_id):
        return (FINISH_TRAINING, {"characterId": character_id, "accessToken": SYNTHETIC_ACCESS_TOKEN})

    def posted_ids(self):
        return [params.get("characterId") for _, params in self.recorder.posts()]

    def test_idle_eligible_crew_get_add_training_only(self):
        # D3: no FinishTraining is sent before an AddTraining for crew with nothing to collect.
        self.assertIs(self.client.manageTraining(), True)

        self.assertEqual(self.recorder.posts(), [self.add_post("101", "11"), self.add_post("102", "21")])
        start_dates = [params["trainingStartDate"] for _, path, params in self.recorder.calls if path == ADD_TRAINING]
        self.assertEqual(len(start_dates), 2)
        for start_date in start_dates:
            self.assertRegex(start_date, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")

    def test_ended_session_gets_finish_then_replan(self):
        # The finished crew is replanned from the FinishTraining reply (74%: S-T2, needs Fitness 201), never from the
        # advisory decision planned on the old stats (S-T1).
        ended = _crew("102", "Galactic Sprite", "500", end="2020-01-01T00:00:00", design="21", Engine=72)
        collected = _crew("102", "Galactic Sprite", "500", end="2020-01-01T00:00:00", fatigue="20", Engine=74)
        self.recorder.replies.update({CHARACTERS: _characters_reply([ended]), SHIP: _training_ship_reply("7", "8"),
                                      FINISH_TRAINING: _finish_reply(collected)})
        self.recorder.after_post[FINISH_TRAINING] = {CHARACTERS: _characters_reply([collected])}

        self.assertIs(self.client.manageTraining(), True)

        self.assertEqual(self.recorder.posts(), [self.finish_post("102"), self.add_post("102", "22")])

    def test_crew_still_training_get_no_request(self):
        self.assertIs(self.client.manageTraining(), True)

        self.assertEqual(self.posted_ids(), ["101", "102"])

    def test_crew_outside_training_rooms_get_no_request(self):
        with self.assertLogs("sdk.execution.training", level="INFO") as logs:
            self.assertIs(self.client.manageTraining(), True)

        output = "\n".join(logs.output)
        self.assertIn("[TestCaptain] training: Galactic Snow Maiden (106) skip not_in_training_room: move to gym", output)
        self.assertIn("[TestCaptain] training: Mistycball (104) skip not_in_training_room: room 'Bridge' is not a "
                      "training room", output)
        self.assertIn("[TestCaptain] training: C.P.U. (108) skip not_in_training_room: room 'Bridge' is not a "
                      "training room", output)
        for character_id in ("104", "106", "108"):
            self.assertNotIn(character_id, self.posted_ids())

    def test_unassigned_crew_after_a_trained_crew_get_no_request(self):
        # D6: the unassigned crew member never inherits the room of the crew member trained before it.
        unassigned = _crew("109", "Galactic Snow Maiden", "0", Weapon=40)
        self.recorder.replies[CHARACTERS] = _characters_reply([self.ROSTER[0], unassigned])

        self.assertIs(self.client.manageTraining(), True)

        self.assertEqual(self.recorder.posts(), [self.add_post("101", "11")])

    def test_single_character_and_training_design_records_are_used(self):
        # D5: one record parses to a dict rather than a list of dicts.
        self.recorder.replies[CHARACTERS] = _characters_reply([self.ROSTER[0]])
        self.recorder.replies[TRAINING_DESIGNS] = _training_designs_reply([self.TRAINING[0]])

        self.assertIs(self.client.manageTraining(), True)

        self.assertEqual(self.recorder.posts(), [self.add_post("101", "11")])

    def test_unknown_character_design_skips_instead_of_borrowing_another(self):
        # D5: an unknown CharacterDesignId gets no capacity, never the last design's.
        stranger = _crew("101", "Delish", "500", character_design="9", Weapon=40)
        self.recorder.replies[CHARACTERS] = _characters_reply([stranger])

        with self.assertLogs("sdk.execution.training", level="INFO") as logs:
            self.assertIs(self.client.manageTraining(), True)

        self.assertIn("INFO:sdk.execution.training:[TestCaptain] training: Delish (101) skip design_missing: no "
                      "training capacity", logs.output)
        self.assertEqual(self.recorder.posts(), [])

    def test_each_required_list_error_returns_false_without_posting(self):
        cases = ((CHARACTERS, "characters"), (SHIP, "ship"), (CHARACTER_DESIGNS, "character designs"),
                 (TRAINING_DESIGNS, "training designs"), (ROOM_DESIGNS, "room designs"),
                 (RESEARCH_DESIGNS, "research designs"))
        for path, label in cases:
            with self.subTest(error_at=path):
                self.setUp()
                self.recorder.replies[path] = _error_reply(path)

                with self.assertLogs("sdk.execution.training", level="ERROR") as logs:
                    self.assertIs(self.client.manageTraining(), False)

                self.assertEqual(logs.output, [f"ERROR:sdk.execution.training:[TestCaptain] training: cannot read "
                                               f"{label}; no training this run"])
                self.assertEqual(self.recorder.posts(), [])

    def test_character_list_error_is_not_read_as_an_empty_roster(self):
        # Regression (fixed in #279): the errorMessage reply still carries <CharacterService>; it used to be accepted
        # as a roster with no crew, so the run counted training as done. listAllCharactersOfUser now refuses it.
        self.recorder.replies[CHARACTERS] = _error_reply(CHARACTERS)

        self.assertIs(self.client.manageTraining(), False)

        self.assertEqual(self.recorder.posts(), [])

    def test_failed_finish_does_not_start_training(self):
        ended = _crew("102", "Galactic Sprite", "500", end="2020-01-01T00:00:00", design="21", Engine=72)
        self.recorder.replies[CHARACTERS] = _characters_reply([ended])
        self.recorder.replies[FINISH_TRAINING] = (
            '<TrainingService><FinishTraining errorMessage="Training is not finished."/></TrainingService>')

        self.assertIs(self.client.manageTraining(), True)

        self.assertEqual(self.recorder.posts(), [self.finish_post("102")])

    def test_research_gate_met_opens_primary_tier(self):
        # D1: research gates read the ship's completed research by design id and the design's name.
        self.recorder.replies[SHIP] = _training_ship_reply()
        self.assertIs(self.client.manageTraining(), True)
        self.assertEqual(self.posted_ids(), ["102"])  # only the ungated S-T1

        self.setUp()
        self.assertIs(self.client.manageTraining(), True)
        self.assertEqual(self.posted_ids(), ["101", "102"])

    def test_rooms_and_research_come_from_the_ship(self):
        # listRoomsViaAccessToken and ListAllResearches are no longer read: one GetShipByUserId carries both.
        self.assertIs(self.client.manageTraining(), True)

        self.assertNotIn(ROOMS, self.recorder.paths())
        self.assertNotIn(RESEARCHES, self.recorder.paths())
        self.assertEqual(self.recorder.paths().count(SHIP), 1)


class TestSMTPPreValidation(unittest.TestCase):
    """Test CLI SMTP pre-validation and exit codes before gameplay (R6)."""

    def test_smtp_disabled_when_no_flags(self):
        client = recording_client()

        with patch("run.email_logfile") as mock_email:
            code = run_main(client)

        self.assertEqual(code, 0)
        self.assertEqual(client.step_calls, list(RUN_MAIN_STEPS))
        mock_email.assert_not_called()

    @patch("run.Client")
    @patch("run.Device")
    def test_smtp_partial_one_flag_exits_2_before_client_creation(self, mock_device, mock_client):
        partial_args_list = [
            ["run.py", "--smtp-email", "sender@example.com"],
            ["run.py", "--smtp-password-file", "/tmp/nonexistent.pwd"],
            ["run.py", "-r", "recv@example.com"],
        ]
        for test_args in partial_args_list:
            mock_device.reset_mock()
            mock_client.reset_mock()
            with patch.object(sys, "argv", test_args), patch("logging.error") as mock_log_err:
                with self.assertRaises(SystemExit) as cm:
                    from run import main
                    main()
                self.assertEqual(cm.exception.code, 2)
                mock_device.assert_not_called()
                mock_client.assert_not_called()
                mock_log_err.assert_called_with("Incomplete SMTP configuration; email delivery was not attempted.")

    @patch("run.Client")
    @patch("run.Device")
    def test_smtp_partial_two_flags_exits_2_before_client_creation(self, mock_device, mock_client):
        partial_args_list = [
            ["run.py", "--smtp-email", "s@e.com", "--smtp-password-file", "/tmp/pw.txt"],
            ["run.py", "--smtp-email", "s@e.com", "-r", "r@e.com"],
            ["run.py", "--smtp-password-file", "/tmp/pw.txt", "-r", "r@e.com"],
        ]
        for test_args in partial_args_list:
            mock_device.reset_mock()
            mock_client.reset_mock()
            with patch.object(sys, "argv", test_args):
                with self.assertRaises(SystemExit) as cm:
                    from run import main
                    main()
                self.assertEqual(cm.exception.code, 2)
                mock_device.assert_not_called()
                mock_client.assert_not_called()

    @patch("run.Client")
    @patch("run.Device")
    def test_smtp_missing_password_file_exits_2(self, mock_device, mock_client):
        test_args = [
            "run.py",
            "--smtp-email",
            "s@e.com",
            "--smtp-password-file",
            "/path/to/nonexistent/password.file",
            "-r",
            "r@e.com",
        ]
        with patch.object(sys, "argv", test_args):
            with self.assertRaises(SystemExit) as cm:
                from run import main
                main()
            self.assertEqual(cm.exception.code, 2)
            mock_device.assert_not_called()
            mock_client.assert_not_called()

    @patch("run.Client")
    @patch("run.Device")
    def test_smtp_empty_password_file_exits_2(self, mock_device, mock_client, tmp_path_factory=None):
        tmp_pwd_file = Path("tests_scratch_empty_pw.txt")
        tmp_pwd_file.write_text("   \n ")
        try:
            test_args = [
                "run.py",
                "--smtp-email",
                "s@e.com",
                "--smtp-password-file",
                str(tmp_pwd_file),
                "-r",
                "r@e.com",
            ]
            with patch.object(sys, "argv", test_args):
                with self.assertRaises(SystemExit) as cm:
                    from run import main
                    main()
                self.assertEqual(cm.exception.code, 2)
                mock_device.assert_not_called()
                mock_client.assert_not_called()
        finally:
            if tmp_pwd_file.exists():
                tmp_pwd_file.unlink()

    def test_smtp_valid_configuration_invokes_email_logfile_after_gameplay(self):
        tmp_pwd_file = Path("tests_scratch_valid_pw.txt")
        tmp_pwd_file.write_text("synthetic_secret_password\n")
        try:
            client = recording_client()

            def email_logfile(*args):
                client.step_calls.append("email_logfile")
                return True

            test_args = [
                "run.py",
                "--smtp-email",
                "s@e.com",
                "--smtp-password-file",
                str(tmp_pwd_file),
                "-r",
                "r@e.com",
            ]
            with patch("run.email_logfile", side_effect=email_logfile) as mock_email:
                code = run_main(client, test_args)

            self.assertEqual(code, 0)
            # The log is e-mailed once, after every gameplay step has run.
            self.assertEqual(client.step_calls, [*RUN_MAIN_STEPS, "email_logfile"])
            mock_email.assert_called_once_with(
                "tachikoma.log", client, "s@e.com", "synthetic_secret_password", "r@e.com"
            )
        finally:
            if tmp_pwd_file.exists():
                tmp_pwd_file.unlink()


class TestRunMainHarness(unittest.TestCase):
    """recording_client stays in step with Client, so a renamed or removed client method fails the run.main() tests."""

    def test_every_run_main_step_is_a_client_method(self):
        for name in RUN_MAIN_STEPS:
            with self.subTest(step=name):
                self.assertTrue(callable(getattr(Client, name, None)), f"Client has no method {name}")

    def test_the_fake_client_rejects_methods_client_does_not_have(self):
        client = recording_client()

        with self.assertRaises(AttributeError):
            client.collectEverythingAtOnce()


class TestExitCodeAggregation(unittest.TestCase):
    """Test truthful exit code aggregation and nonfatal execution sequence (R7)."""

    def test_exit_code_contract_for_every_step_outcome(self):
        # redact_secrets scrubs a token in its accessToken=<value> form (a bare UUID is not redacted).
        secret = f"accessToken={SYNTHETIC_ACCESS_TOKEN}"
        for name in RUN_MAIN_STEPS:
            for outcome, fatal in ((False, FATAL_ON_FALSE), (RuntimeError(f"boom {secret}"), FATAL_ON_RAISE)):
                with self.subTest(step=name, outcome="raises" if isinstance(outcome, RuntimeError) else "False"):
                    client = recording_client({name: outcome})

                    with self.assertLogs(level="DEBUG") as logs:
                        code = run_main(client)

                    self.assertEqual(code, 1 if name in fatal else 0)
                    self.assertEqual(client.step_calls, list(RUN_MAIN_STEPS))
                    output = "\n".join(logs.output)
                    if isinstance(outcome, RuntimeError):
                        self.assertIn(f":root:{name} failed: boom accessToken=***REDACTED***", output)
                    self.assertNotIn(SYNTHETIC_ACCESS_TOKEN, output)

    def test_failed_login_exits_1_before_any_gameplay_step(self):
        client = recording_client()
        client.login.return_value = False

        with self.assertLogs(level="WARNING") as logs:
            code = run_main(client)

        self.assertEqual(code, 1)
        self.assertEqual(client.step_calls, [])
        self.assertIn("WARNING:root:[authenticate] failed to login", logs.output)

    def test_email_logfile_exception_fails_the_run_after_every_step(self):
        with TemporaryDirectory() as directory:
            password_file = Path(directory) / "smtp_password.txt"
            password_file.write_text("synthetic_secret_password\n")
            client = recording_client()
            argv = ["run.py", "--smtp-email", "s@e.com", "--smtp-password-file", str(password_file), "-r", "r@e.com"]

            with (
                patch("run.email_logfile", side_effect=RuntimeError("smtp down")),
                self.assertLogs(level="ERROR") as logs,
            ):
                code = run_main(client, argv)

        self.assertEqual(code, 1)
        self.assertEqual(client.step_calls, list(RUN_MAIN_STEPS))
        self.assertIn("email_logfile raised exception: smtp down", "\n".join(logs.output))

    def test_exit_0_on_success_and_skips(self):
        client = recording_client()

        self.assertEqual(run_main(client), 0)
        self.assertEqual(client.step_calls, list(RUN_MAIN_STEPS))
        self.assertIs(client._automation_done, True)

    def test_exit_1_on_unexpected_room_failure_and_continues_training(self):
        client = recording_client({"upgradeRooms": False})

        self.assertEqual(run_main(client), 1)
        self.assertEqual(client.step_calls, list(RUN_MAIN_STEPS))

    def test_exit_1_on_unexpected_training_failure(self):
        client = recording_client({"manageTraining": False})

        self.assertEqual(run_main(client), 1)
        self.assertEqual(client.step_calls, list(RUN_MAIN_STEPS))

    def test_independent_actions_continue_after_research_failure(self):
        client = recording_client({"upgradeResearches": False})

        self.assertEqual(run_main(client), 1)
        self.assertEqual(client.step_calls, list(RUN_MAIN_STEPS))

    def test_automation_already_done_runs_only_per_pass_steps(self):
        client = recording_client(_automation_done=True)

        self.assertEqual(run_main(client), 0)
        self.assertEqual(
            client.step_calls,
            [
                "heartbeat",
                "purchaseScorchedPodIfAffordable",
                "grabFlyingStarbux",
                "collectTaskReward",
                "getResourceTotals",
                "upgradeCharacters",
            ],
        )

    def test_collect_task_reward_skipped_below_daily_cap(self):
        client = recording_client(freeStarbuxToday=3)

        self.assertEqual(run_main(client), 0)
        self.assertEqual(client.step_calls, [name for name in RUN_MAIN_STEPS if name != "collectTaskReward"])

    def test_collect_task_reward_exception_fails_run(self):
        client = recording_client({"collectTaskReward": RuntimeError("boom")})

        with self.assertLogs(level="ERROR") as logs:
            code = run_main(client)

        self.assertEqual(code, 1)
        self.assertIn("ERROR:root:collectTaskReward failed: boom", logs.output)
        self.assertEqual(client.step_calls, list(RUN_MAIN_STEPS))

    def test_analyze_ship_layout_exception_is_nonfatal(self):
        client = recording_client({"analyzeShipLayout": RuntimeError("boom")})

        with self.assertLogs(level="ERROR") as logs:
            code = run_main(client)

        self.assertEqual(code, 0)
        self.assertIn("ERROR:root:analyzeShipLayout failed: boom", logs.output)
        self.assertEqual(client.step_calls, list(RUN_MAIN_STEPS))


# --- daily-run-benign-refusals: the three known live refusals --------------------------------------------------------
# The live bodies the owner quoted (2026-11-29, pss5), written out here rather than imported from the fake server so a
# typo in the fake cannot hide a client bug.
LIVE_DAILY = '<CollectDailyReward errorMessage="You already collected this reward."/>'
LIVE_STARBUX = '<AddStarbux errorMessage="An error occurred."/>'
# galaxy-marker-location-and-travel-safety: the owner's live CollectMarker2 refusal (2026-11-29, pss5), text only.
MARKER_TEXT = "You must be at this star system to collect your marker."
LIVE_MARKER = f'<CollectMarker errorMessage="{MARKER_TEXT}"/>'
BOOST_TEXT = "Boost amount has to be at least 5 minutes."
PSS = "https://api.pixelstarships.com"
DAILY_URL = (f"{PSS}/UserService/CollectDailyReward2?dailyRewardStatus=Box&argument=3"
             f"&accessToken={SYNTHETIC_ACCESS_TOKEN}")
STARBUX_URL = (f"{PSS}/UserService/AddStarbux2?quantity=2&clientDateTime=2026-11-29T01:02:03&checksum=abc123"
               f"&accessToken={SYNTHETIC_ACCESS_TOKEN}")
MARKER_URL = (f"{PSS}/GalaxyService/CollectMarker2?starSystemMarkerId=9001&clientDateTime=2026-11-29T01:02:03"
              f"&checksum=abc123&accessToken={SYNTHETIC_ACCESS_TOKEN}")
BOOST_URLS = {
    "SpeedUpResearchUsingBoostGauge": f"{PSS}/ResearchService/SpeedUpResearchUsingBoostGauge?researchId=501"
                                      f"&accessToken={SYNTHETIC_ACCESS_TOKEN}&clientDateTime=2026-11-29T01:02:03",
    "SpeedUpRoomConstructionUsingBoostGauge": f"{PSS}/RoomService/SpeedUpRoomConstructionUsingBoostGauge?roomId=104"
                                              f"&clientDateTime=2026-11-29T01:02:03&accessToken={SYNTHETIC_ACCESS_TOKEN}",
    "SpeedUpShipConstructionUsingBoostGauge": f"{PSS}/ShipService/SpeedUpShipConstructionUsingBoostGauge?shipId=800"
                                              f"&clientDateTime=2026-11-29T01:02:03&accessToken={SYNTHETIC_ACCESS_TOKEN}",
}
BOOST_SERVICES = {"SpeedUpResearchUsingBoostGauge": "ResearchService",
                  "SpeedUpRoomConstructionUsingBoostGauge": "RoomService",
                  "SpeedUpShipConstructionUsingBoostGauge": "ShipService"}


def live_boost(element):
    return f'<{element} errorCode="100" errorMessage="{BOOST_TEXT}"/>'


class ExpectedRefusalTests(unittest.TestCase):
    """sdk.client.expected_refusal: the endpoint, the exact errorMessage and the exact errorCode, or None."""

    def test_each_live_refusal_is_recognised_on_its_endpoint(self):
        rows = [(DAILY_URL, LIVE_DAILY, DAILY_REWARD_ALREADY_COLLECTED),
                (DAILY_URL, LIVE_DAILY.encode(), DAILY_REWARD_ALREADY_COLLECTED),
                (STARBUX_URL, LIVE_STARBUX, FREE_STARBUX_REFUSED),
                (STARBUX_URL, LIVE_STARBUX.encode(), FREE_STARBUX_REFUSED),
                (DAILY_URL, '<UserService><CollectDailyReward errorMessage="You already collected this reward."/>'
                            "</UserService>", DAILY_REWARD_ALREADY_COLLECTED),
                (MARKER_URL, LIVE_MARKER, MARKER_NOT_AT_STAR_SYSTEM),
                (MARKER_URL, LIVE_MARKER.encode(), MARKER_NOT_AT_STAR_SYSTEM),
                (MARKER_URL, f"<GalaxyService>{LIVE_MARKER}</GalaxyService>", MARKER_NOT_AT_STAR_SYSTEM)]
        for element, url in BOOST_URLS.items():
            service = BOOST_SERVICES[element]
            rows += [(url, live_boost(element), BOOST_AMOUNT_TOO_LOW),
                     (url, f"<{service}>{live_boost(element)}</{service}>", BOOST_AMOUNT_TOO_LOW),
                     (url, f'<{element} errorMessage="{BOOST_TEXT}" errorCode="100"/>', BOOST_AMOUNT_TOO_LOW)]
        for url, body, name in rows:
            with self.subTest(url=urlsplit(url).path, body=body):
                refusal = expected_refusal(url, body)
                self.assertEqual(getattr(refusal, "name", None), name)

    def test_neighbour_texts_are_not_expected_refusals(self):
        research = BOOST_URLS["SpeedUpResearchUsingBoostGauge"]
        rows = [
            (DAILY_URL, '<CollectDailyReward errorMessage="You already collected this reward"/>'),
            (DAILY_URL, '<UserService><CollectDailyReward errorCode="1" '
                        'errorMessage="You already collected this reward"/></UserService>'),
            (DAILY_URL, '<CollectDailyReward errorMessage="You already collected this reward. "/>'),
            (DAILY_URL, '<CollectDailyReward errorMessage=" You already collected this reward."/>'),
            (DAILY_URL, '<CollectDailyReward errorMessage="you already collected this reward."/>'),
            (DAILY_URL, '<CollectDailyReward errorMessage="You already collected this reward. Try again tomorrow."/>'),
            (DAILY_URL, '<CollectDailyReward errorMessage="Sorry: You already collected this reward."/>'),
            (research, f'<SpeedUpResearchUsingBoostGauge errorCode="1" errorMessage="{BOOST_TEXT}"/>'),
            (research, f'<SpeedUpResearchUsingBoostGauge errorMessage="{BOOST_TEXT}"/>'),
            (research, '<SpeedUpResearchUsingBoostGauge errorCode="100" errorMessage="Not enough boost"/>'),
            (research, '<SpeedUpResearchUsingBoostGauge errorCode="100" '
                       'errorMessage="Boost amount has to be at least 5 minutes"/>'),
            (research, '<SpeedUpResearchUsingBoostGauge errorCode="1000" errorMessage="{}"/>'.format(BOOST_TEXT)),
            (STARBUX_URL, '<AddStarbux errorMessage="An error occurred"/>'),
            (STARBUX_URL, '<AddStarbux errorMessage="An error occurred. Please retry."/>'),
            (STARBUX_URL, '<AddStarbux errorMessage="An Error occurred."/>'),
            (MARKER_URL, '<CollectMarker errorMessage="You must be at this star system to collect your marker"/>'),
            (MARKER_URL, '<CollectMarker errorMessage="You must be at this star system to collect your marker. "/>'),
            (MARKER_URL, f'<CollectMarker errorMessage="{MARKER_TEXT.lower()}"/>'),
            (MARKER_URL, f'<CollectMarker errorMessage="{MARKER_TEXT} Travel there first."/>'),
            (MARKER_URL, '<CollectMarker errorMessage="You must be at this star system"/>'),
        ]
        for url, body in rows:
            with self.subTest(body=body):
                self.assertIsNone(expected_refusal(url, body))

    def test_the_daily_and_starbux_rules_accept_any_error_code(self):
        # The owner quoted only the text of these two refusals, so their errorCode (or its absence) is not matched.
        for code in ("1", "0", "100", "500", ""):
            rows = ((DAILY_URL, f'<CollectDailyReward errorCode="{code}" errorMessage="You already collected this reward."/>',
                     DAILY_REWARD_ALREADY_COLLECTED),
                    (STARBUX_URL, f'<UserService><AddStarbux errorMessage="An error occurred." errorCode="{code}"/>'
                                  "</UserService>", FREE_STARBUX_REFUSED))
            for url, body, name in rows:
                with self.subTest(body=body):
                    refusal = expected_refusal(url, body)
                    self.assertEqual(getattr(refusal, "name", None), name)

    def test_the_marker_location_rule_accepts_any_error_code(self):
        # The owner quoted only the CollectMarker2 refusal's text, so its errorCode (or its absence) is not matched.
        for code in ("1", "0", "100", "", None):
            attribute = "" if code is None else f' errorCode="{code}"'
            body = f'<GalaxyService><CollectMarker{attribute} errorMessage="{MARKER_TEXT}"/></GalaxyService>'
            with self.subTest(body=body):
                self.assertEqual(getattr(expected_refusal(MARKER_URL, body), "name", None), MARKER_NOT_AT_STAR_SYSTEM)

    def test_the_boost_rule_requires_error_code_100(self):
        for element, url in BOOST_URLS.items():
            for code in ("1", "0", "1000", "10", "", " 100", "0100", "00100", None):
                attribute = "" if code is None else f' errorCode="{code}"'
                body = f'<{element}{attribute} errorMessage="{BOOST_TEXT}"/>'
                with self.subTest(body=body):
                    self.assertIsNone(expected_refusal(url, body))
            with self.subTest(element=element, code="100"):
                self.assertEqual(getattr(expected_refusal(url, live_boost(element)), "name", None), BOOST_AMOUNT_TOO_LOW)

    def test_a_refusal_text_on_another_endpoint_is_not_expected(self):
        travel = f"{PSS}/GalaxyService/SpeedUpTravelling?accessToken={SYNTHETIC_ACCESS_TOKEN}"
        authorize = f"{PSS}/UserService/UserEmailPasswordAuthorize4?checksum=x"
        credits_url = f"{PSS}/ResearchService/SpeedUpResearchUsingCredits?researchId=501"
        rows = [
            (travel, LIVE_STARBUX),
            (authorize, LIVE_STARBUX),
            (DAILY_URL, LIVE_STARBUX),
            (STARBUX_URL, LIVE_DAILY),
            (STARBUX_URL, live_boost("AddStarbux")),
            (DAILY_URL, live_boost("CollectDailyReward")),
            (credits_url, live_boost("SpeedUpResearchUsingCredits")),
            (BOOST_URLS["SpeedUpRoomConstructionUsingBoostGauge"], LIVE_STARBUX),
            (f"{PSS}/UserService/AddStarbux2Extra?quantity=1", LIVE_STARBUX),
            (f"{PSS}/UserService/CollectDailyReward2Extra?argument=3", LIVE_DAILY),
            (f"{PSS}/Other/UserService/AddStarbux2?quantity=1", LIVE_STARBUX),
            (f"{PSS}/MessageService/Redirect?next=/UserService/AddStarbux2", LIVE_STARBUX),
            (f"{PSS}/MessageService/Redirect?next=/UserService/CollectDailyReward2", LIVE_DAILY),
            (f"{PSS}/GalaxyService/GoTo?starSystemId=77&accessToken={SYNTHETIC_ACCESS_TOKEN}", LIVE_MARKER),
            (f"{PSS}/GalaxyService/UpdateMarkerMovement?accessToken={SYNTHETIC_ACCESS_TOKEN}", LIVE_MARKER),
            (f"{PSS}/GalaxyService/CollectMarker2Extra?starSystemMarkerId=9001", LIVE_MARKER),
            (MARKER_URL, LIVE_STARBUX),
        ]
        for url, body in rows:
            with self.subTest(url=url, body=body):
                self.assertIsNone(expected_refusal(url, body))

    def test_the_first_error_element_in_document_order_decides(self):
        # Repeated elements (an xmltodict list): the first one carrying an errorMessage is the one matched.
        first_live = ('<UserService><AddStarbux errorMessage="An error occurred."/>'
                      '<AddStarbux errorMessage="Something else."/></UserService>')
        first_other = ('<UserService><AddStarbux errorMessage="Something else."/>'
                       '<AddStarbux errorMessage="An error occurred."/></UserService>')
        self.assertEqual(getattr(expected_refusal(STARBUX_URL, first_live), "name", None), FREE_STARBUX_REFUSED)
        self.assertIsNone(expected_refusal(STARBUX_URL, first_other))

    def test_malformed_or_missing_bodies_are_not_expected_refusals_and_never_raise(self):
        rows = [(DAILY_URL, None), (DAILY_URL, ""), (DAILY_URL, b""), (DAILY_URL, MagicMock()), (DAILY_URL, 42),
                (DAILY_URL, '<CollectDailyReward errorMessage="You already collected this reward."'),
                (DAILY_URL, "You already collected this reward."),
                (DAILY_URL, 'errorMessage="You already collected this reward."'),
                (STARBUX_URL, "<AddStarbux errorMessage=An error occurred./>"),
                (DAILY_URL, "<CollectDailyReward><errorMessage>You already collected this reward.</errorMessage>"
                            "</CollectDailyReward>"),
                (None, LIVE_DAILY), ("", LIVE_DAILY), (MagicMock(), LIVE_DAILY), (b"/UserService/AddStarbux2",
                                                                                LIVE_STARBUX)]
        for url, body in rows:
            with self.subTest(url=url, body=body):
                self.assertIsNone(expected_refusal(url, body))

    def test_a_reply_without_an_error_message_is_not_parsed(self):
        # A success reply (the ship boost returns the whole ship) is never parsed just to find no refusal.
        ship = BOOST_URLS["SpeedUpShipConstructionUsingBoostGauge"]
        with patch("sdk.client.xmltodict.parse") as parse:
            self.assertIsNone(expected_refusal(ship, '<ShipService><SpeedUpShipConstructionUsingBoostGauge><Ship/>'
                                                     "</SpeedUpShipConstructionUsingBoostGauge></ShipService>"))
            self.assertIsNone(expected_refusal(DAILY_URL, b"<UserService><CollectDailyReward/></UserService>"))
        parse.assert_not_called()

    def test_the_client_helper_matches_one_named_refusal_and_never_raises(self):
        self.assertIs(Client._refusal(STARBUX_URL, http_reply(LIVE_STARBUX), FREE_STARBUX_REFUSED), True)
        self.assertIs(Client._refusal(STARBUX_URL, http_reply(LIVE_STARBUX), DAILY_REWARD_ALREADY_COLLECTED), False)
        self.assertIs(Client._refusal(DAILY_URL, http_reply(LIVE_STARBUX), FREE_STARBUX_REFUSED), False)
        for answer in (None, MagicMock(text=None), MagicMock(text=b'<AddStarbux errorMessage="An error occurred."/>'),
                       not_found(), object()):
            with self.subTest(answer=answer):
                self.assertIs(Client._refusal(STARBUX_URL, answer, FREE_STARBUX_REFUSED), False)
        with patch("sdk.client.expected_refusal") as classify:
            self.assertIs(Client._refusal(STARBUX_URL, http_reply("<AddStarbux/>"), FREE_STARBUX_REFUSED), False)
        classify.assert_not_called()

    def test_the_table_names_each_refusal_once(self):
        self.assertEqual(sorted(rule.name for rule in EXPECTED_REFUSALS),
                         sorted({BOOST_AMOUNT_TOO_LOW, DAILY_REWARD_ALREADY_COLLECTED, FREE_STARBUX_REFUSED,
                                 MARKER_NOT_AT_STAR_SYSTEM}))


PRIVATE_INFO = {"@Name": "SecretCaptain", "@Id": "USER-77", "@Email": "c@example.invalid"}


def plain_client(**info):
    """A logged-in Client (no network) whose login info carries a name, an id and an email that must never be logged."""
    client = Client(device=MagicMock(spec=Device))
    client.accessToken = SYNTHETIC_ACCESS_TOKEN
    client.user = MagicMock(id="1", isAuthorized=True)
    client.info = {**PRIVATE_INFO, **info}
    return client


def http_reply(text, status=200):
    return MagicMock(status_code=status, text=text, content=text.encode())


class RequestRefusalLoggingTests(unittest.TestCase):
    """The real Client.request (rate limiter unwrapped) over a mocked session."""

    def setUp(self):
        unwrapped = patch.object(Client, "request", inspect.unwrap(Client.request))
        unwrapped.start()
        self.addCleanup(unwrapped.stop)

    def send(self, client, url, text):
        reply = http_reply(text)
        client.session = MagicMock()
        client.session.request.return_value = reply
        return reply, client.request(url, "POST")

    def assert_nothing_private(self, output):
        for secret in (SYNTHETIC_ACCESS_TOKEN, "SecretCaptain", "USER-77", "c@example.invalid", "accessToken",
                       "checksum", "abc123"):
            self.assertNotIn(secret, output)

    def test_an_expected_refusal_logs_one_info_line_with_the_login_values_and_no_error(self):
        rows = ((DAILY_URL, LIVE_DAILY, "/UserService/CollectDailyReward2", "You already collected this reward."),
                (STARBUX_URL, LIVE_STARBUX, "/UserService/AddStarbux2", "An error occurred."),
                (BOOST_URLS["SpeedUpRoomConstructionUsingBoostGauge"],
                 live_boost("SpeedUpRoomConstructionUsingBoostGauge"),
                 "/RoomService/SpeedUpRoomConstructionUsingBoostGauge", BOOST_TEXT),
                (DAILY_URL, '<CollectDailyReward errorCode="1" errorMessage="You already collected this reward."/>',
                 "/UserService/CollectDailyReward2", "You already collected this reward."),
                (STARBUX_URL, '<AddStarbux errorCode="7" errorMessage="An error occurred."/>',
                 "/UserService/AddStarbux2", "An error occurred."),
                (MARKER_URL, LIVE_MARKER, "/GalaxyService/CollectMarker2", MARKER_TEXT),
                (MARKER_URL,
                 f'<GalaxyService><CollectMarker errorCode="1" errorMessage="{MARKER_TEXT}"/></GalaxyService>',
                 "/GalaxyService/CollectMarker2", MARKER_TEXT))
        for url, body, path, text in rows:
            with self.subTest(path=path):
                client = plain_client(**{"@DailyRewardStatus": "1", "@FreeStarbuxReceivedToday": "4",
                                         "@BoostAmount": "3"})
                with self.assertLogs(level="DEBUG") as logs:
                    reply, response = self.send(client, url, body)
                self.assertIs(response, reply)
                self.assertEqual([record.levelname for record in logs.records], ["INFO"])
                self.assertEqual(logs.records[0].getMessage(),
                                 f"Expected refusal from {path}: {text} (login values: @DailyRewardStatus=1, "
                                 "@FreeStarbuxReceivedToday=4, @BoostAmount=3)")
                self.assert_nothing_private("\n".join(logs.output))
                client.session.request.assert_called_once()

    def test_missing_login_values_are_logged_as_missing(self):
        client = plain_client()
        with self.assertLogs(level="INFO") as logs:
            self.send(client, STARBUX_URL, LIVE_STARBUX)
        self.assertTrue(logs.records[0].getMessage().endswith(
            "(login values: @DailyRewardStatus=missing, @FreeStarbuxReceivedToday=missing, @BoostAmount=missing)"))

    def test_an_empty_login_value_is_logged_empty_not_missing(self):
        client = plain_client(**{"@DailyRewardStatus": "", "@FreeStarbuxReceivedToday": "0"})
        with self.assertLogs(level="INFO") as logs:
            self.send(client, STARBUX_URL, LIVE_STARBUX)
        self.assertTrue(logs.records[0].getMessage().endswith(
            "(login values: @DailyRewardStatus=, @FreeStarbuxReceivedToday=0, @BoostAmount=missing)"))

    def test_a_client_without_login_info_still_logs_the_refusal_and_never_raises(self):
        for info in (None, "not a dict", ["@BoostAmount"]):
            with self.subTest(info=info):
                client = plain_client()
                client.info = info
                with self.assertLogs(level="INFO") as logs:
                    reply, response = self.send(client, STARBUX_URL, LIVE_STARBUX)
                self.assertIs(response, reply)
                self.assertEqual([record.levelname for record in logs.records], ["INFO"])
                self.assertTrue(logs.records[0].getMessage().endswith(
                    "(login values: @DailyRewardStatus=missing, @FreeStarbuxReceivedToday=missing, "
                    "@BoostAmount=missing)"))

    def test_a_login_value_that_is_a_secret_is_redacted(self):
        client = plain_client(**{"@BoostAmount": f"accessToken={SYNTHETIC_ACCESS_TOKEN}"})
        with self.assertLogs(level="INFO") as logs:
            self.send(client, STARBUX_URL, LIVE_STARBUX)
        self.assertNotIn(SYNTHETIC_ACCESS_TOKEN, "\n".join(logs.output))

    def test_other_error_messages_still_log_at_error(self):
        travel = f"{PSS}/GalaxyService/SpeedUpTravelling?accessToken={SYNTHETIC_ACCESS_TOKEN}"
        rows = ((travel, LIVE_STARBUX),
                (DAILY_URL, '<UserService><CollectDailyReward errorCode="1" '
                            'errorMessage="You already collected this reward"/></UserService>'),
                (BOOST_URLS["SpeedUpResearchUsingBoostGauge"],
                 f'<SpeedUpResearchUsingBoostGauge errorCode="1" errorMessage="{BOOST_TEXT}"/>'),
                (STARBUX_URL, '<AddStarbux errorMessage="An error occurred"/>'),
                (MARKER_URL, '<CollectMarker errorMessage="You must be at this star system to collect your marker"/>'))
        for url, body in rows:
            with self.subTest(body=body):
                client = plain_client(**{"@BoostAmount": "3"})
                with self.assertLogs(level="DEBUG") as logs:
                    self.send(client, url, body)
                self.assertEqual([record.levelname for record in logs.records], ["ERROR"])
                self.assertNotIn("Expected refusal", "\n".join(logs.output))

    def test_lab_and_storage_replies_keep_their_handling(self):
        client = plain_client()
        with self.assertNoLogs(level="DEBUG"):
            self.send(client, f"{PSS}/ResearchService/CollectResearch", '<X errorMessage="Please upgrade your lab room."/>')
        with self.assertLogs(level="DEBUG") as logs:
            self.send(client, f"{PSS}/MessageService/CollectReward2",
                      '<CollectReward errorMessage="You cannot collect this reward as your storage is full."/>')
        self.assertEqual([record.levelname for record in logs.records], ["WARNING"])

    def test_an_expected_refusal_on_the_reauthorized_retry_is_logged(self):
        client = plain_client(**{"@DailyRewardStatus": "0", "@FreeStarbuxReceivedToday": "4", "@BoostAmount": "3"})
        client.quickReload = MagicMock()
        retried = http_reply(LIVE_DAILY)
        client.session = MagicMock()
        client.session.request.side_effect = [
            http_reply('<CollectDailyReward errorMessage="Failed to authorize access token"/>'), retried]
        with self.assertLogs(level="DEBUG") as logs:
            self.assertIs(client.request(DAILY_URL, "POST"), retried)
        client.quickReload.assert_called_once()
        refusals = [record.getMessage() for record in logs.records if record.getMessage().startswith("Expected")]
        self.assertEqual(refusals, ["Expected refusal from /UserService/CollectDailyReward2: You already collected "
                                    "this reward. (login values: @DailyRewardStatus=0, @FreeStarbuxReceivedToday=4, "
                                    "@BoostAmount=3)"])
        self.assertEqual([r.levelname for r in logs.records if r.getMessage().startswith("Expected")], ["INFO"])
        self.assert_nothing_private("\n".join(refusals))

    def test_a_reply_without_an_error_logs_nothing(self):
        with self.assertNoLogs(level="DEBUG"):
            self.send(plain_client(), DAILY_URL, '<UserService><CollectDailyReward><User DailyRewardStatus="1"/>'
                                                 "</CollectDailyReward></UserService>")


def not_found():
    response = requests.Response()
    response.status_code = 404
    response._content = b""
    return response


DAILY_SUCCESS = ('<UserService><CollectDailyReward><User Id="1" DailyRewardStatus="1"/></CollectDailyReward>'
                 "</UserService>")
COLLECTED = "You have collected the daily reward from the dropship."
ALREADY_COLLECTED = "You have already collected the daily reward from the dropship."


class CollectDailyRewardOutcomeTests(unittest.TestCase):
    """collectDailyReward's result for each CollectDailyReward2 reply (Client.request patched)."""

    def collect(self, answer):
        client = plain_client(**{"@DailyRewardStatus": "0"})
        client.todayLiveOps = {"LiveOpsService": {"GetTodayLiveOps": {"LiveOps": {"@DailyRewardArgument": "3"}}}}
        with patch.object(Client, "request", return_value=answer) as request, \
                self.assertLogs(level="DEBUG") as logs:
            result = client.collectDailyReward()
        self.assertEqual([call.args for call in request.call_args_list], [(DAILY_URL, "POST")])
        return client, result, "\n".join(logs.output)

    def test_a_success_reply_is_collected(self):
        _client, result, output = self.collect(http_reply(DAILY_SUCCESS))
        self.assertIs(result, True)
        self.assertIn(COLLECTED, output)
        self.assertNotIn("WARNING", output)

    def test_the_live_already_collected_reply_counts_as_collected(self):
        client, result, output = self.collect(http_reply(LIVE_DAILY))
        self.assertIs(result, True)
        self.assertEqual(client.dailyReward, 1)
        self.assertIn(ALREADY_COLLECTED, output)
        self.assertNotIn(COLLECTED, output)

    def test_the_live_text_with_any_error_code_counts_as_collected(self):
        for code in ("1", "100"):
            with self.subTest(code=code):
                client, result, output = self.collect(http_reply(
                    f'<CollectDailyReward errorCode="{code}" errorMessage="You already collected this reward."/>'))
                self.assertIs(result, True)
                self.assertEqual(client.dailyReward, 1)
                self.assertIn(ALREADY_COLLECTED, output)
                self.assertNotIn("WARNING", output)

    def test_any_other_error_reply_is_not_collected(self):
        # DR1: every errorMessage reply used to be logged as collected and returned True.
        rows = ('<UserService><CollectDailyReward errorMessage="Failed to authorize access token"/></UserService>',
                '<CollectDailyReward errorMessage="An error occurred."/>',
                '<CollectDailyReward errorCode="1" errorMessage="Already collected"/>',
                # Shares "already collected" with the live text but is not it, nor a pre-slice variant of it.
                '<CollectDailyReward errorCode="1" errorMessage="This box was already collected on another device"/>')
        for body in rows:
            with self.subTest(body=body):
                client, result, output = self.collect(http_reply(body))
                self.assertIs(result, False)
                self.assertIn("WARNING", output)
                self.assertIn("The daily reward was not collected: the server refused the request.", output)
                self.assertNotIn(COLLECTED, output)
                self.assertNotIn(ALREADY_COLLECTED, output)
                self.assertNotEqual(client.dailyReward, 1)
                self.assertEqual(client.dailyRewardTimestamp, 0)

    def test_already_collected_variants_count_as_collected_but_log_at_error(self):
        # The pre-slice substring match still counts these as collected; only the exact live text is an expected
        # refusal, so request() keeps logging the variants (the fake's default errorCode="1" text) at ERROR.
        rows = ('<UserService><CollectDailyReward errorCode="1" errorMessage="You already collected this reward"/>'
                "</UserService>",
                '<CollectDailyReward errorMessage="You already collected this reward"/>',
                '<CollectDailyReward errorMessage="You already collected this reward. Come back tomorrow."/>')
        for body in rows:
            with self.subTest(body=body):
                client = plain_client(**{"@DailyRewardStatus": "0"})
                client.todayLiveOps = {"LiveOpsService": {"GetTodayLiveOps": {"LiveOps": {"@DailyRewardArgument": "3"}}}}
                client.session = MagicMock()
                client.session.request.return_value = http_reply(body)
                with patch.object(Client, "request", inspect.unwrap(Client.request)), \
                        self.assertLogs(level="DEBUG") as logs:
                    result = client.collectDailyReward()
                output = "\n".join(logs.output)
                self.assertIs(result, True)
                self.assertEqual(client.dailyReward, 1)
                self.assertIn(ALREADY_COLLECTED, output)
                self.assertEqual([r.levelname for r in logs.records], ["ERROR", "INFO"])
                self.assertNotIn("Expected refusal", output)
                self.assertNotIn("WARNING", output)

    def test_a_falsy_reply_is_not_collected(self):
        client = plain_client(**{"@DailyRewardStatus": "0"})
        client.todayLiveOps = {"LiveOpsService": {"GetTodayLiveOps": {"LiveOps": {"@DailyRewardArgument": "3"}}}}
        with patch.object(Client, "request", return_value=not_found()), self.assertNoLogs(level="INFO"):
            self.assertIs(client.collectDailyReward(), False)


class FreeStarbuxRefusalTests(unittest.TestCase):
    """grabFlyingStarbux after an AddStarbux2 reply (Client.request patched)."""

    def setUp(self):
        self.client = self.fresh_client()

    @staticmethod
    def fresh_client():
        client = plain_client(**{"@FreeStarbuxReceivedToday": "4"})
        client.freeStarbuxToday = 4
        client.freeStarbuxTodayTimestamp = 0
        client.quickReload = MagicMock()
        return client

    @staticmethod
    def add_starbux_calls(request):
        return [call for call in request.call_args_list if urlsplit(call.args[0]).path == "/UserService/AddStarbux2"]

    def test_the_live_refusal_stops_free_starbux_for_the_rest_of_the_run(self):
        with patch.object(Client, "request", return_value=http_reply(LIVE_STARBUX)) as request:
            self.assertIs(self.client.grabFlyingStarbux(), False)
            self.assertEqual(len(request.call_args_list), 1)
            self.assertEqual(len(self.add_starbux_calls(request)), 1)
            self.client.quickReload.assert_not_called()
            self.assertIs(self.client.freeStarbuxRefused, True)
            self.assertEqual(self.client.freeStarbuxToday, 4)
            self.client.freeStarbuxTodayTimestamp = 0
            self.assertIs(self.client.grabFlyingStarbux(), False)
            self.assertEqual(len(request.call_args_list), 1)
        self.client.quickReload.assert_not_called()

    def test_the_live_text_with_an_error_code_also_stops_free_starbux(self):
        answer = http_reply('<UserService><AddStarbux errorCode="1" errorMessage="An error occurred."/></UserService>')
        with patch.object(Client, "request", return_value=answer) as request:
            self.assertIs(self.client.grabFlyingStarbux(), False)
            self.client.freeStarbuxTodayTimestamp = 0
            self.assertIs(self.client.grabFlyingStarbux(), False)
        self.assertEqual(len(self.add_starbux_calls(request)), 1)
        self.assertIs(self.client.freeStarbuxRefused, True)
        self.client.quickReload.assert_not_called()

    def test_the_stop_is_logged_at_info(self):
        with patch.object(Client, "request", return_value=http_reply(LIVE_STARBUX)), \
                self.assertLogs(level="INFO") as logs:
            self.client.grabFlyingStarbux()
            self.client.grabFlyingStarbux()
        output = "\n".join(logs.output)
        self.assertIn("The server refused free starbux; no more grabs this run.", output)
        self.assertIn("Free starbux were refused earlier this run; not grabbing again.", output)

    def test_other_add_starbux_failures_keep_todays_behaviour(self):
        rows = (http_reply('<AddStarbux errorMessage="An error occurred"/>'),
                http_reply('<AddStarbux errorCode="1" errorMessage="An error occurred. "/>'),
                http_reply('<AddStarbux errorMessage="Not now."/>'),
                http_reply('<UserService><AddStarbux errorMessage="Failed"/></UserService>'),
                not_found())
        for answer in rows:
            with self.subTest(answer=getattr(answer, "text", answer)):
                client = self.fresh_client()
                with patch.object(Client, "request", return_value=answer) as request:
                    self.assertIs(client.grabFlyingStarbux(), False)
                    client.quickReload.assert_called_once()
                    self.assertIs(client.freeStarbuxRefused, False)
                    client.freeStarbuxTodayTimestamp = 0
                    client.grabFlyingStarbux()
                    self.assertEqual(len(self.add_starbux_calls(request)), 2)

    def test_a_refusal_on_one_client_does_not_stop_another(self):
        with patch.object(Client, "request", return_value=http_reply(LIVE_STARBUX)):
            self.client.grabFlyingStarbux()
        self.assertIs(self.client.freeStarbuxRefused, True)
        self.assertIs(Client.freeStarbuxRefused, False)
        other = self.fresh_client()
        with patch.object(Client, "request", return_value=http_reply(LIVE_STARBUX)) as request:
            other.grabFlyingStarbux()
        self.assertEqual(len(self.add_starbux_calls(request)), 1)

    def test_a_reauthorization_later_in_the_run_keeps_the_stop(self):
        # request() logs in again through quickReload() when a token expires, and a run may call login() again:
        # neither ends the run, so neither may un-stop free starbux.
        with patch.object(Client, "request", return_value=http_reply(LIVE_STARBUX)):
            self.client.grabFlyingStarbux()
        self.client.device.refreshToken = "synthetic-refresh"
        with patch.object(Client, "create_device_session", return_value=True), \
                patch.object(Client, "getLatestVersion3"), patch.object(Client, "getTodayLiveOps2"):
            Client.quickReload(self.client)  # fresh_client() mocks the instance's quickReload
            self.client.accessToken = SYNTHETIC_ACCESS_TOKEN
            self.assertIs(self.client.login(), True)
        self.assertIs(self.client.freeStarbuxRefused, True)
        self.client.freeStarbuxTodayTimestamp = 0
        with patch.object(Client, "request", return_value=http_reply(LIVE_STARBUX)) as request:
            self.assertIs(self.client.grabFlyingStarbux(), False)
        self.assertEqual(self.add_starbux_calls(request), [])


if __name__ == "__main__":
    unittest.main()
