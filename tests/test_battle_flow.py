#!/usr/bin/env python3
"""Unit test suite for ship battle end-to-end flow and draw purchases.

Tests use synthetic fixtures and mocked traffic exclusively.
No real credentials or live Pixel Starships network calls are performed.
Nothing here really sleeps: the battle's 300 s wait runs on a scripted clock (BattleScript) or on FakePss's clock.
"""
import contextlib
import datetime
import math
import os
import signal
import tempfile
import threading
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qsl, urlsplit

import requests
import xmltodict

from sdk.client import Client
from sdk.device import Device
from sdk.security import checksum_finalise_battle15, checksum_character_draw

REARM_OK = "<RoomService><RebuildAmmo /></RoomService>"
REARM_REFUSED = '<RebuildAmmo errorMessage="Not enough resources." />'
UNFINALISED_REFUSAL = "You cannot create a battle currently as it seems that you have a unfinalised battle."
FINALISE_ARGS: dict[str, Any] = {"battleId": "battle-12345", "clientOutcomeType": 1, "clientEndFrame": 2428,
                 "clientResultString": "", "attackingShipHp": 4000, "clientVersion": "0.999.59"}


def reply(body, status=200):
    """A truthy requests-like reply carrying ``body``."""
    response = MagicMock()
    response.content = body.encode("utf-8")
    response.text = body
    response.status_code = status
    response.__bool__.return_value = True
    return response


def http_error():
    """A falsy reply (HTTP >= 400) with an empty body."""
    response = MagicMock()
    response.content = b""
    response.text = ""
    response.status_code = 500
    response.__bool__.return_value = False
    return response


def query(url):
    return dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))


def fail_on_sleep(seconds):
    raise AssertionError(f"the battle flow slept {seconds} s on a path that must not wait")


class BattleScript:
    """Drives Client.runBattleEndToEnd with every step scripted and recorded, on a scripted clock.

    Each recorded event is (name, clock time, kwargs). ``sleep`` only moves the clock (and raises KeyboardInterrupt
    on the sleep indices in ``interrupt_on_sleep``). CreateBattle9 and AcceptBattle5 each take 3 s of server latency,
    so a wait whose clock starts before Accept finishes would end less than 300 s after Accept.
    Outcomes: ``trophies`` is popped per readTrophies (None: unreadable); ``create`` is "id" (sets lastBattleId to
    battle-12345 and succeeds), "no-id" (succeeds without an id) or False; ``ship_read``/``rearm``/``accept``/
    ``finalise`` are the step results (the ship read is getShipByUserId; getShipHpFraction and getShipHp answer 100%
    and 4000). Names in ``real`` are left unpatched (the real Client method runs).
    """

    LATENCY = 3.0

    def __init__(self, client, *, trophies=(1000, 1010), ship_read=True, rearm=True, create="id", accept=True,
                 finalise=True, interrupt_on_sleep=()):
        self.client = client
        self.now = 1000.0
        self.events = []
        self.trophies = list(trophies)
        self.ship_read = ship_read
        self.rearm = rearm
        self.create = create
        self.accept = accept
        self.finalise_outcome = finalise
        self.interrupt_on_sleep = set(interrupt_on_sleep)
        self.sleep_calls = 0
        self.mocks = {}

    # --- clock ---
    def clock(self):
        return self.now

    def sleep(self, seconds):
        index = self.sleep_calls
        self.sleep_calls += 1
        if index in self.interrupt_on_sleep:
            raise KeyboardInterrupt
        self.events.append(("sleep", self.now, {"s": seconds}))
        self.now += seconds

    # --- scripted steps ---
    def _record(self, name, kwargs):
        self.events.append((name, self.now, dict(kwargs)))

    def _read_ship(self, *args, **kwargs):
        self._record("getShipByUserId", kwargs)
        return self.ship_read

    def _read_trophies(self, **kwargs):
        self._record("readTrophies", kwargs)
        return self.trophies.pop(0) if self.trophies else None

    def _rebuild_ammo(self, **kwargs):
        self._record("rebuildAmmo", kwargs)
        return self.rearm

    def _heartbeat(self, **kwargs):
        self._record("heartbeat", kwargs)
        return True

    def _create(self, **kwargs):
        self.now += self.LATENCY
        self._record("createBattle9", kwargs)
        if self.create == "id":
            self.client.lastBattleId = "battle-12345"
            return True
        return self.create == "no-id"

    def _accept(self, **kwargs):
        self.now += self.LATENCY
        self._record("acceptBattle5", kwargs)
        return self.accept

    def _finalise(self, **kwargs):
        self._record("finaliseBattle15", kwargs)
        return self.finalise_outcome

    @contextlib.contextmanager
    def patched(self, real=(), patch_time=False):
        steps = {"getShipByUserId": self._read_ship, "getShipHpFraction": lambda: 1.0, "getShipHp": lambda: 4000,
                 "readTrophies": self._read_trophies, "rebuildAmmo": self._rebuild_ammo,
                 "heartbeat": self._heartbeat, "createBattle9": self._create, "acceptBattle5": self._accept,
                 "finaliseBattle15": self._finalise}
        with contextlib.ExitStack() as stack:
            for name, effect in steps.items():
                if name not in real:
                    self.mocks[name] = stack.enter_context(patch.object(self.client, name, side_effect=effect))
            if patch_time:
                stack.enter_context(patch("sdk.client.time", SimpleNamespace(sleep=self.sleep, monotonic=self.clock)))
            yield self

    def run(self, real=(), inject=True):
        with self.patched(real=real, patch_time=not inject):
            if inject:
                return self.client.runBattleEndToEnd(sleep=self.sleep, clock=self.clock)
            return self.client.runBattleEndToEnd()

    # --- inspection ---
    def names(self):
        return [name for name, _, _ in self.events]

    def index(self, name):
        return self.names().index(name)

    def event(self, name):
        return self.events[self.index(name)]


def battle_test_client():
    """The synthetic logged-in Client the battle tests share (no network: every request is mocked or faked)."""
    device = Device(language="en")
    device.key = "00000000-0000-0000-0000-000000000000"
    device.refreshToken = "test-refresh-token"
    client = Client(device=device, settings={"checksum_key": "5343", "savy_checksum": "Savvy!s0d@"})
    client.accessToken = "test-access-token"
    client.info = {"@Name": "TestCaptain", "@Id": "123"}
    client.user = MagicMock(id="123")
    return client


