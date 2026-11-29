#!/usr/bin/env python3
"""Advanced Engineering construction slots: the pure rules of sdk/construction.py and the daily run's
Client.upgradeResearches, which fills the research slots they leave free.

Owner, 2026-11-29: an account has 2 construction slots plus one per completed Advanced Engineering course ("Advanced
Engineering", "Advanced Engineering Lv2", "Advanced Engineering Lv3"), shared by room upgrades, research and the ship
upgrade. All traffic goes to an in-process fake: nothing leaves the machine and no real credentials are used.
"""

import ast
import collections
import itertools
import logging
import os
import re
import unittest
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qsl, urlsplit
from xml.sax.saxutils import quoteattr

from sdk.client import ROOM_UPGRADE_BLOCKERS, Client, _extract_collection
from sdk.construction import (
    ADVANCED_ENGINEERING_COURSES,
    CONSTRUCTION_SLOTS,
    advanced_engineering_level,
    construction_capacity,
    constructions_in_progress,
    needs_ship_read,
    research_candidates,
    research_free_slots,
    research_slots,
    researching_designs,
)
from sdk.device import Device
from tests.synthetic_fixtures import SYNTHETIC_ACCESS_TOKEN

REPO = Path(os.path.abspath(__file__)).parents[1]


def design(did, root, name, gas="1000", starbux="0"):
    return {"@ResearchDesignId": did, "@RootResearchDesignId": root, "@ResearchName": name, "@GasCost": gas,
            "@StarbuxCost": starbux}


def research(did, state="Completed"):
    return {"@ResearchDesignId": did, "@ResearchState": state}


AE_DESIGNS = [design("30", "30", "Advanced Engineering"), design("31", "30", "Advanced Engineering Lv2"),
              design("32", "30", "Advanced Engineering Lv3")]


class CapacityTableTests(unittest.TestCase):
    def test_capacity_is_two_plus_the_advanced_engineering_level(self):
        self.assertEqual([construction_capacity(level) for level in range(4)], [2, 3, 4, 5])
        self.assertEqual(CONSTRUCTION_SLOTS, (2, 3, 4, 5))

    def test_capacity_rejects_levels_outside_the_table_and_non_integers(self):
        for level in (-1, 4, True, False, 1.0, "1", None):
            with self.subTest(level=level), self.assertRaises(ValueError):
                construction_capacity(level)

    def test_course_names_map_to_levels_one_to_three(self):
        self.assertEqual(ADVANCED_ENGINEERING_COURSES, {"Advanced Engineering": 1, "Advanced Engineering Lv2": 2,
                                                        "Advanced Engineering Lv3": 3})
        self.assertIsInstance(ADVANCED_ENGINEERING_COURSES, MappingProxyType)
        with self.assertRaises(TypeError):
            ADVANCED_ENGINEERING_COURSES["Advanced Engineering Lv4"] = 4


class FreeSlotTests(unittest.TestCase):
    # (capacity, in progress in total, research in progress) -> research starts allowed. One slot is always left for
    # room or ship work, so the bound is the smaller of the shared pool's free slots and (capacity - 1) - research.
    TABLE = (
        ((2, 0, 0), 1), ((2, 1, 1), 0), ((2, 2, 0), 0), ((3, 2, 0), 1), ((4, 2, 0), 2), ((4, 0, 0), 3),
        ((5, 1, 1), 3), ((5, 5, 1), 0), ((5, 7, 2), 0), ((3, 0, 2), 0), ((5, 2, 0), 3), ((5, 0, 0), 4),
        ((3, 1, 0), 2), ((3, 1, 1), 1),
    )

    def test_free_research_slots_table(self):
        for args, expected in self.TABLE:
            with self.subTest(args=args):
                self.assertEqual(research_free_slots(*args), expected)


class SlotPolicyTests(unittest.TestCase):
    # (level, research in progress) -> whether the ship must be read: never at level 0, nor when research alone
    # already fills the research bound (capacity - 1).
    SHIP_READ = (
        ((0, 0), False), ((0, 1), False), ((1, 0), True), ((1, 1), True), ((1, 2), False), ((2, 2), True),
        ((2, 3), False), ((3, 0), True), ((3, 3), True), ((3, 4), False), ((3, 9), False),
    )
    # (level, research in progress, in progress in total or None when the ship is unknown) -> research starts.
    SLOTS = (
        ((0, 0, None), 1), ((0, 1, None), 0), ((0, 0, 0), 1), ((0, 1, 1), 0), ((0, 0, 5), 1), ((0, 2, 2), 0),
        ((1, 0, None), 1), ((3, 0, None), 1), ((3, 1, None), 0), ((3, 2, None), 0),  # the ship unknown: level 0 rule
        ((1, 0, 0), 2), ((1, 0, 1), 2), ((1, 0, 2), 1), ((1, 0, 3), 0), ((1, 1, 1), 1), ((2, 1, 3), 1),
        ((3, 1, 3), 2), ((3, 0, 0), 4), ((3, 1, 7), 0), ((2, 3, 3), 0),
    )

    def test_needs_ship_read_table(self):
        for args, expected in self.SHIP_READ:
            with self.subTest(args=args):
                self.assertIs(needs_ship_read(*args), expected)

    def test_research_slots_table(self):
        for args, expected in self.SLOTS:
            with self.subTest(args=args):
                self.assertEqual(research_slots(*args), expected)

    def test_policy_rejects_levels_outside_the_table(self):
        for level in (-1, 4, True, None):
            with self.subTest(level=level), self.assertRaises(ValueError):
                needs_ship_read(level, 0)
            for in_progress in (None, 0):
                with self.subTest(level=level, in_progress=in_progress), self.assertRaises(ValueError):
                    research_slots(level, 0, in_progress)


