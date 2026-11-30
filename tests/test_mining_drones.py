"""Tests for the mining drone find-travel-collect flow.

All Pixel Starships network traffic is mocked. No real credentials or live calls.
"""
import contextlib
import datetime
import os
import time
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from sdk.client import Client
from sdk.device import Device
from tests.fakes.pss_server import HOST_UTC, HOST_UTC_MINUS_5, HOST_UTC_PLUS_9, FakePss
from tests.fakes.state import FAKE_EPOCH, default_world, fmt

# The operating system zone each fake host offset stands for (no DST on the fake dates: New York is on EST in late
# November). FakeClock's local_offset only moves the clock reads production makes through the time and datetime
# modules; datetime.astimezone() on a NAIVE datetime asks the OS zone directly, so a naive-date regression (reading a
# server date as local time) passes on a UTC host unless the OS zone moves too (TZ2).
HOST_ZONES = ((HOST_UTC, "UTC"), (HOST_UTC_MINUS_5, "America/New_York"), (HOST_UTC_PLUS_9, "Asia/Tokyo"))


@contextlib.contextmanager
def os_zone(name: str):
    """Run the body with the process's OS time zone set to ``name`` (TZ + tzset), then restore the original zone."""
    original = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if original is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = original
        time.tzset()


class TestMiningDroneFlow(unittest.TestCase):
    """Tests for findMiningDrones, goToStarSystem, speedUpTravelling,
    waitForArrival, and collectMiningDronesWithTravel."""

    def setUp(self):
        """Create a mocked client with synthetic settings."""
        self.device = Device(language="en")
        self.device.key = "00000000-0000-0000-0000-000000000000"
        self.device.refreshToken = "test-refresh-token"
        self.client = Client(device=self.device)
        self.client.accessToken = "test-access-token"
        self.client.info = {"@Name": "TestCaptain", "@Id": "123"}
        self.client.user = MagicMock(id="123")
        self.client.settings = {
            "checksum_key": "5343",
            "savy_checksum": "Savvy!s0d@",
        }
        self.client.dronesCollected = {}
        self.client.baseUrl = "https://api.pixelstarships.com"

    # ── findMiningDrones ──────────────────────────────────────────────

    def test_find_mining_drones_finds_mining_markers(self):
        """findMiningDrones returns only uncollected Mining markers."""
        xml = (
            b'<GalaxyService><ListStarSystemMarkersAndUserMarkers>'
            b'<StarSystemMarkers>'
            b'<StarSystemMarker StarSystemMarkerId="95140453" StarSystemId="24" '
            b'MarkerType="Mining" IsCollected="false" MissionDesignId="307" '
            b'MissionEventId="1697" RewardString="item:781x1|item:105x1" '
            b'IsRepeatable="true" />'
            b'<StarSystemMarker StarSystemMarkerId="9927041" StarSystemId="39" '
            b'MarkerType="MissionObjective" IsCollected="false" />'
            b'<StarSystemMarker StarSystemMarkerId="95372006" StarSystemId="47" '
            b'MarkerType="NPCShip" IsCollected="false" Title="Void Asteroid" />'
            b'</StarSystemMarkers>'
            b'<UserMarkers><UserMarker StarSystemMarkerId="95140453" IsCollected="false" /></UserMarkers>'
            b'</ListStarSystemMarkersAndUserMarkers></GalaxyService>'
        )
        self.client.request = MagicMock()
        mock_r = MagicMock()
        mock_r.content = xml
        self.client.request.return_value = mock_r

        # Patch listStarSystemMarkersAndUserMarkers to set the attribute
        import xmltodict

        def fake_list(self_inner):
            self.client.starSystemMarkersAndUserMarkers = xmltodict.parse(
                xml, xml_attribs=True
            )

        with patch.object(Client, "listStarSystemMarkersAndUserMarkers", fake_list):
            drones = self.client.findMiningDrones()

        self.assertEqual(len(drones), 1)
        self.assertEqual(drones[0]["markerId"], "95140453")
        self.assertEqual(drones[0]["starSystemId"], "24")
        self.assertEqual(drones[0]["missionDesignId"], "307")
        self.assertEqual(drones[0]["missionEventId"], "1697")
        self.assertTrue(drones[0]["isRepeatable"])

    def test_find_mining_drones_skips_collected(self):
        """findMiningDrones skips markers with IsCollected=true."""
        xml = (
            b'<GalaxyService><ListStarSystemMarkersAndUserMarkers>'
            b'<StarSystemMarkers>'
            b'<StarSystemMarker StarSystemMarkerId="100" StarSystemId="5" '
            b'MarkerType="Mining" IsCollected="true" />'
            b'<StarSystemMarker StarSystemMarkerId="200" StarSystemId="6" '
            b'MarkerType="Mining" IsCollected="false" />'
            b'</StarSystemMarkers>'
            b'<UserMarkers><UserMarker StarSystemMarkerId="100" IsCollected="false" />'
            b'<UserMarker StarSystemMarkerId="200" IsCollected="false" /></UserMarkers>'
            b'</ListStarSystemMarkersAndUserMarkers></GalaxyService>'
        )
        import xmltodict

        def fake_list(self_inner):
            self.client.starSystemMarkersAndUserMarkers = xmltodict.parse(
                xml, xml_attribs=True
            )

        with patch.object(Client, "listStarSystemMarkersAndUserMarkers", fake_list):
            drones = self.client.findMiningDrones()

        self.assertEqual(len(drones), 1)
        self.assertEqual(drones[0]["markerId"], "200")

    def test_find_mining_drones_empty_when_no_mining(self):
        """findMiningDrones returns empty list when no Mining markers exist."""
        xml = (
            b'<GalaxyService><ListStarSystemMarkersAndUserMarkers>'
            b'<StarSystemMarkers>'
            b'<StarSystemMarker StarSystemMarkerId="1" StarSystemId="1" '
            b'MarkerType="MerchantShip" IsCollected="false" />'
            b'</StarSystemMarkers>'
            b'<UserMarkers><UserMarker StarSystemMarkerId="1" IsCollected="false" /></UserMarkers>'
            b'</ListStarSystemMarkersAndUserMarkers></GalaxyService>'
        )
        import xmltodict

        def fake_list(self_inner):
            self.client.starSystemMarkersAndUserMarkers = xmltodict.parse(
                xml, xml_attribs=True
            )

        with patch.object(Client, "listStarSystemMarkersAndUserMarkers", fake_list):
            drones = self.client.findMiningDrones()

        self.assertEqual(drones, [])

    def test_find_mining_drones_no_access_token(self):
        """findMiningDrones returns empty list when not logged in."""
        self.client.accessToken = None
        drones = self.client.findMiningDrones()
        self.assertEqual(drones, [])

    def test_find_mining_drones_handles_single_marker(self):
        """findMiningDrones handles a single StarSystemMarker (dict not list)."""
        xml = (
            b'<GalaxyService><ListStarSystemMarkersAndUserMarkers>'
            b'<StarSystemMarkers>'
            b'<StarSystemMarker StarSystemMarkerId="500" StarSystemId="7" '
            b'MarkerType="Mining" IsCollected="false" />'
            b'</StarSystemMarkers>'
            b'<UserMarkers><UserMarker StarSystemMarkerId="500" IsCollected="false" /></UserMarkers>'
            b'</ListStarSystemMarkersAndUserMarkers></GalaxyService>'
        )
        import xmltodict

        def fake_list(self_inner):
            self.client.starSystemMarkersAndUserMarkers = xmltodict.parse(
                xml, xml_attribs=True
            )

        with patch.object(Client, "listStarSystemMarkersAndUserMarkers", fake_list):
            drones = self.client.findMiningDrones()

        self.assertEqual(len(drones), 1)
        self.assertEqual(drones[0]["markerId"], "500")

    def find_in(self, xml):
        import xmltodict

        def fake_list(self_inner):
            self.client.starSystemMarkersAndUserMarkers = xmltodict.parse(xml, xml_attribs=True)

        with patch.object(Client, "listStarSystemMarkersAndUserMarkers", fake_list):
            return self.client.findMiningDrones()

    def test_find_mining_drones_ignores_another_accounts_mining_marker(self):
        """A Mining marker whose id is not in the account's UserMarkers is another account's drone: never a target."""
        xml = (
            b'<GalaxyService><ListStarSystemMarkersAndUserMarkers>'
            b'<StarSystemMarkers>'
            b'<StarSystemMarker StarSystemMarkerId="300" StarSystemId="5" MarkerType="Mining" IsCollected="false" />'
            b'<StarSystemMarker StarSystemMarkerId="301" StarSystemId="6" MarkerType="Mining" IsCollected="false" />'
            b'</StarSystemMarkers>'
            b'<UserMarkers><UserMarker StarSystemMarkerId="301" IsCollected="false" /></UserMarkers>'
            b'</ListStarSystemMarkersAndUserMarkers></GalaxyService>'
        )
        with self.assertLogs(level="INFO") as logs:
            drones = self.find_in(xml)
        self.assertEqual([(d["markerId"], d["starSystemId"]) for d in drones], [("301", "6")])
        self.assertEqual(logs.output, ["INFO:root:[TestCaptain] Ignored 1 mining marker(s): 1 not deployed by this "
                                       "account, 0 with no known star system"])

    def test_find_mining_drones_ignores_every_mining_marker_without_user_markers(self):
        """No UserMarkers at all: no mining marker is the account's."""
        xml = (
            b'<GalaxyService><ListStarSystemMarkersAndUserMarkers>'
            b'<StarSystemMarkers>'
            b'<StarSystemMarker StarSystemMarkerId="300" StarSystemId="5" MarkerType="Mining" IsCollected="false" />'
            b'</StarSystemMarkers>'
            b'</ListStarSystemMarkersAndUserMarkers></GalaxyService>'
        )
        self.assertEqual(self.find_in(xml), [])

    def test_find_mining_drones_skips_a_drone_with_no_known_star_system(self):
        """An owned drone whose star system is missing or moving is not a target: travel there is impossible."""
        xml = (
            b'<GalaxyService><ListStarSystemMarkersAndUserMarkers>'
            b'<StarSystemMarkers>'
            b'<StarSystemMarker StarSystemMarkerId="400" MarkerType="Mining" IsCollected="false" />'
            b'<StarSystemMarker StarSystemMarkerId="401" FromStarSystemId="5" NextStarSystemId="6" '
            b'MarkerType="Mining" IsCollected="false" />'
            b'<StarSystemMarker StarSystemMarkerId="402" FromStarSystemId="8" NextStarSystemId="8" '
            b'MarkerType="Mining" IsCollected="false" />'
            b'</StarSystemMarkers>'
            b'<UserMarkers><UserMarker StarSystemMarkerId="400" /><UserMarker StarSystemMarkerId="401" />'
            b'<UserMarker StarSystemMarkerId="402" /></UserMarkers>'
            b'</ListStarSystemMarkersAndUserMarkers></GalaxyService>'
        )
        with self.assertLogs(level="INFO") as logs:
            drones = self.find_in(xml)
        self.assertEqual([(d["markerId"], d["starSystemId"]) for d in drones], [("402", "8")])
        self.assertEqual(logs.output, ["INFO:root:[TestCaptain] Ignored 2 mining marker(s): 0 not deployed by this "
                                       "account, 2 with no known star system"])

    # ── goToStarSystem ─────────────────────────────────────────────────

    def test_go_to_star_system_returns_arrival_date(self):
        """goToStarSystem parses StarSystemArrivalDate from the response."""
        arrival = "2026-08-16T07:34:26"
        xml = (
            f'<GalaxyService><GoTo><Ship ShipId="6957420" '
            f'StarSystemId="24" FromStarSystemId="42" '
            f'NextStarSystemId="24" StarSystemArrivalDate="{arrival}" />'
            f'</GoTo></GalaxyService>'
        ).encode()

        mock_r = MagicMock()
        mock_r.content = xml
        mock_r.text = xml.decode()
        self.client.request = MagicMock(return_value=mock_r)

        result = self.client.goToStarSystem("24")
        self.assertEqual(result, arrival)

    def test_go_to_star_system_returns_none_on_error(self):
        """goToStarSystem returns None when server returns errorMessage."""
        mock_r = MagicMock()
        mock_r.text = '<GalaxyService><GoTo errorMessage="Failed to authorize access token." /></GalaxyService>'
        self.client.request = MagicMock(return_value=mock_r)

        result = self.client.goToStarSystem("24")
        self.assertIsNone(result)

    def test_go_to_star_system_no_checksum_config(self):
        """goToStarSystem returns None when checksum_key is not configured."""
        self.client.settings = {"checksum_key": "", "savy_checksum": ""}
        result = self.client.goToStarSystem("24")
        self.assertIsNone(result)

    # ── speedUpTravelling ──────────────────────────────────────────────

    def test_speed_up_travelling_success(self):
        """speedUpTravelling returns True when server says Success."""
        mock_r = MagicMock()
        mock_r.text = '<GalaxyService><SpeedUpTravelling>Success</SpeedUpTravelling></GalaxyService>'
        self.client.request = MagicMock(return_value=mock_r)

        result = self.client.speedUpTravelling()
        self.assertTrue(result)

    def test_speed_up_travelling_failure(self):
        """speedUpTravelling returns False on errorMessage."""
        mock_r = MagicMock()
        mock_r.text = '<GalaxyService><SpeedUpTravelling errorMessage="An error occurred." /></GalaxyService>'
        self.client.request = MagicMock(return_value=mock_r)

        result = self.client.speedUpTravelling()
        self.assertFalse(result)

    def test_speed_up_travelling_no_checksum_config(self):
        """speedUpTravelling returns False when checksum_key not configured."""
        self.client.settings = {"checksum_key": "", "savy_checksum": ""}
        result = self.client.speedUpTravelling()
        self.assertFalse(result)

    # ── waitForArrival ─────────────────────────────────────────────────

    def test_wait_for_arrival_already_arrived(self):
        """waitForArrival returns True immediately if arrival time is in the past."""
        past = "2020-01-01T00:00:00"
        result = self.client.waitForArrival(past)
        self.assertTrue(result)

    def test_wait_for_arrival_reads_the_utc_arrival_on_every_host(self):
        """TZ2: the server's StarSystemArrivalDate is UTC; the wait is the same on a UTC, a UTC-5 and a UTC+9 host.

        Each host moves both the fake clock's local offset and the OS zone (os_zone), so reading the naive arrival as
        local time fails here even when the suite itself runs on a UTC machine.
        """
        rows = (
            (datetime.timedelta(seconds=120), True, [15] * 8),
            (datetime.timedelta(seconds=-1), True, []),
            (datetime.timedelta(seconds=600), False, [15] * 20),
        )
        for offset, zone in HOST_ZONES:
            for travel, arrived, sleeps in rows:
                with self.subTest(host=zone, travel=travel):
                    arrival = fmt(FAKE_EPOCH + travel)
                    self.client.request = MagicMock()
                    with os_zone(zone), FakePss(default_world(), local_offset=offset).install() as fake, \
                            self.assertLogs(level="INFO") as logs:
                        result = self.client.waitForArrival(arrival)
                    self.assertIs(result, arrived)
                    self.assertEqual(fake.clock.sleeps, sleeps)
                    self.assertEqual(self.client.request.call_count, 0)
                    timeout = f"WARNING:root:[TestCaptain] waitForArrival timed out after 300s (arrival {arrival})"
                    self.assertEqual(timeout in logs.output, not arrived)

    def test_wait_for_arrival_converts_an_aware_arrival(self):
        """An arrival with an offset is converted to UTC before it is compared."""
        self.client.request = MagicMock()
        with FakePss(default_world(), local_offset=HOST_UTC_MINUS_5).install() as fake:
            result = self.client.waitForArrival("2026-11-20T21:02:00+09:00")
        self.assertIs(result, True)
        self.assertEqual(fake.clock.sleeps, [15] * 8)

    def test_wait_for_arrival_never_speeds_up_a_short_trip(self):
        """A trip under 5 minutes is waited for: SpeedUpTravelling may be a starbux rush, so it is never sent."""
        self.client.request = MagicMock()
        with FakePss(default_world()).install() as fake, self.assertLogs(level="INFO") as logs:
            result = self.client.waitForArrival(fmt(FAKE_EPOCH + datetime.timedelta(seconds=60)))
        self.assertIs(result, True)
        self.assertEqual(fake.clock.sleeps, [15] * 4)
        self.assertEqual(self.client.request.call_count, 0)
        self.assertNotIn("SpeedUpTravelling", "\n".join(logs.output))

    def test_wait_for_arrival_timeout(self):
        """waitForArrival returns False after max_wait seconds if not arrived."""
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        arrival = (now + datetime.timedelta(hours=1)).isoformat(timespec="seconds")

        with patch.object(Client, "speedUpTravelling", return_value=True) as speed_up:
            with patch("time.sleep"):  # prevent real sleeping
                result = self.client.waitForArrival(arrival, max_wait=2, poll_interval=1)

        self.assertFalse(result)
        speed_up.assert_not_called()  # a timeout is a timeout: never rescued by a (possibly paid) speed-up

    def test_wait_for_arrival_invalid_date(self):
        """waitForArrival returns False for unparseable arrival_date."""
        result = self.client.waitForArrival("not-a-date")
        self.assertFalse(result)

    def test_wait_for_arrival_empty_date(self):
        """waitForArrival returns False for empty arrival_date."""
        result = self.client.waitForArrival("")
        self.assertFalse(result)

    # ── collectMiningDronesWithTravel ───────────────────────────────────

    def test_collect_no_drones_found(self):
        """collectMiningDronesWithTravel returns 0 when no drones found."""
        with patch.object(Client, "findMiningDrones", return_value=[]):
            result = self.client.collectMiningDronesWithTravel()
        self.assertEqual(result, 0)

    def test_collect_no_access_token(self):
        """collectMiningDronesWithTravel returns 0 when not logged in."""
        self.client.accessToken = None
        result = self.client.collectMiningDronesWithTravel()
        self.assertEqual(result, 0)

    def test_collect_drone_same_star_system(self):
        """collectMiningDronesWithTravel collects without travel when already at the drone's star system."""
        drones = [
            {
                "markerId": "500",
                "starSystemId": "24",
                "missionDesignId": "307",
                "missionEventId": "1697",
                "rewardString": "item:781x1",
                "isRepeatable": True,
            }
        ]
        ship_xml = (
            b'<ShipService><GetShipByUserId><Ship StarSystemId="24" /></GetShipByUserId></ShipService>'
        )
        mock_ship_r = MagicMock()
        mock_ship_r.content = ship_xml

        with patch.object(Client, "findMiningDrones", return_value=drones):
            with patch.object(Client, "getShipByUserId", return_value=True):
                self.client.shipByUserId = __import__("xmltodict").parse(ship_xml, xml_attribs=True)
                with patch.object(Client, "goToStarSystem") as mock_goto:
                    with patch.object(Client, "collectMiningDrone", return_value=True) as mock_collect:
                        result = self.client.collectMiningDronesWithTravel()

        self.assertEqual(result, 1)
        mock_goto.assert_not_called()  # no travel needed
        mock_collect.assert_called_once_with("500")

    def test_collect_drone_with_travel_waits_then_collects(self):
        """collectMiningDronesWithTravel travels, waits for the arrival (no speed-up), then collects."""
        drones = [
            {
                "markerId": "500",
                "starSystemId": "99",
                "missionDesignId": "307",
                "missionEventId": "1697",
                "rewardString": "item:781x1",
                "isRepeatable": True,
            }
        ]
        arrival = "2026-11-20T12:00:30"
        reads = self.ship_reads('<Ship StarSystemId="24" />', '<Ship StarSystemId="99" />')  # before, after the trip

        with patch.object(Client, "findMiningDrones", return_value=drones):
            with patch.object(Client, "getShipByUserId", side_effect=reads):
                with patch.object(Client, "goToStarSystem", return_value=arrival):
                    with patch.object(Client, "waitForArrival", return_value=True) as mock_wait, \
                            patch.object(Client, "speedUpTravelling") as mock_speed_up:
                        with patch.object(Client, "collectMiningDrone", return_value=True) as mock_collect:
                            result = self.client.collectMiningDronesWithTravel()

        self.assertEqual(result, 1)
        mock_wait.assert_called_once_with(arrival)
        mock_speed_up.assert_not_called()
        mock_collect.assert_called_once_with("500")

    def drone_run(self, drones, ship='<Ship StarSystemId="24" />', arrived=False):
        """The drone step over ``drones`` with the ship record ``ship``; GoTo answers, the wait returns ``arrived``."""
        self.client.shipByUserId = __import__("xmltodict").parse(
            f"<ShipService><GetShipByUserId>{ship}</GetShipByUserId></ShipService>", xml_attribs=True)
        with patch.object(Client, "findMiningDrones", return_value=drones), \
                patch.object(Client, "getShipByUserId", return_value=True), \
                patch.object(Client, "goToStarSystem", return_value="2026-11-20T12:10:00") as goto, \
                patch.object(Client, "waitForArrival", return_value=arrived), \
                patch.object(Client, "collectMiningDrone", return_value=True) as collect, \
                self.assertLogs(level="INFO") as logs:
            result = self.client.collectMiningDronesWithTravel()
        return result, goto, collect, logs.output

    def ship_reads(self, *ships):
        """A getShipByUserId stand-in: each call stores the next ``Ship`` element and succeeds (None: the read fails)."""
        records = iter(ships)

        def read(*_args, **_kwargs):
            ship = next(records)
            if ship is None:
                return False
            self.client.shipByUserId = __import__("xmltodict").parse(
                f"<ShipService><GetShipByUserId>{ship}</GetShipByUserId></ShipService>", xml_attribs=True)
            return True
        return read

    def test_an_arrival_the_ship_record_does_not_confirm_is_not_collected(self):
        """The wait ended, but only a fresh GetShipByUserId at the drone's system (not travelling) counts as arrived."""
        drones = [{"markerId": "500", "starSystemId": "99"}, {"markerId": "600", "starSystemId": "6"}]
        for case, after in (("still elsewhere", '<Ship StarSystemId="24" />'),
                            ("still travelling", '<Ship StarSystemId="99" StarSystemArrivalDate="2100-01-01T00:00:00" />'),
                            ("read failed", None)):
            with self.subTest(case=case), \
                    patch.object(Client, "findMiningDrones", return_value=drones), \
                    patch.object(Client, "getShipByUserId",
                                 side_effect=self.ship_reads('<Ship StarSystemId="24" />', after)) as read, \
                    patch.object(Client, "goToStarSystem", return_value="2026-11-20T12:10:00") as goto, \
                    patch.object(Client, "waitForArrival", return_value=True), \
                    patch.object(Client, "collectMiningDrone", return_value=True) as collect, \
                    self.assertLogs(level="INFO") as logs:
                result = self.client.collectMiningDronesWithTravel()
                self.assertEqual(result, 0)
                self.assertEqual(read.call_count, 2)
                goto.assert_called_once_with("99")  # no second GoTo: the ship may still be moving
                collect.assert_not_called()
                self.assertIn("INFO:root:[TestCaptain] Ship is not confirmed at StarSystem 99 for drone 500; not "
                              "collecting, and no more drone travel this run", logs.output)

    def test_an_arrival_the_ship_record_confirms_is_collected(self):
        drones = [{"markerId": "500", "starSystemId": "99"}]
        with patch.object(Client, "findMiningDrones", return_value=drones), \
                patch.object(Client, "getShipByUserId", side_effect=self.ship_reads(
                    '<Ship StarSystemId="24" />',
                    '<Ship StarSystemId="99" StarSystemArrivalDate="2020-01-01T00:00:00" />')) as read, \
                patch.object(Client, "goToStarSystem", return_value="2026-11-20T12:10:00"), \
                patch.object(Client, "waitForArrival", return_value=True), \
                patch.object(Client, "collectMiningDrone", return_value=True) as collect:
            result = self.client.collectMiningDronesWithTravel()
        self.assertEqual(result, 1)
        self.assertEqual(read.call_count, 2)
        collect.assert_called_once_with("500")

    def test_an_unknown_ship_location_neither_travels_nor_collects(self):
        """An unknown location may be a ship in flight: a GoTo would redirect it, and a collect may be refused."""
        drones = [{"markerId": "500", "starSystemId": "24"}, {"markerId": "600", "starSystemId": "6"}]
        for case, ship in (("read failed", None),
                           ("unreadable arrival date", '<Ship StarSystemId="24" StarSystemArrivalDate="soon" />'),
                           ("no star system", '<Ship StarSystemId="0" />')):
            # A stale record that would place the ship at 24 must not be trusted after a failed read.
            self.client.shipByUserId = __import__("xmltodict").parse(
                '<ShipService><GetShipByUserId><Ship StarSystemId="24" /></GetShipByUserId></ShipService>',
                xml_attribs=True)
            with self.subTest(case=case), \
                    patch.object(Client, "findMiningDrones", return_value=drones), \
                    patch.object(Client, "getShipByUserId", side_effect=self.ship_reads(ship)), \
                    patch.object(Client, "goToStarSystem", return_value="2026-11-20T12:10:00") as goto, \
                    patch.object(Client, "waitForArrival", return_value=True), \
                    patch.object(Client, "collectMiningDrone", return_value=True) as collect, \
                    self.assertLogs(level="INFO") as logs:
                self.assertEqual(self.client.collectMiningDronesWithTravel(), 0)
                goto.assert_not_called()
                collect.assert_not_called()
                self.assertIn("INFO:root:[TestCaptain] Ship's star system could not be read; no drone travel or "
                              "collection this run", logs.output)

    def test_failed_arrival_skips_the_collect(self):
        """The ship is still travelling: a collect would be refused, so none is sent."""
        result, goto, collect, output = self.drone_run([{"markerId": "500", "starSystemId": "99"}])
        self.assertEqual(result, 0)
        goto.assert_called_once_with("99")
        collect.assert_not_called()
        self.assertNotIn("attempting collection anyway", "\n".join(output))
        self.assertIn("INFO:root:[TestCaptain] Ship has not arrived at StarSystem 99 for drone 500; not collecting, "
                      "and no more drone travel this run", output)

    def test_failed_arrival_stops_further_drone_travel(self):
        """Another GoTo would redirect the ship in mid-flight: drone travel stops for the run."""
        drones = [{"markerId": "600", "starSystemId": "6"}, {"markerId": "700", "starSystemId": "7"}]
        result, goto, collect, output = self.drone_run(drones, ship='<Ship StarSystemId="5" />')
        self.assertEqual(result, 0)
        self.assertEqual([c.args for c in goto.call_args_list], [("6",)])
        collect.assert_not_called()
        self.assertFalse(any("drone 700" in line for line in output))

    def test_a_travelling_ship_neither_travels_nor_collects(self):
        drones = [{"markerId": "500", "starSystemId": "24"}, {"markerId": "600", "starSystemId": "6"}]
        result, goto, collect, output = self.drone_run(
            drones, ship='<Ship StarSystemId="6" StarSystemArrivalDate="2100-01-01T00:00:00" />', arrived=True)
        self.assertEqual(result, 0)
        goto.assert_not_called()
        collect.assert_not_called()
        self.assertIn("INFO:root:[TestCaptain] Ship is travelling; no drone travel or collection this run", output)

    def test_collect_drone_goto_failure_skips(self):
        """collectMiningDronesWithTravel skips a drone when GoTo fails."""
        drones = [
            {
                "markerId": "500",
                "starSystemId": "99",
                "missionDesignId": "307",
                "missionEventId": "1697",
                "rewardString": "",
                "isRepeatable": False,
            }
        ]
        ship_xml = (
            b'<ShipService><GetShipByUserId><Ship StarSystemId="24" /></GetShipByUserId></ShipService>'
        )
        self.client.shipByUserId = __import__("xmltodict").parse(ship_xml, xml_attribs=True)

        with patch.object(Client, "findMiningDrones", return_value=drones):
            with patch.object(Client, "getShipByUserId"):
                with patch.object(Client, "goToStarSystem", return_value=None):
                    with patch.object(Client, "collectMiningDrone") as mock_collect:
                        result = self.client.collectMiningDronesWithTravel()

        self.assertEqual(result, 0)
        mock_collect.assert_not_called()

    def test_collect_skips_already_collected(self):
        """collectMiningDronesWithTravel skips drones in dronesCollected."""
        drones = [
            {
                "markerId": "500",
                "starSystemId": "24",
                "missionDesignId": "307",
                "missionEventId": "1697",
                "rewardString": "",
                "isRepeatable": False,
            }
        ]
        self.client.dronesCollected = {"500": 1}
        ship_xml = (
            b'<ShipService><GetShipByUserId><Ship StarSystemId="24" /></GetShipByUserId></ShipService>'
        )
        self.client.shipByUserId = __import__("xmltodict").parse(ship_xml, xml_attribs=True)

        with patch.object(Client, "findMiningDrones", return_value=drones):
            with patch.object(Client, "getShipByUserId"):
                with patch.object(Client, "collectMiningDrone") as mock_collect:
                    result = self.client.collectMiningDronesWithTravel()

        self.assertEqual(result, 0)
        mock_collect.assert_not_called()

    def test_collect_multiple_drones(self):
        """collectMiningDronesWithTravel handles multiple drones across star systems."""
        drones = [
            {
                "markerId": "100",
                "starSystemId": "5",
                "missionDesignId": "1",
                "missionEventId": "1",
                "rewardString": "",
                "isRepeatable": False,
            },
            {
                "markerId": "200",
                "starSystemId": "6",
                "missionDesignId": "2",
                "missionEventId": "2",
                "rewardString": "",
                "isRepeatable": False,
            },
        ]
        past_arrival = "2020-01-01T00:00:00"  # already arrived
        reads = self.ship_reads('<Ship StarSystemId="5" />', '<Ship StarSystemId="6" />')  # before, after the trip to 6

        with patch.object(Client, "findMiningDrones", return_value=drones):
            with patch.object(Client, "getShipByUserId", side_effect=reads):
                with patch.object(Client, "goToStarSystem", return_value=past_arrival):
                    with patch.object(Client, "waitForArrival", return_value=True):
                        with patch.object(Client, "collectMiningDrone", return_value=True) as mock_collect:
                            result = self.client.collectMiningDronesWithTravel()

        self.assertEqual(result, 2)
        self.assertEqual(mock_collect.call_count, 2)


UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)


class MarkerLocationHelperTests(unittest.TestCase):
    """The pure helpers that place a marker and the ship (galaxy-marker-location-and-travel-safety)."""

    def test_marker_system_reads_the_star_system_defensively(self):
        from sdk.client import _marker_system

        rows = [
            ({"@StarSystemId": "5"}, "5"),
            ({"@StarSystemId": "05"}, "5"),
            ({"@StarSystemId": "0"}, None),
            ({"@StarSystemId": "abc"}, None),
            ({}, None),
            ({"@StarSystemId": ""}, None),
            ({"@FromStarSystemId": "5", "@NextStarSystemId": "5"}, "5"),
            ({"@FromStarSystemId": "5", "@NextStarSystemId": "6"}, None),
            ({"@FromStarSystemId": "5"}, None),
            ({"@StarSystemId": "5", "@NextStarSystemId": "6"}, None),
            ({"@StarSystemId": "5", "@FromStarSystemId": "6", "@NextStarSystemId": "5"}, None),
            ({"@StarSystemId": "5", "@FromStarSystemId": "5", "@NextStarSystemId": "5"}, "5"),
            ({"@StarSystemId": "5", "@FromStarSystemId": "0"}, "5"),
            ({"@StarSystemId": "5", "@NextStarSystemId": "x"}, None),  # a hop it cannot read: unknown, not ignored
            ({"@StarSystemId": "5", "@FromStarSystemId": "-1"}, None),
            ({"@StarSystemId": "5", "@FromStarSystemId": "", "@NextStarSystemId": "5"}, None),
            ({"@StarSystemId": "5", "@NextStarSystemId": "0"}, "5"),
            ({"@StarSystemId": "5", "@FromStarSystemId": "0", "@NextStarSystemId": "5"}, "5"),
            ({"@DestinationStarSystemId": "5"}, None),
            ({"@StarSystemId": "5", "@DestinationStarSystemId": "9"}, "5"),
            # A present @StarSystemId it cannot read is unknown, like an unreadable hop: agreeing hops do not override
            # it. "0" (no system) is ignored, like a "0" hop, so the hops decide.
            ({"@StarSystemId": "abc", "@FromStarSystemId": "5", "@NextStarSystemId": "5"}, None),
            ({"@StarSystemId": "", "@FromStarSystemId": "5", "@NextStarSystemId": "5"}, None),
            ({"@StarSystemId": "-5", "@FromStarSystemId": "5", "@NextStarSystemId": "5"}, None),
            ({"@StarSystemId": "0", "@FromStarSystemId": "5", "@NextStarSystemId": "5"}, "5"),
            (None, None),
            ("5", None),
        ]
        for marker, expected in rows:
            with self.subTest(marker=marker):
                self.assertEqual(_marker_system(marker), expected)

    def test_ship_position_is_unknown_travelling_or_at_a_system(self):
        from sdk.client import _ship_position

        rows = [
            (None, (None, False)),
            ({}, (None, False)),
            ({"@StarSystemId": "42"}, ("42", False)),
            ({"@StarSystemId": "42", "@StarSystemArrivalDate": ""}, ("42", False)),
            ({"@StarSystemId": "8", "@StarSystemArrivalDate": "2000-01-01T00:00:00"}, ("8", False)),
            # An unreadable arrival is unknown even when it looks like the at-rest placeholder (QA round 2).
            ({"@StarSystemId": "8", "@StarSystemArrivalDate": "2000-01-01Tnoon"}, (None, False)),
            ({"@StarSystemId": "42", "@StarSystemArrivalDate": "2026-11-20T12:00:00"}, ("42", False)),
            ({"@StarSystemId": "77", "@StarSystemArrivalDate": "2026-11-20T12:00:01"}, (None, True)),
            ({"@StarSystemId": "77", "@StarSystemArrivalDate": "2026-11-20T21:00:01+09:00"}, (None, True)),
            ({"@StarSystemId": "77", "@StarSystemArrivalDate": "2026-11-20T20:59:59+09:00"}, ("77", False)),
            ({"@StarSystemId": "42", "@StarSystemArrivalDate": "soon"}, (None, False)),
            ({"@StarSystemId": "0"}, (None, False)),
            ({"@StarSystemId": "abc"}, (None, False)),
        ]
        for ship, expected in rows:
            with self.subTest(ship=ship):
                self.assertEqual(_ship_position(ship, NOW), expected)

    def test_utc_datetime_treats_naive_as_utc_and_converts_aware(self):
        from sdk.client import _utc_datetime

        self.assertEqual(_utc_datetime("2026-11-20T12:02:00"), datetime.datetime(2026, 11, 20, 12, 2, tzinfo=UTC))
        self.assertEqual(_utc_datetime("2026-11-20T21:02:00+09:00"),
                         datetime.datetime(2026, 11, 20, 12, 2, tzinfo=UTC))
        self.assertEqual(_utc_datetime("2026-11-20T12:02:00Z"), datetime.datetime(2026, 11, 20, 12, 2, tzinfo=UTC))
        converted = _utc_datetime("2026-11-20T21:02:00+09:00")
        self.assertIsNotNone(converted)
        self.assertEqual(converted.utcoffset() if converted else None, datetime.timedelta(0))
        for garbage in ("not-a-date", "", None, 42, b"2026-11-20T12:02:00"):
            with self.subTest(garbage=garbage):
                self.assertIsNone(_utc_datetime(garbage))

    def test_a_naive_server_date_is_utc_whatever_the_os_zone(self):
        """TZ2: a naive date is UTC on a UTC-5 and a UTC+9 OS zone too, not the host's local time (os_zone)."""
        from sdk.client import _ship_position, _utc_datetime

        for _, zone in HOST_ZONES:
            with self.subTest(zone=zone), os_zone(zone):
                self.assertEqual(_utc_datetime("2026-11-20T12:02:00"),
                                 datetime.datetime(2026, 11, 20, 12, 2, tzinfo=UTC))
                self.assertEqual(_utc_datetime("2026-11-20T21:02:00+09:00"),
                                 datetime.datetime(2026, 11, 20, 12, 2, tzinfo=UTC))
                travelling = {"@StarSystemId": "77", "@StarSystemArrivalDate": "2026-11-20T12:00:01"}
                arrived = {"@StarSystemId": "42", "@StarSystemArrivalDate": "2026-11-20T12:00:00"}
                self.assertEqual(_ship_position(travelling, NOW), (None, True))
                self.assertEqual(_ship_position(arrived, NOW), ("42", False))