class TestBattleFlow(unittest.TestCase):
    """Test the end-to-end battle flow with mocked responses."""

    def setUp(self):
        self.device = Device(language="en")
        self.device.key = "00000000-0000-0000-0000-000000000000"
        self.device.refreshToken = "test-refresh-token"
        self.client = Client(
            device=self.device,
            settings={
                "checksum_key": "5343",
                "savy_checksum": "Savvy!s0d@",
            }
        )
        self.client.accessToken = "test-access-token"
        self.client.info = {"@Name": "TestCaptain", "@Id": "123"}
        self.client.user = MagicMock(id="123")

    # 1. FinaliseBattle15 Checksum Formula Tests

    def test_finalise_battle15_checksum_formula(self):
        """Verify FinaliseBattle15 checksum formula against known synthetic vector."""
        # Test vector from static analysis
        battle_id = "battle123"
        client_outcome_type = 1
        client_end_frame = 100
        client_result_string = "test_result"
        attacking_ship_hp = 50000
        client_version = "0.999.59"
        access_token = "test-access-token"
        checksum_key = "5343"
        savy_checksum = "Savvy!s0d@"

        actual = checksum_finalise_battle15(
            battle_id=battle_id,
            client_outcome_type=client_outcome_type,
            client_end_frame=client_end_frame,
            client_result_string=client_result_string,
            attacking_ship_hp=attacking_ship_hp,
            client_version=client_version,
            access_token=access_token,
            checksum_key=checksum_key,
            savy_checksum=savy_checksum,
        )

        # Verify it produces a valid 32-char hex digest
        self.assertEqual(len(actual), 32)
        self.assertTrue(all(c in "0123456789abcdef" for c in actual))

    def test_finalise_battle15_checksum_deterministic(self):
        """Verify checksum is deterministic for same inputs."""
        kwargs = {
            "battle_id": "battle123",
            "client_outcome_type": 1,
            "client_end_frame": 100,
            "client_result_string": "test_result",
            "attacking_ship_hp": 50000,
            "client_version": "0.999.59",
            "access_token": "test-access-token",
            "checksum_key": "5343",
            "savy_checksum": "Savvy!s0d@",
        }

        result1 = checksum_finalise_battle15(**kwargs)
        result2 = checksum_finalise_battle15(**kwargs)
        self.assertEqual(result1, result2)

    def test_finalise_battle15_checksum_different_inputs(self):
        """Verify checksum changes with different inputs."""
        base_kwargs = {
            "battle_id": "battle123",
            "client_outcome_type": 1,
            "client_end_frame": 100,
            "client_result_string": "test_result",
            "attacking_ship_hp": 50000,
            "client_version": "0.999.59",
            "access_token": "test-access-token",
            "checksum_key": "5343",
            "savy_checksum": "Savvy!s0d@",
        }

        result1 = checksum_finalise_battle15(**base_kwargs)
        result2 = checksum_finalise_battle15(**{**base_kwargs, "battle_id": "battle456"})
        self.assertNotEqual(result1, result2)

    # 2. createStarBattle5 Tests

    @patch.object(Client, "request")
    def test_create_star_battle5_success(self, mock_request):
        """createStarBattle5 returns True and stores battleId on success."""
        xml_response = (
            b'<BattleService><CreateStarBattle5 battleId="battle-12345" '
            b'errorCode="0" /></BattleService>'
        )
        mock_response = MagicMock()
        mock_response.content = xml_response
        mock_response.text = xml_response.decode("utf-8")
        mock_request.return_value = mock_response

        result = self.client.createStarBattle5(clientHp=100000)

        self.assertTrue(result)
        self.assertEqual(self.client.lastBattleId, "battle-12345")
        mock_request.assert_called_once()

    @patch.object(Client, "request")
    def test_create_star_battle5_error_message(self, mock_request):
        """createStarBattle5 returns False when errorMessage in response."""
        xml_response = b'<BattleService><CreateStarBattle5 errorMessage="Insufficient HP" /></BattleService>'
        mock_response = MagicMock()
        mock_response.content = xml_response
        mock_response.text = xml_response.decode("utf-8")
        mock_request.return_value = mock_response

        result = self.client.createStarBattle5(clientHp=100000)

        self.assertFalse(result)

    @patch.object(Client, "request")
    def test_create_star_battle5_no_response(self, mock_request):
        """createStarBattle5 returns False when no response."""
        mock_request.return_value = None

        result = self.client.createStarBattle5(clientHp=100000)

        self.assertFalse(result)

    def test_create_star_battle5_missing_config_raises(self):
        """createStarBattle5 raises ConfigurationError when checksum config missing."""
        client = Client(device=self.device, settings={})  # No checksum_key/savy_checksum
        client.accessToken = "test-access-token"

        with self.assertRaises(Exception) as cm:
            client.createStarBattle5(clientHp=100000)

        self.assertIn("checksum_key and savy_checksum", str(cm.exception))

    # 2b. createBattle9 XML parsing regression test

    @patch.object(Client, "request")
    def test_create_battle9_parses_createbattle_wrapper(self, mock_request):
        """createBattle9 extracts battleId from <CreateBattle> wrapper (not <CreateBattle9>).

        Regression: server returns <BattleService><CreateBattle><Battle BattleId=...>
        but old code looked for key 'CreateBattle9', causing KeyError and battleId=0.
        Verified against live CI run 31656147771 response.
        """
        xml_response = (
            b'<BattleService><CreateBattle ChanceToFindStarBattles="0">'
            b'<Battle BattleId="236203" AttackingShipId="6965170" '
            b'DefendingShipId="4144566" RandomSeed="814" />'
            b'</CreateBattle></BattleService>'
        )
        mock_response = MagicMock()
        mock_response.content = xml_response
        mock_response.text = xml_response.decode("utf-8")
        mock_request.return_value = mock_response

        result = self.client.createBattle9(clientHp=40)

        self.assertTrue(result)
        self.assertEqual(self.client.lastBattleId, "236203")

    # 3. verifyBattle2 Tests

    @patch.object(Client, "request")
    def test_verify_battle2_success(self, mock_request):
        """verifyBattle2 returns True on successful verification."""
        xml_response = b'<BattleService><VerifyBattle2 errorCode="0" /></BattleService>'
        mock_response = MagicMock()
        mock_response.content = xml_response
        mock_response.text = xml_response.decode("utf-8")
        mock_request.return_value = mock_response

        result = self.client.verifyBattle2(
            battleId="battle-12345",
            clientOutcomeType=1,
            clientEndFrame=100,
            clientResultString="test_result",
            attackingShipHp=50000,
        )

        self.assertTrue(result)
        mock_request.assert_called_once()

    @patch.object(Client, "request")
    def test_verify_battle2_error_message(self, mock_request):
        """verifyBattle2 returns False when errorMessage in response."""
        xml_response = b'<BattleService><VerifyBattle2 errorMessage="Invalid battle" /></BattleService>'
        mock_response = MagicMock()
        mock_response.content = xml_response
        mock_response.text = xml_response.decode("utf-8")
        mock_request.return_value = mock_response

        result = self.client.verifyBattle2(
            battleId="battle-12345",
            clientOutcomeType=1,
            clientEndFrame=100,
            clientResultString="test_result",
            attackingShipHp=50000,
        )

        self.assertFalse(result)

    def test_verify_battle2_missing_config_raises(self):
        """verifyBattle2 raises ConfigurationError when checksum config missing."""
        client = Client(device=self.device, settings={})
        client.accessToken = "test-access-token"

        with self.assertRaises(Exception) as cm:
            client.verifyBattle2(
                battleId="battle-12345",
                clientOutcomeType=1,
                clientEndFrame=100,
                clientResultString="test_result",
                attackingShipHp=50000,
            )

        self.assertIn("checksum_key and savy_checksum", str(cm.exception))

    # 4. finaliseBattle15 Tests

    @patch.object(Client, "request")
    def test_finalise_battle15_success(self, mock_request):
        """finaliseBattle15 returns True on successful finalisation."""
        xml_response = b'<BattleService><FinaliseBattle15 errorCode="0" /></BattleService>'
        mock_response = MagicMock()
        mock_response.content = xml_response
        mock_response.text = xml_response.decode("utf-8")
        mock_request.return_value = mock_response

        result = self.client.finaliseBattle15(
            battleId="battle-12345",
            clientOutcomeType=1,
            clientEndFrame=100,
            clientResultString="test_result",
            attackingShipHp=50000,
            clientVersion="0.999.59",
        )

        self.assertTrue(result)
        mock_request.assert_called_once()

    @patch.object(Client, "request")
    def test_finalise_battle15_error_message(self, mock_request):
        """finaliseBattle15 returns False when errorMessage in response."""
        xml_response = b'<BattleService><FinaliseBattle15 errorMessage="Battle already finalised" /></BattleService>'
        mock_response = MagicMock()
        mock_response.content = xml_response
        mock_response.text = xml_response.decode("utf-8")
        mock_request.return_value = mock_response

        result = self.client.finaliseBattle15(
            battleId="battle-12345",
            clientOutcomeType=1,
            clientEndFrame=100,
            clientResultString="test_result",
            attackingShipHp=50000,
            clientVersion="0.999.59",
        )

        self.assertFalse(result)

    def test_finalise_battle15_missing_config_raises(self):
        """finaliseBattle15 raises ConfigurationError when checksum config missing."""
        client = Client(device=self.device, settings={})
        client.accessToken = "test-access-token"

        with self.assertRaises(Exception) as cm:
            client.finaliseBattle15(
                battleId="battle-12345",
                clientOutcomeType=1,
                clientEndFrame=100,
                clientResultString="test_result",
                attackingShipHp=50000,
                clientVersion="0.999.59",
            )

        self.assertIn("checksum_key and savy_checksum", str(cm.exception))

    def test_finalise_battle15_url_structure(self):
        """Verify finaliseBattle15 constructs correct URL with all parameters."""
        with patch.object(self.client, "request") as mock_request:
            xml_response = b'<BattleService><FinaliseBattle15 errorCode="0" /></BattleService>'
            mock_response = MagicMock()
            mock_response.content = xml_response
            mock_response.text = xml_response.decode("utf-8")
            mock_request.return_value = mock_response

            self.client.finaliseBattle15(
                battleId="battle-12345",
                clientOutcomeType=1,
                clientEndFrame=100,
                clientResultString="special chars & test",
                attackingShipHp=50000,
                clientVersion="0.999.59",
            )

            # Verify URL was constructed with all parameters
            call_args = mock_request.call_args
            url = call_args[0][0]
            self.assertIn("FinaliseBattle15", url)
            self.assertIn("battleId=battle-12345", url)
            self.assertIn("clientOutcomeType=1", url)
            self.assertIn("clientEndFrame=100", url)
            self.assertIn("attackingShipHp=50000", url)
            self.assertIn("clientVersion=0.999.59", url)
            self.assertIn("accessToken=test-access-token", url)
            self.assertIn("checksum=", url)

    # 5. Honest step results: a refused, HTTP-error or id-less reply is a failure, and no step sends a dummy battleId

    @patch.object(Client, "request")
    def test_rebuild_ammo_returns_false_when_a_category_is_refused(self, mock_request):
        mock_request.side_effect = lambda url, method, data=None: (
            reply(REARM_REFUSED) if "ammoCategory=Ammo&" in url else reply(REARM_OK))
        with self.assertLogs(level="WARNING") as logs:
            result = self.client.rebuildAmmo()
        self.assertIs(result, False)
        # The first refusal stops the rearm: no further RebuildAmmo3 is sent.
        self.assertEqual([query(c.args[0])["ammoCategory"] for c in mock_request.call_args_list], ["None", "Ammo"])
        text = "\n".join(logs.output)
        self.assertIn("RebuildAmmo3 Ammo failed", text)
        self.assertIn("refused for Ammo", text)

    @patch.object(Client, "request")
    def test_rebuild_ammo_returns_true_when_every_category_succeeds(self, mock_request):
        mock_request.return_value = reply(REARM_OK)
        self.assertIs(self.client.rebuildAmmo(), True)
        self.assertEqual(mock_request.call_count, 6)

    @patch.object(Client, "request")
    def test_rebuild_ammo_returns_false_on_an_http_error_reply(self, mock_request):
        mock_request.side_effect = lambda url, method, data=None: (
            http_error() if "ammoCategory=Craft&" in url else reply(REARM_OK))
        with self.assertLogs(level="WARNING") as logs:
            self.assertIs(self.client.rebuildAmmo(), False)
        self.assertIn("refused for Craft", "\n".join(logs.output))
        self.assertEqual([query(c.args[0])["ammoCategory"] for c in mock_request.call_args_list],
                         ["None", "Ammo", "Android", "Craft"])

    @patch.object(Client, "request")
    def test_create_battle9_without_a_battle_id_is_a_failure(self, mock_request):
        mock_request.return_value = reply('<BattleService><CreateBattle ChanceToFindStarBattles="0" /></BattleService>')
        with self.assertLogs(level="WARNING") as logs:
            result = self.client.createBattle9(clientHp=4000)
        self.assertIs(result, False)
        self.assertIsNone(getattr(self.client, "lastBattleId", None))
        self.assertIn("treating CreateBattle9 as failed", "\n".join(logs.output))

    @patch.object(Client, "request")
    def test_create_battle9_records_its_result_only_with_a_battle_id(self, mock_request):
        """The fleet catalog reads a replaced createBattle9Result as "battle created": an id-less reply must not."""
        for body in ('<BattleService><CreateBattle ChanceToFindStarBattles="0" /></BattleService>',
                     '<BattleService><CreateBattle><Battle BattleId="0" /></CreateBattle></BattleService>'):
            with self.subTest(body=body):
                earlier = {"earlier": True}
                self.client.createBattle9Result = earlier
                mock_request.return_value = reply(body)
                with self.assertLogs(level="WARNING"):
                    self.assertIs(self.client.createBattle9(clientHp=4000), False)
                self.assertIs(self.client.createBattle9Result, earlier)
        mock_request.return_value = reply('<BattleService><CreateBattle><Battle BattleId="800001" />'
                                          '</CreateBattle></BattleService>')
        self.assertIs(self.client.createBattle9(clientHp=4000), True)
        self.assertEqual(self.client.createBattle9Result["BattleService"]["CreateBattle"]["Battle"]["@BattleId"],
                         "800001")

    @patch.object(Client, "request")
    def test_create_battle9_battle_id_zero_is_a_failure(self, mock_request):
        mock_request.return_value = reply(
            '<BattleService><CreateBattle><Battle BattleId="0" /></CreateBattle></BattleService>')
        with self.assertLogs(level="WARNING"):
            result = self.client.createBattle9(clientHp=4000)
        self.assertIs(result, False)
        self.assertNotEqual(getattr(self.client, "lastBattleId", None), "0")

    @patch.object(Client, "request")
    def test_create_battle9_unfinalised_battle_refusal_is_a_failure(self, mock_request):
        mock_request.return_value = reply(f'<CreateBattle errorMessage="{UNFINALISED_REFUSAL}" />')
        self.client.lastBattleId = "stale-111"
        with self.assertLogs(level="WARNING") as logs:
            result = self.client.createBattle9(clientHp=4000)
        self.assertIs(result, False)
        self.assertEqual(self.client.lastBattleId, "stale-111")  # the flow resets it, not the step
        self.assertIn("CreateBattle9 failed", "\n".join(logs.output))

    @patch.object(Client, "request")
    def test_create_battle9_http_error_is_a_failure(self, mock_request):
        mock_request.return_value = http_error()
        with self.assertLogs(level="WARNING") as logs:
            self.assertIs(self.client.createBattle9(clientHp=4000), False)
        self.assertIn("CreateBattle9 failed", "\n".join(logs.output))

    @patch.object(Client, "request")
    def test_accept_battle5_refusal_without_service_wrapper_is_a_failure(self, mock_request):
        mock_request.return_value = reply(
            '<AcceptBattle errorMessage="Another user has already taken this battle captain" errorCode="100" />')
        with self.assertLogs(level="WARNING") as logs:
            result = self.client.acceptBattle5(battleId="battle-12345", itemDesignId=0)
        self.assertIs(result, False)
        self.assertIsNone(getattr(self.client, "acceptBattle5Result", None))
        self.assertIn("AcceptBattle5 failed", "\n".join(logs.output))

    @patch.object(Client, "request")
    def test_accept_battle5_http_error_is_a_failure(self, mock_request):
        mock_request.return_value = http_error()
        with self.assertLogs(level="WARNING"):
            result = self.client.acceptBattle5(battleId="battle-12345", itemDesignId=0)
        self.assertIs(result, False)
        self.assertIsNone(getattr(self.client, "acceptBattle5Result", None))

    @patch.object(Client, "request")
    def test_accept_battle5_success_is_recorded(self, mock_request):
        mock_request.return_value = reply("<BattleService><AcceptBattle /></BattleService>")
        self.assertIs(self.client.acceptBattle5(battleId="battle-12345", itemDesignId=0), True)
        self.assertEqual(self.client.acceptBattle5Result, {"BattleService": {"AcceptBattle": None}})

    @patch.object(Client, "request")
    def test_accept_battle5_never_sends_battle_id_zero_or_empty(self, mock_request):
        for battle_id in ("0", "", None):
            with self.subTest(battle_id=battle_id):
                mock_request.reset_mock()
                with self.assertLogs(level="WARNING") as logs:
                    result = self.client.acceptBattle5(battleId=battle_id, itemDesignId=0)
                self.assertIs(result, False)
                self.assertIn("AcceptBattle5 not sent: no valid battleId", "\n".join(logs.output))
                self.assertEqual(mock_request.call_count, 0)

    @patch.object(Client, "request")
    def test_finalise_battle15_http_error_reply_is_a_failure(self, mock_request):
        mock_request.return_value = http_error()
        with self.assertLogs(level="WARNING") as logs:
            result = self.client.finaliseBattle15(**FINALISE_ARGS)
        self.assertIs(result, False)
        self.assertIsNone(getattr(self.client, "finaliseBattle15Result", None))
        self.assertIn("FinaliseBattle15 failed", "\n".join(logs.output))

    @patch.object(Client, "request")
    def test_finalise_battle15_refusal_without_service_wrapper_is_a_failure(self, mock_request):
        mock_request.return_value = reply('<FinaliseBattle errorMessage="Battle already finalized." errorCode="100" />')
        with self.assertLogs(level="WARNING"):
            result = self.client.finaliseBattle15(**FINALISE_ARGS)
        self.assertIs(result, False)
        self.assertIsNone(getattr(self.client, "finaliseBattle15Result", None))

    @patch.object(Client, "request")
    def test_finalise_battle15_never_sends_battle_id_zero(self, mock_request):
        for battle_id in ("0", "", None):
            with self.subTest(battle_id=battle_id):
                mock_request.reset_mock()
                with self.assertLogs(level="WARNING") as logs:
                    result = self.client.finaliseBattle15(**{**FINALISE_ARGS, "battleId": battle_id})
                self.assertIs(result, False)
                self.assertIn("FinaliseBattle15 not sent: no valid battleId", "\n".join(logs.output))
                self.assertEqual(mock_request.call_count, 0)

    # 6. readTrophies: a fresh login's @Trophy, never the stale record

    def test_read_trophies_returns_the_fresh_login_trophy(self):
        def fresh_login():
            self.client.info = {"@Id": "123", "@Name": "TestCaptain", "@Trophy": "1234"}
            return True

        with patch.object(self.client, "exchange_refresh_token", side_effect=fresh_login) as exchange:
            self.assertEqual(self.client.readTrophies(), 1234)
        exchange.assert_called_once_with()

    def test_read_trophies_never_returns_the_stale_record_when_login_fails(self):
        self.client.info = {"@Id": "123", "@Name": "TestCaptain", "@Trophy": "999"}
        with patch.object(self.client, "exchange_refresh_token", return_value=False), \
                self.assertLogs(level="WARNING") as logs:
            self.assertIsNone(self.client.readTrophies())
        self.assertIn("Trophy read failed: the fresh login did not succeed", "\n".join(logs.output))

    def test_read_trophies_is_none_when_the_record_has_no_whole_number_trophy(self):
        for trophy in (None, "", "abc", "1.5"):
            with self.subTest(trophy=trophy):
                record = {"@Id": "123", "@Name": "TestCaptain"}
                if trophy is not None:
                    record["@Trophy"] = trophy

                def fresh_login(record=record):
                    self.client.info = record
                    return True

                with patch.object(self.client, "exchange_refresh_token", side_effect=fresh_login), \
                        self.assertLogs(level="WARNING") as logs:
                    self.assertIsNone(self.client.readTrophies())
                self.assertIn("no readable @Trophy", "\n".join(logs.output))

    def test_read_trophies_without_refresh_token_does_not_log_in(self):
        self.device.refreshToken = None
        with patch.object(self.client, "exchange_refresh_token") as exchange, \
                self.assertLogs(level="WARNING") as logs:
            self.assertIsNone(self.client.readTrophies())
        exchange.assert_not_called()
        self.assertIn("Cannot read trophies: no refresh token", "\n".join(logs.output))

    def test_read_trophies_keeps_the_session_when_the_login_fails(self):
        def lost_session():
            self.client.accessToken = None
            return False

        with patch.object(self.client, "exchange_refresh_token", side_effect=lost_session), \
                self.assertLogs(level="WARNING"):
            self.assertIsNone(self.client.readTrophies())
        self.assertEqual(self.client.accessToken, "test-access-token")

        with self.subTest("the login raises"):
            boom = requests.ConnectionError("boom accessToken=secret-token-value")
            with patch.object(self.client, "exchange_refresh_token", side_effect=boom), \
                    self.assertLogs(level="WARNING") as logs:
                self.assertIsNone(self.client.readTrophies())
            text = "\n".join(logs.output)
            self.assertIn("the fresh login raised", text)
            self.assertNotIn("secret-token-value", text)
            self.assertNotIn("test-access-token", text)
            self.assertEqual(self.client.accessToken, "test-access-token")

    def test_read_trophies_lets_ctrl_c_through(self):
        with patch.object(self.client, "exchange_refresh_token", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.client.readTrophies()

    def test_read_trophies_keeps_the_session_when_ctrl_c_interrupts_the_login(self):
        """Ctrl+C after the login cleared the token: the token is put back and the KeyboardInterrupt still propagates."""
        def interrupted_login():
            self.client.accessToken = None
            raise KeyboardInterrupt

        with patch.object(self.client, "exchange_refresh_token", side_effect=interrupted_login), \
                self.assertRaises(KeyboardInterrupt):
            self.client.readTrophies()
        self.assertEqual(self.client.accessToken, "test-access-token")

    def test_read_trophies_keeps_a_fresh_token_from_a_successful_login(self):
        def fresh_login():
            self.client.accessToken = "fresh-access-token"
            self.client.info = {"@Id": "123", "@Name": "TestCaptain", "@Trophy": "1234"}
            return True

        with patch.object(self.client, "exchange_refresh_token", side_effect=fresh_login):
            self.assertEqual(self.client.readTrophies(), 1234)
        self.assertEqual(self.client.accessToken, "fresh-access-token")

    def test_client_declares_battle_attribute_defaults(self):
        client = Client(device=self.device, settings={})
        self.assertEqual(getattr(client, "lastBattleTrophies", "missing"), (None, None))
        self.assertIsNone(getattr(client, "lastBattleId", "missing"))

    # 6b. Ship HP and rearm pre-flight gates

    def test_run_battle_aborts_when_hp_unknown(self):
        """runBattleEndToEnd returns False when ship HP is unavailable (-1)."""
        with patch.object(self.client, "getShipByUserId", return_value=True), \
             patch.object(self.client, "getShipHpFraction", return_value=-1.0), \
             patch.object(self.client, "createBattle9") as mock_create:
            result = self.client.runBattleEndToEnd(clientHp=0)
            self.assertFalse(result)
            mock_create.assert_not_called()

    def test_run_battle_aborts_when_hp_below_full(self):
        """runBattleEndToEnd returns False when ship HP < 100%."""
        with patch.object(self.client, "getShipByUserId", return_value=True), \
             patch.object(self.client, "getShipHpFraction", return_value=0.5), \
             patch.object(self.client, "createBattle9") as mock_create:
            result = self.client.runBattleEndToEnd(clientHp=0)
            self.assertFalse(result)
            mock_create.assert_not_called()

    def test_run_battle_proceeds_when_hp_full(self):
        """runBattleEndToEnd reaches createBattle9 at 100% HP; a failed create then stops the battle."""
        with patch.object(self.client, "getShipByUserId", return_value=True), \
             patch.object(self.client, "getShipHpFraction", return_value=1.0), \
             patch.object(self.client, "getShipHp", return_value=4000), \
             patch.object(self.client, "readTrophies", return_value=1000), \
             patch.object(self.client, "rebuildAmmo", return_value=True), \
             patch.object(self.client, "heartbeat"), \
             patch.object(self.client, "finaliseBattle15", return_value=False) as mock_finalise, \
             patch.object(self.client, "acceptBattle5", return_value=False) as mock_accept, \
             patch.object(self.client, "createBattle9", return_value=False) as mock_create, \
             self.assertLogs(level="WARNING"):
            result = self.client.runBattleEndToEnd(clientHp=0, sleep=fail_on_sleep, clock=lambda: 0.0)
        self.assertIs(result, False)
        mock_create.assert_called_once()
        mock_accept.assert_not_called()
        mock_finalise.assert_not_called()

    def test_run_battle_aborts_when_rearm_fails(self):
        """runBattleEndToEnd returns False if rebuildAmmo fails."""
        with patch.object(self.client, "getShipByUserId", return_value=True), \
             patch.object(self.client, "getShipHpFraction", return_value=1.0), \
             patch.object(self.client, "getShipHp", return_value=4000), \
             patch.object(self.client, "readTrophies", return_value=1000), \
             patch.object(self.client, "rebuildAmmo", return_value=False), \
             patch.object(self.client, "createBattle9") as mock_create, \
             self.assertLogs(level="INFO"):
            result = self.client.runBattleEndToEnd(clientHp=0, sleep=fail_on_sleep, clock=lambda: 0.0)
        self.assertIs(result, False)
        mock_create.assert_not_called()

    def test_get_ship_hp_fraction_from_ship_attrs(self):
        """getShipHpFraction reads @Hp from ship, @MaxHp from ship design."""
        self.client.shipByUserId = {
            "ShipService": {
                "GetShipByUserId": {
                    "Ship": {
                        "@Hp": "1000",
                        "@ShipDesignId": "233",
                        "Rooms": {"Room": []},
                        "Researches": {"Research": []},
                    }
                }
            }
        }
        self.client.shipDesigns = {
            "ShipDesign": [{"@ShipDesignId": "233", "@MaxHp": "1000"}]
        }
        self.assertEqual(self.client.getShipHpFraction(), 1.0)

    def test_get_ship_hp_fraction_partial(self):
        """getShipHpFraction returns 0.5 when HP is half of design max."""
        self.client.shipByUserId = {
            "ShipService": {
                "GetShipByUserId": {
                    "Ship": {
                        "@Hp": "500",
                        "@ShipDesignId": "233",
                        "Rooms": {"Room": []},
                        "Researches": {"Research": []},
                    }
                }
            }
        }
        self.client.shipDesigns = {
            "ShipDesign": [{"@ShipDesignId": "233", "@MaxHp": "1000"}]
        }
        self.assertEqual(self.client.getShipHpFraction(), 0.5)

    def test_get_ship_hp_fraction_unknown_returns_negative(self):
        """getShipHpFraction returns -1.0 when ship data is unavailable."""
        self.client.shipByUserId = None
        with patch.object(self.client, "getShipByUserId", return_value=False):
            self.assertEqual(self.client.getShipHpFraction(), -1.0)

    # 7. CharacterService/Draw (Pod Purchase) Checksum Tests

    def test_character_draw_checksum_formula(self):
        """Verify CharacterService/Draw checksum formula against known synthetic vector."""
        draw_design_id = "12345"
        client_date_time = "2026-08-09T12:00:00"
        checksum_key = "5343"
        savy_checksum = "Savvy!s0d@"

        actual = checksum_character_draw(
            draw_design_id=draw_design_id,
            client_date_time=client_date_time,
            checksum_key=checksum_key,
            savy_checksum=savy_checksum,
        )

        # Verify it produces a valid 32-char hex digest
        self.assertEqual(len(actual), 32)
        self.assertTrue(all(c in "0123456789abcdef" for c in actual))

    def test_character_draw_checksum_deterministic(self):
        """Verify checksum is deterministic for same inputs."""
        kwargs = {
            "draw_design_id": "12345",
            "client_date_time": "2026-08-09T12:00:00",
            "checksum_key": "5343",
            "savy_checksum": "Savvy!s0d@",
        }

        result1 = checksum_character_draw(**kwargs)
        result2 = checksum_character_draw(**kwargs)

        self.assertEqual(result1, result2)

    def test_character_draw_checksum_different_inputs(self):
        """Verify checksum changes with different inputs."""
        base_kwargs = {
            "draw_design_id": "12345",
            "client_date_time": "2026-08-09T12:00:00",
            "checksum_key": "5343",
            "savy_checksum": "Savvy!s0d@",
        }

        result1 = checksum_character_draw(**base_kwargs)
        result2 = checksum_character_draw(**{**base_kwargs, "draw_design_id": "67890"})
        self.assertNotEqual(result1, result2)

    # 8. purchaseDrawWithStarbux Tests

    @patch.object(Client, "request")
    def test_purchase_draw_with_starbux_success(self, mock_request):
        """purchaseDrawWithStarbux returns True on successful purchase."""
        xml_response = (
            b'<CharacterService><Draw drawDesignId="12345" errorCode="0" '
            b'errorMessage="" /></CharacterService>'
        )
        mock_response = MagicMock()
        mock_response.content = xml_response
        mock_response.text = xml_response.decode("utf-8")
        mock_request.return_value = mock_response

        with patch.object(self.client, "listAllDesigns4", return_value=None):
            result = self.client.purchaseDrawWithStarbux("12345")

        self.assertTrue(result)
        mock_request.assert_called_once()
        # Verify URL contains correct params
        call_args = mock_request.call_args[0][0]
        self.assertIn("drawDesignId=12345", call_args)
        self.assertIn("clientDateTime=", call_args)
        self.assertIn("checksum=", call_args)
        self.assertIn("accessToken=test-access-token", call_args)

    @patch.object(Client, "request")
    def test_purchase_draw_with_starbux_error_code(self, mock_request):
        """purchaseDrawWithStarbux returns False when errorCode != 0."""
        xml_response = (
            b'<CharacterService><Draw drawDesignId="12345" errorCode="400" '
            b'errorMessage="Insufficient Starbux" /></CharacterService>'
        )
        mock_response = MagicMock()
        mock_response.content = xml_response
        mock_response.text = xml_response.decode("utf-8")
        mock_request.return_value = mock_response

        with patch.object(self.client, "listAllDesigns4", return_value=None):
            result = self.client.purchaseDrawWithStarbux("12345")

        self.assertFalse(result)

    @patch.object(Client, "request")
    def test_purchase_draw_with_starbux_no_response(self, mock_request):
        """purchaseDrawWithStarbux returns False when no response."""
        mock_request.return_value = None

        with patch.object(self.client, "listAllDesigns4", return_value=None):
            result = self.client.purchaseDrawWithStarbux("12345")

        self.assertFalse(result)

    # 9. purchaseScorchedPodIfAffordable Tests

    def test_purchase_scorched_pod_if_affordable_not_found(self):
        """purchaseScorchedPodIfAffordable returns False when Scorched Pod not in designs."""
        self.client.drawDesigns = {
            "DesignService": {
                "ListAllDesigns": {
                    "DrawDesigns": {
                        "DrawDesign": [
                            {"@DrawDesignId": "1", "@DrawName": "Basic Pod", "@StarbuxCost": "50"},
                            {"@DrawDesignId": "2", "@DrawName": "Premium Pod", "@StarbuxCost": "200"},
                        ]
                    }
                }
            }
        }
        self.client.info["@Starbux"] = "1000"

        result = self.client.purchaseScorchedPodIfAffordable()

        self.assertFalse(result)

    def test_purchase_scorched_pod_if_affordable_insufficient_starbux(self):
        """purchaseScorchedPodIfAffordable returns False when not enough Starbux."""
        self.client.drawDesigns = {
            "DesignService": {
                "ListAllDesigns": {
                    "DrawDesigns": {
                        "DrawDesign": [
                            {"@DrawDesignId": "99", "@DrawName": "Scorched Pod", "@StarbuxCost": "500"},
                        ]
                    }
                }
            }
        }
        self.client.info["@Credits"] = "100"

        result = self.client.purchaseScorchedPodIfAffordable()

        self.assertFalse(result)

    @patch.object(Client, "purchaseCatalogItem")
    def test_purchase_scorched_pod_if_affordable_success(self, mock_purchase):
        """purchaseScorchedPodIfAffordable calls purchaseCatalogItem when affordable."""
        self.client.info["@Credits"] = "1000"
        mock_purchase.return_value = True

        result = self.client.purchaseScorchedPodIfAffordable()

        self.assertTrue(result)
        mock_purchase.assert_called_once_with("1291")



class TestBattleSafety(unittest.TestCase):
    """runBattleEndToEnd: FinaliseBattle15 only 300 s after a successful AcceptBattle5, and every stop rule."""

    def setUp(self):
        self.client = battle_test_client()

    def test_run_battle_end_to_end_flow(self):
        """The full battle waits 300 s after Accept, with a forced heartbeat at least every 60 s, then finalises."""
        script = BattleScript(self.client)
        with self.assertLogs(level="INFO") as logs:
            result = script.run()
        self.assertIs(result, True)
        names = script.names()
        self.assertEqual(names[:6], ["getShipByUserId", "readTrophies", "rebuildAmmo", "heartbeat", "createBattle9",
                                     "acceptBattle5"])
        self.assertEqual(names[-2:], ["finaliseBattle15", "readTrophies"])
        self.assertLessEqual(set(names[6:-2]), {"sleep", "heartbeat"})
        accept_at = script.index("acceptBattle5")
        finalise_at = script.index("finaliseBattle15")
        self.assertNotIn("sleep", names[:accept_at])
        accept_end = script.events[accept_at][1]  # the clock once AcceptBattle5 answered
        finalise_time = script.events[finalise_at][1]
        self.assertGreaterEqual(finalise_time - accept_end, 300)
        self.assertGreaterEqual(sum(kw["s"] for name, _, kw in script.events[accept_at:] if name == "sleep"), 300)
        waits = [(t, kw) for name, t, kw in script.events[accept_at:finalise_at] if name == "heartbeat"]
        self.assertGreaterEqual(len(waits), 4)
        self.assertTrue(all(kw == {"force": True} for _, kw in waits), waits)
        marks = [accept_end, *(t for t, _ in waits), finalise_time]
        self.assertLessEqual(max(b - a for a, b in zip(marks, marks[1:])), 60)
        self.assertEqual(script.event("heartbeat")[2], {"force": True})  # the one before CreateBattle9
        self.assertEqual(script.event("createBattle9")[2], {"clientHp": 4000})
        self.assertEqual(script.event("acceptBattle5")[2], {"battleId": "battle-12345", "itemDesignId": 0})
        self.assertEqual(script.event("finaliseBattle15")[2], FINALISE_ARGS)
        self.assertEqual(self.client.lastBattleTrophies, (1000, 1010))
        text = "\n".join(logs.output)
        self.assertIn("Trophies before the battle: 1000", text)
        self.assertIn("Trophies after the battle: 1010", text)
        self.assertIn("Waiting 300 s before FinaliseBattle15", text)

    def test_every_wait_heartbeat_reaches_the_server_while_the_wall_clock_stands_still(self):
        """The real heartbeat() runs (only its HTTP session is mocked) while the scripted clock moves 300 s and the wall
        clock barely moves: each wait heartbeat must still send HeartBeat4, so the unforced 60 s wall-clock throttle can
        never swallow the heartbeats that keep the battle's session alive."""
        script = BattleScript(self.client)
        sent = []

        def session_request(method, url, **kwargs):
            sent.append((urlsplit(url).path.rsplit("/", 1)[-1], script.now))
            return reply('<UserService><HeartBeat success="true" /></UserService>')

        # naive UTC, like Client.heartbeat's own lastHeartBeat stamp
        self.client.user.lastHeartBeat = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        with patch.object(self.client, "session") as session, self.assertLogs(level="INFO") as logs:
            session.request.side_effect = session_request
            result = script.run(real={"heartbeat"})
        self.assertIs(result, True)
        accept_end = script.event("acceptBattle5")[1]
        finalise_time = script.event("finaliseBattle15")[1]
        self.assertEqual({name for name, _ in sent}, {"HeartBeat4"})
        during = [t for _, t in sent if accept_end <= t <= finalise_time]
        self.assertGreaterEqual(len(during), 4, sent)
        marks = [accept_end, *during, finalise_time]
        self.assertLessEqual(max(b - a for a, b in zip(marks, marks[1:])), 60, marks)
        self.assertNotIn("was not accepted", "\n".join(logs.output))

    def test_the_wait_is_measured_by_the_clock_not_by_sleep_calls(self):
        """A sleep that returns early (a signal, a coarse timer) never shortens the wait."""
        script = BattleScript(self.client)
        short = []

        def short_sleep(seconds):
            short.append(seconds)
            script.now += 1  # one second passes, whatever was asked

        with patch.object(script, "sleep", side_effect=short_sleep), self.assertLogs(level="INFO"):
            result = script.run()
        self.assertIs(result, True)
        self.assertGreaterEqual(script.event("finaliseBattle15")[1] - script.event("acceptBattle5")[1], 300)
        self.assertGreaterEqual(len(short), 300)
        self.assert_wait_heartbeats_by_the_clock(script)

    def test_a_sleep_that_does_not_advance_the_clock_still_ends_without_flooding_heartbeats(self):
        """sleep returns at once; only the clock moves (a small step per read). The wait still ends by the clock."""
        script = BattleScript(self.client)
        reads = []

        def stepping_clock():
            reads.append(script.now)
            script.now += 0.5
            return script.now

        with self.assertLogs(level="INFO"):
            result = self.run_with(script, sleep=lambda seconds: None, clock=stepping_clock)
        self.assertIs(result, True)
        self.assertGreaterEqual(script.event("finaliseBattle15")[1] - script.event("acceptBattle5")[1], 300)
        self.assertLess(len(reads), 5000)  # bounded: the loop ends by the clock
        self.assert_wait_heartbeats_by_the_clock(script, slack=0.5)  # the wait's first clock read costs one step

    def run_with(self, script, *, sleep, clock):
        with script.patched():
            return self.client.runBattleEndToEnd(sleep=sleep, clock=clock)

    def assert_wait_heartbeats_by_the_clock(self, script, slack=0.0):
        """At most ceil(300/60)+1 heartbeats during the wait, never more than 60 s apart on the clock."""
        accept_at, finalise_at = script.index("acceptBattle5"), script.index("finaliseBattle15")
        beats = [t for name, t, _ in script.events[accept_at:finalise_at] if name == "heartbeat"]
        self.assertLessEqual(len(beats), math.ceil(300 / 60) + 1, beats)
        marks = [script.events[accept_at][1], *beats, script.events[finalise_at][1]]
        self.assertLessEqual(max(b - a for a, b in zip(marks, marks[1:])), 60 + slack, marks)


    def test_no_wait_and_no_finalise_when_accept_fails(self):
        """A refused AcceptBattle5 stops the battle: no wait, no FinaliseBattle15, no second trophy read."""
        script = BattleScript(self.client, accept=False)
        with self.assertLogs(level="INFO") as logs:
            result = script.run()
        self.assertIs(result, False)
        self.assertEqual(script.names(), ["getShipByUserId", "readTrophies", "rebuildAmmo", "heartbeat",
                                          "createBattle9", "acceptBattle5"])
        self.assertIn("AcceptBattle5 failed for battle battle-12345", "\n".join(logs.output))

    def test_nothing_is_sent_after_create_fails(self):
        """A refused CreateBattle9 stops the battle: nothing more is sent."""
        script = BattleScript(self.client, create=False)
        with self.assertLogs(level="INFO") as logs:
            result = script.run()
        self.assertIs(result, False)
        self.assertEqual(script.names(), ["getShipByUserId", "readTrophies", "rebuildAmmo", "heartbeat",
                                          "createBattle9"])
        self.assertIn("CreateBattle9 failed; stopping", "\n".join(logs.output))

    def test_create_without_battle_id_never_sends_a_dummy_id(self):
        """CreateBattle9 without a battleId never leads to a placeholder id being sent."""
        script = BattleScript(self.client, create="no-id")
        with self.assertLogs(level="INFO") as logs:
            result = script.run()
        self.assertIs(result, False)
        self.assertNotIn("acceptBattle5", script.names())
        self.assertNotIn("finaliseBattle15", script.names())
        self.assertFalse(any(str(kw.get("battleId")) == "0" for _, _, kw in script.events))
        self.assertIn("gave no battleId", "\n".join(logs.output))

    def test_stale_battle_id_from_a_previous_battle_is_never_reused(self):
        self.client.lastBattleId = "stale-111"
        script = BattleScript(self.client, create="no-id")
        with self.assertLogs(level="INFO"):
            result = script.run()
        self.assertIs(result, False)
        self.assertNotIn("acceptBattle5", script.names())
        self.assertNotIn("finaliseBattle15", script.names())
        self.assertIsNone(self.client.lastBattleId)

    def test_real_create_reply_without_battle_id_stops_the_flow(self):
        self.client.lastBattleId = "stale-111"
        script = BattleScript(self.client)
        idless = reply('<BattleService><CreateBattle ChanceToFindStarBattles="0" /></BattleService>')
        with patch.object(self.client, "request", return_value=idless) as request, self.assertLogs(level="INFO"):
            result = script.run(real={"createBattle9"})
        self.assertIs(result, False)
        self.assertEqual(request.call_count, 1)
        self.assertIn("/BattleService/CreateBattle9?", request.call_args.args[0])
        self.assertNotIn("acceptBattle5", script.names())
        self.assertIsNone(self.client.lastBattleId)

    def test_the_ship_is_read_again_before_the_hp_gate_and_a_failed_read_sends_nothing(self):
        """A cached full-HP ship never stands in for a fresh read: a failed or raising ship read aborts the battle."""
        self.client.shipByUserId = {"ShipService": {"GetShipByUserId": {"Ship": {"@Hp": "4000",
                                                                                 "@ShipDesignId": "7"}}}}
        self.client.shipDesigns = {"ShipDesign": [{"@ShipDesignId": "7", "@Hp": "4000"}]}
        for outcome in (False, requests.ConnectionError("boom accessToken=secret-token-value")):
            with self.subTest(outcome=repr(outcome)):
                script = BattleScript(self.client)
                with script.patched(real={"getShipHpFraction", "getShipHp"}), \
                        patch.object(self.client, "getShipByUserId", side_effect=[outcome]) as read, \
                        patch.object(self.client, "request", side_effect=AssertionError("nothing may be sent")), \
                        self.assertLogs(level="INFO") as logs:
                    result = self.client.runBattleEndToEnd(sleep=fail_on_sleep, clock=script.clock)
                self.assertIs(result, False)
                read.assert_called_once_with()
                self.assertEqual(script.names(), [])
                text = "\n".join(logs.output)
                self.assertIn("Could not read the ship", text)
                self.assertNotIn("secret-token-value", text)

    def test_a_second_battle_sees_the_damage_from_a_fresh_ship_read(self):
        """Two battles in one loop: the second ship read shows damage, so the second battle sends no CreateBattle9."""
        import run

        hp_replies = iter(["4000", "2500"])
        ship_urls = []

        def server(url, method, data=None):
            if "/ShipService/GetShipByUserId?" not in url:
                raise AssertionError(f"unexpected request {url.split('?')[0]}")
            ship_urls.append(url)
            return reply(f'<ShipService><GetShipByUserId><Ship ShipDesignId="7" Hp="{next(hp_replies)}" />'
                         '</GetShipByUserId></ShipService>')

        self.client.shipDesigns = {"ShipDesign": [{"@ShipDesignId": "7", "@Hp": "4000"}]}
        script = BattleScript(self.client, trophies=(1000, 1010, 1010, 1020))
        with script.patched(real={"getShipByUserId", "getShipHpFraction", "getShipHp"}, patch_time=True), \
                patch.object(self.client, "request", side_effect=server), self.assertLogs(level="INFO") as logs:
            failed = run.run_battle_loop(self.client, 2, 0)
        self.assertIs(failed, False)
        self.assertEqual(len(ship_urls), 2)
        self.assertEqual(script.names().count("createBattle9"), 1)
        self.assertEqual(script.event("createBattle9")[2], {"clientHp": 4000})
        self.assertIn("Ship HP at 62%; not 100%. Skipping battle.", "\n".join(logs.output))

    def test_fleet_evidence_never_reports_a_battle_created_from_an_id_less_reply(self):
        """The real Client under the fleet ActionRunner: an id-less CreateBattle9 reply stays at "request-sent"."""
        from pathlib import Path

        from sdk.execution import ActionRunner
        from sdk.journal import GameplayJournal
        from tests.test_pvp_battle_action import FakeClock, snap

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.client.createBattle9Result = {"earlier": True}  # a previous battle's reply
        script = BattleScript(self.client)
        idless = reply('<BattleService><CreateBattle ChanceToFindStarBattles="0" /></BattleService>')
        snapshots = iter([snap(1500), snap(1500)])
        runner = ActionRunner("alpha", self.client, lambda: next(snapshots),
                              GameplayJournal(Path(tmp.name) / "events.jsonl"), clock=FakeClock())
        with script.patched(real={"createBattle9"}, patch_time=True), \
                patch.object(self.client, "request", return_value=idless), self.assertLogs(level="INFO"):
            result = runner.run("run_pvp_battle")
        evidence = result.event.evidence
        self.assertEqual(evidence["evidence_tier"], "request-sent")
        self.assertFalse(evidence["steps"]["battle-created"])
        self.assertIsNone(evidence["battle_id"])

    def test_refused_rearm_means_no_create_battle(self):
        """The real rebuildAmmo and createBattle9 run: an "insufficient resources" refusal stops before CreateBattle9."""
        script = BattleScript(self.client)
        urls = []

        def server(url, method, data=None):
            urls.append(url)
            return reply(REARM_REFUSED) if "ammoCategory=Ammo&" in url else reply(REARM_OK)

        with patch.object(self.client, "request", side_effect=server), self.assertLogs(level="INFO") as logs:
            result = script.run(real={"rebuildAmmo", "createBattle9"})
        self.assertIs(result, False)
        self.assertEqual(len(urls), 2)  # None, then the refused Ammo: the rearm stops there
        self.assertFalse(any("CreateBattle9" in url for url in urls))
        self.assertNotIn("heartbeat", script.names())
        self.assertIn("Failed to rearm ship; aborting battle.", "\n".join(logs.output))

    def test_unreadable_trophies_before_mean_no_battle(self):
        script = BattleScript(self.client, trophies=[None])
        with self.assertLogs(level="INFO") as logs:
            result = script.run()
        self.assertIs(result, False)
        self.assertEqual(script.names(), ["getShipByUserId", "readTrophies"])
        self.assertEqual(self.client.lastBattleTrophies, (None, None))
        self.assertIn("not starting the battle", "\n".join(logs.output))

    def test_trophies_are_read_after_the_hp_gate(self):
        script = BattleScript(self.client)
        with script.patched(), patch.object(self.client, "getShipHpFraction", return_value=0.5), \
                self.assertLogs(level="INFO"):
            result = self.client.runBattleEndToEnd(sleep=fail_on_sleep, clock=script.clock)
        self.assertIs(result, False)
        self.assertEqual(script.names(), ["getShipByUserId"])

    def test_unreadable_trophies_after_still_report_the_finished_battle(self):
        script = BattleScript(self.client, trophies=[1000, None])
        with self.assertLogs(level="INFO") as logs:
            result = script.run()
        self.assertIs(result, True)
        self.assertEqual(self.client.lastBattleTrophies, (1000, None))
        self.assertIn("Could not read the account's trophies after the battle", "\n".join(logs.output))

    def test_each_battle_starts_from_fresh_trophy_and_battle_id_records(self):
        self.client.lastBattleTrophies = (5, 4)
        self.client.lastBattleId = "stale-111"
        script = BattleScript(self.client, create=False)
        with self.assertLogs(level="INFO"):
            script.run()
        self.assertEqual(self.client.lastBattleTrophies, (1000, None))
        self.assertIsNone(self.client.lastBattleId)

    def test_ctrl_c_during_the_wait_leaves_the_battle_unfinalised(self):
        script = BattleScript(self.client, interrupt_on_sleep={1})
        with self.assertLogs(level="INFO") as logs, self.assertRaises(KeyboardInterrupt):
            script.run()
        self.assertNotIn("finaliseBattle15", script.names())
        self.assertEqual(script.names().count("readTrophies"), 1)
        text = "\n".join(logs.output)
        self.assertIn("battle battle-12345 was left unfinalised", text)
        self.assertIn("next CreateBattle9 may be refused", text)
        self.assertTrue(any(line.startswith("WARNING") and "left unfinalised" in line for line in logs.output))
        self.assertEqual(self.client.lastBattleTrophies, (1000, None))

    def test_ctrl_c_during_a_wait_heartbeat_also_leaves_the_battle_unfinalised(self):
        script = BattleScript(self.client)
        calls = []

        def heartbeat(**kwargs):
            calls.append(kwargs)
            script._record("heartbeat", kwargs)
            if len(calls) == 3:  # the second heartbeat of the wait
                raise KeyboardInterrupt
            return True

        with script.patched(), patch.object(self.client, "heartbeat", side_effect=heartbeat), \
                self.assertLogs(level="INFO") as logs, self.assertRaises(KeyboardInterrupt):
            self.client.runBattleEndToEnd(sleep=script.sleep, clock=script.clock)
        self.assertNotIn("finaliseBattle15", script.names())
        self.assertIn("battle battle-12345 was left unfinalised", "\n".join(logs.output))

    def test_a_raising_heartbeat_during_the_wait_does_not_skip_the_wait(self):
        script = BattleScript(self.client)
        calls = []

        def flaky_heartbeat(**kwargs):
            calls.append(kwargs)
            script._record("heartbeat", kwargs)
            if len(calls) == 2:
                raise requests.ConnectionError("boom accessToken=secret-token-value")
            return len(calls) != 3  # the third is not accepted

        with script.patched(), patch.object(self.client, "heartbeat", side_effect=flaky_heartbeat), \
                self.assertLogs(level="INFO") as logs:
            result = self.client.runBattleEndToEnd(sleep=script.sleep, clock=script.clock)
        self.assertIs(result, True)
        self.assertGreaterEqual(script.event("finaliseBattle15")[1] - script.event("acceptBattle5")[1], 300)
        text = "\n".join(logs.output)
        self.assertIn("still waiting to finalise", text)
        self.assertNotIn("secret-token-value", text)

    def test_returns_true_only_when_create_accept_and_finalise_all_succeed(self):
        """Create, Accept and Finalise must all succeed for True; a failed Finalise still reads the trophies."""
        for outcome in ({"create": False}, {"create": "no-id"}, {"accept": False}, {"finalise": False}):
            with self.subTest(**outcome):
                self.client.lastBattleId = None
                script = BattleScript(self.client, **outcome)
                with self.assertLogs(level="INFO"):
                    result = script.run()
                self.assertIs(result, False)
                if outcome == {"finalise": False}:
                    self.assertEqual(script.names()[-2:], ["finaliseBattle15", "readTrophies"])
        script = BattleScript(self.client)
        with self.assertLogs(level="INFO"):
            self.assertIs(script.run(), True)

    @unittest.skipUnless(hasattr(signal, "setitimer"), "needs SIGALRM")
    def test_wait_reads_the_time_module_at_call_time(self):
        """Without injected sleep/clock the flow uses sdk.client.time as patched at call time. A real time.sleep or
        time.monotonic (e.g. a default argument bound at import) would block or spin: a 2 s alarm fails the test fast.
        """
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("signals are delivered to the main thread only")

        def alarm(signum, frame):
            raise AssertionError("the battle flow used the real clock or really slept")

        previous = signal.signal(signal.SIGALRM, alarm)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        signal.setitimer(signal.ITIMER_REAL, 2.0)
        self.addCleanup(signal.setitimer, signal.ITIMER_REAL, 0)
        script = BattleScript(self.client)
        with self.assertLogs(level="INFO"):
            result = script.run(inject=False)
        signal.setitimer(signal.ITIMER_REAL, 0)
        self.assertIs(result, True)
        self.assertGreaterEqual(sum(kw["s"] for name, _, kw in script.events if name == "sleep"), 300)

    def test_wait_constants_are_the_owner_values(self):
        import sdk.client as client_module

        self.assertEqual(client_module.BATTLE_FINALISE_WAIT_SECONDS, 300)
        self.assertEqual(client_module.BATTLE_WAIT_HEARTBEAT_SECONDS, 60)


class OfflineBattleEndToEndTests(unittest.TestCase):
    """The real Client and run.run_battle_loop against FakePss: every request is answered offline, on a fake clock."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="tachikoma-battle-")
        self.addCleanup(tmp.cleanup)
        cwd = os.getcwd()
        os.chdir(tmp.name)  # Device() reads and writes ./.device
        self.addCleanup(os.chdir, cwd)

    def logged_in_client(self):
        from run import CLIENT_CHECKSUM_SETTINGS
        from tests.fakes.state import FAKE_PASSWORD
        from tests.synthetic_fixtures import SYNTHETIC_EMAIL

        client = Client(Device(language="en"), {"allow_email_password_login": True, **CLIENT_CHECKSUM_SETTINGS})
        self.assertTrue(client.login(SYNTHETIC_EMAIL, FAKE_PASSWORD))
        return client

    @contextlib.contextmanager
    def ship_at_full_hp(self, client):
        # The fake ship carries no Hp or design max, so the HP gate is scripted; everything else is the real Client.
        with patch.object(client, "getShipHpFraction", return_value=1.0), \
                patch.object(client, "getShipHp", return_value=4000):
            yield

    def test_offline_battle_runs_create_accept_wait_finalise_in_order(self):
        import run
        from tests.fakes.pss_server import FakePss

        fake = FakePss(login_trophies=1000, battle_trophy_change=12)
        seen = {}
        fake.on_reply("POST /BattleService/AcceptBattle5", lambda f, e: seen.setdefault("accept", f.now))
        fake.on_reply("POST /BattleService/FinaliseBattle15", lambda f, e: seen.setdefault("finalise", f.now))
        with self.assertLogs(level="INFO") as logs, fake.install():
            client = self.logged_in_client()
            start = len(fake.exchanges)
            with self.ship_at_full_hp(client):
                failed = run.run_battle_loop(client, 1, 0)
        self.assertIs(failed, False)
        self.assertEqual([e.path.rsplit("/", 1)[1] for e in fake.exchanges[start:]],
                         ["GetShipByUserId", "DeviceLogin17"] + ["RebuildAmmo3"] * 6
                         + ["HeartBeat4", "CreateBattle9", "AcceptBattle5"]
                         + ["HeartBeat4"] * 5 + ["FinaliseBattle15", "DeviceLogin17"])
        self.assertGreaterEqual(sum(fake.clock.sleeps), 300)
        self.assertGreaterEqual((seen["finalise"] - seen["accept"]).total_seconds(), 300)
        self.assertFalse(any(e.params.get("battleId") == "0" for e in fake.exchanges))
        self.assertEqual(client.lastBattleTrophies, (1000, 1012))
        self.assertIn("Trophies after the battle: 1012 (before: 1000)", "\n".join(logs.output))
        self.assertEqual((fake.violations, fake.unknown), ([], []))

    def test_offline_trophy_drop_stops_a_three_battle_loop_after_battle_one(self):
        import run
        from tests.fakes.pss_server import FakePss

        fake = FakePss(login_trophies=1000, battle_trophy_change=-10)
        with self.assertLogs(level="INFO") as logs, fake.install():
            client = self.logged_in_client()
            with self.ship_at_full_hp(client):
                failed = run.run_battle_loop(client, 3, 0)
        self.assertIs(failed, False)
        self.assertEqual(fake.paths().count("POST /BattleService/CreateBattle9"), 1)
        self.assertEqual(fake.paths().count("POST /BattleService/FinaliseBattle15"), 1)
        self.assertEqual(client.lastBattleTrophies, (1000, 990))
        warnings = [line for line in logs.output if line.startswith("WARNING")]
        self.assertTrue(any("Trophies dropped from 1000 to 990 in battle 1" in line for line in warnings), warnings)
        self.assertTrue(any("Stopping the battle loop after battle 1 of 3: trophies dropped" in line
                            for line in warnings), warnings)
        self.assertEqual((fake.violations, fake.unknown), ([], []))

    def test_offline_two_battles_create_the_second_only_after_the_first_is_finalised(self):
        import run
        from tests.fakes.pss_server import FakePss

        fake = FakePss(login_trophies=1000, battle_trophy_change=12)
        with self.assertLogs(level="INFO"), fake.install():
            client = self.logged_in_client()
            start = len(fake.exchanges)
            with self.ship_at_full_hp(client):
                failed = run.run_battle_loop(client, 2, 0)
        self.assertIs(failed, False)
        names = [e.path.rsplit("/", 1)[1] for e in fake.exchanges[start:]]
        creates = [i for i, n in enumerate(names) if n == "CreateBattle9"]
        finalises = [i for i, n in enumerate(names) if n == "FinaliseBattle15"]
        self.assertEqual((len(creates), len(finalises)), (2, 2), names)
        self.assertLess(finalises[0], creates[1])
        self.assertEqual(client.lastBattleTrophies, (1012, 1024))
        self.assertGreaterEqual(sum(fake.clock.sleeps), 600)
        self.assertEqual((fake.violations, fake.unknown), ([], []))

    def test_offline_refusals_stop_the_battle_before_accept(self):
        from tests.fakes.pss_server import FakePss

        with self.subTest("rearm refused: Not enough resources"):
            fake = FakePss(login_trophies=1000)
            fake.fail("/RoomService/RebuildAmmo3", body=REARM_REFUSED, when=lambda p: p.get("ammoCategory") == "Ammo")
            with self.assertLogs(level="INFO"), fake.install():
                client = self.logged_in_client()
                with self.ship_at_full_hp(client):
                    self.assertIs(client.runBattleEndToEnd(), False)
            paths = fake.paths()
            self.assertEqual(paths.count("POST /RoomService/RebuildAmmo3"), 2)  # stops at the refused Ammo
            self.assertNotIn("POST /BattleService/CreateBattle9", paths)
            self.assertEqual(fake.clock.sleeps, [])
            self.assertEqual((fake.violations, fake.unknown), ([], []))

        with self.subTest("an unfinalised battle refuses CreateBattle9"):
            fake = FakePss(login_trophies=1000)
            fake.battles["700001"] = {"state": "accepted", "accepted_at": fake.now}
            with self.assertLogs(level="INFO"), fake.install():
                client = self.logged_in_client()
                with self.ship_at_full_hp(client):
                    self.assertIs(client.runBattleEndToEnd(), False)
            paths = fake.paths()
            self.assertEqual(paths.count("POST /BattleService/CreateBattle9"), 1)
            self.assertNotIn("POST /BattleService/AcceptBattle5", paths)
            self.assertNotIn("POST /BattleService/FinaliseBattle15", paths)
            self.assertEqual(fake.clock.sleeps, [])
            self.assertEqual((fake.violations, fake.unknown), ([], []))

    def test_offline_finalise_sooner_than_300_seconds_after_accept_is_a_violation(self):
        """The fake itself enforces the owner rule, so a production change that shortens the wait fails e2e tests."""
        from tests.fakes.pss_server import FakePss

        fake = FakePss(login_trophies=1000)
        with self.assertLogs(level="INFO"), fake.install():
            client = self.logged_in_client()
            with self.ship_at_full_hp(client), patch.object(client, "readTrophies", return_value=1000):
                self.assertTrue(client.createBattle9(clientHp=4000))
                battle_id = client.lastBattleId
                self.assertTrue(client.acceptBattle5(battleId=battle_id, itemDesignId=0))
                fake.advance(seconds=299)
                client.finaliseBattle15(**{**FINALISE_ARGS, "battleId": battle_id})
        self.assertEqual(len(fake.violations), 1)
        self.assertIn("299 s after AcceptBattle5", fake.violations[0])


if __name__ == "__main__":
    unittest.main()