class LevelDetectionTests(unittest.TestCase):
    def test_level_is_the_highest_completed_course(self):
        cases = (
            ([], 0),
            ([research("30")], 1),
            ([research("30"), research("31")], 2),
            ([research("30"), research("31"), research("32")], 3),
            ([research("32")], 3),  # a gap: the highest completed course still decides
            ([research("30"), research("31", "Researching")], 1),
        )
        for researches, expected in cases:
            with self.subTest(researches=researches):
                self.assertEqual(advanced_engineering_level(AE_DESIGNS, researches), expected)
                self.assertEqual(advanced_engineering_level(AE_DESIGNS[::-1], researches), expected)  # any order

    def test_near_miss_names_and_bad_records_read_level_zero(self):
        near_misses = ("Advanced Engineering Lv1", "Advanced Engineering Lv4", "advanced engineering",
                       "Advanced Engineering ", " Advanced Engineering", "XAdvanced Engineering",
                       "Advanced Engineering Lv", None, 1, ["Advanced Engineering"])
        for name in near_misses:
            with self.subTest(name=name):
                designs = [{"@ResearchDesignId": "30", "@RootResearchDesignId": "30", "@ResearchName": name}]
                self.assertEqual(advanced_engineering_level(designs, [research("30")]), 0)
        nameless = [{"@ResearchDesignId": "30", "@RootResearchDesignId": "30"}]
        self.assertEqual(advanced_engineering_level(nameless, [research("30")]), 0)
        self.assertEqual(advanced_engineering_level(AE_DESIGNS, [research("99")]), 0)  # unknown design id
        self.assertEqual(advanced_engineering_level(["x", None, *AE_DESIGNS], ["30", None, 7]), 0)
        self.assertEqual(advanced_engineering_level(["x", AE_DESIGNS[0]], [None, research("30")]), 1)

    def test_regression_an_id_less_design_never_matches_an_id_less_completed_record(self):
        # Both ids missing read as None on each side: None must not match None and complete the course.
        idless = [{"@RootResearchDesignId": "30", "@ResearchName": "Advanced Engineering Lv3"}]
        self.assertEqual(advanced_engineering_level(idless, [{"@ResearchState": "Completed"}]), 0)
        self.assertEqual(advanced_engineering_level([*AE_DESIGNS[:1], *idless],
                                                    [research("30"), {"@ResearchState": "Completed"}]), 1)

    def test_regression_the_first_design_of_a_repeated_id_decides_the_level(self):
        # A payload repeating a design id: the first design in payload order is the one read, never a later duplicate.
        repeated = [design("30", "30", "Advanced Engineering Lv3"), design("30", "30", "Advanced Engineering")]
        self.assertEqual(advanced_engineering_level(repeated, [research("30")]), 3)
        self.assertEqual(advanced_engineering_level(repeated[::-1], [research("30")]), 1)
        named = [d["@ResearchName"] for d in researching_designs(repeated, [research("30", "Researching")])]
        self.assertEqual(named, ["Advanced Engineering Lv3"])


class InProgressTests(unittest.TestCase):
    DESIGNS = [design("1", "1", "Fitness 101"), design("10", "10", "Education 101"), *AE_DESIGNS]

    def test_researching_designs_are_the_researching_records_of_known_designs_only(self):
        researches = [research("1"), research("10", "Researching"), research("99", "Researching"),
                      research("31", "Researching")]
        self.assertEqual([d["@ResearchDesignId"] for d in researching_designs(self.DESIGNS, researches)], ["10", "31"])
        self.assertEqual(researching_designs(self.DESIGNS, [research("1")]), [])

    def test_only_the_first_record_of_each_design_counts(self):
        # The daily run's research count before Advanced Engineering was read: level-0 identity depends on it.
        cases = (
            ([research("1"), research("1", "Researching")], []),
            ([research("10", "Researching"), research("10")], ["10"]),
            ([research("10", "Researching"), research("10", "Researching"), research("31", "Researching")],
             ["10", "31"]),
        )
        for researches, expected in cases:
            with self.subTest(researches=researches):
                self.assertEqual([d["@ResearchDesignId"] for d in researching_designs(self.DESIGNS, researches)],
                                 expected)

    def test_constructions_in_progress_adds_upgrading_rooms_and_the_hull_upgrade(self):
        upgrading, normal = {"@RoomId": "1", "@RoomStatus": "Upgrading"}, {"@RoomId": "2", "@RoomStatus": "Normal"}
        cases = (
            ({"Rooms": {"Room": upgrading}, "@UpgradeShipDesignId": "0"}, 1, 2),
            ({"Rooms": {"Room": [upgrading, normal, dict(upgrading, **{"@RoomId": "3"})]}}, 0, 2),
            ({"Rooms": None, "@UpgradeShipDesignId": "109"}, 1, 2),
            ({"@UpgradeShipDesignId": ""}, 2, 2),
            ({"Rooms": {"Room": [upgrading, "x"]}, "@UpgradeShipDesignId": None}, 0, 1),
            ({"Rooms": {}, "@UpgradeShipDesignId": "109"}, 0, 1),
            # regression: the same hull rule as Client._tryUpgradeShip (no stripping), so the two never disagree
            ({"@UpgradeShipDesignId": " 0"}, 0, 1),
        )
        for ship, researching, expected in cases:
            with self.subTest(ship=ship, researching=researching):
                self.assertEqual(constructions_in_progress(ship, researching), expected)

    def test_only_an_upgrading_room_holds_a_slot(self):
        # The spec counts @RoomStatus == "Upgrading" only: any other status, a blank one or none holds no slot.
        rooms = [{"@RoomId": "1", "@RoomStatus": "Normal"}, {"@RoomId": "2", "@RoomStatus": "Damaged"},
                 {"@RoomId": "3", "@RoomStatus": ""}, {"@RoomId": "4"}, {"@RoomId": "5", "@RoomStatus": "upgrading"},
                 {"@RoomId": "6", "@RoomStatus": "Upgrading"}]
        self.assertEqual(constructions_in_progress({"Rooms": {"Room": rooms}, "@UpgradeShipDesignId": "0"}, 0), 1)

    def test_constructions_in_progress_refuses_a_missing_ship(self):
        with self.assertRaises(TypeError):
            constructions_in_progress(None, 0)