def marker_listing_xml(star=(), user=()):
    """A marker listing reply. ``star``: (id, extra attributes); ``user``: id or (id, collected)."""
    stars = "".join(f'<StarSystemMarker StarSystemMarkerId="{marker_id}" {extra} />' for marker_id, extra in star)
    users = "".join(
        f'<UserMarker StarSystemMarkerId="{u[0]}" IsCollected="{u[1]}" />' if isinstance(u, tuple)
        else f'<UserMarker StarSystemMarkerId="{u}" IsCollected="false" />' for u in user)
    return (f"<GalaxyService><ListStarSystemMarkersAndUserMarkers><StarSystemMarkers>{stars}</StarSystemMarkers>"
            f"<UserMarkers>{users}</UserMarkers></ListStarSystemMarkersAndUserMarkers></GalaxyService>")


def ship_xml(star_system_id, arrival=None):
    arrival_attr = f' StarSystemArrivalDate="{arrival}"' if arrival else ""
    return (f'<ShipService><GetShipByUserId><Ship ShipId="800" StarSystemId="{star_system_id}"{arrival_attr} />'
            "</GetShipByUserId></ShipService>")


def reply(text, ok=True):
    response = MagicMock(text=text, content=text.encode())
    response.__bool__.return_value = ok
    return response