class CandidateTests(unittest.TestCase):
    def ids(self, designs, researches):
        return [d["@ResearchDesignId"] for d in research_candidates(designs, researches)]

    def test_first_design_without_any_record_per_line_in_payload_order(self):
        designs = [design("20", "20", "Advanced Training"), design("1", "1", "Fitness 101"),
                   design("2", "1", "Fitness 102"), design("10", "10", "Education 101")]
        self.assertEqual(self.ids(designs, []), ["20", "1", "10"])
        # A record in any state removes its design: the next course of the line is offered.
        self.assertEqual(self.ids(designs, [research("1", "Whatever"), research("10")]), ["20", "2"])

    def test_regression_a_line_with_a_course_in_progress_offers_nothing(self):
        # The defect: once a second slot exists, the next course of a line already researching was a candidate.
        designs = [design("1", "1", "Fitness 101"), design("2", "1", "Fitness 102"),
                   design("10", "10", "Education 101")]
        self.assertEqual(self.ids(designs, [research("1", "Researching")]), ["10"])



# --- Client.upgradeResearches against a plain in-process research server -------------------------------------------

ROOM_LIMIT_TEXT = "You cannot build or upgrade more rooms. Please wait for other constructions to be completed."
FORBIDDEN = ("UsingCredits", "Rush", "SpeedUp")
LISTS = ["ListAllResearches", "ListAllResearchDesigns2"]
SHIP, COLLECT = "GetShipByUserId", "CollectAllResources"
NOT_ENOUGH_GAS = '<ResearchService><AddResearch errorMessage="Not enough gas"/></ResearchService>'
REFUSED_AFTER_ONE = ("INFO:root:[SyntheticCaptain] Research start refused after 1 start(s); stopping research for "
                     "this run.")


def add(did):
    return f"AddResearch {did}"


class Reply:
    def __init__(self, text, status=200):
        self.text, self.content, self.status_code = text, text.encode(), status

    def __bool__(self):
        return self.status_code < 400


def attrs(record):
    return " ".join(f"{key[1:]}={quoteattr(str(value))}" for key, value in record.items())


class FakeResearchServer:
    """The research, ship and collect endpoints the daily research step uses, over plain Python state.

    ``log`` records every request in order ("AddResearch <design id>" for starts); ``shared_cap`` (None: off) refuses
    a start once rooms, research and the ship upgrade under way reach it, with the live server's text; ``replies``
    (design id -> Reply) answers AddResearch for that design with the given reply and starts nothing.
    """

    def __init__(self, designs, researches=(), *, gas=40000, rooms=(), hull="0", shared_cap=None, lab=(),
                 ship_reply="ok", collect_fails_after=None, surcharge=0, replies=None):
        self.designs = [dict(d) for d in designs]
        self.researches = [dict(r) for r in researches]
        self.gas, self.rooms, self.hull, self.shared_cap = gas, [dict(r) for r in rooms], hull, shared_cap
        self.lab, self.ship_reply, self.collect_fails_after = set(lab), ship_reply, collect_fails_after
        self.surcharge = surcharge  # gas a start costs beyond its design's @GasCost (only a collect shows it)
        self.replies = dict(replies or {})
        self.log: list[str] = []
        self.collects = 0

    def researching(self):
        return [r["@ResearchDesignId"] for r in self.researches if r["@ResearchState"] == "Researching"]

    def in_progress(self):
        return (len(self.researching()) + sum(r.get("@RoomStatus") == "Upgrading" for r in self.rooms)
                + (self.hull not in ("", "0")))

    def request(self, url, method, data=None):
        parts = urlsplit(url)
        endpoint, params = parts.path.rsplit("/", 1)[1], dict(parse_qsl(parts.query))
        self.log.append(add(params.get("researchDesignId")) if endpoint == "AddResearch" else endpoint)
        handler = getattr(self, f"_h_{endpoint}", None)
        return handler(params) if handler else Reply('<Error errorMessage="unknown endpoint"/>', 404)

    def _h_ListAllResearches(self, params):
        rows = "".join(f"<Research {attrs(r)}/>" for r in self.researches)
        return Reply(f"<ResearchService><ListAllResearches><Researches>{rows}</Researches></ListAllResearches>"
                     "</ResearchService>")

    def _h_ListAllResearchDesigns2(self, params):
        rows = "".join(f"<ResearchDesign {attrs(d)}/>" for d in self.designs)
        return Reply(f"<ResearchService><ListAllResearchDesigns><ResearchDesigns>{rows}</ResearchDesigns>"
                     "</ListAllResearchDesigns></ResearchService>")

    def _h_GetShipByUserId(self, params):
        if self.ship_reply == "raise":  # a transport error whose text carries the request URL, as requests' do
            raise ConnectionError(f"synthetic ship read failure: GetShipByUserId?accessToken={params['accessToken']}")
        if self.ship_reply == "error":
            return Reply('<ShipService><GetShipByUserId errorMessage="Ship not found"/></ShipService>')
        if self.ship_reply == "unavailable":
            return Reply("", 503)
        if self.ship_reply == "malformed":  # not XML: the parser raises, which is no transport error
            return Reply("<ShipService><GetShipByUserId><Ship")
        rooms = "".join(f"<Room {attrs(r)}/>" for r in self.rooms)
        return Reply(f'<ShipService><GetShipByUserId><Ship ShipId="1" UpgradeShipDesignId="{self.hull}">'
                     f"<Rooms>{rooms}</Rooms></Ship></GetShipByUserId></ShipService>")

    def _h_CollectAllResources(self, params):
        self.collects += 1
        if self.collect_fails_after is not None and self.collects > self.collect_fails_after:
            return Reply("", 503)  # a failed request: collectAllResources returns False and keeps gasTotal
        return Reply('<RoomService><CollectResources><Items><Item ItemType="Mineral" Quantity="1000"/>'
                     f'<Item ItemType="Gas" Quantity="{self.gas}"/></Items></CollectResources></RoomService>')

    def _h_AddResearch(self, params):
        did = params.get("researchDesignId")
        if did in self.replies:
            return self.replies[did]
        found = next((d for d in self.designs if d["@ResearchDesignId"] == did), None)
        if found is None or any(r["@ResearchDesignId"] == did for r in self.researches):
            return Reply('<ResearchService><AddResearch errorMessage="Research already done"/></ResearchService>')
        if did in self.lab:
            return Reply('<ResearchService><AddResearch errorMessage="Please upgrade your lab room."/>'
                         "</ResearchService>")
        if self.shared_cap is not None and self.in_progress() >= self.shared_cap:
            return Reply(f"<ResearchService><AddResearch errorMessage={quoteattr(ROOM_LIMIT_TEXT)}/>"
                         "</ResearchService>")
        cost = int(found["@GasCost"])
        if cost > self.gas:
            return Reply('<ResearchService><AddResearch errorMessage="Not enough gas"/></ResearchService>')
        self.gas -= cost + self.surcharge
        self.researches.append(research(did, "Researching"))
        return Reply(f'<ResearchService><AddResearch><Research ResearchDesignId="{did}" ResearchState="Researching"/>'
                     "</AddResearch></ResearchService>")


def bound_client(server):
    """A real Client whose every request goes to ``server`` (never the network), with synthetic credentials."""
    client = Client(device=MagicMock(spec=Device))
    client.accessToken = SYNTHETIC_ACCESS_TOKEN
    client.info = {"@Name": "SyntheticCaptain"}
    client.user = SimpleNamespace(id="1")
    client.latestVersion = {"SettingService": {"GetLatestSetting": {"Setting": {"@ResearchDesignVersion": "1"}}}}
    client.request = server.request
    return client


class LogLines(logging.Handler):
    """The root logger's INFO-and-above lines, formatted as assertLogs formats them (tracebacks included)."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(self.format(record))


def run_step(server):
    """(upgradeResearches' return value, the request log, the log lines it wrote).

    The lines are captured with a plain handler, not assertLogs: a helper that asserts would make every test that
    only calls it look as if it checked something (the hollow-test check follows helpers).
    """
    root, capture = logging.getLogger(), LogLines()
    handlers, level = root.handlers[:], root.level
    root.handlers, root.level = [capture], logging.INFO
    try:
        logging.info("start")
        result = bound_client(server).upgradeResearches()
    finally:
        root.handlers, root.level = handlers, level
    return result, server.log, "\n".join(capture.lines)


def legacy_upgrade_researches(self):
    """Client.upgradeResearches before Advanced Engineering was read (main at c099402), copied verbatim but for line
    breaks: the level-0 reference."""
    self.listAllResearches()
    self.listAllResearchDesigns2()

    upgradeList = []
    rootDesigns = collections.defaultdict(list)
    designExceptionList = []
    rootDesignExceptionList = []
    researchingFlag = False

    try:
        all_researches = _extract_collection(getattr(self, "allResearches", None), "Research")
        all_research_designs = _extract_collection(getattr(self, "allResearchDesigns", None), "ResearchDesign")

        for research_ in all_researches:
            for design_ in all_research_designs:
                if (
                    research_.get("@ResearchDesignId") == design_.get("@ResearchDesignId")
                    and design_.get("@ResearchDesignId") not in designExceptionList
                ):
                    if research_.get("@ResearchState") == "Researching":
                        logging.info(f"[{self.info['@Name']}] {''.join(design_.get('@ResearchName', ''))} "
                                     "is currently being researched.")
                        researchingFlag = True
                    designExceptionList.append(design_.get("@ResearchDesignId"))
        for design_ in all_research_designs:
            if (
                design_.get("@ResearchDesignId") not in designExceptionList
                and design_.get("@RootResearchDesignId") not in rootDesignExceptionList
            ):
                rootDesigns[design_.get("@RootResearchDesignId")].append(design_)
                upgradeList.append([design_.get("@ResearchDesignId"), design_.get("@GasCost", "0"),
                                    design_.get("@StarbuxCost", "0"), design_.get("@ResearchName", "")])
                rootDesignExceptionList.append(design_.get("@RootResearchDesignId"))
        self.collectAllResources()
        if not researchingFlag:
            for researchItem in upgradeList:
                if int(researchItem[1]) > 0 and int(researchItem[1]) < int(self.gasTotal):
                    res = self.addResearch(researchItem[0])
                    if res is True:
                        logging.info(f"[{self.info['@Name']}] Beginning research for {researchItem[3]}")
                        researchingFlag = True
                        break
                    elif res == "LAB_UPGRADE_REQUIRED":
                        continue
                    else:
                        return False
        return True
    except Exception:
        logging.exception("Unable to upgrade research.", exc_info=True)
        return False


LINES = [design("1", "1", "Fitness 101", "1000"), design("2", "1", "Fitness 102", "1000"),
         design("10", "10", "Education 101", "1000"), design("20", "20", "Advanced Training", "1000"),
         design("40", "40", "Engineering 101", "1000"), design("41", "40", "Engineering 102", "1000")]
LV1, LV2, LV3 = ([research(str(30 + i)) for i in range(n)] for n in (1, 2, 3))
NOT_UPGRADING = [{"@RoomId": "101", "@RoomStatus": "Normal"}]


def server_at(level_researches, researches=(), **kwargs):
    return FakeResearchServer([*LINES, *AE_DESIGNS], [*level_researches, *researches], **kwargs)


class LevelZeroTests(unittest.TestCase):
    def test_level_zero_starts_one_research_without_reading_the_ship(self):
        server = server_at([])
        result, log, _ = run_step(server)
        self.assertEqual((result, log), (True, [*LISTS, COLLECT, add("1")]))
        self.assertEqual(server.researching(), ["1"])

    def test_level_zero_starts_nothing_while_a_research_runs(self):
        server = server_at([], [research("10", "Researching")])
        result, log, text = run_step(server)
        self.assertEqual((result, log), (True, [*LISTS, COLLECT]))
        self.assertIn("[SyntheticCaptain] Education 101 is currently being researched.", text)

    def test_level_zero_is_request_for_request_the_legacy_step(self):
        # name: (designs, researches, server options, (result, requests after the lists and the collect)). The
        # recorded outcome is the legacy step's on main at c099402, frozen so that the copy above cannot drift
        # together with production.
        scenarios = {
            "fresh": ([*LINES], [], {}, (True, [add("1")])),
            "researching": ([*LINES], [research("10", "Researching")], {}, (True, [])),
            "researching unknown design": ([*LINES], [research("99", "Researching")], {}, (True, [add("1")])),
            "lab then start": ([*LINES], [], {"lab": {"1"}}, (True, [add("1"), add("10")])),
            "all lab": ([*LINES], [], {"lab": {"1", "10", "20", "40"}},
                        (True, [add("1"), add("10"), add("20"), add("40")])),
            "refused": ([*LINES], [research("2", "Completed")], {"shared_cap": 0}, (False, [add("1")])),
            "gas equals cost": ([design("1", "1", "Fitness 101", "3000")], [], {"gas": 3000}, (True, [])),
            "starbux only": ([design("1", "1", "Fitness 101", "0", "500"), *LINES[2:]], [], {}, (True, [add("10")])),
            "bad gas cost": ([design("1", "1", "Fitness 101", "lots"), *LINES[2:]], [], {}, (False, [])),
            "no gas cost": ([{k: v for k, v in LINES[0].items() if k != "@GasCost"}, *LINES[2:]], [], {},
                            (True, [add("10")])),
            "one gas": ([design("1", "1", "Fitness 101", "1"), *LINES[2:]], [], {}, (True, [add("1")])),
            "one gas more than the cost": ([design("1", "1", "Fitness 101", "2999")], [], {"gas": 3000},
                                           (True, [add("1")])),
            "no designs": ([], [], {}, (True, [])),
            "completed course skipped": ([*LINES], [research("1"), research("10")], {}, (True, [add("2")])),
            "near-miss name": ([*LINES, design("30", "30", "Advanced Engineering Lv1")], [research("30")], {},
                               (True, [add("1")])),
            "completed then researching record": ([*LINES], [research("1"), research("1", "Researching")], {},
                                                  (True, [add("2")])),
            "researching then completed record": ([*LINES], [research("10", "Researching"), research("10")], {},
                                                  (True, [])),
            "collect fails": ([*LINES], [], {"collect_fails_after": 0}, (True, [])),
            # The run's earlier collects left a gas total: a failed collect keeps it and research still starts.
            "collect fails after an earlier total": ([*LINES], [], {"collect_fails_after": 0, "earlier_gas": "40000"},
                                                     (True, [add("1")])),
            "AddResearch unavailable": ([*LINES], [], {"replies": {"1": Reply("", 503)}}, (False, [add("1")])),
            "AddResearch not enough gas": ([*LINES], [], {"replies": {"1": Reply(NOT_ENOUGH_GAS)}},
                                           (False, [add("1")])),
        }
        for name, (designs, researches, kwargs, (result, requests)) in scenarios.items():
            with self.subTest(name):
                options = {key: value for key, value in kwargs.items() if key != "earlier_gas"}
                legacy, current = (FakeResearchServer(designs, researches, **options) for _ in range(2))
                old_client, new_client = bound_client(legacy), bound_client(current)
                if "earlier_gas" in kwargs:
                    old_client.gasTotal = new_client.gasTotal = kwargs["earlier_gas"]
                with self.assertLogs(level="DEBUG") as old_logs:
                    logging.debug("start")
                    old_result = legacy_upgrade_researches(old_client)
                with self.assertLogs(level="DEBUG") as new_logs:
                    logging.debug("start")
                    new_result = new_client.upgradeResearches()
                self.assertEqual((new_result, current.log), (result, [*LISTS, COLLECT, *requests]))
                self.assertEqual((new_result, current.log, current.researches),
                                 (old_result, legacy.log, legacy.researches))
                self.assertEqual([line.splitlines()[0] for line in new_logs.output],
                                 [line.splitlines()[0] for line in old_logs.output])

    def test_level_zero_first_attempt_refusal_returns_false(self):
        server = server_at([], shared_cap=0)
        result, log, _ = run_step(server)
        self.assertEqual((result, log, server.researching()), (False, [*LISTS, COLLECT, add("1")], []))


class AdvancedEngineeringTests(unittest.TestCase):
    def test_level_one_fills_two_slots_with_one_collect_between(self):
        server = server_at(LV1, rooms=NOT_UPGRADING)
        result, log, text = run_step(server)
        self.assertEqual((result, log), (True, [*LISTS, SHIP, COLLECT, add("1"), COLLECT, add("10")]))
        self.assertEqual(server.researching(), ["1", "10"])
        self.assertIn("[SyntheticCaptain] Advanced Engineering level 1: 2 of 3 construction slots free for research "
                      "(0 under way).", text)
        self.assertIn("[SyntheticCaptain] Beginning research for Education 101", text)

    def test_level_two_counts_upgrading_rooms_and_the_ship_upgrade_from_one_ship_read(self):
        upgrading = [{"@RoomId": "101", "@RoomStatus": "Upgrading"}, {"@RoomId": "102", "@RoomStatus": "Normal"}]
        server = server_at(LV2, rooms=upgrading, hull="109")  # 4 slots, 2 under way: 2 starts
        result, log, _ = run_step(server)
        self.assertEqual((result, log), (True, [*LISTS, SHIP, COLLECT, add("1"), COLLECT, add("10")]))
        server = server_at(LV2, rooms=upgrading + [{"@RoomId": "103", "@RoomStatus": "Upgrading"}], hull="109")
        result, log, _ = run_step(server)  # 3 under way: 1 start
        self.assertEqual((result, log, server.researching()), (True, [*LISTS, SHIP, COLLECT, add("1")], ["1"]))

    def test_level_three_skips_the_line_in_progress_and_never_collects_after_the_last_start(self):
        server = server_at(LV3, [research("1", "Researching")])  # 5 slots, 1 research: 3 more
        result, log, _ = run_step(server)
        self.assertEqual((result, log), (True, [*LISTS, SHIP, COLLECT, add("10"), COLLECT, add("20"), COLLECT,
                                                add("40")]))
        self.assertEqual(server.researching(), ["1", "10", "20", "40"])

    def test_research_under_way_shares_the_pool_with_rooms_and_the_ship_upgrade(self):
        # Research under way counts against the shared pool, not only against the research bound.
        two_rooms = [{"@RoomId": "101", "@RoomStatus": "Upgrading"}, {"@RoomId": "102", "@RoomStatus": "Upgrading"}]
        server = server_at(LV2, [research("1", "Researching")], rooms=two_rooms, shared_cap=4)  # 3 under way: 1 start
        result, log, text = run_step(server)
        self.assertEqual((result, log, server.researching()), (True, [*LISTS, SHIP, COLLECT, add("10")], ["1", "10"]))
        self.assertIn("INFO:root:[SyntheticCaptain] Advanced Engineering level 2: 1 of 4 construction slots free for "
                      "research (3 under way).", text)
        server = server_at(LV3, [research("1", "Researching")], rooms=two_rooms[:1], hull="109", shared_cap=5)
        result, log, text = run_step(server)  # 5 slots, 1 research + 1 room + the ship upgrade: 2 starts
        self.assertEqual((result, log), (True, [*LISTS, SHIP, COLLECT, add("10"), COLLECT, add("20")]))
        self.assertEqual(server.researching(), ["1", "10", "20"])
        self.assertIn("INFO:root:[SyntheticCaptain] Advanced Engineering level 3: 2 of 5 construction slots free for "
                      "research (3 under way).", text)

    def test_regression_next_course_of_a_researching_line_is_not_started(self):
        # The defect: with a second slot the next course of the line in progress (Fitness 102) came first.
        server = server_at(LV1, [research("1", "Researching")])
        result, log, _ = run_step(server)
        self.assertEqual((result, log, server.researching()), (True, [*LISTS, SHIP, COLLECT, add("10")], ["1", "10"]))
        self.assertNotIn(add("2"), log)

    def test_regression_extra_slots_are_used_while_a_research_runs(self):
        # The defect: nothing started while any research was Researching, so Advanced Engineering's slots sat idle.
        server = server_at(LV2, [research("10", "Researching")])
        result, log, _ = run_step(server)
        self.assertEqual((result, server.researching()), (True, ["10", "1", "20"]))

    def test_refusal_after_a_start_is_the_cap(self):
        server = server_at(LV3, shared_cap=1)
        result, log, text = run_step(server)
        self.assertEqual((result, log), (True, [*LISTS, SHIP, COLLECT, add("1"), COLLECT, add("10")]))
        self.assertEqual(server.researching(), ["1"])
        self.assertIn(REFUSED_AFTER_ONE, text.splitlines())

    def test_any_refusal_after_a_start_stops_research_without_claiming_the_slots_are_full(self):
        for name, reply in (("unavailable, empty", Reply("", 503)), ("not enough gas", Reply(NOT_ENOUGH_GAS))):
            with self.subTest(name):
                server = server_at(LV3, replies={"10": reply})
                result, log, text = run_step(server)
                self.assertEqual((result, log), (True, [*LISTS, SHIP, COLLECT, add("1"), COLLECT, add("10")]))
                self.assertEqual(server.researching(), ["1"])
                self.assertIn(REFUSED_AFTER_ONE, text.splitlines())
                self.assertNotIn("full", text)

    def test_first_attempt_refusal_at_level_two_returns_false(self):
        server = server_at(LV2, shared_cap=0)
        result, log, _ = run_step(server)
        self.assertEqual((result, log, server.researching()), (False, [*LISTS, SHIP, COLLECT, add("1")], []))

    def test_lab_refusal_uses_no_slot_and_no_collect(self):
        server = server_at(LV1, lab={"1"})
        result, log, _ = run_step(server)
        self.assertEqual((result, log), (True, [*LISTS, SHIP, COLLECT, add("1"), add("10"), COLLECT, add("20")]))
        self.assertEqual(server.researching(), ["10", "20"])

    def test_gas_spent_is_deducted_before_the_next_start(self):
        designs = [design("1", "1", "Fitness 101", "3000"), design("10", "10", "Education 101", "3000"), AE_DESIGNS[0]]
        server = FakeResearchServer(designs, LV1, gas=5000)
        result, log, _ = run_step(server)
        self.assertEqual((result, log, server.researching()), (True, [*LISTS, SHIP, COLLECT, add("1")], ["1"]))
        designs[1] = design("10", "10", "Education 101", "1000")
        server = FakeResearchServer(designs, LV1, gas=5000)
        result, log, _ = run_step(server)
        self.assertEqual((result, log), (True, [*LISTS, SHIP, COLLECT, add("1"), COLLECT, add("10")]))
        self.assertEqual(server.gas, 1000)

    def test_gas_equal_to_the_cost_never_starts(self):
        # RS1 (pinned): the strict gas < gasTotal rule holds for every start, also after a collect.
        designs = [design("1", "1", "Fitness 101", "1000"), design("10", "10", "Education 101", "3000"), AE_DESIGNS[0]]
        server = FakeResearchServer(designs, LV1, gas=4000)
        result, log, _ = run_step(server)
        self.assertEqual((result, log, server.researching()), (True, [*LISTS, SHIP, COLLECT, add("1")], ["1"]))
        server = FakeResearchServer(designs[1:], LV1, gas=3000)
        result, log, _ = run_step(server)
        self.assertEqual((result, log, server.researching()), (True, [*LISTS, SHIP, COLLECT], []))
        server = FakeResearchServer(designs[1:], LV1, gas=3001)  # one gas more than the cost starts
        result, log, _ = run_step(server)
        self.assertEqual((result, log, server.researching()), (True, [*LISTS, SHIP, COLLECT, add("10")], ["10"]))

    def test_one_gas_courses_start_before_and_after_a_collect(self):
        designs = [design("1", "1", "Fitness 101", "1"), design("10", "10", "Education 101", "1"), AE_DESIGNS[0]]
        server = FakeResearchServer(designs, LV1, gas=3)  # the collect after the first start shows 2
        result, log, _ = run_step(server)
        self.assertEqual((result, log), (True, [*LISTS, SHIP, COLLECT, add("1"), COLLECT, add("10")]))
        self.assertEqual(server.researching(), ["1", "10"])

    def test_the_collect_between_starts_decides_with_the_strict_rule(self):
        designs = [design("1", "1", "Fitness 101", "2000"), design("10", "10", "Education 101", "2000"), AE_DESIGNS[0]]
        for surcharge in (1500, 1000):  # the collect shows 1500, then exactly 2000 gas: neither starts design 10
            with self.subTest(surcharge=surcharge):
                server = FakeResearchServer(designs, LV1, gas=5000, surcharge=surcharge)
                result, log, _ = run_step(server)
                self.assertEqual((result, log), (True, [*LISTS, SHIP, COLLECT, add("1"), COLLECT]))
                self.assertEqual(server.researching(), ["1"])
        server = FakeResearchServer(designs, LV1, gas=5000, surcharge=999)  # the collect shows 2001: design 10 starts
        result, log, _ = run_step(server)
        self.assertEqual((result, log), (True, [*LISTS, SHIP, COLLECT, add("1"), COLLECT, add("10")]))
        self.assertEqual(server.researching(), ["1", "10"])

    def test_an_unexpected_error_returns_false_and_logs_its_traceback(self):
        designs = [design("1", "1", "Fitness 101", "lots"), design("10", "10", "Education 101"), AE_DESIGNS[0]]
        server = FakeResearchServer(designs, LV1)
        result, log, text = run_step(server)
        self.assertEqual((result, log, server.researching()), (False, [*LISTS, SHIP, COLLECT], []))
        self.assertIn("ERROR:root:Unable to upgrade research.\nTraceback (most recent call last):", text)
        self.assertIn("ValueError: invalid literal for int() with base 10: 'lots'", text)

    def test_a_failed_collect_keeps_the_gas_already_spent(self):
        designs = [design("1", "1", "Fitness 101", "2000"), design("10", "10", "Education 101", "2000"),
                   design("20", "20", "Advanced Training", "2000"), *AE_DESIGNS[:2]]
        server = FakeResearchServer(designs, LV2, gas=5000, collect_fails_after=1)
        result, log, _ = run_step(server)
        self.assertEqual((result, log), (True, [*LISTS, SHIP, COLLECT, add("1"), COLLECT, add("10")]))
        self.assertEqual((server.researching(), server.gas), (["1", "10"], 1000))

    def test_starbux_only_research_is_never_started(self):
        designs = [design("1", "1", "Fitness 101", "0", "500"), design("10", "10", "Education 101"), AE_DESIGNS[0]]
        server = FakeResearchServer(designs, LV1)
        result, log, _ = run_step(server)
        self.assertEqual((result, log, server.researching()), (True, [*LISTS, SHIP, COLLECT, add("10")], ["10"]))

    def test_a_failed_ship_read_falls_back_to_one_start(self):
        for level in (LV1, LV3):
            for reply in ("error", "raise", "unavailable", "malformed"):
                with self.subTest(level=len(level), reply=reply):  # 2 or 4 starts had the ship been read
                    server = server_at(level, ship_reply=reply)
                    result, log, text = run_step(server)
                    self.assertEqual((result, log, server.researching()),
                                     (True, [*LISTS, SHIP, COLLECT, add("1")], ["1"]))
                    self.assertIn("ship not read", text)
                    # No slot count is claimed for a ship that was not read, and the failure never logs the token.
                    self.assertNotIn("construction slots free", text)
                    self.assertNotIn(SYNTHETIC_ACCESS_TOKEN, text)
                    if reply == "raise":
                        self.assertIn("ship not read: synthetic ship read failure: GetShipByUserId?accessToken="
                                      "***REDACTED***; at most one research starts.", text)
        server = server_at(LV3, [research("10", "Researching")], ship_reply="error")
        result, log, _ = run_step(server)
        self.assertEqual((result, log, server.researching()), (True, [*LISTS, SHIP, COLLECT], ["10"]))

    def test_an_unavailable_ship_read_never_counts_an_earlier_read(self):
        # An earlier step's ship read (nothing under way) stays on the client; a failed read must not reuse it.
        server = server_at(LV3, rooms=NOT_UPGRADING)
        client = bound_client(server)
        self.assertTrue(client.getShipByUserId())
        server.ship_reply, server.log[:] = "unavailable", []
        with self.assertLogs(level="INFO") as logs:
            result = client.upgradeResearches()
        self.assertEqual((result, server.log, server.researching()), (True, [*LISTS, SHIP, COLLECT, add("1")], ["1"]))
        self.assertIn("ship not read", "\n".join(logs.output))

    def test_lab_refusal_after_a_start_moves_on_to_the_next_line(self):
        server = server_at(LV2, lab={"10"})  # 4 slots, nothing under way: 3 starts, the lab-bound line skipped
        result, log, text = run_step(server)
        self.assertEqual((result, log), (True, [*LISTS, SHIP, COLLECT, add("1"), COLLECT, add("10"), add("20"),
                                                COLLECT, add("40")]))
        self.assertEqual(server.researching(), ["1", "20", "40"])
        self.assertNotIn("Research start refused", text)

    def test_no_ship_read_when_research_already_fills_its_slots(self):
        cases = ((LV1, ["1", "10"]), (LV2, ["1", "10", "20"]), (LV3, ["1", "10", "20", "40"]))
        for level, running in cases:
            with self.subTest(level=len(level)):
                server = server_at(level, [research(did, "Researching") for did in running], rooms=NOT_UPGRADING)
                result, log, text = run_step(server)
                self.assertEqual((result, log, server.researching()), (True, [*LISTS, COLLECT], running))
                self.assertNotIn("construction slots free for research", text)
                names = [d["@ResearchName"] for did in running for d in LINES if d["@ResearchDesignId"] == did]
                self.assertEqual([line for line in text.splitlines() if "currently being researched" in line],
                                 [f"INFO:root:[SyntheticCaptain] {name} is currently being researched." for name in names])

    def test_regression_no_ship_read_when_no_line_offers_a_course(self):
        every_line_done = [research(d["@ResearchDesignId"]) for d in LINES]
        server = server_at(LV3, every_line_done, rooms=NOT_UPGRADING)
        result, log, text = run_step(server)
        self.assertEqual((result, log, server.researching()), (True, [*LISTS, COLLECT], []))
        self.assertNotIn("construction slots free", text)

    def test_never_calls_a_paid_or_speed_up_endpoint(self):
        servers = [server_at(level) for level in ([], LV1, LV2, LV3)]
        servers += [server_at(LV3, shared_cap=2, lab={"10"}), server_at(LV2, [research("1", "Researching")])]
        for server in servers:
            result, log, _ = run_step(server)
            self.assertTrue(result)
            self.assertEqual([entry for entry in log if any(word in entry for word in FORBIDDEN)], [])
            self.assertEqual({entry.split()[0] for entry in log} - {*LISTS, SHIP, COLLECT, "AddResearch"}, set())


class DocsTests(unittest.TestCase):
    """README.template, README.md and docs/baseline/progression-policy.md state the rules the code applies."""

    def bullet(self, name):
        lines = [line for line in (REPO / name).read_text().splitlines() if "construction slot left free" in line]
        self.assertEqual(len(lines), 1, name)
        return lines[0]

    def section(self):
        text = (REPO / "docs/baseline/progression-policy.md").read_text()
        return text.split("\n## Construction slots (daily run)\n", 1)[1].split("\n## ", 1)[0]

    def test_readme_repeats_the_template_bullet_and_its_slot_table(self):
        bullet = self.bullet("README.template")
        self.assertEqual(self.bullet("README.md"), bullet)
        top = max(ADVANCED_ENGINEERING_COURSES.values())
        ordered = sorted(ADVANCED_ENGINEERING_COURSES, key=ADVANCED_ENGINEERING_COURSES.get)
        courses = ", ".join(f'"{name}"' for name in ordered)
        self.assertIn(f"{CONSTRUCTION_SLOTS[0]} slots plus one per completed Advanced Engineering course ({courses})",
                      bullet)
        self.assertEqual(CONSTRUCTION_SLOTS, tuple(CONSTRUCTION_SLOTS[0] + level for level in range(top + 1)))

    def test_policy_doc_states_the_owner_facts_the_code_applies(self):
        section = self.section()
        first = min(ADVANCED_ENGINEERING_COURSES, key=ADVANCED_ENGINEERING_COURSES.get)
        self.assertIn(f'"{first}"', section)
        self.assertIn(f"so the account has {CONSTRUCTION_SLOTS[0]} to {CONSTRUCTION_SLOTS[-1]} slots", section)
        self.assertIn(f'"{ROOM_UPGRADE_BLOCKERS[0]}"', section)
        self.assertIn("never after the last start", section)

    def test_the_policy_doc_rule_is_the_code_rule(self):
        stated = re.search(r"Research starts allowed = `([^`]+)`", self.section()).group(1)
        expression = stated.replace("research in progress", "researching").replace("in progress", "in_progress")
        tree = ast.parse(expression, mode="eval").body

        def value(node, names):  # the doc's arithmetic only: names, integers, subtraction, max and min
            if isinstance(node, ast.Name):
                return names[node.id]
            if isinstance(node, ast.Constant) and type(node.value) is int:
                return node.value
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub):
                return value(node.left, names) - value(node.right, names)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("max", "min"):
                return {"max": max, "min": min}[node.func.id](value(arg, names) for arg in node.args)
            raise AssertionError(f"unexpected term in the stated rule: {ast.dump(node)}")

        for capacity, in_progress, researching in itertools.product(range(2, 6), range(8), range(6)):
            names = {"capacity": capacity, "in_progress": in_progress, "researching": researching}
            with self.subTest(**names):
                self.assertEqual(value(tree, names), research_free_slots(capacity, in_progress, researching))


if __name__ == "__main__":
    unittest.main()