class AccountMarkerCollectionTests(unittest.TestCase):
    """collectAvailableMarkers over the real listing, ship read and collectMiningDrone; only ``request`` is mocked."""

    def setUp(self):
        device = Device(language="en")
        device.key = "00000000-0000-0000-0000-000000000000"
        self.client = Client(device=device)
        self.client.accessToken = "test-access-token"
        self.client.info = {"@Name": "TestCaptain", "@Id": "123"}
        self.client.user = MagicMock(id="123", isAuthorized=True)
        self.client.settings = {"checksum_key": "5343", "savy_checksum": "Savvy!s0d@"}
        self.client.dronesCollected = {}
        self.listing = marker_listing_xml()
        self.ship = reply(ship_xml("5"))
        self.client.request = MagicMock(side_effect=self._reply)

    def _reply(self, url, method="GET", *args, **kwargs):
        if "/ListStarSystemMarkersAndUserMarkers" in url:
            return reply(self.listing)
        if "/GetShipByUserId" in url:
            return self.ship
        if "/CollectMarker2" in url:
            return reply("<GalaxyService><CollectMarker2><StarSystemMarker /></CollectMarker2></GalaxyService>")
        raise AssertionError(f"unexpected request {url}")

    def paths(self):
        return [urlsplit(c.args[0]).path for c in self.client.request.call_args_list]

    def collected_ids(self):
        return [parse_qs(urlsplit(c.args[0]).query)["starSystemMarkerId"][0]
                for c in self.client.request.call_args_list if "/CollectMarker2" in c.args[0]]

    def test_collects_only_account_markers_at_the_ships_star_system(self):
        self.listing = marker_listing_xml(star=[("7", 'StarSystemId="5" MarkerType="Event"'),
                                                ("8", 'StarSystemId="6" MarkerType="Event"')], user=["7", "8", "9"])
        with self.assertLogs(level="INFO") as logs:
            result = self.client.collectAvailableMarkers()
        self.assertEqual(result, 1)
        self.assertEqual(self.collected_ids(), ["7"])
        self.assertEqual(logs.output, [
            "INFO:root:[TestCaptain] Collected marker 7",
            "INFO:root:[TestCaptain] Collected 1 galaxy marker(s)",
            "INFO:root:[TestCaptain] Skipped 2 galaxy marker(s) not at the ship's star system 5: 1 at another star "
            "system, 1 with no known star system",
        ])

    def test_five_account_markers_elsewhere_send_nothing_and_log_one_info_line(self):
        """The live loop (668 refusals, 5 per run): five markers elsewhere now send no CollectMarker2 at all."""
        ids = ["9101", "9102", "9103", "9104", "9105"]
        self.listing = marker_listing_xml(star=[(i, 'StarSystemId="77" MarkerType="Event"') for i in ids], user=ids)
        with self.assertLogs(level="DEBUG") as logs:
            result = self.client.collectAvailableMarkers()
        self.assertEqual(result, 0)
        self.assertEqual(self.collected_ids(), [])
        self.assertNotIn("/GalaxyService/CollectMarker2", self.paths())
        self.assertEqual([r.levelname for r in logs.records], ["INFO"])
        self.assertEqual(logs.records[0].getMessage(), "[TestCaptain] Skipped 5 galaxy marker(s) not at the ship's "
                                                       "star system 5: 5 at another star system, 0 with no known "
                                                       "star system")

    def test_no_marker_is_collected_while_the_ship_is_travelling(self):
        self.listing = marker_listing_xml(star=[("7", 'StarSystemId="5"')], user=["7"])
        self.ship = reply(ship_xml("5", arrival="2100-01-01T00:00:00"))
        with self.assertLogs(level="INFO") as logs:
            result = self.client.collectAvailableMarkers()
        self.assertEqual(result, 0)
        self.assertEqual(self.collected_ids(), [])
        self.assertEqual(logs.output, ["INFO:root:[TestCaptain] Skipped 1 galaxy marker(s): the ship is travelling"])

    def test_a_ship_that_has_arrived_collects(self):
        self.listing = marker_listing_xml(star=[("7", 'StarSystemId="5"')], user=["7"])
        self.ship = reply(ship_xml("5", arrival="2000-01-01T00:00:00"))
        with self.assertLogs(level="INFO") as logs:
            self.assertEqual(self.client.collectAvailableMarkers(), 1)
        self.assertEqual(self.collected_ids(), ["7"])
        # QA round 2: nothing was skipped, so there is no "Skipped 0 galaxy marker(s)" summary line.
        self.assertEqual(logs.output, ["INFO:root:[TestCaptain] Collected marker 7",
                                       "INFO:root:[TestCaptain] Collected 1 galaxy marker(s)"])

    def test_a_refused_collect_is_neither_counted_nor_logged_as_collected(self):
        """QA round 2: only a CollectMarker2 the server accepted is logged as "Collected marker"."""
        self.listing = marker_listing_xml(star=[("7", 'StarSystemId="5"')], user=["7"])
        refused = reply('<GalaxyService><CollectMarker2 errorCode="1" errorMessage="You must be at this star system '
                        'to collect your marker." /></GalaxyService>')
        self.client.request = MagicMock(side_effect=lambda url, *a, **k: refused if "/CollectMarker2" in url
                                        else self._reply(url, *a, **k))
        with self.assertNoLogs(level="INFO"):
            self.assertIs(self.client.collectAvailableMarkers(), 0)
        self.assertEqual(self.collected_ids(), ["7"])
        self.assertEqual(self.client.dronesCollected, {})

    def test_the_inventory_cites_the_marker_tests(self):
        """QA round 2: docs/baseline/capability-inventory.json keeps citing the tests this slice added."""
        import json

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "docs", "baseline", "capability-inventory.json"), encoding="utf-8") as fh:
            inventory = json.load(fh)
        entries = {entry["name"]: entry for entry in inventory["client_methods"]}
        expected = {
            "collectAvailableMarkers": {"tests/test_mining_drones.py", "tests/test_fleet_v1_actions.py",
                                        "tests/test_daily_run_offline_e2e.py"},
            "findMiningDrones": {"tests/test_mining_drones.py", "tests/test_fleet_v1_actions.py"},
            "collectMiningDronesWithTravel": {"tests/test_mining_drones.py", "tests/test_fleet_v1_actions.py",
                                              "tests/test_daily_run_offline_e2e.py"},
        }
        for name, cited in expected.items():
            with self.subTest(name=name):
                self.assertEqual(entries[name]["evidence"], "mocked-test")
                self.assertLessEqual(cited, set(entries[name]["tests"]))

    def test_an_unreadable_ship_collects_nothing_and_returns_zero(self):
        self.listing = marker_listing_xml(star=[("7", 'StarSystemId="5"')], user=["7"])
        unreadable = "INFO:root:[TestCaptain] Skipped 1 galaxy marker(s): the ship's star system could not be read"
        for ship in (reply("", ok=False), reply(ship_xml("0")), reply(ship_xml("5", arrival="soon"))):
            with self.subTest(ship=ship.text):
                self.client.request.reset_mock()
                self.ship = ship
                with self.assertLogs(level="INFO") as logs:
                    result = self.client.collectAvailableMarkers()
                self.assertIs(result, 0)
                self.assertEqual(self.collected_ids(), [])
                self.assertEqual(logs.output, [unreadable])
        self.client.getShipByUserId = MagicMock(side_effect=RuntimeError("boom"))
        with self.assertLogs(level="INFO") as logs:
            self.assertIs(self.client.collectAvailableMarkers(), 0)
        self.assertIn(unreadable, logs.output)

    def test_no_candidate_markers_reads_no_ship(self):
        self.listing = marker_listing_xml(star=[("7", 'StarSystemId="5"')], user=[("7", "true")])
        self.assertIs(self.client.collectAvailableMarkers(), 0)
        self.assertEqual(self.paths(), ["/GalaxyService/ListStarSystemMarkersAndUserMarkers"])

    def test_a_collected_star_system_marker_is_skipped_even_if_its_user_marker_is_not(self):
        self.listing = marker_listing_xml(star=[("7", 'StarSystemId="5" IsCollected="true"')], user=["7"])
        self.assertIs(self.client.collectAvailableMarkers(), 0)
        self.assertEqual(self.paths(), ["/GalaxyService/ListStarSystemMarkersAndUserMarkers"])

    def test_an_unreadable_star_system_id_is_not_collected_even_with_agreeing_hops(self):
        """QA round 1: a present but unreadable @StarSystemId made the hops decide, so marker 7 was collected at 5."""
        self.listing = marker_listing_xml(
            star=[("7", 'StarSystemId="abc" FromStarSystemId="5" NextStarSystemId="5"'),
                  ("8", 'FromStarSystemId="5" NextStarSystemId="5"')], user=["7", "8"])
        with self.assertLogs(level="INFO") as logs:
            result = self.client.collectAvailableMarkers()
        self.assertEqual(result, 1)
        self.assertEqual(self.collected_ids(), ["8"])
        self.assertIn("INFO:root:[TestCaptain] Skipped 1 galaxy marker(s) not at the ship's star system 5: 0 at another "
                      "star system, 1 with no known star system", logs.output)


if __name__ == "__main__":
    unittest.main()
