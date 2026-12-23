from __future__ import annotations

import urllib.parse
import re
import time
import datetime
import xmltodict
import requests
import random
import logging
import hashlib
import math
from email.utils import parsedate_to_datetime
from itertools import accumulate
from typing import NamedTuple
from xml.parsers.expat import ExpatError
from requests.adapters import HTTPAdapter
from urllib3.util import Retry
from ratelimit import limits, sleep_and_retry
from sdk.device import Device
from .security import (
    ChecksumEmailAuthorize,
    checksum_user_email_password_authorize4,
    checksum_device_login17,
)
from .dotnet import DotNet
from .redaction import redact_secrets, safe_log_message  # noqa: F401
from .dropship import BOX as BOX_REWARD, COMMON_CREW as COMMON_CREW_REWARD, Skip as DropshipSkip, plan_mineral_crew, reward_taken
from .execution.training import run_training
from .training.parse import parse_research_family_levels, research_course
from .boost import plan_boost_gauge
from .state.profile_reads import int_or_none, user_record
from .construction import (
    advanced_engineering_level,
    construction_capacity,
    constructions_in_progress,
    needs_ship_read,
    research_candidates,
    research_slots,
    researching_designs,
)


def lowercase_urlencode(params: dict) -> str:
    """URL-encode with lowercase hex digits to match official iOS client.
    
    urllib.parse.urlencode uses uppercase (%3A) but the official client
    sends lowercase (%3a). Server requires exact byte-for-byte match.
    """
    parts = []
    for k, v in params.items():
        k_enc = urllib.parse.quote(k, safe='')
        v_enc = urllib.parse.quote(v, safe='')
        # Force lowercase hex digits
        k_enc = re.sub(r'%([0-9A-F]{2})', lambda m: '%' + m.group(1).lower(), k_enc)
        v_enc = re.sub(r'%([0-9A-F]{2})', lambda m: '%' + m.group(1).lower(), v_enc)
        parts.append(f'{k_enc}={v_enc}')
    return '&'.join(parts)


class ConfigurationError(RuntimeError):
    """Raised when required configuration is missing or invalid."""
    pass


# The element a BuyRoom2 success reply puts its Room under: the live server's reply to the POST (run 43393262041,
# 2026-11-13), then the owner's 2026-10-19 capture.
PLACE_ROOM_REPLY_ELEMENTS = ("BuyRoom", "BuyRoom2")
# No captured ActivateItem3 success exists; the server sometimes names the reply element without the version
# suffix (BuyRoom for BuyRoom2), so both are accepted.
ACTIVATE_ITEM_REPLY_ELEMENTS = ("ActivateItem3", "ActivateItem")
# UpgradeRoom2 replies that mean no further room can be upgraded this run.
SHIP_UPGRADE_REQUIRED = "You need to upgrade your ship first."
ROOM_UPGRADE_BLOCKERS = (
    "You cannot build or upgrade more rooms. Please wait for other constructions to be completed.",
    SHIP_UPGRADE_REQUIRED,
)
PLACE_REPLY_TEXT_LIMIT = 300
PLACE_REPLY_ELEMENT_LIMIT = 12
PLACE_REPLY_MESSAGE_LIMIT = 3
# Owner rule: FinaliseBattle15 is sent only BATTLE_FINALISE_WAIT_SECONDS after a successful AcceptBattle5, with a
# forced HeartBeat4 about every BATTLE_WAIT_HEARTBEAT_SECONDS during that wait (the official client's cadence).
BATTLE_FINALISE_WAIT_SECONDS = 300
BATTLE_WAIT_HEARTBEAT_SECONDS = 60


def place_room_reply(response) -> dict:
    """What ``placeRoom`` keeps of a ``BuyRoom2`` reply, for the journal (SPEC-13): never the raw body.

    The HTTP status, the element names in document order, and the text of attributes whose name says
    error or message (at most three, each cut to ``PLACE_REPLY_TEXT_LIMIT`` characters). The catalog
    leak-scans and redacts that text before it is journaled. A reply that is not XML keeps only its
    status and length.
    """
    summary = {"http_status": getattr(response, "status_code", None), "success_shape": False,
               "elements": [], "messages": [], "parsed": False, "length": None}
    if response is None:
        return summary
    content = getattr(response, "content", None) or b""
    summary["length"] = len(content)
    try:
        parsed = xmltodict.parse(content, xml_attribs=True)
    except Exception:
        return summary
    summary["parsed"] = True

    def walk(node, name):
        if len(summary["elements"]) < PLACE_REPLY_ELEMENT_LIMIT:
            summary["elements"].append(name)
        if isinstance(node, list):
            for item in node:
                walk(item, name)
            return
        if not isinstance(node, dict):
            return
        for key, value in node.items():
            if key.startswith("@"):
                lowered = key.lower()
                if ("error" in lowered or "message" in lowered) and len(summary["messages"]) < PLACE_REPLY_MESSAGE_LIMIT:
                    summary["messages"].append({"attribute": key[1:], "text": str(value)[:PLACE_REPLY_TEXT_LIMIT]})
            elif key == "#text":
                if len(summary["messages"]) < PLACE_REPLY_MESSAGE_LIMIT:
                    summary["messages"].append({"attribute": f"{name} text", "text": str(value)[:PLACE_REPLY_TEXT_LIMIT]})
            else:
                walk(value, key)

    if isinstance(parsed, dict):
        for key, value in parsed.items():
            walk(value, key)
    return summary


def _extract_collection(data, item_key: str) -> list[dict]:
    """Extract and normalize an item collection from raw parsed dict into a list of dicts.

    Supports:
    - Top-level key matching (data[item_key])
    - Nested dict matching (e.g. data["RoomService"]["ListRoomDesigns"]["RoomDesigns"][item_key])
    - Dict to 1-element list conversion
    - Missing/None/invalid data returning []
    """
    if not isinstance(data, dict):
        return []
    if item_key in data:
        val = data[item_key]
        if isinstance(val, list):
            return [item for item in val if isinstance(item, dict)]
        if isinstance(val, dict):
            return [val]
        return []
    for val in data.values():
        if isinstance(val, dict):
            res = _extract_collection(val, item_key)
            if res:
                return res
    return []


def _has_error_message(node) -> bool:
    """True when any element of a parsed reply carries an errorMessage (attribute or child)."""
    if isinstance(node, list):
        return any(_has_error_message(item) for item in node)
    if not isinstance(node, dict):
        return False
    if "@errorMessage" in node or "errorMessage" in node:
        return True
    return any(_has_error_message(value) for key, value in node.items() if not key.startswith("@"))


# Known live refusals the daily run meets as ordinary outcomes (owner, 2026-11-29, pss5). Each is matched on the exact
# endpoint path and the exact errorMessage text, never on a substring; the boost rule also needs errorCode "100" (the
# owner quoted that code), while the other three accept any errorCode or none (ANY_CODE: only their text was quoted).
# Every other errorMessage reply is still an error.
DAILY_REWARD_ALREADY_COLLECTED = "daily_reward_already_collected"
BOOST_AMOUNT_TOO_LOW = "boost_amount_too_low"
FREE_STARBUX_REFUSED = "free_starbux_refused"
MARKER_NOT_AT_STAR_SYSTEM = "marker_not_at_star_system"
ANY_CODE = object()  # an ExpectedRefusal.error_code that matches any @errorCode, or none


class ExpectedRefusal(NamedTuple):
    name: str
    paths: frozenset[str]  # exact URL paths, e.g. "/UserService/AddStarbux2"
    error_code: object  # exact @errorCode string, or ANY_CODE (any @errorCode, or none)
    message: str  # exact @errorMessage (no strip, no case-fold)


EXPECTED_REFUSALS = (
    ExpectedRefusal(DAILY_REWARD_ALREADY_COLLECTED, frozenset({"/UserService/CollectDailyReward2"}), ANY_CODE,
                    "You already collected this reward."),
    ExpectedRefusal(BOOST_AMOUNT_TOO_LOW, frozenset({"/ResearchService/SpeedUpResearchUsingBoostGauge",
                                                     "/RoomService/SpeedUpRoomConstructionUsingBoostGauge",
                                                     "/ShipService/SpeedUpShipConstructionUsingBoostGauge"}),
                    "100", "Boost amount has to be at least 5 minutes."),
    ExpectedRefusal(FREE_STARBUX_REFUSED, frozenset({"/UserService/AddStarbux2"}), ANY_CODE, "An error occurred."),
    # CollectMarker2 for a marker in another star system (or while the ship travels): both senders, collectMiningDrone
    # and collectMarker2, post to this one path.
    ExpectedRefusal(MARKER_NOT_AT_STAR_SYSTEM, frozenset({"/GalaxyService/CollectMarker2"}), ANY_CODE,
                    "You must be at this star system to collect your marker."),
)
# The login values logged with an expected refusal (values only: never a token, an id, a name or an email).
LOGIN_VALUES_AT_REFUSAL = ("@DailyRewardStatus", "@FreeStarbuxReceivedToday", "@BoostAmount")


def _error_attributes(node) -> dict | None:
    """The attributes of the first element (document order, depth first) carrying an @errorMessage, or None."""
    if isinstance(node, list):
        for item in node:
            found = _error_attributes(item)
            if found is not None:
                return found
        return None
    if not isinstance(node, dict):
        return None
    if "@errorMessage" in node:
        return node
    for key, value in node.items():
        if not key.startswith("@"):
            found = _error_attributes(value)
            if found is not None:
                return found
    return None


def expected_refusal(url, body) -> ExpectedRefusal | None:
    """The known benign refusal ``body`` is for ``url``'s endpoint, or None. Never raises."""
    try:
        path = urllib.parse.urlsplit(url).path if isinstance(url, str) else None
        rules = [rule for rule in EXPECTED_REFUSALS if path in rule.paths]
        if not rules or not isinstance(body, (str, bytes)) or not body:
            return None
        if ("errorMessage" if isinstance(body, str) else b"errorMessage") not in body:
            return None  # a success reply: nothing to parse
        attrs = _error_attributes(xmltodict.parse(body, xml_attribs=True))
    except Exception:
        return None
    if attrs is None:
        return None
    return next((rule for rule in rules if attrs.get("@errorMessage") == rule.message
                 and (rule.error_code is ANY_CODE or attrs.get("@errorCode") == rule.error_code)), None)


def _parse_reply(response) -> dict | None:
    """The parsed XML of a reply that did not fail, or None.

    None for: a falsy response (HTTP >= 400), empty or non-bytes/str content, a body that is not XML,
    or an errorMessage anywhere in the reply (service root, method element or deeper).
    """
    if not response:
        return None
    content = getattr(response, "content", None)
    if not content or not isinstance(content, (bytes, str)):
        return None
    try:
        parsed = xmltodict.parse(content, xml_attribs=True)
    except ExpatError:
        return None
    if _has_error_message(parsed):
        return None
    return parsed


def _reply_element(parsed, service: str, elements: tuple[str, ...]) -> dict | None:
    """``parsed[service][element]`` for the first of ``elements`` present, as a mapping, or None.

    An empty element (``<AddTraining/>``) is ``{}``: present, so a success. A missing service root, a missing
    element, a repeated element (list) or a text-only element is None. Callers test ``is None``, not truthiness.
    """
    root = parsed.get(service) if isinstance(parsed, dict) else None
    if not isinstance(root, dict):
        return None
    for element in elements:
        if element in root:
            node = root[element]
            if node is None:
                return {}
            return node if isinstance(node, dict) else None
    return None


def _game_id(value) -> str | None:
    """A server id as the decimal string a request sends, or None for anything but a positive integer.

    Accepts an int or a string of ASCII digits. Refuses None, bools, zero, negatives, floats and other text.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.isascii() and value.isdigit():
        number = int(value)
    else:
        return None
    return str(number) if number > 0 else None


def _marker_collected(marker: dict) -> bool:
    """Whether a star system or user marker's ``@IsCollected`` flag says it was already collected."""
    return str(marker.get("@IsCollected", "false")).lower() == "true"


def _utc_datetime(text) -> datetime.datetime | None:
    """A server date as an aware UTC datetime, or None when it is not an ISO date string.

    A naive date is read as UTC (every server date is UTC); an aware one is converted to UTC.
    """
    if not isinstance(text, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _marker_system(star_marker) -> str | None:
    """The star system a StarSystemMarker is at, as a request id, or None when that is not known for sure.

    No live ListStarSystemMarkersAndUserMarkers reply has been captured (galaxy-live-capture must confirm the attribute
    names), so the location is read defensively. ``@StarSystemId`` (the fake's attribute) wins when every readable
    ``@FromStarSystemId``/``@NextStarSystemId`` hop agrees with it; without it, both hops must be present and equal (the
    game client's PSSystemMarker model, and a ship at rest, carry From == Next). A hop that disagrees means the marker
    is moving: None. An absent or "0" attribute (``@StarSystemId`` or a hop) is ignored; one that is present but
    unreadable (empty, negative, text) makes the location unknown: None, whatever the others say.
    ``@DestinationStarSystemId`` names where a moving marker is going, not where it is: never used.
    """
    if not isinstance(star_marker, dict):
        return None
    here = None
    hops = []
    for key in ("@StarSystemId", "@FromStarSystemId", "@NextStarSystemId"):
        if key not in star_marker or star_marker[key] == "0":
            continue
        system = _game_id(star_marker[key])
        if system is None:
            return None
        if key == "@StarSystemId":
            here = system
        else:
            hops.append(system)
    if here is not None:
        return here if all(hop == here for hop in hops) else None
    if len(hops) == 2 and hops[0] == hops[1]:
        return hops[0]
    return None


def _ship_position(ship, now: datetime.datetime) -> tuple[str | None, bool]:
    """Where a GetShipByUserId ``Ship`` record is: ``(star system, travelling)``.

    ``(None, True)``: travelling (``@StarSystemArrivalDate`` is later than ``now``, an aware UTC datetime).
    ``(id, False)``: at that star system (no arrival date, or one at or before ``now``; a ship at rest carries an old
    placeholder such as 2000-01-01). ``(None, False)``: unknown (no record, no positive ``@StarSystemId``, or an arrival
    date that cannot be read).
    """
    if not isinstance(ship, dict):
        return None, False
    arrival_text = ship.get("@StarSystemArrivalDate")
    if arrival_text:
        arrival = _utc_datetime(arrival_text)
        if arrival is None:
            return None, False
        if arrival > now:
            return None, True
    return _game_id(ship.get("@StarSystemId")), False


def _owned_marker_ids(galaxy) -> list[str]:
    """The ``@StarSystemMarkerId`` of every uncollected UserMarker (the account's own markers), in listing order."""
    return [marker["@StarSystemMarkerId"] for marker in _extract_collection(galaxy, "UserMarker")
            if not _marker_collected(marker) and marker.get("@StarSystemMarkerId")]


def _star_markers_by_id(galaxy) -> dict[str, dict]:
    """Every StarSystemMarker by its exact ``@StarSystemMarkerId`` string (the id is sent back exactly as listed)."""
    return {marker["@StarSystemMarkerId"]: marker for marker in _extract_collection(galaxy, "StarSystemMarker")
            if marker.get("@StarSystemMarkerId")}


DEFAULT_TIMEOUT = 5  # seconds
ONE_MINUTE = 60
MAX_CALLS_PER_MINUTE = 30
DEVICE_LOGIN_COOLDOWN_SECONDS = 60
MAX_DEVICE_LOGIN_COOLDOWN_SECONDS = 120


def _device_login_throttled(reply) -> bool:
    """Recognize the service's XML throttle, not a bad password or a transport failure."""
    if not isinstance(reply, dict):
        return False
    service = reply.get("UserService")
    login = service.get("UserLogin") if isinstance(service, dict) else reply.get("UserLogin")
    message = login.get("@errorMessage") if isinstance(login, dict) else None
    return isinstance(message, str) and message.strip().casefold().startswith("too many requests")


def _device_login_cooldown(headers) -> int:
    """Allow a longer server-requested wait, never a shorter one."""
    value = headers.get("Retry-After", "").strip()
    try:
        seconds = int(value)
    except ValueError:
        if not value:
            return DEVICE_LOGIN_COOLDOWN_SECONDS
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=datetime.timezone.utc)
            seconds = math.ceil((retry_at - datetime.datetime.now(datetime.timezone.utc)).total_seconds())
        except (ValueError, OverflowError):
            return DEVICE_LOGIN_COOLDOWN_SECONDS
    return max(DEVICE_LOGIN_COOLDOWN_SECONDS, seconds)


@sleep_and_retry
@limits(calls=MAX_CALLS_PER_MINUTE, period=ONE_MINUTE)
class TimeoutHTTPAdapter(HTTPAdapter):
    def __init__(self, *args, **kwargs):
        self.timeout = DEFAULT_TIMEOUT
        if "timeout" in kwargs:
            self.timeout = kwargs["timeout"]
            del kwargs["timeout"]
        super().__init__(*args, **kwargs)

    def send(self, request, **kwargs):
        timeout = kwargs.get("timeout")
        if timeout is None:
            kwargs["timeout"] = self.timeout
        return super().send(request, **kwargs)


class User(object):
    id = 0
    name = None
    isAuthorized = False
    clientDateTime = 0
    lastHeartBeat = datetime.datetime.utcnow()

    def __init__(self, id, name, lastHeartBeat, isAuthorized):
        self.id = id
        self.name = name
        self.lastHeartBeat = lastHeartBeat
        self.isAuthorized = True if isAuthorized else False


class Client(object):
    # device data
    device = Device

    # configuration
    salt = "5343"
    headers = {
        "Accept": "*/*",
        "Accept-Encoding": "deflate, gzip",
        "User-Agent": "UnityPlayer/6000.0.77f1 (UnityWebRequest/1.0, libcurl/8.10.1-DEV)",
        "X-Unity-Version": "6000.0.77f1",
    }
    # Use the actual base url and implement handling for different services
    baseUrl = "https://api.pixelstarships.com"

    # runtime data
    accessToken = None
    checksum = None
    freeStarbuxToday = 0
    freeStarbuxMax = 10
    freeStarbuxTodayTimestamp = 0
    dailyReward = 0
    dailyRewardTimestamp = 0
    rssCollected = 0
    rssCollectedTimestamp = 0
    mineralTotal = 0
    gasTotal = 0
    mineralIncrease = 0

    # Gas cost tables for crew upgrades, indexed by the crew member's current level.
    CREW_GAS_COSTS = [
        0,
        0,
        17,
        33,
        65,
        130,
        325,
        650,
        1300,
        3200,
        6500,
        9700,
        13000,
        19500,
        26000,
        35700,
        43800,
        52000,
        61700,
        71500,
        84500,
        104000,
        117000,
        130000,
        156000,
        175000,
        201000,
        227000,
        253000,
        279000,
        312000,
        351000,
        383000,
        422000,
        468000,
        507000,
        552000,
        604000,
        650000,
        715000,
    ]
    LEGENDARY_CREW_GAS_COSTS = [
        0,
        130000,
        162500,
        195000,
        227500,
        260000,
        292500,
        325000,
        357500,
        390000,
        422500,
        455000,
        487500,
        520000,
        552500,
        585000,
        617500,
        650000,
        682500,
        715000,
        747500,
        780000,
        812500,
        845000,
        877500,
        910000,
        942000,
        975000,
        1007500,
        1040000,
        1072500,
        1105000,
        1137500,
        1170000,
        1202500,
        1235000,
        1267500,
        1300000,
        1332500,
        1365000,
    ]
    gasIncrease = 0
    dronesCollected = {}
    dailyRewardArgument = 0
    credits = 0
    max_room_upgrades = False
    # Stops for the life of this Client instance (assignment makes an instance attribute, never a shared one).
    boostGaugeRefused = False  # set on a boost errorCode 100 refusal: speedUpBoostGauge tries nothing more
    freeStarbuxRefused = False  # set on the AddStarbux2 "An error occurred." refusal: no more free-starbux grabs
    upgradeShipReply = None  # the sanitized summary of the last UpgradeShip reply
    lastBattleId: str | None = None  # the battleId the last CreateBattle9 gave; runBattleEndToEnd resets it before each battle
    # (trophies before, trophies after) the last runBattleEndToEnd, each None when unread or unreadable
    lastBattleTrophies: tuple[int | None, int | None] = (None, None)
    training_journal = None  # where manageTraining journals (None: an in-memory journal for the run)
    training_account_alias = "legacy"  # the account alias manageTraining's journal events carry
    info = {"@Name": ""}
    user: User

    # tcp session, backoff timer, and rate limiter
    retry_strategy = Retry(
        total=10,
        backoff_factor=1,
        status_forcelist=[500, 502, 503, 504, 520],
        allowed_methods=["GET", "POST"],
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)

    def __init__(self, device, settings=None):
        self.device = device
        self.settings = settings or {}
        self._device_login_cooldown_available = False

    @sleep_and_retry
    @limits(calls=MAX_CALLS_PER_MINUTE, period=ONE_MINUTE)
    def request(self, url, method, data=None):
        r = self.session.request(method, url, headers=self.headers, data=data)

        if "errorMessage" in r.text:
            refusal = expected_refusal(url, r.text)
            if refusal is not None:
                self._logExpectedRefusal(url, refusal)
            # "storage is full" is a benign condition, log as warning not error
            elif "storage is full" in r.text.lower():
                logging.warning("[%s] {%s} - storage is full", self.info["@Name"], redact_secrets(url))
            elif "Please upgrade your lab room." not in r.text:
                d = xmltodict.parse(r.content, xml_attribs=True)
                logging.error("[%s] {%s} - {%s}", self.info["@Name"], redact_secrets(url), redact_secrets(str(d)))

        if "Failed to authorize access token" in r.text:
            logging.info(
                "[%s] Attempting to reauthorized access token.", self.info["@Name"]
            )
            self.user.isAuthorized = False
            self.quickReload()
            r = self.session.request(method, url, headers=self.headers, data=data)
            # The retried reply is classified too, so a known refusal still writes its login-values line.
            refusal = expected_refusal(url, r.text)
            if refusal is not None:
                self._logExpectedRefusal(url, refusal)

        return r

    @staticmethod
    def _refusal(url, r, name: str) -> bool:
        """True when ``r`` (a response or None) is the expected refusal ``name`` for ``url``. Never raises."""
        text = getattr(r, "text", None) if r is not None else None
        if not isinstance(text, str) or "errorMessage" not in text:
            return False
        refusal = expected_refusal(url, text)
        return refusal is not None and refusal.name == name

    def _logExpectedRefusal(self, url, refusal: ExpectedRefusal) -> None:
        """One INFO line for a known refusal: the endpoint path (never the query) and the login values behind it."""
        info = self.info if isinstance(self.info, dict) else {}
        values = ", ".join(
            f"{key}={'missing' if info.get(key) is None else redact_secrets(str(info.get(key)))}"
            for key in LOGIN_VALUES_AT_REFUSAL
        )
        logging.info("Expected refusal from %s: %s (login values: %s)", urllib.parse.urlsplit(url).path,
                     refusal.message, values)

    def _call(self, url, method, service: str, elements: tuple[str, ...]) -> tuple[dict | None, dict | None]:
        """Send one request; (parsed reply, ``service``/``elements`` reply element), each None when absent.

        The reply is None for a failed, unparseable or errorMessage reply (``_parse_reply``); the element follows
        ``_reply_element``. Transport errors from ``request`` propagate.
        """
        reply = _parse_reply(self.request(url, method))
        return reply, _reply_element(reply, service, elements)

    def parseUserLoginData(self, r):
        if not r or not r.content:
            logging.error("Failed to login.")
            return False

        try:
            d = xmltodict.parse(r.content, xml_attribs=True)
        except Exception:
            logging.error("Failed to login.")
            return False

        if not isinstance(d, dict):
            logging.error("Failed to login.")
            return False

        user_login = d.get("UserLogin")
        if user_login is None and "UserService" in d and isinstance(d["UserService"], dict):
            user_login = d["UserService"].get("UserLogin")

        if not user_login or not isinstance(user_login, dict):
            logging.error("Failed to login.")
            return False

        user_dict = user_login.get("User")
        if not user_dict or not isinstance(user_dict, dict):
            logging.error("Failed to login.")
            return False

        last_hb_str = user_dict.get("@LastHeartBeatDate")
        if last_hb_str:
            try:
                LastHeartBeat = datetime.datetime.strptime(
                    last_hb_str.split(".")[0],
                    "%Y-%m-%dT%H:%M:%S",
                )
            except ValueError:
                LastHeartBeat = datetime.datetime.now()
        else:
            LastHeartBeat = datetime.datetime.now()

        self.info = user_dict
        if "@Name" not in self.info:
            self.info["@Name"] = ""
        logging.info("[%s] Authenticated...", self.info["@Name"])

        userId = user_login.get("@UserId") or user_dict.get("@Id") or "0"

        if "@Credits" in user_dict:
            try:
                self.credits = int(user_dict["@Credits"])
            except (ValueError, TypeError):
                self.credits = 0

        if "@DailyRewardStatus" in user_dict:
            try:
                self.dailyReward = int(user_dict["@DailyRewardStatus"])
            except (ValueError, TypeError):
                self.dailyReward = 0
        else:
            self.dailyReward = 0

        if not self.device.refreshToken:
            myName = "guest"
        else:
            myName = user_dict.get("@Name", "")

        if "@FreeStarbuxReceivedToday" in user_dict:
            try:
                self.freeStarbuxToday = int(user_dict["@FreeStarbuxReceivedToday"])
            except (ValueError, TypeError):
                pass
        elif "FreeStarbuxReceivedToday" in r.text:
            try:
                self.freeStarbuxToday = int(
                    r.text.split('FreeStarbuxReceivedToday="')[1].split('"')[0]
                )
            except Exception:
                pass

        self.user = User(
            userId,
            myName,
            LastHeartBeat,
            self.device.refreshToken,
        )

        return True

    def getAccessToken(self):
        """Backward-compatible accessor — delegates to create_device_session()."""
        return self.create_device_session()

    def _build_device_login_payload(self):
        """Build the DeviceLogin17 JSON payload for the current device state.
        
        Format matches official iOS client (Unity 6000.0.77f1, build 18054).

        Protocol detail (verified 2026-08-03, 7/7 captures):
        - The full-precision timestamp (with microseconds + Z) is sent in the
          request body ClientDateTime field.
        - The checksum preimage uses the timestamp STRIPPED to seconds
          (no microseconds, no Z suffix).
        """
        checksum_key = self.settings.get("checksum_key") or "5343"
        savy_checksum = self.settings.get("savy_checksum") or "Savvy!s0d@"
        
        # Full precision timestamp for the request body
        client_dt = "{0:%Y-%m-%dT%H:%M:%S.%f}Z".format(DotNet.validDateTime())
        # Stripped to seconds for the checksum preimage
        client_dt_checksum = client_dt.split(".")[0]
        
        self.checksum = checksum_device_login17(
            device_key=self.device.key,
            client_date_time=client_dt_checksum,
            checksum_key=checksum_key,
            savy_checksum=savy_checksum,
        )
        return {
            "DeviceKey": self.device.key,
            "AdvertisingKey": "00000000-0000-0000-0000-000000000000",
            "ClientDateTime": client_dt,
            "IsJailBroken": False,
            "Checksum": self.checksum,
            "DeviceType": 0,  # iOS = 0, Mac = 2 (official iOS client uses 0)
            "Signal": False,
            "LanguageKey": self.device.languageKey or "en",
            "RefreshToken": self.device.refreshToken if self.device.refreshToken else "",
            "UserDeviceInfo": {
                "OsVersion": "iOS 26.5.2",
                "Locale": "en",
                "DeviceName": "iPhone16,2",
                "OSBuild": "0",
                "ClientBuild": "18054",
                "ClientVersion": "0.999.59",
            },
            "AccessToken": "00000000-0000-0000-0000-000000000000",
        }

    @staticmethod
    def _extract_access_token(response):
        """Extract the accessToken attribute value from a DeviceLogin17 response."""
        if (
            (not response or response.status_code != 200)
            or ("accessToken" not in response.text)
        ):
            return None
        return response.text.split('accessToken="')[1].split('"')[0]

    def create_device_session(self) -> bool:
        """Stage 1: Call DeviceLogin17 without a refresh token.

        Establishes an unauthenticated device session and returns an access token.
        If the device already has a refresh token, it is included in the payload
        so DeviceLogin17 creates an authenticated session directly.

        Returns:
            True if the server returned an access token and user data was parsed.
        """
        url = f"{self.baseUrl}/UserService/DeviceLogin17"
        while True:
            r = self.session.post(url, json=self._build_device_login_payload())
            d = xmltodict.parse(r.content, xml_attribs=True) if r else None
            if not _device_login_throttled(d):
                break
            if self._device_login_cooldown_available:
                delay = _device_login_cooldown(r.headers)
                if delay <= MAX_DEVICE_LOGIN_COOLDOWN_SECONDS:
                    self._device_login_cooldown_available = False
                    logging.warning("Device login rate limited; waiting %d seconds before one retry.", delay)
                    time.sleep(delay)
                    continue
            self.accessToken = ""
            logging.error("Device login rate limited; not retrying in this login.")
            return False

        if r:
            token = self._extract_access_token(r)
            if token is None:
                logging.error("{%s}", redact_secrets(str(d)))
                self.accessToken = ""
                return False
            self.accessToken = token

        if not self.parseUserLoginData(r):
            return False

        return True

    def authorize_email_password(self, email: str, password: str) -> bool:
        """Stage 2: Call UserEmailPasswordAuthorize4 to submit email and password.

        Sends the email/password along with the native checksum. On success, the
        server returns a refreshToken which is persisted to the device.

        Requires checksum_key and savy_checksum configuration settings because the
        native IL2CPP checksum depends on runtime-only Configuration values.

        Raises:
            UnsupportedNativeChecksum: If checksum_key or savy_checksum missing.
            ValueError: If called without an existing access token.

        Returns:
            True if the server returned a refreshToken.
        """
        if not self.accessToken:
            raise ValueError("authorize_email_password requires an existing access token")

        checksum_key = self.settings.get("checksum_key") or "5343"
        savy_checksum = self.settings.get("savy_checksum") or "Savvy!s0d@"

        ts = self._client_datetime_utc()
        self.checksum = checksum_user_email_password_authorize4(
            self.device.key,
            email,
            ts,
            self.accessToken,
            checksum_key,
            savy_checksum,
        )

        post_data = lowercase_urlencode({
            "clientDateTime": ts,
            "checksum": self.checksum,
            "deviceKey": self.device.key,
            "email": email,
            "password": password,
            "languageKey": self.device.languageKey or "en",
            "isWeb": "False",
            "accessToken": self.accessToken,
        })
        # Official client sends ALL params in URL query string AND POST body
        url = f"{self.baseUrl}/UserService/UserEmailPasswordAuthorize4?{post_data}"
        r = self.request(url, "POST", data=post_data)

        if r and "errorMessage=" in r.text:
            logging.error(
                "[authorize_email_password] failed: %s",
                redact_secrets(r.text),
            )
            return False

        if r and "refreshToken" not in r.text:
            logging.error(
                "[authorize_email_password] no refreshToken in response: %s",
                redact_secrets(r.text),
            )
            return False

        self.device.refreshTokenAcquire(
            r.text.split('refreshToken="')[1].split('"')[0]
        )
        return True

    def exchange_refresh_token(self) -> bool:
        """Stage 3: Call DeviceLogin17 again with the account refresh token.

        After Stage 2 stored a refresh token, this re-invokes DeviceLogin17 with
        that token to establish a fully authenticated session.

        Returns:
            True if the server returned an access token and user data was parsed.
        """
        self.accessToken = None
        return self.create_device_session()

    def readTrophies(self) -> int | None:
        """The account's current trophies from a fresh login (DeviceLogin17 with the refresh token), or None.

        None when the device has no refresh token (a guest login would replace the account session), when the login
        fails or raises, or when the login User record has no whole-number @Trophy. A failed login never falls back to
        the previous self.info. Each call is one extra DeviceLogin17 and rotates the session token, so each battle of
        runBattleEndToEnd performs two extra logins (trophies before and after). Whenever the login leaves no token
        (a failure, an exception or a KeyboardInterrupt), the previous token is put back so the rest of the run keeps
        its session. KeyboardInterrupt is never caught: it propagates after the token is put back.
        """
        if not getattr(self.device, "refreshToken", None):
            logging.warning("Cannot read trophies: no refresh token (a fresh login would be a guest session).")
            return None
        previous_token = self.accessToken
        try:
            ok = self.exchange_refresh_token()
        except Exception as e:
            logging.warning(f"Trophy read failed: the fresh login raised: {redact_secrets(str(e))}")
            ok = False
        finally:
            if not self.accessToken:
                self.accessToken = previous_token
        if not ok:
            logging.warning("Trophy read failed: the fresh login did not succeed.")
            return None
        value = int_or_none((user_record(self.info) or {}).get("@Trophy"))
        if value is None:
            logging.warning("Trophy read failed: the login record has no readable @Trophy.")
        return value

    @staticmethod
    def _client_datetime_utc() -> str:
        """Return the current UTC time in format: yyyy-MM-ddTHH:mm:ss (no fractional seconds, no Z)."""
        return datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S")

    def quickReload(self):
        self.accessToken = None
        self.create_device_session()

    def login(self, email=None, password=None):
        """Orchestrate the three-stage authentication sequence.

        Stage 1: create_device_session() — DeviceLogin17 → access token
        Stage 2: authorize_email_password() — UserEmailPasswordAuthorize4 → refresh token
        Stage 3: exchange_refresh_token() — DeviceLogin17 with refresh token

        If the device already has a refresh token, Stage 1 establishes a full
        session directly and Stages 2-3 are skipped. If only a device session is
        needed (guest/tutorial), Stage 1 alone suffices.
        """
        self._device_login_cooldown_available = self.settings.get("device_login_cooldown") is True
        try:
            return self._login(email, password)
        finally:
            # A later token reload during a gameplay request must not inherit the login retry.
            self._device_login_cooldown_available = False

    def _login(self, email, password):
        # Stage 1: create device session
        if not self.create_device_session():
            return False

        if not self.accessToken:
            return False

        # Refresh-token path: device already has a valid refresh token, Stage 1
        # completed the full session — no email/password needed.
        if self.device.refreshToken:
            self.getLatestVersion3()
            self.getTodayLiveOps2()  # Populate todayLiveOps for downstream calls
            return True

        # Guest path: no email means a device-only session for the tutorial.
        if not email:
            return True

        if not password:
            raise ValueError("login() received email but no password")

        # Feature gate: email/password login requires explicit enablement
        # (UserEmailPasswordAuthorize4 is static-analysis-derived and unverified)
        if not self.settings.get("allow_email_password_login", False):
            logging.warning("[login] email/password login blocked: allow_email_password_login feature flag disabled")
            return False

        # Stage 2: submit email + password to acquire a refresh token
        if not self.authorize_email_password(email, password):
            return False

        # Stage 3: exchange refresh token for an authenticated session
        if not self.exchange_refresh_token():
            return False

        self.getLatestVersion3()
        self.getTodayLiveOps2()  # Populate todayLiveOps for downstream calls
        return True

    def getLatestVersion3(self):
        url = f"https://api.pixelstarships.com/SettingService/GetLatestVersion3?languageKey={self.device.languageKey}&deviceType=DeviceTypeIPhone"
        r = self.request(url, "GET")
        if r.content:
            self.latestVersion = xmltodict.parse(r.content, xml_attribs=True)

    def _settings(self):
        """GetLatestVersion3's ``Setting`` record, or None (for example an error payload).

        When login left no settings (nothing, or an error payload), they are fetched once more for the
        session, not once per caller.
        """
        setting = self._loadedSettings()
        if setting is None and not getattr(self, "_latestVersionRetried", False):
            self._latestVersionRetried = True
            self.getLatestVersion3()
            setting = self._loadedSettings()
        return setting

    def _loadedSettings(self):
        """The ``Setting`` record already in ``self.latestVersion``, or None."""
        try:
            setting = self.latestVersion["SettingService"]["GetLatestSetting"]["Setting"]
        except (AttributeError, KeyError, TypeError):
            return None
        return setting if isinstance(setting, dict) else None

    def _designVersion(self, key):
        """GetLatestVersion3's ``@<key>`` design version, or None when the settings are unavailable or lack it."""
        return (self._settings() or {}).get(f"@{key}")

    def _fetchDesignList(self, path, versionKey, attribute):
        """GET ``<path>`` at the server's ``versionKey`` design version into ``self.<attribute>``; True on success.

        Only a reply rooted at the path's service (``RoomService`` for ``RoomService/...``) with content is
        stored. An empty root or an error payload (another service's, or this service's ``errorMessage``) is not,
        so callers that load a list only while its attribute is absent fetch it again rather than reuse a bad
        reply.
        """
        version = self._designVersion(versionKey)
        if version is None:
            return False
        url = f"{self.baseUrl}/{path}?languageKey={self.device.languageKey}&designVersion={version}"
        r = self.request(url, "GET")
        if not r or not r.content or "errorMessage=" in r.text:
            return False
        reply = xmltodict.parse(r.content, xml_attribs=True)
        service = path.split("/", 1)[0]
        if not isinstance(reply.get(service), dict):
            logging.error("[%s] %s data not available.", (self.info or {}).get("@Name", ""), service)
            return False
        setattr(self, attribute, reply)
        return True

    def getTodayLiveOps2(self):
        url = f"https://api.pixelstarships.com/LiveOpsService/GetTodayLiveOps2?languageKey={self.device.languageKey}&deviceType=DeviceTypeIPhone"
        r = self.request(url, "GET")
        if r:
            self.todayLiveOps = xmltodict.parse(r.content, xml_attribs=True)

    def listRoomDesigns2(self):
        return self._fetchDesignList("RoomService/ListRoomDesigns2", "RoomDesignVersion", "roomDesigns")

    def listAllTaskDesigns2(self):
        return self._fetchDesignList("TaskService/ListAllTaskDesigns2", "TaskDesignVersion", "allTaskDesigns")

    def listAllTrainingDesigns2(self):
        return self._fetchDesignList("TrainingService/ListAllTrainingDesigns2", "TrainingDesignVersion",
                                     "trainingDesigns")

    def _shipRecord(self):
        """The ``Ship`` record of the last GetShipByUserId reply, or None.

        An empty ``<ShipService/>`` or ``<GetShipByUserId/>`` parses to None rather than a mapping.
        """
        node = getattr(self, "shipByUserId", None)
        for key in ("ShipService", "GetShipByUserId", "Ship"):
            node = node.get(key) if isinstance(node, dict) else None
        return node if isinstance(node, dict) else None

    def getShipByUserId(self, userId=0):
        url = f"https://api.pixelstarships.com/ShipService/GetShipByUserId?userId={userId if userId else self.user.id}&accessToken={self.accessToken}&clientDateTime={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}"
        r = self.request(url, "GET")
        if r:
            self.shipByUserId = xmltodict.parse(r.content, xml_attribs=True)
            ship = self._shipRecord()
            if ship is None:
                logging.error("Ship data not available.")
                return False
            # A new ship can return an empty <Rooms/> or <Researches/>, which parses to
            # None: treat it as no records instead of failing the whole read.
            self.rooms = (ship.get("Rooms") or {}).get("Room") or []
            self.researches = (ship.get("Researches") or {}).get("Research") or []
            return True
        return False

    def _readShipPosition(self) -> tuple[str | None, bool]:
        """A fresh GetShipByUserId read as ``_ship_position``: ``(star system, travelling)``.

        ``(None, False)`` when the read fails or raises: only a successful read is trusted (it guarantees a ship
        record), because a failed one would leave an earlier, possibly stale, record behind.
        """
        try:
            if self.getShipByUserId():
                return _ship_position(self._shipRecord(), datetime.datetime.now(datetime.timezone.utc))
        except Exception as e:
            logging.debug(f"getShipByUserId failed: {redact_secrets(str(e))}")
        return None, False

    def listAchievementsOfAUser(self):
        url = f"https://api.pixelstarships.com/AchievementService/ListAchievementsOfAUser?accessToken={self.accessToken}&clientDateTime={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}"
        r = self.request(url, "GET")
        if r:
            self.achievementsOfAUser = xmltodict.parse(r.content, xml_attribs=True)

    def listImportantMessagesForUser(self):
        url = f"https://api.pixelstarships.com/MessageService/ListImportantMessagesForUser?accessToken={self.accessToken}&clientDateTime={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}"
        r = self.request(url, "GET")
        if r:
            self.importantMessagesForUser = xmltodict.parse(r.content, xml_attribs=True)

    def listUserStarSystems(self):
        url = f"https://api.pixelstarships.com/GalaxyService/ListUserStarSystems?accessToken={self.accessToken}&clientDateTime={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}"
        r = self.request(url, "GET")
        if r:
            self.userStarSystems = xmltodict.parse(r.content, xml_attribs=True)

    def listStarSystemMarkersAndUserMarkers(self):
        url = f"https://api.pixelstarships.com/GalaxyService/ListStarSystemMarkersAndUserMarkers?accessToken={self.accessToken}"
        r = self.request(url, "GET")
        # A failed read (an HTTP error, no content, or an errorMessage payload) drops the previous listing, so
        # callers never collect from a stale one and report the failure rather than an empty listing.
        ok = r and r.content and "errorMessage=" not in r.text
        self.starSystemMarkersAndUserMarkers = xmltodict.parse(r.content, xml_attribs=True) if ok else None

    def _markerListing(self):
        """The ``GalaxyService`` node of the last marker listing, or None when that read failed.

        Its lists sit under a ``ListStarSystemMarkersAndUserMarkers`` node; ``_extract_collection`` finds them
        there or directly under ``GalaxyService``.
        """
        data = getattr(self, "starSystemMarkersAndUserMarkers", None)
        galaxy = data.get("GalaxyService") if isinstance(data, dict) else None
        return galaxy if isinstance(galaxy, dict) else None

    def collectAvailableMarkers(self) -> int:
        """Collect the account's markers that are at the ship's current star system. It never travels.

        A marker is the account's when it is an uncollected UserMarker; its StarSystemMarker (joined by
        ``@StarSystemMarkerId``) says where it is and whether it was collected. Only markers whose star system
        (``_marker_system``) equals the ship's ``@StarSystemId`` (from a fresh GetShipByUserId) are collected: the
        server refuses the rest ("You must be at this star system to collect your marker."). Nothing is collected
        while the ship is travelling, when its location cannot be read, or for a marker whose location is unknown.
        The skipped markers are logged in one INFO line.

        Returns the count of markers collected (0 when there was nothing to collect), or False when the
        markers could not be listed, so a caller can tell a failed read from an empty one.
        """
        if not self.accessToken:
            return False
        try:
            self.listStarSystemMarkersAndUserMarkers()
        except Exception as e:
            logging.error(f"listStarSystemMarkersAndUserMarkers failed: {redact_secrets(str(e))}")
            return False

        galaxy = self._markerListing()
        if galaxy is None:
            return False

        char_name = self.info.get("@Name", "") if isinstance(self.info, dict) else ""
        # UserMarker entries are the account's markers; a collected one (on either list) cannot be collected again.
        star_markers = _star_markers_by_id(galaxy)
        candidates = [(marker_id, _marker_system(star_markers.get(marker_id)))
                      for marker_id in _owned_marker_ids(galaxy)
                      if not _marker_collected(star_markers.get(marker_id) or {})]
        if not candidates:
            return 0

        here, travelling = self._readShipPosition()
        if here is None:
            reason = "the ship is travelling" if travelling else "the ship's star system could not be read"
            logging.info(f"[{char_name}] Skipped {len(candidates)} galaxy marker(s): {reason}")
            return 0

        collected = 0
        for marker_id, star_system in candidates:
            if star_system != here:
                continue
            try:
                if self.collectMiningDrone(marker_id):
                    collected += 1
                    logging.info(f"[{char_name}] Collected marker {marker_id}")
            except Exception as e:
                logging.debug(f"collectMiningDrone({marker_id}) failed: {redact_secrets(str(e))}")
        if collected:
            logging.info(f"[{char_name}] Collected {collected} galaxy marker(s)")
        elsewhere = sum(1 for _, star_system in candidates if star_system is not None and star_system != here)
        unknown = sum(1 for _, star_system in candidates if star_system is None)
        if elsewhere or unknown:
            logging.info(f"[{char_name}] Skipped {elsewhere + unknown} galaxy marker(s) not at the ship's star system "
                         f"{here}: {elsewhere} at another star system, {unknown} with no known star system")
        return collected

    def listTasksOfAUser(self):
        url = f"https://api.pixelstarships.com/TaskService/ListTasksOfAUser?accessToken={self.accessToken}&clientDateTime={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}"
        r = self.request(url, "GET")
        if r:
            self.tasksOfAUser = xmltodict.parse(r.content, xml_attribs=True)

    def listCompletedMissionEvents(self):
        ts = f"{DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}"
        #        ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
        checksum = ChecksumEmailAuthorize(
            self.device.key,
            self.info["@Email"],
            ts,
            self.accessToken,
            self.salt,
        )
        url = f"https://api.pixelstarships.com/MissionService/ListCompletedMissionEvents?clientDateTime={ts}&checksum={checksum}&accessToken={self.accessToken}"
        r = self.request(url, "GET")
        if r:
            self.completedMissionEvents = xmltodict.parse(r.content, xml_attribs=True)

    def listSituations(self):
        url = f"https://api.pixelstarships.com/SituationService/ListSituations?accessToken={self.accessToken}&clientDateTime={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}"
        r = self.request(url, "GET")
        if r:
            self.situations = xmltodict.parse(r.content, xml_attribs=True)

    def listPvPBattles2(self, take=25, skip=0):
        if self.user.isAuthorized:
            url = f"https://api.pixelstarships.com/BattleService/ListPvPBattles2?take={take}&skip={skip}&accessToken={self.accessToken}&clientDateTime={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}"
            r = self.request(url, "GET")
            if r:
                self.pvpBattles = xmltodict.parse(r.content, xml_attribs=True)
                return True
        return False

    def listMissionBattles(self, take=25, skip=0):
        if self.user.isAuthorized:
            url = f"https://api.pixelstarships.com/BattleService/ListMissionBattles?take={take}&skip={skip}&accessToken={self.accessToken}&clientDateTime={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}"
            r = self.request(url, "GET")
            if r:
                self.missionBattles = xmltodict.parse(r.content, xml_attribs=True)
                return True
        return False

    def listActionTypes2(self):
        return bool(self.user.isAuthorized) and self._fetchDesignList(
            "RoomService/ListActionTypes2", "ActionTypeVersion", "actionTypes")

    def listConditionTypes2(self):
        return bool(self.user.isAuthorized) and self._fetchDesignList(
            "RoomService/ListConditionTypes2", "ConditionTypeVersion", "conditionTypes")

    def listAllResearches(self):
        url = f"https://api.pixelstarships.com/ResearchService/ListAllResearches?accessToken={self.accessToken}&clientDateTime={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}"
        r = self.request(url, "GET")
        if r:
            self.allResearches = xmltodict.parse(r.content, xml_attribs=True)

    def listItemsOfAShip(self):
        if self.user.isAuthorized:
            url = f"https://api.pixelstarships.com/ItemService/ListItemsOfAShip?accessToken={self.accessToken}&clientDateTime={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}"
            r = self.request(url, "GET")
            if r:
                self.itemsOfAShip = xmltodict.parse(r.content, xml_attribs=True)
                return True
        return False

    def listRoomsViaAccessToken(self):
        url = f"https://api.pixelstarships.com/RoomService/ListRoomsViaAccessToken?accessToken={self.accessToken}&clientDateTime={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}"
        r = self.request(url, "GET")
        if r:
            self.roomsViaAccessToken = xmltodict.parse(r.content, xml_attribs=True)

    def listAllCharactersOfUser(self) -> bool:
        """GET the crew into ``self.allCharactersOfUser``; True only for a parsed crew list (an empty one too).

        A failed read leaves ``self.allCharactersOfUser`` None, never an earlier crew or an error payload.
        """
        self.allCharactersOfUser = None
        url = (f"{self.baseUrl}/CharacterService/ListAllCharactersOfUser?accessToken={self.accessToken}"
               f"&clientDateTime={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}")
        reply, crew = self._call(url, "GET", "CharacterService", ("ListAllCharactersOfUser",))
        if crew is None or "Characters" not in crew:
            logging.error("Failed to get list of characters on the ship.")
            return False
        self.allCharactersOfUser = reply
        return True

    def getRoomName(self, roomDesignId):
        if not hasattr(self, "roomDesigns"):
            self.listAllDesigns4()

        room_designs = _extract_collection(getattr(self, "roomDesigns", None), "RoomDesign")
        for design in room_designs:
            if roomDesignId == design.get("@RoomDesignId"):
                self.roomName = "".join(design.get("@RoomName", ""))
                return True

        self.roomName = ""
        return False

    def finishTraining(self, characterId) -> dict | None:
        """POST FinishTraining; the reply's ``Character`` mapping, or None when it did not finish.

        ``self.trainingFinish`` holds the whole reply after a success and is None after anything else.

        Returns a mapping, not a bool, because manageTraining reports the trained stats from it. The action
        runner's ``_response_ok`` (sdk/execution/runner.py) treats any non-bool, non-count result as ambiguous,
        so this must not be a catalog ``client_method`` without an adapter that maps it to True/False.
        """
        self.trainingFinish = None
        character_id = _game_id(characterId)
        if character_id is None:
            logging.error("finishTraining refused: the character id is not a positive integer.")
            return None
        url = f"{self.baseUrl}/TrainingService/FinishTraining?characterId={character_id}&accessToken={self.accessToken}"
        reply, finished = self._call(url, "POST", "TrainingService", ("FinishTraining",))
        character = finished.get("Character") if finished is not None else None
        if not isinstance(character, dict):
            return None
        self.trainingFinish = reply
        return character

    def listAllDesigns4(self):
        """
        ListAllDesigns4 has been deprecated
        The design data will be fetched individually
        """
        versions = self._settings()
        if not versions or "@FileVersion" not in versions:
            return False
        url = f"{self.baseUrl}/DesignService/ListAllDesigns4?LanguageKey=en&ListFileVersion={versions['@FileVersion']}&ListSpriteVersion={versions['@SpriteVersion']}&ListBackgroundVersion={versions['@BackgroundVersion']}&ListAllShipDesignVersion={versions['@ShipDesignVersion']}&ListRoomDesignVersion={versions['@RoomDesignVersion']}&ListAllCharacterDesignVersion={versions['@CharacterDesignVersion']}&ListAllCharacterDesignActionVersion={versions['@CharacterDesignActionVersion']}&ListItemDesignVersion={versions['@ItemDesignVersion']}&ListCraftDesignVersion={versions['@CraftDesignVersion']}&ListMissileDesignVersion={versions['@MissileDesignVersion']}&ListStarSystemVersion={versions['@StarSystemVersion']}&ListStarSystemLinkVersion={versions['@StarSystemLinkVersion']}&ListAllNewsDesignVersion={versions['@NewsDesignVersion']}&ListLeagueVersion={versions['@LeagueVersion']}&ListAchievementDesignVersion={versions['@AchievementDesignVersion']}&ListRoomDesignPurchaseVersion={versions['@RoomDesignPurchaseVersion']}&ListRoomDesignSpriteVersion={versions['@RoomDesignSpriteVersion']}&ListAllMissionDesignVersion={versions['@MissionDesignVersion']}&ListAnimationVersion={versions['@AnimationVersion']}&ListAllResearchDesignVersion={versions['@ResearchDesignVersion']}&ListAllTrainingDesignVersion={versions['@TrainingDesignVersion']}&ListAllChallengeDesignVersion={versions['@ChallengeDesignVersion']}&ListAllRewardDesignVersion={versions['@RewardDesignVersion']}&ListAllDivisionDesignVersion={versions['@DivisionDesignVersion']}&ListAllCollectionDesignVersion={versions['@CollectionDesignVersion']}&ListAllDrawDesignVersion={versions['@DrawDesignVersion']}&ListAllPromotionDesignVersion={versions['@PromotionDesignVersion']}&ListAllSituationDesignVersion={versions['@SituationDesignVersion']}&ListAllTaskDesignVersion={versions['@TaskDesignVersion']}&ListActionTypeVersion={versions['@ActionTypeVersion']}&ListConditionTypeVersion={versions['@ConditionTypeVersion']}&ListItemDesignActionVersion={versions['@ItemDesignActionVersion']}&ListSeasonDesignVersion={versions['@SeasonDesignVersion']}&ListAssetVersion={versions['@AssetVersion']}&ListMarkerGeneratorDesignVersion={versions['@MarkerGeneratorDesignVersion']}"
        r = self.request(url, "GET")
        if r:
            allDesignVersion = xmltodict.parse(r.content, xml_attribs=True)

            if (
                "DesignService" not in allDesignVersion
                and "ListAllDesigns" not in allDesignVersion["DesignService"]
            ):
                return False
            designs = [
                "Files",
                "Sprites",
                "Backgrounds",
                "ShipDesigns",
                "RoomDesigns",
                "CharacterDesigns",
                "CharacterDesignActions",
                "ItemDesigns",
                "CraftDesigns",
                "MissileDesigns",
                "StarSystems",
                "StarSystemLinks",
                "NewsDesigns",
                "Leagues",
                "AchievementDesigns",
                "RoomDesignPurchases",
                "RoomDesignSprites",
                "MissionDesigns",
                "Animations",
                "ResearchDesigns",
                "TrainingDesigns",
                "ChallengeDesigns",
                "RewardDesigns",
                "DivisionDesigns",
                "CollectionDesigns",
                "DrawDesigns",
                "PromotionDesigns",
                "SituationDesigns",
                "ItemDesignActions",
                "SeasonDesigns",
                "Assets",
                "StarSystemMarkerGenerators",
            ]
            for design in designs:
                if design not in allDesignVersion["DesignService"]["ListAllDesigns"]:
                    logging.error("Missing design data.")
                    return False
            self.files = allDesignVersion["DesignService"]["ListAllDesigns"]["Files"]
            self.sprites = allDesignVersion["DesignService"]["ListAllDesigns"][
                "Sprites"
            ]
            self.backgrounds = allDesignVersion["DesignService"]["ListAllDesigns"][
                "Backgrounds"
            ]
            self.shipDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "ShipDesigns"
            ]
            self.roomDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "RoomDesigns"
            ]
            self.characterDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "CharacterDesigns"
            ]
            self.characterDesignActions = allDesignVersion["DesignService"][
                "ListAllDesigns"
            ]["CharacterDesignActions"]
            self.itemDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "ItemDesigns"
            ]
            self.craftDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "CraftDesigns"
            ]
            self.missileDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "MissileDesigns"
            ]
            self.starSystems = allDesignVersion["DesignService"]["ListAllDesigns"][
                "StarSystems"
            ]
            self.starSystemsLinks = allDesignVersion["DesignService"]["ListAllDesigns"][
                "StarSystemLinks"
            ]
            self.newsDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "NewsDesigns"
            ]
            self.leagues = allDesignVersion["DesignService"]["ListAllDesigns"][
                "Leagues"
            ]
            self.achievementDesigns = allDesignVersion["DesignService"][
                "ListAllDesigns"
            ]["AchievementDesigns"]
            self.roomDesignPurchases = allDesignVersion["DesignService"][
                "ListAllDesigns"
            ]["RoomDesignPurchases"]
            self.roomDesignSprites = allDesignVersion["DesignService"][
                "ListAllDesigns"
            ]["RoomDesignSprites"]
            self.missionDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "MissionDesigns"
            ]
            self.animations = allDesignVersion["DesignService"]["ListAllDesigns"][
                "Animations"
            ]
            self.researchDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "ResearchDesigns"
            ]
            self.trainingDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "TrainingDesigns"
            ]
            self.challengeDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "ChallengeDesigns"
            ]
            self.rewardDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "RewardDesigns"
            ]
            self.divisionDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "DivisionDesigns"
            ]
            self.collectionDesigns = allDesignVersion["DesignService"][
                "ListAllDesigns"
            ]["CollectionDesigns"]
            self.drawDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "DrawDesigns"
            ]
            self.promotionDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "PromotionDesigns"
            ]
            self.situationDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "SituationDesigns"
            ]
            self.itemDesignActions = allDesignVersion["DesignService"][
                "ListAllDesigns"
            ]["ItemDesignActions"]
            self.seasonDesigns = allDesignVersion["DesignService"]["ListAllDesigns"][
                "SeasonDesigns"
            ]
            self.assets = allDesignVersion["DesignService"]["ListAllDesigns"]["Assets"]
            self.starSystemMarkerGenerators = allDesignVersion["DesignService"][
                "ListAllDesigns"
            ]["StarSystemMarkerGenerators"]
        return True

    def listAllCharacterDesigns2(self):
        return self._fetchDesignList("CharacterService/ListAllCharacterDesigns2", "CharacterDesignVersion",
                                     "allCharacterDesigns")

    def addTraining(self, trainingDesignId, characterId) -> bool:
        """POST AddTraining; True only for a parsed ``TrainingService/AddTraining`` reply without an error.

        Refuses (False, no request) when either id is not a positive integer, e.g. an unknown training design.
        """
        design_id, character_id = _game_id(trainingDesignId), _game_id(characterId)
        if design_id is None or character_id is None:
            logging.error("addTraining refused: the training design or character id is not a positive integer.")
            return False
        url = (f"{self.baseUrl}/TrainingService/AddTraining?trainingDesignId={design_id}&characterId={character_id}"
               f"&trainingStartDate={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}&accessToken={self.accessToken}")
        return self._call(url, "POST", "TrainingService", ("AddTraining",))[1] is not None

    def prestigeCharacterTo(self, characterDesignId) -> dict | None:
        """GET CharacterService/PrestigeCharacterTo: the recipes that Prestige into a character design (read-only).

        Returns the parsed reply (``sdk.training.parse.parse_prestige_recipes`` reads it) when it holds a
        ``CharacterService/PrestigeCharacterTo`` element without an error, else None. Sends no access token. Refuses
        (None, no request) an id that is not a positive integer. Transport errors propagate.
        """
        design_id = _game_id(characterDesignId)
        if design_id is None:
            logging.error("prestigeCharacterTo refused: the character design id is not a positive integer.")
            return None
        url = (f"{self.baseUrl}/CharacterService/PrestigeCharacterTo?characterDesignId={design_id}"
               f"&languageKey={self.device.languageKey}")
        reply, element = self._call(url, "GET", "CharacterService", ("PrestigeCharacterTo",))
        return reply if element is not None else None

    def manageTraining(self) -> bool:
        """The daily training step: ``sdk.execution.training.run_training`` on this client.

        Reads the crew, ship, character, training, room and research designs once, plans with the training planner,
        and carries out each decision (finish, start, consumable) through the action runner and its catalog spec.
        One crew member's failure never stops the rest; failures are logged and counted in the summary line.
        Consumables are planned only when ``self.itemDesigns`` is already loaded. ``training_journal`` (None: an
        in-memory journal) receives the runner's events and one ``training_decision`` record per crew member, under
        ``training_account_alias``.

        Returns True when the training data was readable (even if some crew failed), False when it was not.
        """
        result = run_training(
            self,
            now=lambda: datetime.datetime.now(datetime.timezone.utc),
            account_alias=self.training_account_alias,
            journal=self.training_journal,
            item_designs_raw=getattr(self, "itemDesigns", None),
            label=(self.info or {}).get("@Name", ""),
        )
        return result.readable

    def upgradeCharacter(self, characterId, gasCost=None, gas_cost=None, **kwargs) -> bool:
        """POST UpgradeCharacter; True only for a parsed ``CharacterService/UpgradeCharacter`` reply without an error.

        The ship must have enough gas to perform the upgrade: when a gas cost is known (passed in or
        derivable from the loaded character/design data) the endpoint is only called when
        ``gasCost <= self.gasTotal``. A ship with no gas at all is treated as unable to upgrade.
        """
        character_id = _game_id(characterId)
        if character_id is None:
            logging.error("upgradeCharacter refused: the character id is not a positive integer.")
            return False

        cost = gasCost if gasCost is not None else gas_cost
        if cost is None:
            cost = kwargs.get("gas") if kwargs.get("gas") is not None else kwargs.get("cost")
        if cost is None:
            cost = self._character_upgrade_gas_cost(character_id)

        try:
            gas_available = int(self.gasTotal)
        except (ValueError, TypeError):
            gas_available = 0
        if cost is not None:
            try:
                if int(cost) > gas_available:
                    logging.info(
                        f"[{self.info.get('@Name', '')}] Not enough gas for UpgradeCharacter: "
                        f"need {cost}, have {self.gasTotal}."
                    )
                    return False
            except (ValueError, TypeError):
                pass
        elif gas_available <= 0:
            logging.info(
                f"[{self.info.get('@Name', '')}] Not enough gas for UpgradeCharacter: "
                f"have {self.gasTotal}."
            )
            return False

        url = f"{self.baseUrl}/CharacterService/UpgradeCharacter?characterId={character_id}&accessToken={self.accessToken}"
        return self._call(url, "POST", "CharacterService", ("UpgradeCharacter",))[1] is not None

    def _character_upgrade_gas_cost(self, character_id):
        """Return the gas cost for upgrading ``character_id`` from the loaded data, or None."""
        try:
            characters = _extract_collection(getattr(self, "allCharactersOfUser", {}), "Character")
            designs = _extract_collection(getattr(self, "allCharacterDesigns", {}), "CharacterDesign")
        except Exception:
            return None
        design_by_id = {}
        for design in designs:
            if isinstance(design, dict):
                design_by_id[design.get("@CharacterDesignId")] = design
        for character in characters:
            if not isinstance(character, dict):
                continue
            if _game_id(character.get("@CharacterId")) != character_id:
                continue
            try:
                level = int(character.get("@Level", 0))
            except (ValueError, TypeError):
                return None
            design = design_by_id.get(character.get("@CharacterDesignId"), {}) or {}
            rarity = design.get("@Rarity", "")
            table = (
                self.LEGENDARY_CREW_GAS_COSTS
                if rarity == "Legendary"
                else self.CREW_GAS_COSTS
            )
            if 0 <= level < len(table):
                return table[level]
            return None
        return None

    def upgradeCharacters(self):
        try:
            character_names = []

            if not self.allCharactersOfUser:
                self.listAllCharactersOfUser()

            if not hasattr(self, "itemsOfAShip"):
                self.listItemsOfAShip()

            if not hasattr(self, "allCharacterDesigns"):
                self.listAllCharacterDesigns2()

            crewCostsPerLevel = [
                0,
                90,
                270,
                450,
                630,
                810,
                1020,
                1230,
                1440,
                1650,
                1860,
                2130,
                2400,
                2670,
                2940,
                3210,
                3540,
                3870,
                4200,
                4530,
                4860,
                5220,
                5580,
                5940,
                6300,
                6660,
                7050,
                7440,
                7830,
                8220,
                8610,
                9030,
                9450,
                9870,
                10290,
                10710,
                11160,
                11610,
                12060,
                12510,
            ]
            crewCosts = list(accumulate(crewCostsPerLevel))
            legendaryCrewCosts = [cost * 3 for cost in crewCosts]

            legendaryCrewGasCosts = [
                0,
                130000,
                162500,
                195000,
                227500,
                260000,
                292500,
                325000,
                357500,
                390000,
                422500,
                455000,
                487500,
                520000,
                552500,
                585000,
                617500,
                650000,
                682500,
                715000,
                747500,
                780000,
                812500,
                845000,
                877500,
                910000,
                942000,
                975000,
                1007500,
                1040000,
                1072500,
                1105000,
                1137500,
                1170000,
                1202500,
                1235000,
                1267500,
                1300000,
                1332500,
                1365000,
            ]
            crewGasCosts = [
                0,
                0,
                17,
                33,
                65,
                130,
                325,
                650,
                1300,
                3200,
                6500,
                9700,
                13000,
                19500,
                26000,
                35700,
                43800,
                52000,
                61700,
                71500,
                84500,
                104000,
                117000,
                130000,
                156000,
                175000,
                201000,
                227000,
                253000,
                279000,
                312000,
                351000,
                383000,
                422000,
                468000,
                507000,
                552000,
                604000,
                650000,
                715000,
            ]

            characters = _extract_collection(getattr(self, "allCharactersOfUser", {}), "Character")
            character_designs = _extract_collection(getattr(self, "allCharacterDesigns", {}), "CharacterDesign")

            for character in characters:
                if character.get("@RoomId") != "0" and character.get("@Level") != "40":
                    for characterDesign in character_designs:
                        if (
                            character.get("@CharacterDesignId")
                            == characterDesign.get("@CharacterDesignId")
                        ):
                            character_names.append(character.get("@CharacterName", ""))
                            logging.debug(f"{len(crewCosts)=} {len(legendaryCrewCosts)=}")
                            try:
                                lvl = int(character.get("@Level", 0))
                                xp = int(character.get("@Xp", 0))
                            except (ValueError, TypeError):
                                continue

                            rarity = characterDesign.get("@Rarity", "")
                            xp_cost = (
                                legendaryCrewCosts[lvl]
                                if rarity == "Legendary"
                                else crewCosts[lvl]
                            )
                            if xp >= xp_cost:
                                self.collectAllResources()
                                date_str = character.get("@AvailableDate", "")
                                try:
                                    date_to_check = datetime.datetime.strptime(
                                        date_str.split(".")[0], "%Y-%m-%dT%H:%M:%S"
                                    )
                                except ValueError:
                                    date_to_check = datetime.datetime.now()
                                current_datetime = datetime.datetime.now()
                                gas_cost = (
                                    legendaryCrewGasCosts[lvl]
                                    if rarity == "Legendary"
                                    else crewGasCosts[lvl]
                                )
                                try:
                                    gas_avail = int(self.gasTotal)
                                except (ValueError, TypeError):
                                    gas_avail = 0

                                if gas_cost <= gas_avail and date_to_check <= current_datetime:
                                    char_id = character.get("@CharacterId")
                                    char_name = character.get("@CharacterName", "")
                                    logging.info(
                                        f"[{self.info.get('@Name', '')}] Upgrading {char_name} to level {lvl + 1} costing {gas_cost}/{self.gasTotal} gas and {xp}/{xp_cost} xp."
                                    )
                                    if char_id:
                                        self.upgradeCharacter(char_id)

            if character_names:
                logging.info(
                    f"[{self.info.get('@Name', '')}] The following characters are below level 40: {', '.join(character_names)}"
                )
            return True
        except Exception as e:
            logging.error(f"upgradeCharacters failed: {redact_secrets(str(e))}")
            return False

    def listAllRoomActionsOfShip(self):
        if self.user.isAuthorized:
            url = f"https://api.pixelstarships.com/RoomService/ListAllRoomActionsOfShip?accessToken={self.accessToken}&clientDateTime={'{0:%Y-%m-%dT%H:%M:%S}'.format(DotNet.validDateTime())}"
            r = self.request(url, "GET")
            if r:
                self.allRoomActionsOfShip = xmltodict.parse(r.content, xml_attribs=True)
                return True
        return False

    def pusherAuth(self):
        url = f"https://api.pixelstarships.com/UserService/PusherAuth?accessToken={self.accessToken}"
        self.request(url, "POST")

    def listSystemMessagesForUser3(self, fromMessageId=0, take=10000):
        url = f"https://api.pixelstarships.com/MessageService/ListSystemMessagesForUser3?fromMessageId={fromMessageId}&take={take}&accessToken={self.accessToken}"
        r = self.request(url, "GET")
        if r:
            self.systemMessagesForUser = xmltodict.parse(r.content, xml_attribs=True)
        if "MessageService" not in self.systemMessagesForUser:
            logging.error("MessageService data unavailable.")
            return False

        return True

    def listFriends(self, userId=0):
        if self.user.isAuthorized:
            url = f"https://api.pixelstarships.com/UserService/ListFriends?UserId={userId if userId else self.info['@Id']}&accessToken={self.accessToken}"
            logging.debug(redact_secrets(url))
            r = self.request(url, "POST")
            if r:
                self.systemMessagesForUser = xmltodict.parse(
                    r.content, xml_attribs=True
                )
            return True
        return False

    def listMessagesForChannelKey(self, channelKey="alliance-43958"):
        url = f"https://api.pixelstarships.com/MessageService/ListMessagesForChannelKey?channelKey=channelKey={channelKey}&accessToken={self.accessToken}"
        r = self.request(url, "GET")
        if r:
            self.messagesForChannelKey = xmltodict.parse(r.content, xml_attribs=True)
        # Perform error handling and return values based on the results
        # return True
        # return False

    def findUserRanking(self):
        url = f"https://api.pixelstarships.com/LadderService/FindUserRanking?accessToken={self.accessToken}"
        r = self.request(url, "GET")
        if r:
            self.userRanking = xmltodict.parse(r.content, xml_attribs=True)

    def activateItem3(self, itemId, targetId) -> bool:
        """POST ActivateItem3 (use an item on a target); True only for a parsed success reply.

        ``self.item`` holds the reply after a success and is None after anything else.
        """
        self.item = None
        item_id, target_id = _game_id(itemId), _game_id(targetId)
        if item_id is None or target_id is None:
            logging.error("activateItem3 refused: the item or target id is not a positive integer.")
            return False
        url = (f"{self.baseUrl}/ItemService/ActivateItem3?itemId={item_id}&targetId={target_id}"
               f"&accessToken={self.accessToken}")
        reply, activated = self._call(url, "POST", "ItemService", ACTIVATE_ITEM_REPLY_ELEMENTS)
        if activated is None:
            return False
        self.item = reply
        return True

    def useConsumable(self, consumableItemDesignId: int, characterId: int) -> bool:
        """Use a consumable item on a character.

        Args:
            consumableItemDesignId: The ItemDesignId of the consumable (e.g., grey HP cons, hero ATK cons)
            characterId: The character to use the consumable on

        Returns:
            True if successful, False otherwise
        """
        if not hasattr(self, "itemsOfAShip") or not self.itemsOfAShip:
            self.listItemsOfAShip()

        items = _extract_collection(getattr(self, "itemsOfAShip", {}), "Item")
        if not items:
            logging.info("No items found on ship")
            return False

        # Find the first available consumable with matching design ID
        item_id = None
        for item in items:
            if item.get("@ItemDesignId") == str(consumableItemDesignId):
                item_id = item.get("@ItemId")
                break

        if not item_id:
            logging.info(f"Consumable itemDesignId {consumableItemDesignId} not found in inventory")
            return False

        logging.info(f"Using consumable {consumableItemDesignId} (itemId={item_id}) on character {characterId}")
        if not self.activateItem3(itemId=item_id, targetId=characterId):
            logging.error(f"useConsumable failed: consumable {consumableItemDesignId} was not activated.")
            return False
        return True

    def findConsumableDesignId(self, statType: str, tier: str = "Common") -> int:
        """Find a consumable item design ID by stat type and tier.
        
        Args:
            statType: One of "HP", "ATK", "ABL", "STA", "WPN", "PLT", "SCI", "ENG"
            tier: One of "Common" (grey), "Uncommon", "Rare", "Epic", "Legendary", "Hero"
            
        Returns:
            ItemDesignId or 0 if not found
        """
        if not hasattr(self, "itemDesigns") or not self.itemDesigns:
            self.listAllDesigns4()
            
        items = _extract_collection(getattr(self, "itemDesigns", {}), "ItemDesign")
        if not items:
            return 0
            
        for item in items:
            item_name = item.get("@ItemName", "")
            item_subtype = item.get("@ItemSubType", "")
            # Look for consumables matching the stat type and tier
            if item_subtype == "Consumable" or "Consumable" in item_name:
                if statType.upper() in item_name.upper() and tier.capitalize() in item_name.capitalize():
                    try:
                        return int(item.get("@ItemDesignId", "0"))
                    except (ValueError, TypeError):
                        pass
        return 0

    def print_market_data(self, v):
        if not isinstance(v, dict):
            return
        message = v.get("@Message", "")
        if isinstance(message, list):
            message = "".join(message)
        activity_arg = v.get("@ActivityArgument", "")
        if activity_arg and isinstance(activity_arg, str) and ":" in activity_arg:
            parts = activity_arg.split(":")
            currency = parts[0]
            price = parts[1] if len(parts) > 1 else ""
            logging.info(f"[{self.info.get('@Name', '')}] {message} for {price} {currency}.")
        else:
            logging.info(f"[{self.info.get('@Name', '')}] {message}.")

    def listActiveMarketplaceMessages(self):
        user_id = getattr(self.user, "id", "0") if hasattr(self, "user") and self.user else "0"
        url = "https://api.pixelstarships.com/MessageService/ListActiveMarketplaceMessages5?itemSubType=None&rarity=None&currencyType=Unknown&itemDesignId=0&userId={}&accessToken={}".format(
            user_id, self.accessToken
        )
        # Parsed Message records from the last successful read; None until one succeeds.
        self.marketplaceMessages = None
        try:
            r = self.request(url, "GET")
            if not r or not r.content:
                return False
            if "errorMessage=" in r.text:
                logging.error(f"An error occurred: {r.text}.")
                return False
            d = xmltodict.parse(r.content, xml_attribs=True)
            if not isinstance(d, dict):
                return False

            messages = _extract_collection(d, "Message")
            self.marketplaceMessages = messages
            if not messages:
                logging.debug(
                    f'[{self.info.get("@Name", "")}] You have no items listed on the marketplace.'
                )
                return True

            for msg in messages:
                self.print_market_data(msg)
            return True
        except Exception as e:
            logging.error(f"listActiveMarketplaceMessages failed: {redact_secrets(str(e))}")
            return False

    def infoBux(self):
        logging.info(
            f"[{self.info['@Name']}] A total of {self.freeStarbuxToday} free starbux was collected today."
        )
        logging.info(
            f"[{self.info['@Name']}] You have a total of {self.credits} starbux."
        )

    def collectAllResources(self):
        url = "https://api.pixelstarships.com/RoomService/CollectAllResources?itemType=None&collectDate={}&accessToken={}".format(
            "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime()),
            self.accessToken,
        )
        try:
            r = self.request(url, "POST")
            if not r or not r.content:
                return False
            d = xmltodict.parse(r.content, xml_attribs=True)
            if not isinstance(d, dict):
                return False
        except Exception as e:
            logging.error(f"collectAllResources failed: {redact_secrets(str(e))}")
            return False

        items = _extract_collection(d, "Item")
        mineral = None
        gas = None
        for item in items:
            t = (item.get("@Type") or item.get("@ItemType") or "").lower()
            qty = str(item.get("@Quantity", "0"))
            if "mineral" in t:
                mineral = qty
            elif "gas" in t:
                gas = qty

        if items:
            if mineral is None and gas is None:
                mineral = str(items[0].get("@Quantity", "0"))
                if len(items) > 1:
                    gas = str(items[1].get("@Quantity", "0"))
            elif mineral is None:
                for item in items:
                    t = (item.get("@Type") or item.get("@ItemType") or "").lower()
                    if "gas" not in t:
                        mineral = str(item.get("@Quantity", "0"))
                        break
            elif gas is None:
                for item in items:
                    t = (item.get("@Type") or item.get("@ItemType") or "").lower()
                    if "mineral" not in t:
                        gas = str(item.get("@Quantity", "0"))
                        break

        self.mineralTotal = mineral if mineral is not None else "0"
        self.gasTotal = gas if gas is not None else "0"

        try:
            user_node = d.get("RoomService", {}).get("CollectResources", {}).get("User", {})
            if isinstance(user_node, dict) and "@Credits" in user_node:
                self.credits = user_node["@Credits"]
        except Exception:
            pass

        self.rssCollectedTimestamp = time.time()
        return True

    def getResourceTotals(self):
        logging.info(
            f'[{self.info["@Name"]}] There is a total of {self.mineralTotal} minerals on your ship.'
        )
        logging.info(
            f'[{self.info["@Name"]}] There is a total of {self.gasTotal} gas on your ship.'
        )

    def collectDailyReward(self):
        try:
            if not getattr(self, "todayLiveOps", None) or "LiveOpsService" not in self.todayLiveOps:
                logging.error(
                    "Unable to collect daily reward because of missing Live Ops data."
                )
                return False
            live_ops = self.todayLiveOps.get("LiveOpsService", {}).get("GetTodayLiveOps", {}).get("LiveOps", {})
            if isinstance(live_ops, dict) and "@DailyRewardArgument" in live_ops:
                self.dailyRewardArgument = live_ops["@DailyRewardArgument"]

            if reward_taken(self.info.get("@DailyRewardStatus"), BOX_REWARD):
                logging.info(
                    f"[{self.info.get('@Name', '')}] Daily reward already collected today."
                )
                return True

            if self.user.isAuthorized:
                url = "https://api.pixelstarships.com/UserService/CollectDailyReward2?dailyRewardStatus=Box&argument={}&accessToken={}".format(
                    getattr(self, "dailyRewardArgument", ""),
                    self.accessToken,
                )

                r = self.request(url, "POST")
                if r:
                    # The exact live text (any errorCode) is an expected refusal, logged at INFO by request(); the
                    # pre-slice substring match keeps counting its variants as collected (request() logs them at ERROR).
                    if "You already collected this reward" in r.text:
                        self.dailyRewardTimestamp = time.time()
                        self.dailyReward = 1
                        logging.info(
                            f"[{self.info.get('@Name', '')}] You have already collected the daily reward from the dropship."
                        )
                        return True
                    if "errorMessage" in r.text:
                        logging.warning(
                            f"[{self.info.get('@Name', '')}] The daily reward was not collected: "
                            "the server refused the request."
                        )
                        return False

                    logging.info(
                        f"[{self.info.get('@Name', '')}] You have collected the daily reward from the dropship."
                    )
                    return True
            return False
        except Exception as e:
            logging.error(f"collectDailyReward failed: {redact_secrets(str(e))}")
            return False

    def buyDropshipMineralCrew(self):
        """Buy today's dropship crew for minerals (LiveOps@CommonCrewId), never the starbux hero crew.

        sdk/dropship.py decides: a crew on sale, not bought today (the CommonCrew bit of @DailyRewardStatus), a known
        whole @MineralCost with no gas price, and strictly more minerals than that. No purchase is sent otherwise.
        The character designs (the price) are read only for a crew on sale and not yet bought, and only when not
        already loaded; upgradeCharacters reuses them. Returns True when nothing needed buying or the purchase
        succeeded, False when the server refused it or the step failed.
        """
        name = self.info.get("@Name", "")
        try:
            live_ops = (getattr(self, "todayLiveOps", None) or {}).get("LiveOpsService", {}).get(
                "GetTodayLiveOps", {}).get("LiveOps", {})
            crew_id = live_ops.get("@CommonCrewId") if isinstance(live_ops, dict) else None
            design = None
            status = self.info.get("@DailyRewardStatus")
            # The price is on the crew's design: read the designs only for a crew on sale and not yet bought today.
            if crew_id not in (None, "", "0") and reward_taken(status, COMMON_CREW_REWARD) is False:
                if not getattr(self, "allCharacterDesigns", None):
                    self.listAllCharacterDesigns2()
                designs = _extract_collection(getattr(self, "allCharacterDesigns", {}), "CharacterDesign")
                design = next((d for d in designs if d.get("@CharacterDesignId") == crew_id), None)
            decision = plan_mineral_crew(crew_id, design, status, self.mineralTotal)
            if isinstance(decision, DropshipSkip):
                logging.info(f"[{name}] Dropship crew not bought: {decision.reason}.")
                return True
            if not self.user.isAuthorized:
                return False
            url = (f"{self.baseUrl}/UserService/CollectDailyReward2?dailyRewardStatus=CommonCrew"
                   f"&argument={decision.crew_design_id}&accessToken={self.accessToken}")
            r = self.request(url, "POST")
            if not r or "errorMessage" in r.text:
                logging.warning(f"[{name}] The dropship crew was not bought: the server refused the request.")
                return False
            flags = int(self.info.get("@DailyRewardStatus", "0"))
            self.info["@DailyRewardStatus"] = str(flags | COMMON_CREW_REWARD)
            self.mineralTotal = str(int(self.mineralTotal) - decision.mineral_cost)
            logging.info(f"[{name}] Bought {decision.name} from the dropship for {decision.mineral_cost} minerals.")
            return True
        except Exception as e:
            logging.error(f"buyDropshipMineralCrew failed: {redact_secrets(str(e))}")
            return False

    def collectMiningDrone(self, starSystemMarkerId):
        if self.user.isAuthorized and starSystemMarkerId not in self.dronesCollected:
            from sdk.security import checksum_collect_marker2
            checksum_key = self.settings.get("checksum_key")
            savy_checksum = self.settings.get("savy_checksum")
            if not checksum_key or not savy_checksum:
                logging.warning(
                    f'[{self.info.get("@Name", "")}] collectMiningDrone skipped: '
                    "checksum_key/savy_checksum not configured"
                )
                return False
            ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
            checksum = checksum_collect_marker2(
                marker_id=str(starSystemMarkerId),
                client_date_time=ts,
                access_token=self.accessToken,
                checksum_key=checksum_key,
                savy_checksum=savy_checksum,
            )
            url = "https://api.pixelstarships.com/GalaxyService/CollectMarker2?starSystemMarkerId={}&clientDateTime={}&checksum={}&accessToken={}".format(
                starSystemMarkerId,
                ts,
                checksum,
                self.accessToken,
            )
            r = self.request(url, "POST")
            if "errorMessage=" in r.text:
                return False

            self.dronesCollected[starSystemMarkerId] = 1
            return True
        return False

    def placeMiningDrone(self, missionDesignId, missionEventId):
        if self.user.isAuthorized:
            url = "https://api.pixelstarships.com/MissionService/SelectInstantMission3?missionDesignId={}&missionEventId={}&messageId=0&clientDateTime={},clientNumber=0&checksum={}&accessToken={}".format(
                missionDesignId,
                missionEventId,
                "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime()),
                self.checksum,
                self.accessToken,
            )
            r = self.request(url, "POST")
            if "errorMessage=" in r.text:
                return False
            return True
        return False

    def collectReward2(self, messageId):
        from sdk.security import ChecksumTimeForDate, ChecksumPasswordWithString
        url = f"https://api.pixelstarships.com/MessageService/CollectReward2?messageId={messageId}&clientDateTime={'{0:%Y-%m-%dT%H:%M:%S}'.format(DotNet.validDateTime())}&checksum={str(ChecksumTimeForDate(DotNet.get_time()) + ChecksumPasswordWithString(self.accessToken))}&accessToken={self.accessToken}"
        self.request(url, "POST")

    def AddStarbux2(self, quantity=1):
        from sdk.security import checksum_add_starbux2
        ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
        checksum = checksum_add_starbux2(str(quantity), ts, self.accessToken)
        url = f"https://api.pixelstarships.com/UserService/AddStarbux2?quantity={quantity}&clientDateTime={ts}&checksum={checksum}&accessToken={self.accessToken}"
        r = self.request(url, "POST")
        if self._refusal(url, r, FREE_STARBUX_REFUSED):
            self.freeStarbuxRefused = True
        if r:
            self.starbux = xmltodict.parse(r.content, xml_attribs=True)

    def grabFlyingStarbux(self):
        if self.freeStarbuxRefused:
            logging.info(f"[{self.info['@Name']}] Free starbux were refused earlier this run; not grabbing again.")
            return False
        if (
            self.freeStarbuxToday < self.freeStarbuxMax
            and self.freeStarbuxTodayTimestamp + 180 < time.time()
            and self.accessToken
        ):
            logging.debug(f"[{self.info['@Name']}] {self.freeStarbuxToday=}")
            quantity = 0
            if self.freeStarbuxToday < self.freeStarbuxMax:
                quantity = random.randint(1, 5)
                while quantity + self.freeStarbuxToday > self.freeStarbuxMax:
                    quantity = random.randint(1, 5)
            else:
                logging.info(
                    f'[{self.info["@Name"]}] You have collected a total of {self.freeStarbuxToday} starbux today.'
                )
                return True
            logging.debug(f"[{self.info['@Name']}] {quantity=}")
            self.AddStarbux2(quantity)
            if self.freeStarbuxRefused:
                # A well-formed, known refusal, not a broken session: no re-login, and no more grabs this run.
                logging.info(f"[{self.info['@Name']}] The server refused free starbux; no more grabs this run.")
                return False

            if not isinstance(getattr(self, "starbux", None), dict):
                self.quickReload()
                return False

            try:
                user_node = self.starbux.get("UserService", {}).get("AddStarbux", {}).get("User", {})
                if not isinstance(user_node, dict) or "@FreeStarbuxReceivedToday" not in user_node:
                    self.quickReload()
                    return False
                self.freeStarbuxToday = int(user_node["@FreeStarbuxReceivedToday"])
            except (ValueError, TypeError, AttributeError):
                self.quickReload()
                return False

            logging.info(
                f'[{self.info["@Name"]}] You have collected a total of {self.freeStarbuxToday} starbux today.'
            )
            self.freeStarbuxTodayTimestamp = time.time()

            return True
        return False

    def purchaseDrawWithStarbux(self, drawDesignId: str) -> bool:
        """Purchase a draw (pod) using Starbux.
        
        Endpoint: CharacterService/Draw?drawDesignId={drawDesignId}&clientDateTime={}&checksum={}&accessToken={}
        Checksum: MD5(drawDesignId + clientDateTime + ChecksumKey + SavyChecksum)
        
        Args:
            drawDesignId: The ID of the draw design to purchase (e.g., "Scorched Pod")
            
        Returns:
            True if purchase successful, False otherwise
        """
        from sdk.security import checksum_character_draw
        
        ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
        settings = self.settings or {}
        checksum_key = settings.get("checksum_key", "5343")
        savy_checksum = settings.get("savy_checksum", "Savvy!s0d@")
        
        checksum = checksum_character_draw(
            draw_design_id=drawDesignId,
            client_date_time=ts,
            checksum_key=checksum_key,
            savy_checksum=savy_checksum,
        )
        
        url = f"https://api.pixelstarships.com/CharacterService/Draw?drawDesignId={drawDesignId}&clientDateTime={ts}&checksum={checksum}&accessToken={self.accessToken}"
        r = self.request(url, "POST")
        
        if r:
            result = xmltodict.parse(r.content, xml_attribs=True)
            logging.info(f'[{self.info["@Name"]}] Draw purchase result: {result}')
            
            # Check for error
            if "CharacterService" in result:
                draw_result = result["CharacterService"].get("Draw", {})
                if "@errorCode" in draw_result and draw_result["@errorCode"] != "0":
                    logging.error(f'[{self.info["@Name"]}] Draw purchase failed: {draw_result.get("@errorMessage", "Unknown error")}')
                    return False
            
            # Refresh designs to get updated state
            self.listAllDesigns4()
            return True
        
        return False


    def purchaseCatalogItem(self, argument: str) -> bool:
        """Purchase an item from the shop using PurchaseCatalog2 endpoint.

        Endpoint: /ShopService/PurchaseCatalog2?argument={argument}&clientDateTime={}&checksum={}&accessToken={}
        Checksum: MD5(argument + clientDateTime + accessToken + ChecksumKey + SavyChecksum)

        Args:
            argument: The catalog item argument (e.g., "1291" for Scorched Pod)

        Returns:
            True if purchase successful, False otherwise
        """
        from sdk.security import checksum_purchase_catalog2

        ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
        settings = self.settings or {}
        checksum_key = settings.get("checksum_key", "5343")
        savy_checksum = settings.get("savy_checksum", "Savvy!s0d@")

        if not self.accessToken:
            raise ConfigurationError("purchaseCatalogItem requires accessToken (must be logged in)")

        checksum = checksum_purchase_catalog2(
            argument=argument,
            client_date_time=ts,
            access_token=self.accessToken,
            checksum_key=checksum_key,
            savy_checksum=savy_checksum,
        )

        url = f"https://api.pixelstarships.com/ShopService/PurchaseCatalog2?argument={argument}&clientDateTime={ts}&checksum={checksum}&accessToken={self.accessToken}"
        r = self.request(url, "POST")

        if r:
            result = xmltodict.parse(r.content, xml_attribs=True)
            logging.info(f'[{self.info["@Name"]}] PurchaseCatalog2 result: {result}')

            # Check for error
            if "ShopService" in result:
                purchase_result = result["ShopService"].get("PurchaseCatalog2", {})
                if "@errorCode" in purchase_result and purchase_result["@errorCode"] != "0":
                    logging.error(f'[{self.info["@Name"]}] PurchaseCatalog2 failed: {purchase_result.get("@errorMessage", "Unknown error")}')
                    return False

                # Update credits balance from response if available
                user_node = purchase_result.get("User", {})
                if isinstance(user_node, dict) and "@Credits" in user_node:
                    try:
                        self.credits = int(user_node["@Credits"])
                    except (ValueError, TypeError):
                        pass
                elif isinstance(purchase_result.get("User"), list) and purchase_result["User"]:
                    user_node = purchase_result["User"][0]
                    if isinstance(user_node, dict) and "@Credits" in user_node:
                        try:
                            self.credits = int(user_node["@Credits"])
                        except (ValueError, TypeError):
                            pass

            return True

        return False


    def purchaseScorchedPodIfAffordable(self) -> bool:
        """Purchase Scorched Pod from Shop if user has enough Starbux.

        Uses PurchaseCatalog2 endpoint with argument=1291.

        Returns:
            True if purchased, False otherwise (not enough Starbux, not found, or error)
        """
        # Check Starbux balance (Credits == Starbux on the User element)
        try:
            starbux = int(self.info.get("@Credits", self.credits))
        except (ValueError, TypeError):
            starbux = int(self.credits) if self.credits else 0

        # Scorched Pod costs 1000 Starbux (argument 1291)
        cost = 1000

        if starbux < cost:
            logging.info(f'[{self.info["@Name"]}] Not enough Starbux for Scorched Pod: have {starbux}, need {cost}')
            return False

        logging.info(f'[{self.info["@Name"]}] Purchasing Scorched Pod (Cost: {cost} Starbux, Argument: 1291)')
        return self.purchaseCatalogItem("1291")

    def getCatalogQuantity(self) -> dict:
        """Get available catalog quantities from the shop.

        Endpoint: /LibeOpsService/GetCatalogQuantity?clientDateTime={}&checksum={}&accessToken={}
        Checksum: MD5(clientDateTime + accessToken + ChecksumKey + SavyChecksum)

        Returns:
            Dict with catalog quantities, or empty dict on failure
        """
        from sdk.security import checksum_get_catalog_quantity

        ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
        settings = self.settings or {}
        checksum_key = settings.get("checksum_key", "5343")
        savy_checksum = settings.get("savy_checksum", "Savvy!s0d@")

        if not self.accessToken:
            raise ConfigurationError("getCatalogQuantity requires accessToken (must be logged in)")

        checksum = checksum_get_catalog_quantity(
            client_date_time=ts,
            access_token=self.accessToken,
            checksum_key=checksum_key,
            savy_checksum=savy_checksum,
        )

        url = f"https://api.pixelstarships.com/LibeOpsService/GetCatalogQuantity?clientDateTime={ts}&checksum={checksum}&accessToken={self.accessToken}"
        r = self.request(url, "POST")

        if r:
            result = xmltodict.parse(r.content, xml_attribs=True)
            logging.info(f'[{self.info["@Name"]}] GetCatalogQuantity result: {result}')
            return result

        return {}

    def _speedUpUsingBoostGauge(self, what, url):
        """POST one boost-gauge speedup; True on a reply without an error message."""
        r = self.request(url, "POST")
        if self._refusal(url, r, BOOST_AMOUNT_TOO_LOW):
            self.boostGaugeRefused = True
        if not r or "errorMessage" in r.text:
            logging.info(f"[{self.info['@Name']}] Failed to speed up {what} with the boost gauge.")
            return False
        logging.info(f"[{self.info['@Name']}] Sped up {what} with the boost gauge.")
        return True

    def speedUpResearchUsingBoostGauge(self, researchId):
        """``researchId`` is the in-progress research's ``@ResearchId``, not its ``@ResearchDesignId``.

        An errorCode 100 'Boost amount has to be at least 5 minutes.' refusal sets ``boostGaugeRefused``."""
        url = f"https://api.pixelstarships.com/ResearchService/SpeedUpResearchUsingBoostGauge?researchId={researchId}&accessToken={self.accessToken}&clientDateTime={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}"
        return self._speedUpUsingBoostGauge("research", url)

    def speedUpRoomConstructionUsingBoostGauge(self, roomId):
        """An errorCode 100 'Boost amount has to be at least 5 minutes.' refusal sets ``boostGaugeRefused``."""
        url = f"https://api.pixelstarships.com/RoomService/SpeedUpRoomConstructionUsingBoostGauge?roomId={roomId}&clientDateTime={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}&accessToken={self.accessToken}"
        return self._speedUpUsingBoostGauge("room construction", url)

    def speedUpShipConstructionUsingBoostGauge(self, shipId, shipDesignId=None):
        """Speeds up a ship upgrade too: the live game sends ship upgrades to this construction endpoint.
        Live capture returns the full upgraded ship; parse it like a ship read
        so callers see the updated state without an extra GetShipByUserId.
        An errorCode 100 'Boost amount has to be at least 5 minutes.' refusal sets ``boostGaugeRefused``."""
        url = f"https://api.pixelstarships.com/ShipService/SpeedUpShipConstructionUsingBoostGauge?shipId={shipId}&clientDateTime={'{0:%Y-%m-%dT%H:%M:%S}'.format(DotNet.validDateTime())}&accessToken={self.accessToken}"
        r = self.request(url, "POST")
        if self._refusal(url, r, BOOST_AMOUNT_TOO_LOW):
            self.boostGaugeRefused = True
        if not r or "errorMessage" in r.text or "@errorMessage" in r.text:
            logging.info(f"[{self.info['@Name']}] Failed to speed up ship construction.")
            return False
        try:
            parsed = xmltodict.parse(r.content, xml_attribs=True)
            reply = (parsed.get("ShipService") or {}) if isinstance(parsed, dict) else {}
            boosted = reply.get("SpeedUpShipConstructionUsingBoostGauge") if isinstance(reply, dict) else None
            ship = boosted.get("Ship") if isinstance(boosted, dict) else None
            if isinstance(ship, dict):
                # Store the upgraded ship as a ship read: every reader of
                # ShipService/GetShipByUserId/Ship (getShipHp, the snapshot provider)
                # then sees it. A reply without a Ship keeps the last ship read.
                self.shipByUserId = {"ShipService": {"GetShipByUserId": {"Ship": ship}}}
                self.rooms = (ship.get("Rooms") or {}).get("Room") or []
                self.researches = (ship.get("Researches") or {}).get("Research") or []
        except Exception:
            logging.exception(f"[{self.info['@Name']}] Failed to parse ship boost reply.")
        logging.info(f"[{self.info['@Name']}] Speeding up ship construction.")
        return True

    def speedUpBoostGauge(self):
        """Spend the boost gauge on at most one in-progress item per run.

        Tries ``sdk.boost.plan_boost_gauge``'s candidates (research, then rooms, then the ship upgrade) in order
        and stops after the first success; a failed or raising call moves on to the next, except an errorCode 100
        refusal (boost amount under 5 minutes), which ends the boost for the rest of the run. Returns True after a
        success and None when nothing was sped up (no candidate, every call failed as with an empty gauge, or the
        boost was refused). Never raises.
        """
        if self.boostGaugeRefused:
            logging.info(f"[{self.info['@Name']}] Boost gauge: refused earlier this run (boost amount under 5 minutes);"
                         " not trying again.")
            return None
        try:
            if self._shipRecord() is None:
                self.getShipByUserId()
            decisions = plan_boost_gauge(self._shipRecord())
        except Exception as e:
            logging.warning(f"[{self.info['@Name']}] Boost gauge: ship not read: {redact_secrets(str(e))}")
            return None
        speedups = {"research": self.speedUpResearchUsingBoostGauge,
                    "room": self.speedUpRoomConstructionUsingBoostGauge,
                    "ship": self.speedUpShipConstructionUsingBoostGauge}
        for decision in decisions:
            try:
                if speedups[decision.kind](decision.id):
                    return True
            except Exception as e:
                logging.warning(
                    f"[{self.info['@Name']}] Boost gauge: {decision.kind} speedup failed: {redact_secrets(str(e))}")
            if self.boostGaugeRefused:
                logging.info(f"[{self.info['@Name']}] Boost gauge: the server refused the boost amount (under 5 "
                             "minutes); skipping the remaining candidates.")
                return None
        logging.debug(f"[{self.info['@Name']}] Boost gauge: nothing sped up ({len(decisions)} candidates).")
        return None

    def upgradeResearches(self):
        """Start research in the construction slots left free, one course per research line (sdk/construction.py).

        Owner, 2026-11-29: 2 slots plus one per completed Advanced Engineering course, shared with room upgrades and
        the ship upgrade. Research never holds the last slot, which stays for room or ship work (run.py starts room work
        after this step; rooms and a ship upgrade already under way may hold it). At level 0 the ship is not read: one
        start when no research runs, none otherwise. From level 1 one ship read counts the upgrading rooms and the
        ship upgrade, unless research alone fills the slots or no line offers a course; when it fails, the level-0
        rule applies. A line with a course in progress is skipped. Every start keeps the strict gas < gasTotal rule
        (RS1, pinned) with the gas already spent this step deducted; resources are collected once before the first
        start and then only between starts, never after the last. A lab-upgrade refusal uses no slot and moves on to
        the next line. Any other refusal after a start stops research for this run and returns True (the reply may be
        the full pool, too little gas or a failed request); a refusal of the first attempt returns False. Never spends
        starbux.
        """
        self.listAllResearches()
        self.listAllResearchDesigns2()

        try:
            all_researches = _extract_collection(getattr(self, "allResearches", None), "Research")
            all_research_designs = _extract_collection(getattr(self, "allResearchDesigns", None), "ResearchDesign")

            researching = researching_designs(all_research_designs, all_researches)
            for design in researching:
                logging.info(
                    f"[{self.info['@Name']}] {''.join(design.get('@ResearchName', ''))} is currently being researched."
                )
            candidates = research_candidates(all_research_designs, all_researches)
            # No ship read when no line offers a course: free slots could not change the outcome.
            free = self._freeResearchSlots(all_research_designs, all_researches, len(researching)) if candidates else 0
            self.collectAllResources()
            started, spent, collected = 0, 0, True
            for design in candidates:
                if started >= free:
                    break
                cost = int(design.get("@GasCost", "0"))
                if not 0 < cost < int(self.gasTotal) - spent:
                    continue
                if not collected:
                    collected = True
                    if self.collectAllResources():
                        spent = 0  # gasTotal is fresh; a failed collect keeps the stale total and what was spent
                    if not 0 < cost < int(self.gasTotal) - spent:
                        continue
                res = self.addResearch(design.get("@ResearchDesignId"))
                if res is True:
                    logging.info(f"[{self.info['@Name']}] Beginning research for {design.get('@ResearchName', '')}")
                    started, spent, collected = started + 1, spent + cost, False
                elif res == "LAB_UPGRADE_REQUIRED":
                    continue
                elif started:
                    logging.info(f"[{self.info['@Name']}] Research start refused after {started} start(s); stopping "
                                 "research for this run.")
                    break
                else:
                    return False
            return True
        except Exception:
            logging.exception("Unable to upgrade research.", exc_info=True)
            return False

    def _freeResearchSlots(self, research_designs, researches, researching):
        """Research starts allowed now. The policy is ``sdk.construction``'s; this only reads the ship when it asks."""
        level = advanced_engineering_level(research_designs, researches)
        if not needs_ship_read(level, researching):
            return research_slots(level, researching, researching)
        in_progress = self._constructionsInProgress(researching)
        free = research_slots(level, researching, in_progress)
        if in_progress is not None:
            logging.info(f"[{self.info['@Name']}] Advanced Engineering level {level}: {free} of "
                         f"{construction_capacity(level)} construction slots free for research ({in_progress} under "
                         "way).")
        return free

    def _constructionsInProgress(self, researching):
        """Rooms, research and the ship upgrade under way, from one ship read; None when the ship is not read."""
        try:
            ship = self._shipRecord() if self.getShipByUserId() else None
        except Exception as e:
            logging.warning(f"[{self.info['@Name']}] Advanced Engineering: ship not read: {redact_secrets(str(e))}; "
                            "at most one research starts.")
            return None
        if ship is None:
            logging.warning(f"[{self.info['@Name']}] Advanced Engineering: ship not read; at most one research starts.")
            return None
        return constructions_in_progress(ship, researching)

    def _researchLevels(self):
        """Research family (line) -> highest completed course, by ``sdk.training.parse``'s contract.

        Each list is fetched at most once per client. A failed fetch leaves its attribute absent (never a None
        placeholder), so readers that fetch on a missing attribute still do.
        """
        attempted = self.__dict__.setdefault("_researchFetchAttempted", set())
        for attribute, fetch in (("allResearches", self.listAllResearches),
                                 ("allResearchDesigns", self.listAllResearchDesigns2)):
            if not hasattr(self, attribute) and attribute not in attempted:
                attempted.add(attribute)
                try:
                    fetch()
                except ExpatError:
                    logging.error("Research data could not be parsed.")
        return parse_research_family_levels(getattr(self, "allResearches", None),
                                            getattr(self, "allResearchDesigns", None))

    def getResearchLevel(self, researchName: str) -> int:
        """The highest completed course of a research line ("Fitness 201" completed -> 201).

        The line and its level follow ``sdk.training.parse.research_course``, the parser crew training uses: a
        course's line is its root design's family, and an unnumbered completed design is level 1.

        Args:
            researchName: The research line, e.g. "Fitness" or "Education"; a course number in it is ignored.

        Returns:
            The course number, or 0 when no course of that line is completed or the research lists are unavailable.
        """
        return self._researchLevels().get(research_course(researchName)[0], 0)

    def hasResearch(self, researchName: str, minLevel: int = 1) -> bool:
        """Whether this account has completed a course of a research line at or above ``minLevel``.

        Args:
            researchName: Name of the research line (e.g., "Fitness", "Education")
            minLevel: Minimum required course (e.g., 101, 201, 202, 203)

        Returns:
            True if the highest completed course is >= minLevel
        """
        return self.getResearchLevel(researchName) >= minLevel

    def upgradeRoom(self, roomId, upgradeRoomDesignId):
        """Request one room upgrade (UpgradeRoom2) and return the raw response.

        This is the single request ``upgradeRooms`` issues per eligible room.
        It performs no eligibility or cost checks of its own; callers decide.
        """
        url = f"https://api.pixelstarships.com/RoomService/UpgradeRoom2?roomId={roomId}&upgradeRoomDesignId={upgradeRoomDesignId}&accessToken={self.accessToken}"
        return self.request(url, "POST")

    def upgradeShip(self, design_id):
        """Request a hull upgrade to ``design_id`` (ShipService/UpgradeShip) and return the raw response.

        Sent as a POST, like the client's other ship-changing calls, with the client's time as
        ``clientDateTime``. It makes no eligibility or cost checks of its own; callers decide.
        ``self.upgradeShipReply`` keeps a sanitized summary of the reply for the log and for any
        caller that journals it (HTTP status, element names, error or message text; never the raw
        body), built the way ``place_room_reply`` builds one for BuyRoom2. Nothing here decides whether the
        upgrade happened: no reply to this call has been captured, so only a later ship read can.
        """
        url = (
            f"{self.baseUrl}/ShipService/UpgradeShip?shipDesignId={design_id}"
            f"&accessToken={self.accessToken}&clientDateTime={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}"
        )
        self.upgradeShipReply = None  # never left over from an earlier call
        r = self.request(url, "POST")
        summary = place_room_reply(r)
        summary.pop("success_shape", None)  # a BuyRoom2 notion; a ship read decides a hull upgrade
        self.upgradeShipReply = summary
        return r

    def nextHullDesign(self):
        """The ``ShipDesign`` record the ship's hull upgrades to next, or None (the reason is logged).

        Pixel Starships has one hull design per race per level, so the next hull is the design one
        level above the ship's whose ``@RaceId`` (and ``@ShipType``, when the current design has one)
        matches the ship's current design. Reads only the loaded ``shipByUserId`` and ``shipDesigns``;
        it sends nothing. Returns None when the ship or its current design is unknown, the race or
        level is unknown, the ship's level disagrees with its design's, or there is not exactly one
        candidate.
        """
        name = self.info.get("@Name", "")
        ship = self._shipRecord()
        if not ship:
            logging.info(f"[{name}] No next hull: ship data unavailable.")
            return None
        designs = _extract_collection(getattr(self, "shipDesigns", None), "ShipDesign")
        current_id = ship.get("@ShipDesignId")
        current = [design for design in designs if current_id and design.get("@ShipDesignId") == current_id]
        if len(current) != 1:
            logging.info(f"[{name}] No next hull: {len(current)} design records for the ship's design {current_id}.")
            return None
        race = (current[0].get("@RaceId") or "").strip()
        if not race:
            logging.info(f"[{name}] No next hull: the race of the ship's design {current_id} is unknown.")
            return None

        def as_level(value):
            text = str(value).strip() if value is not None else ""
            return int(text) if text.isdigit() else None

        level = as_level(current[0].get("@ShipLevel"))
        ship_level = as_level(ship.get("@ShipLevel"))
        if level is None:
            level = ship_level
        if level is None:
            logging.info(f"[{name}] No next hull: the ship's level is unknown.")
            return None
        if ship_level is not None and ship_level != level:
            logging.info(f"[{name}] No next hull: the ship is level {ship_level} but its design {current_id} "
                         f"is level {level}.")
            return None
        ship_type = (current[0].get("@ShipType") or "").strip()
        candidates = [
            design for design in designs
            if as_level(design.get("@ShipLevel")) == level + 1
            and (design.get("@RaceId") or "").strip() == race
            and (not ship_type or (design.get("@ShipType") or "").strip() == ship_type)
        ]
        if len(candidates) != 1:
            ids = ", ".join(str(design.get("@ShipDesignId")) for design in candidates)
            logging.info(
                f"[{name}] No next hull: {len(candidates)} level {level + 1} hull designs for race {race}"
                + (f" ({ids})." if ids else ".")
            )
            return None
        return candidates[0]

    def _tryUpgradeShip(self):
        """Request one hull upgrade to the next hull of the ship's race, and confirm it with a ship read.

        Returns True only when a ship read after the request shows the target design as the ship's
        design (an instant upgrade) or as its ``@UpgradeShipDesignId`` (an upgrade under way). A
        reply alone never counts: an unchanged ship means the upgrade did not happen.
        """
        name = self.info.get("@Name", "")
        try:
            if not getattr(self, "shipByUserId", None) and not self.getShipByUserId():
                return False
            ship = self._shipRecord()
            if not ship:
                return False
            if ship.get("@UpgradeShipDesignId") not in (None, "", "0"):
                logging.info(f"[{name}] A hull upgrade is already under way; not requesting another.")
                return False
            if not _extract_collection(getattr(self, "shipDesigns", None), "ShipDesign") and not self.listAllDesigns4():
                logging.info(f"[{name}] Hull designs unavailable; not upgrading the ship.")
                return False

            design = self.nextHullDesign()
            if design is None:
                return False
            target = design.get("@ShipDesignId")
            if not target:
                logging.warning(f"[{name}] The next hull design has no @ShipDesignId; not upgrading.")
                return False
            cost_text = str(design.get("@MineralCost") or "").strip()
            if not cost_text.isdigit():
                logging.warning(f"[{name}] Invalid mineral cost for hull design {target}; not upgrading.")
                return False
            mineral_cost = int(cost_text)
            current_minerals = int(self.mineralTotal) if self.mineralTotal else 0
            if current_minerals < mineral_cost:
                logging.info(
                    f"[{name}] Insufficient minerals for hull upgrade to design {target}: "
                    f"need {mineral_cost}, have {current_minerals}."
                )
                return False

            logging.info(f"[{name}] Requesting hull upgrade to design {target} (cost: {mineral_cost} minerals).")
            self.upgradeShip(target)
            reply = redact_secrets(str(getattr(self, "upgradeShipReply", None)))
            if not self.getShipByUserId():
                logging.warning(f"[{name}] Could not read the ship after the hull upgrade request; reply {reply}.")
                return False
            ship = self._shipRecord() or {}
            if target in (ship.get("@UpgradeShipDesignId"), ship.get("@ShipDesignId")):
                logging.info(f"[{name}] Hull upgrade to design {target} confirmed by a ship read.")
                return True
            logging.warning(f"[{name}] Ship not upgraded to hull design {target}; reply {reply}.")
            return False
        except Exception:
            logging.exception(f"[{name}] Error attempting ship upgrade", exc_info=True)
            return False

    def placeRoom(self, roomDesignId, row, column):
        """Buy one room and place its top-left cell at ``row``, ``column`` (BuyRoom2; SPEC-13, S13-R2).

        The query reproduces the owner's sanitized capture in
        ``tests/fixtures/live_sanitized/rooms/buy_room2.json``: ``roomDesignId``,
        ``column``, ``row``, ``constructionStartDate`` (the client's time) and
        ``accessToken``, in that order, with no body and no checksum. It is sent
        as a POST, like the client's other room-changing calls: the capture
        records a GET, but the live server answered HTTP 405 to a GET in both
        placement runs of 2026-11-13 (43389706745, 43391935925). No existing
        code path calls it, and it makes no eligibility or cost checks of its own.

        Returns ``True`` only for a success reply: a ``Room`` of that design at
        that row and column, under ``RoomService/BuyRoom`` (what the live server
        sends to the POST, run 43393262041) or ``RoomService/BuyRoom2`` (the
        owner's capture). Any other response,
        including an error, is returned raw. No refusal response has been
        captured, so the runner treats it as ambiguous and a later ship read
        decides.
        """
        url = (
            f"{self.baseUrl}/RoomService/BuyRoom2?roomDesignId={roomDesignId}&column={column}&row={row}"
            f"&constructionStartDate={DotNet.validDateTime():%Y-%m-%dT%H:%M:%S}&accessToken={self.accessToken}"
        )
        self.placeRoomReply = None  # never left over from an earlier call
        r = self.request(url, "POST")
        self.placeRoomReply = place_room_reply(r)
        try:
            service = xmltodict.parse(r.content, xml_attribs=True)["RoomService"]
            reply = next(service[name] for name in PLACE_ROOM_REPLY_ELEMENTS if name in service)
            room = reply["Room"]
        except Exception:
            return r
        if (
            isinstance(room, dict)
            and room.get("@RoomDesignId") == str(roomDesignId)
            and room.get("@Row") == str(row)
            and room.get("@Column") == str(column)
        ):
            self.placeRoomReply["success_shape"] = True
            return True
        return r

    def upgradeRooms(self):
        try:
            if not hasattr(self, "roomDesigns"):
                self.listRoomDesigns2()

            raw_rd = getattr(self, "roomDesigns", None)
            room_designs = _extract_collection(raw_rd, "RoomDesign")
            if not room_designs:
                logging.info("Room design data unavailable; skipping room upgrades.")
                if raw_rd is None or not isinstance(raw_rd, dict) or "errorMessage" in str(raw_rd):
                    return False
                return True

            # Pass after pass until a pass requests nothing: an upgrade's collection can fund another. Each room is
            # requested at most once per run, so a rejected upgrade is never resent and the loop always ends.
            requested_rooms: set = set()
            ship_upgrade_tried = False
            while True:
                self.listUpgradingRooms()  # reads the ship into shipByUserId
                shipByUserId = getattr(self, "shipByUserId", None)
                if not shipByUserId:
                    logging.info("Ship data unavailable; stopping room upgrades.")
                    break

                requested_this_pass = False
                restart_scan = False
                for room in _extract_collection(shipByUserId, "Room"):
                    if restart_scan:
                        break
                    roomId = room.get("@RoomId")
                    roomStatus = room.get("@RoomStatus")
                    roomDesignId = room.get("@RoomDesignId")
                    roomName = ""
                    upgradeRoomDesignId = ""
                    upgradeRoomName = ""

                    for roomDesignData in room_designs:
                        if roomDesignId == roomDesignData.get("@RoomDesignId"):
                            roomName = "".join(roomDesignData.get("@RoomName", ""))
                        if roomDesignId == roomDesignData.get("@UpgradeFromRoomDesignId"):
                            upgradeRoomDesignId = roomDesignData.get("@RoomDesignId")
                            upgradeRoomName = "".join(roomDesignData.get("@RoomName", ""))
                            cost_str = roomDesignData.get("@PriceString", "")
                            cost = cost_str.split(":") if cost_str else [""]
                            if (cost[0] == "mineral") and (
                                len(cost) > 1 and int(cost[1]) > int(self.mineralTotal)
                            ):
                                continue

                            if (cost[0] == "gas") and (
                                len(cost) > 1 and int(cost[1]) > int(self.gasTotal)
                            ):
                                continue

                            if (
                                roomName
                                and upgradeRoomName
                                and (roomStatus != "Upgrading")
                                and upgradeRoomDesignId != "0"
                                and roomId not in requested_rooms
                            ):
                                logging.info(
                                    f'[{self.info["@Name"]}] Upgrading {roomName} to {upgradeRoomName}.'
                                )
                                requested_rooms.add(roomId)
                                r = self.upgradeRoom(roomId, upgradeRoomDesignId)
                                roomName = ""
                                upgradeRoomName = ""
                                blocker = next((msg for msg in ROOM_UPGRADE_BLOCKERS if r and msg in r.text), None)
                                if blocker == SHIP_UPGRADE_REQUIRED and not ship_upgrade_tried:
                                    # At most one hull upgrade per run, so the loop stays bounded.
                                    ship_upgrade_tried = True
                                    logging.info(f'[{self.info["@Name"]}] Ship upgrade required for room upgrade.')
                                    if self._tryUpgradeShip():
                                        logging.info(f'[{self.info["@Name"]}] Ship upgraded, restarting room upgrade scan.')
                                        requested_rooms.clear()  # rooms refused at the old hull level may now upgrade
                                        restart_scan = True
                                        break
                                if blocker:
                                    logging.info(f'[{self.info["@Name"]}] Blocker encountered: {blocker}')
                                    self.max_room_upgrades = True
                                    return True
                                self.collectAllResources()
                                requested_this_pass = True

                if restart_scan:
                    continue
                if not requested_this_pass:
                    logging.info("No more rooms to upgrade or insufficient resources.")
                    break

            return True
        except Exception:
            logging.exception("Unable to upgrade rooms.", exc_info=True)
            return False

    def listUpgradingRooms(self):
        self.getShipByUserId()
        shipByUserId = getattr(self, "shipByUserId", None)
        room_designs = _extract_collection(getattr(self, "roomDesigns", None), "RoomDesign")
        if shipByUserId and room_designs:
            if "ShipService" not in shipByUserId:
                logging.debug(f"{shipByUserId=}")
            rooms = _extract_collection(shipByUserId, "Room")
            for room in rooms:
                if room.get("@RoomStatus") == "Upgrading":
                    for roomDesignData in room_designs:
                        if room.get("@RoomDesignId") == roomDesignData.get("@RoomDesignId"):
                            logging.info(
                                f"[{self.info['@Name']}] {''.join(roomDesignData.get('@RoomName', ''))} is currently being upgraded."
                            )

    def listAllResearchDesigns2(self):
        return self._fetchDesignList("ResearchService/ListAllResearchDesigns2", "ResearchDesignVersion",
                                     "allResearchDesigns")

    def _researchDesign(self, researchDesignId) -> dict:
        """The loaded research design record with this id, or ``{}`` when designs are not loaded or it is unknown."""
        designs = _extract_collection(getattr(self, "allResearchDesigns", None), "ResearchDesign")
        return next((d for d in designs if d.get("@ResearchDesignId") == str(researchDesignId)), {})

    def _researchLabel(self, researchDesignId) -> str:
        """``research <name> (design <id>)`` from the loaded designs; ``research design <id>`` when the name is unknown."""
        name = self._researchDesign(researchDesignId).get("@ResearchName")
        if isinstance(name, str) and name.strip():
            return f"research {name.strip()} (design {researchDesignId})"
        return f"research design {researchDesignId}"

    def _requiredLabLevelSuffix(self, researchDesignId) -> str:
        """`` (lab level N)`` from the design's ``@RequiredLabLevel`` when it is a positive whole number, else ``""``."""
        level = self._researchDesign(researchDesignId).get("@RequiredLabLevel")
        if isinstance(level, str) and level.isdigit() and int(level) > 0:
            return f" (lab level {int(level)})"
        return ""

    def addResearch(self, researchDesignId):
        url = f"https://api.pixelstarships.com/ResearchService/AddResearch?researchDesignId={researchDesignId}&researchStartDate={'{0:%Y-%m-%dT%H:%M:%S}'.format(DotNet.validDateTime())}&accessToken={self.accessToken}"
        r = self.request(url, "POST")
        if r and "Please upgrade your lab room." in r.text:
            logging.info(f"Skipped {self._researchLabel(researchDesignId)}: lab upgrade required"
                         f"{self._requiredLabLevelSuffix(researchDesignId)}.")
            return "LAB_UPGRADE_REQUIRED"
        if not r or "errorMessage" in r.text:
            return False
        return True

    def rebuildAmmo(self) -> bool:
        """Restock ammo, android, craft, module, and charge items.

        The categories are sent in order. Returns True only when every RebuildAmmo3 succeeded; the first refused
        category (for example "Not enough resources."), HTTP error or unreadable reply stops the rearm (no further
        RebuildAmmo3 is sent) and makes it False, so a battle never starts on a ship that was not fully rearmed.

        Uses RebuildAmmo3 with checksum derived from configuration values.
        Requires checksum_key and savy_checksum configuration settings.

        Checksum formula (URL parameter order: ammoCategory + clientDateTime + accessToken + checksum_key):
        preimage = ammoCategory + clientDateTime + accessToken + checksum_key
        encrypted = preimage + savy_checksum
        checksum = MD5(encrypted)
        """
        from sdk.security import checksum_rebuild_ammo3
        # These must be provided via configuration - no fallback to hardcoded values
        checksum_key = self.settings.get("checksum_key")
        savy_checksum = self.settings.get("savy_checksum")

        if not checksum_key or not savy_checksum:
            raise ConfigurationError(
                "RebuildAmmo3 requires checksum_key and savy_checksum configuration "
                "values compatible with the installed game version."
            )

        if not self.accessToken:
            raise ConfigurationError("RebuildAmmo3 requires accessToken (must be logged in)")

        ammoCategories = [
            "None",
            "Ammo",
            "Android",
            "Craft",
            "Module",
            "Charge",
        ]
        for ammoCategory in ammoCategories:
            if ammoCategory == "None":
                logging.info(f'[{self.info["@Name"]}] Restocking all ammo items.')
            else:
                logging.info(
                    f'[{self.info["@Name"]}] Restocking {ammoCategory.lower()} items.'
                )
            ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
            checksum = checksum_rebuild_ammo3(
                ammo_category=ammoCategory,
                client_date_time=ts,
                access_token=self.accessToken,
                checksum_key=checksum_key,
                savy_checksum=savy_checksum,
            )
            url = f"{self.baseUrl}/RoomService/RebuildAmmo3?ammoCategory={ammoCategory}&clientDateTime={ts}&checksum={checksum}&accessToken={self.accessToken}"
            logging.debug(redact_secrets(f"{url=}"))
            r = self.request(url, "POST")
            if _parse_reply(r) is None:
                body = getattr(r, "text", "") or ""
                logging.warning(f'[{self.info["@Name"]}] RebuildAmmo3 {ammoCategory} failed: {body[:200]}')
                logging.warning(f'[{self.info["@Name"]}] Rearm incomplete: RebuildAmmo3 refused for {ammoCategory}; '
                                'no further category is sent.')
                return False
        return True

    def updateMarkerMovement(self, marker_id: str) -> bool:
        """Update marker movement for collecting resources from galaxy markers.

        Uses UpdateMarkerMovement with verified checksum formula.

        Checksum formula:
        preimage = markerId + clientDateTime + accessToken + checksumKey
        encrypted = preimage + savyChecksum
        checksum = MD5(encrypted)
        """
        from sdk.security import checksum_update_marker_movement
        checksum_key = self.settings.get("checksum_key")
        savy_checksum = self.settings.get("savy_checksum")

        if not checksum_key or not savy_checksum:
            raise ConfigurationError(
                "UpdateMarkerMovement requires checksum_key and savy_checksum configuration "
                "values compatible with the installed game version."
            )

        if not self.accessToken:
            raise ConfigurationError("UpdateMarkerMovement requires accessToken (must be logged in)")

        ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
        checksum = checksum_update_marker_movement(
            marker_id=marker_id,
            client_date_time=ts,
            access_token=self.accessToken,
            checksum_key=checksum_key,
            savy_checksum=savy_checksum,
        )
        url = f"{self.baseUrl}/GalaxyService/UpdateMarkerMovement?starSystemMarkerId={marker_id}&clientDateTime={ts}&checksum={checksum}&accessToken={self.accessToken}"
        logging.debug(redact_secrets(f"{url=}"))
        r = self.request(url, "POST")
        if "errorMessage=" in r.text:
            logging.warning(f'[{self.info["@Name"]}] UpdateMarkerMovement failed: {r.text[:200]}')
            return False
        return True

    def collectMarker2(self, marker_id: str) -> bool:
        """Collect a galaxy marker (resources, rewards) using the CollectMarker2 endpoint.

        Uses the same verified checksum formula as UpdateMarkerMovement (same Galaxy
        marker endpoint family):
            MD5(starSystemMarkerId + clientDateTime + accessToken + ChecksumKey + SavyChecksum)

        Args:
            marker_id: Star system marker ID to collect.
        """
        from sdk.security import checksum_collect_marker2
        checksum_key = self.settings.get("checksum_key")
        savy_checksum = self.settings.get("savy_checksum")

        if not checksum_key or not savy_checksum:
            raise ConfigurationError(
                "CollectMarker2 requires checksum_key and savy_checksum configuration "
                "values compatible with the installed game version."
            )

        if not self.accessToken:
            raise ConfigurationError("CollectMarker2 requires accessToken (must be logged in)")

        ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
        checksum = checksum_collect_marker2(
            marker_id=marker_id,
            client_date_time=ts,
            access_token=self.accessToken,
            checksum_key=checksum_key,
            savy_checksum=savy_checksum,
        )
        url = f"{self.baseUrl}/GalaxyService/CollectMarker2?starSystemMarkerId={marker_id}&clientDateTime={ts}&checksum={checksum}&accessToken={self.accessToken}"
        logging.debug(redact_secrets(f"{url=}"))
        r = self.request(url, "POST")
        if "errorMessage=" in r.text:
            logging.warning(f'[{self.info["@Name"]}] CollectMarker2 failed: {r.text[:200]}')
            return False
        return True

    def findMiningDrones(self) -> list:
        """Find the account's mining drones on the star map.

        Calls ListStarSystemMarkersAndUserMarkers and keeps the StarSystemMarkers with
        MarkerType="Mining" and IsCollected="false" whose id is also an uncollected UserMarker (a drone this
        account deployed) and whose star system is known (``_marker_system``). Other accounts' drones and drones
        with no known star system are counted in one INFO line, never travelled to.

        Returns:
            A list of dicts, each with keys: markerId, starSystemId,
            missionDesignId, missionEventId, rewardString, isRepeatable.
        """
        if not self.accessToken:
            return []

        try:
            self.listStarSystemMarkersAndUserMarkers()
        except Exception as e:
            logging.error(
                f"[{self.info.get('@Name', '')}] "
                f"findMiningDrones: ListStarSystemMarkersAndUserMarkers failed: "
                f"{redact_secrets(str(e))}"
            )
            return []

        galaxy = self._markerListing()
        if galaxy is None:
            return []

        owned = set(_owned_marker_ids(galaxy))
        drones = []
        not_owned = unplaced = 0
        for m in _extract_collection(galaxy, "StarSystemMarker"):
            if m.get("@MarkerType") != "Mining" or _marker_collected(m):
                continue
            if m.get("@StarSystemMarkerId") not in owned:
                not_owned += 1
                continue
            star_system = _marker_system(m)
            if star_system is None:
                unplaced += 1
                continue
            drone = {
                "markerId": m.get("@StarSystemMarkerId", ""),
                "starSystemId": star_system,
                "missionDesignId": m.get("@MissionDesignId", "0"),
                "missionEventId": m.get("@MissionEventId", "0"),
                "rewardString": m.get("@RewardString", ""),
                "isRepeatable": m.get("@IsRepeatable", "false").lower() == "true",
            }
            drones.append(drone)

        if not_owned or unplaced:
            char_name = self.info.get("@Name", "") if isinstance(self.info, dict) else ""
            logging.info(f"[{char_name}] Ignored {not_owned + unplaced} mining marker(s): "
                         f"{not_owned} not deployed by this account, {unplaced} with no known star system")
        return drones

    def goToStarSystem(self, star_system_id: str) -> str | None:
        """Travel to a star system.

        Sends a GoTo request to the galaxy service. Returns the
        StarSystemArrivalDate from the response, or None on failure.

        Args:
            star_system_id: Target star system ID.

        Returns:
            ISO-format arrival timestamp string, or None on error.
        """
        from sdk.security import checksum_go_to

        checksum_key = self.settings.get("checksum_key")
        savy_checksum = self.settings.get("savy_checksum")
        if not checksum_key or not savy_checksum:
            logging.warning(
                f"[{self.info.get('@Name', '')}] goToStarSystem skipped: "
                "checksum_key/savy_checksum not configured"
            )
            return None

        if not self.accessToken:
            return None

        ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
        checksum = checksum_go_to(
            star_system_id=star_system_id,
            client_date_time=ts,
            access_token=self.accessToken,
            checksum_key=checksum_key,
            savy_checksum=savy_checksum,
        )
        url = (
            f"{self.baseUrl}/GalaxyService/GoTo?starSystemId={star_system_id}"
            f"&clientDateTime={ts}&checksum={checksum}&accessToken={self.accessToken}"
        )
        logging.debug(redact_secrets(f"{url=}"))
        r = self.request(url, "POST")
        if not r or "errorMessage=" in r.text:
            logging.warning(
                f"[{self.info.get('@Name', '')}] GoTo({star_system_id}) failed: "
                f"{r.text[:200] if r else 'no response'}"
            )
            return None

        try:
            parsed = xmltodict.parse(r.content, xml_attribs=True)
            ship = parsed.get("GalaxyService", {}).get("GoTo", {}).get("Ship", {})
            arrival = ship.get("@StarSystemArrivalDate", "")
            current_ss = ship.get("@StarSystemId", "")
            logging.info(
                f"[{self.info.get('@Name', '')}] GoTo({star_system_id}): "
                f"now at StarSystem {current_ss}, arrives {arrival}"
            )
            return arrival
        except Exception as e:
            logging.error(f"GoTo parse error: {redact_secrets(str(e))}")
            return None

    def speedUpTravelling(self) -> bool:
        """Speed up ship travel, eliminating remaining travel time.

        Sends a SpeedUpTravelling request that instantly completes the
        current journey. Not called by the daily run until galaxy-live-capture shows it is free: the game client has
        separate paid and free travel-rush buttons, so this may be a starbux rush.

        Returns:
            True if the server responded with Success, False otherwise.
        """
        from sdk.security import checksum_speedup_travelling

        checksum_key = self.settings.get("checksum_key")
        savy_checksum = self.settings.get("savy_checksum")
        if not checksum_key or not savy_checksum:
            logging.warning(
                f"[{self.info.get('@Name', '')}] speedUpTravelling skipped: "
                "checksum_key/savy_checksum not configured"
            )
            return False

        if not self.accessToken:
            return False

        ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
        checksum = checksum_speedup_travelling(
            client_date_time=ts,
            access_token=self.accessToken,
            checksum_key=checksum_key,
            savy_checksum=savy_checksum,
        )
        url = (
            f"{self.baseUrl}/GalaxyService/SpeedUpTravelling"
            f"?checksum={checksum}&clientDateTime={ts}&accessToken={self.accessToken}"
        )
        logging.debug(redact_secrets(f"{url=}"))
        r = self.request(url, "POST")
        if not r or "errorMessage=" in r.text:
            logging.warning(
                f"[{self.info.get('@Name', '')}] SpeedUpTravelling failed: "
                f"{r.text[:200] if r else 'no response'}"
            )
            return False

        if "Success" in r.text:
            logging.info(
                f"[{self.info.get('@Name', '')}] SpeedUpTravelling: Success"
            )
            return True
        return False

    def waitForArrival(
        self, arrival_date: str, max_wait: int = 300, poll_interval: int = 15
    ) -> bool:
        """Wait for the ship to arrive at its destination. It only waits: it never speeds the trip up.

        Sleeps ``poll_interval`` seconds at a time, for at most ``max_wait`` seconds, until the arrival time has
        passed. The arrival is the server's UTC ``StarSystemArrivalDate`` (a naive date is read as UTC) and is
        compared with the current UTC time, so the result does not depend on the host's time zone (defect TZ2).
        SpeedUpTravelling is never called: it may be a paid (starbux) rush.

        Args:
            arrival_date: ISO-format timestamp from GoTo response
                (StarSystemArrivalDate).
            max_wait: Maximum seconds to wait before giving up (default 300).
            poll_interval: Seconds between checks (default 15).

        Returns:
            True if the ship has arrived, False on timeout or an unreadable arrival date.
        """
        if not arrival_date:
            return False

        arrival_dt = _utc_datetime(arrival_date)
        if arrival_dt is None:
            logging.error(
                f"[{self.info.get('@Name', '')}] "
                f"waitForArrival: cannot parse arrival_date='{arrival_date}'"
            )
            return False

        now = datetime.datetime.now(datetime.timezone.utc)
        remaining = (arrival_dt - now).total_seconds()

        if remaining <= 0:
            logging.info(
                f"[{self.info.get('@Name', '')}] "
                f"Ship already arrived (arrival {arrival_date})"
            )
            return True

        # Wait for arrival by polling
        logging.info(
            f"[{self.info.get('@Name', '')}] "
            f"Waiting for arrival at {arrival_date} ({int(remaining)}s remaining)"
        )

        waited = 0
        while waited < max_wait:
            sleep_time = min(poll_interval, max_wait - waited)
            time.sleep(sleep_time)
            waited += sleep_time

            now = datetime.datetime.now(datetime.timezone.utc)
            if now >= arrival_dt:
                logging.info(
                    f"[{self.info.get('@Name', '')}] Ship arrived at {arrival_date}"
                )
                return True

        logging.warning(
            f"[{self.info.get('@Name', '')}] "
            f"waitForArrival timed out after {max_wait}s (arrival {arrival_date})"
        )
        return False

    def collectMiningDronesWithTravel(self) -> int:
        """Find the account's mining drones, travel to them, and collect them.

        The full flow is:
        1. Find the account's uncollected mining drones (findMiningDrones).
        2. Read the ship. If it is travelling, or its location cannot be read (it may be travelling), stop: no GoTo
           in mid-flight and no collect the server would refuse.
        3. For each drone at a star system different from the ship's current
           position:
           a. Call GoTo to travel there.
           b. Wait for arrival (waitForArrival: UTC, up to 300 s; never SpeedUpTravelling).
           c. If the ship has not arrived, or a fresh GetShipByUserId does not show it at the drone's star system
              (not travelling), do not collect, and stop drone travel for this run (another GoTo would redirect the
              ship in mid-flight).
        4. Call CollectMarker2 to collect the mining drone.

        Skips drones that are already collected (tracks via dronesCollected).

        Returns:
            The number of mining drones successfully collected (0 when none was found), or False when
            there is no session to search with.
        """
        if not self.accessToken:
            return False

        char_name = self.info.get("@Name", "") if isinstance(self.info, dict) else ""
        drones = self.findMiningDrones()
        if not drones:
            logging.info(f"[{char_name}] No uncollected mining drones found")
            return 0

        logging.info(
            f"[{char_name}] Found {len(drones)} uncollected mining drone(s)"
        )

        current_star_system, travelling = self._readShipPosition()
        if travelling:
            logging.info(f"[{char_name}] Ship is travelling; no drone travel or collection this run")
            return 0
        if current_star_system is None:  # it may be in flight: a GoTo would redirect it
            logging.info(f"[{char_name}] Ship's star system could not be read; no drone travel or collection this run")
            return 0

        collected = 0
        for drone in drones:
            marker_id = drone["markerId"]
            if not marker_id:
                continue
            if marker_id in self.dronesCollected:
                continue

            target_ss = drone["starSystemId"]
            logging.info(
                f"[{char_name}] Processing mining drone {marker_id} "
                f"at StarSystem {target_ss}"
            )

            # Travel if needed
            if target_ss != current_star_system:
                arrival = self.goToStarSystem(target_ss)
                if not arrival:
                    logging.warning(
                        f"[{char_name}] GoTo failed for drone {marker_id}, skipping"
                    )
                    continue

                if not self.waitForArrival(arrival):
                    # Still in transit: a collect would be refused and another GoTo would redirect the ship.
                    logging.info(
                        f"[{char_name}] Ship has not arrived at StarSystem {target_ss} for drone {marker_id}; "
                        "not collecting, and no more drone travel this run"
                    )
                    break

                # The clock says arrived; only the ship record proves it (at the drone's system, not travelling).
                arrived_at, _ = self._readShipPosition()
                if arrived_at != target_ss:
                    logging.info(
                        f"[{char_name}] Ship is not confirmed at StarSystem {target_ss} for drone {marker_id}; "
                        "not collecting, and no more drone travel this run"
                    )
                    break
                current_star_system = target_ss

            # Collect the drone
            try:
                if self.collectMiningDrone(marker_id):
                    collected += 1
                    logging.info(
                        f"[{char_name}] Collected mining drone {marker_id}"
                    )
                else:
                    logging.warning(
                        f"[{char_name}] CollectMiningDrone({marker_id}) returned False"
                    )
            except Exception as e:
                logging.error(
                    f"[{char_name}] CollectMiningDrone({marker_id}) failed: "
                    f"{redact_secrets(str(e))}"
                )

        if collected:
            logging.info(
                f"[{char_name}] Collected {collected} mining drone(s)"
            )
        return collected

    def getCrewInfo(self):
        try:
            character_list = []
            self.listAllCharactersOfUser()
            characters = _extract_collection(getattr(self, "allCharactersOfUser", {}), "Character")
            if not characters:
                if not getattr(self, "allCharactersOfUser", {}):
                    logging.error("ListAllCharactersOfUser endpoint failed.")
                    return False
                return True
            for character in characters:
                name = character.get("@CharacterName")
                if name:
                    character_list.append(name)
            if character_list:
                logging.info(
                    f"[{self.info.get('@Name', '')}] List of characters: {', '.join(character_list)}"
                )
            return True
        except Exception as e:
            logging.error(f"getCrewInfo failed: {redact_secrets(str(e))}")
            return False

    def analyzeShipLayout(self):
        """Analyze the current ship layout and log recommendations.

        Reads ship data (getShipByUserId) and room designs (listAllDesigns4)
        to evaluate armor coverage, repair proximity, weapon distribution,
        and power balance.  Logs a formatted report with recommendations.

        This is a read-only analysis — it does not modify the ship.
        """
        try:
            from sdk.ship_layout import (
                parse_rooms, analyze_layout, format_analysis_report,
            )

            # Ensure ship data is loaded
            if not hasattr(self, "shipByUserId") or not self.shipByUserId:
                if not self.getShipByUserId():
                    logging.warning(f"[{self.info.get('@Name', '')}] Cannot analyze layout: ship data unavailable")
                    return False

            # Ensure room designs are loaded
            if not hasattr(self, "roomDesigns") or not self.roomDesigns:
                if not self.listRoomDesigns2():
                    logging.warning(f"[{self.info.get('@Name', '')}] Cannot analyze layout: room designs unavailable")
                    return False

            # Extract ship data
            ship = self._shipRecord()
            if ship is None:
                logging.warning(f"[{self.info.get('@Name', '')}] Cannot analyze layout: Ship data unavailable")
                return False
            ship_name = ship.get("@ShipName", "")
            ship_level = int(ship.get("@ShipLevel", 0))
            ship_design_id = ship.get("@ShipDesignId", "")

            # Extract room designs
            room_design_list = _extract_collection(self.roomDesigns, "RoomDesign")

            # Parse and analyze
            rooms = parse_rooms(ship, room_design_list)
            analysis = analyze_layout(
                rooms, ship_name=ship_name, ship_level=ship_level,
                ship_design_id=ship_design_id,
            )

            report = format_analysis_report(analysis)
            for line in report.split("\n"):
                logging.info(f"[{ship_name}] {line}")

            return True
        except Exception as e:
            logging.error(f"analyzeShipLayout failed: {redact_secrets(str(e))}")
            return False

    def getMessages(self):
        try:
            if not self.listSystemMessagesForUser3():
                return False

            messages = _extract_collection(getattr(self, "systemMessagesForUser", {}), "Message")
            if not messages:
                return True

            for message in messages:
                activity_arg = message.get("@ActivityArgument", "")
                message_text = message.get("@Message", "")
                message_id = message.get("@MessageId")

                if activity_arg and activity_arg != "None" and isinstance(activity_arg, str) and ":" in activity_arg:
                    parts = activity_arg.split(":")
                    arg_type = parts[0]
                    arg_val = parts[1] if len(parts) > 1 else ""
                    logging.info(
                        f"[{self.info.get('@Name', '')}] {message_text} {arg_val} {arg_type} is collectable."
                    )
                    if arg_type not in ["gas", "mineral"] and message_id:
                        self.collectReward2(message_id)
                else:
                    logging.info(f"[{self.info.get('@Name', '')}] {message_text}")
                    if message_id:
                        self.actionMessage(message_id)
            return True
        except Exception as e:
            logging.error(f"getMessages failed: {redact_secrets(str(e))}")
            return False

    def listFinishTasks(self):
        try:
            self.listTasksOfAUser()
            self.listAllTaskDesigns2()
            tasks = _extract_collection(getattr(self, "tasksOfAUser", {}), "Task")
            task_designs = _extract_collection(getattr(self, "allTaskDesigns", {}), "TaskDesign")

            for task in tasks:
                logging.debug(f"{task=}")
                if task.get("@Collected") == "true":
                    for taskDesign in task_designs:
                        if taskDesign.get("@TaskDesignId") == task.get("@TaskDesignId"):
                            logging.info(
                                f"[{self.info.get('@Name', '')}] Completed task to {taskDesign.get('@Description', '')}."
                            )
            return True
        except Exception as e:
            logging.error(f"listFinishTasks failed: {redact_secrets(str(e))}")
            return False

    def collectTaskCompletion(self, taskDesignId):
        url = f"{self.baseUrl}/TaskService/CollectTaskCompletion?taskDesignId={taskDesignId}&accessToken={self.accessToken}"
        r = self.request(url, "POST")
        if "errorMessage" in r.text:
            return False
        return True

    def actionMessage(self, messageId):
        url = f"{self.baseUrl}/MessageService/ActionMessage?messageId={messageId}&accessToken={self.accessToken}"
        r = self.request(url, "GET")
        if r and "errorMessage" in r.text:
            return False
        return True

    def collectTaskReward(self):
        try:
            self.listTasksOfAUser()
            self.listAllTaskDesigns2()
            tasks = _extract_collection(getattr(self, "tasksOfAUser", {}), "Task")
            task_designs = _extract_collection(getattr(self, "allTaskDesigns", {}), "TaskDesign")

            for task in tasks:
                if task.get("@Collected") == "false" and task.get("@ProgressValue") != "0":
                    for taskDesign in task_designs:
                        if taskDesign.get("@TaskDesignId") == task.get("@TaskDesignId"):
                            if task.get("@ProgressValue") == taskDesign.get("@ObjectiveAmount"):
                                if self.collectTaskCompletion(task.get("@TaskDesignId")):
                                    logging.info(
                                        f"[{self.info.get('@Name', '')}] Collecting reward for objective: {taskDesign.get('@Name', '')}."
                                    )
            return True
        except Exception as e:
            logging.error(f"collectTaskReward failed: {redact_secrets(str(e))}")
            return False

    def heartbeat(self, force: bool = False):
        """Send HeartBeat4 to keep the game session alive.

        The official client sends this every ~60 seconds continuously.
        The server uses this to validate that the game session is active;
        without it, CreateBattle9 (and other actions) may return errors.

        Args:
            force: If True, send heartbeat even if <60s since last heartbeat.
                   Use this before critical operations like CreateBattle9.
        """
        if not force:
            if (
                divmod(
                    (datetime.datetime.utcnow() - self.user.lastHeartBeat).seconds,
                    60,
                )[0]
                == 0
            ):
                return False

        if not self.accessToken:
            self.quickReload()

        from sdk.security import checksum_heartbeat4
        ts_str = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
        checksum = checksum_heartbeat4(
            ticks=DotNet.get_time(),
            access_token=self.accessToken,
        )
        url = f"{self.baseUrl}/UserService/HeartBeat4?clientDateTime={ts_str}&checksum={checksum}&accessToken={self.accessToken}"
        r = self.session.request("POST", url, headers=self.headers)
        d = xmltodict.parse(r.content, xml_attribs=True)

        if "errorMessage" in r.text:
            logging.error(f"[{self.info['@Name']}] {d}")
            return False

        if "UserService" in d and d["UserService"]["HeartBeat"]["@success"] == "true":
            self.user.lastHeartBeat = datetime.datetime.utcnow()
            logging.info(f"[{self.info['@Name']}] Successful sent heartbeat.")
            return True

        return False

    def createBattle9(self, clientHp: int = 4000) -> bool:
        """Create a battle using the older CreateBattle9 endpoint.

        Uses CreateBattle9 endpoint with checksum (the actual endpoint used by the game client).

        Checksum formula (verified against capture: 8118b3ffc06d9e8b520c1b6956e7ca9a):
        preimage = clientDateTime + checksum_key
        encrypted = preimage + savy_checksum
        checksum = MD5(encrypted)

        Args:
            clientHp: Client HP to use for battle matchmaking (default 4000)

        Returns:
            True if battle created successfully, False otherwise
        """
        checksum_key = self.settings.get("checksum_key")
        savy_checksum = self.settings.get("savy_checksum")

        if not checksum_key or not savy_checksum:
            raise ConfigurationError(
                "CreateBattle9 requires checksum_key and savy_checksum configuration "
                "values compatible with the installed game version."
            )

        if not self.accessToken:
            raise ConfigurationError("CreateBattle9 requires accessToken (must be logged in)")

        ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
        # CreateBattle9 checksum (VERIFIED against capture): clientDateTime + checksum_key
        preimage = ts + checksum_key
        encrypted = preimage + savy_checksum
        checksum = hashlib.md5(encrypted.encode("utf-8")).hexdigest()

        url = f"{self.baseUrl}/BattleService/CreateBattle9?clientHp={clientHp}&clientDateTime={ts}&checksum={checksum}&accessToken={self.accessToken}"
        # Game client also sends the same params as form-encoded POST body
        post_data = f"clientDateTime={ts}&checksum={checksum}&accessToken={self.accessToken}"
        logging.debug(redact_secrets(f"{url=}"))
        r = self.request(url, "POST", data=post_data)
        parsed = _parse_reply(r)
        if parsed is None:
            body = getattr(r, "text", "") or ""
            logging.warning(f'[{self.info["@Name"]}] CreateBattle9 failed: {body[:200]}')
            return False

        # Log the raw response for debugging
        logging.debug(f'[{self.info["@Name"]}] CreateBattle9 response: {redact_secrets(r.text[:300])}')
        # createBattle9Result is assigned only once the battleId is validated: the fleet catalog
        # (sdk/actions/catalog.py) reads a replaced createBattle9Result as the "battle-created" evidence tier.
        # Extract battleId from response for subsequent calls.
        # The server returns <CreateBattle> not <CreateBattle9> as the wrapper element,
        # so we try both keys. (Verified against live CI run 31656147771.) A bare CreateBattle root is read too.
        battle_service = parsed.get("BattleService") or {}
        if not isinstance(battle_service, dict):
            battle_service = {}
        battle_wrapper = (
            battle_service.get("CreateBattle9")
            or battle_service.get("CreateBattle")
            or parsed.get("CreateBattle")
            or {}
        )
        try:
            battle_id = battle_wrapper["Battle"]["@BattleId"]
        except (KeyError, TypeError) as e:
            logging.warning(f'[{self.info["@Name"]}] Could not extract BattleId: {e}. Response structure: {redact_secrets(str(parsed)[:200])}; treating CreateBattle9 as failed')
            return False
        if not battle_id or str(battle_id) == "0":
            logging.warning(f'[{self.info["@Name"]}] Could not extract BattleId: {battle_id!r} is not a battle. Response structure: {redact_secrets(str(parsed)[:200])}; treating CreateBattle9 as failed')
            return False
        self.createBattle9Result = parsed
        self.lastBattleId = battle_id
        logging.info(f'[{self.info["@Name"]}] Created battle: {battle_id}')
        return True

    def acceptBattle5(self, battleId: str, itemDesignId: int = 0) -> bool:
        """Accept a battle using the AcceptBattle5 endpoint.

        Uses AcceptBattle5 endpoint with checksum.

        Checksum formula (VERIFIED against 3 mitmproxy captures):
        preimage = accessToken + battleId + clientDateTime
        encrypted = preimage + savy_checksum
        checksum = MD5(encrypted)

        Note: itemDesignId is NOT included in preimage, ChecksumKey is NOT used.

        Args:
            battleId: Battle ID from CreateBattle9 response
            itemDesignId: Item design ID (default 0) — NOT used in checksum

        Returns:
            True if battle accepted successfully, False otherwise
        """
        savy_checksum = self.settings.get("savy_checksum")

        if not savy_checksum:
            raise ConfigurationError(
                "AcceptBattle5 requires savy_checksum configuration "
                "value compatible with the installed game version."
            )

        if not self.accessToken:
            raise ConfigurationError("AcceptBattle5 requires accessToken (must be logged in)")

        if not battleId or str(battleId) == "0":
            logging.warning(f'[{self.info["@Name"]}] AcceptBattle5 not sent: no valid battleId.')
            return False

        ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
        # AcceptBattle5 checksum: accessToken + battleId + clientDateTime + savy_checksum
        # No itemDesignId, no checksum_key
        preimage = self.accessToken + battleId + ts
        encrypted = preimage + savy_checksum
        checksum = hashlib.md5(encrypted.encode("utf-8")).hexdigest()

        url = f"{self.baseUrl}/BattleService/AcceptBattle5?battleId={battleId}&itemDesignId={itemDesignId}&clientDateTime={ts}&checksum={checksum}&accessToken={self.accessToken}"
        # Game client also sends the same params as form-encoded POST body (verified against capture)
        post_data = f"battleId={battleId}&itemDesignId={itemDesignId}&clientDateTime={ts}&checksum={checksum}&accessToken={self.accessToken}"
        logging.debug(redact_secrets(f"{url=}"))
        r = self.request(url, "POST", data=post_data)
        parsed = _parse_reply(r)
        if parsed is None:
            body = getattr(r, "text", "") or ""
            logging.warning(f'[{self.info["@Name"]}] AcceptBattle5 failed: {body[:200]}')
            return False
        self.acceptBattle5Result = parsed
        return True

    def createStarBattle5(self, clientHp: int, searchNumber: int = 0, value: int = 0) -> bool:
            """Create a star battle (PvP matchmaking).

            Uses CreateStarBattle5 endpoint with checksum.
            Requires checksum_key and savy_checksum configuration settings.

            Checksum formula (original implementation with deviceKey and email):
            preimage = clientHp + clientDateTime + accessToken + searchNumber + value + deviceKey + email + checksumKey
            encrypted = preimage + savyChecksum
            checksum = MD5(encrypted)
            """
            checksum_key = self.settings.get("checksum_key")
            savy_checksum = self.settings.get("savy_checksum")

            if not checksum_key or not savy_checksum:
                raise ConfigurationError(
                    "CreateStarBattle5 requires checksum_key and savy_checksum configuration "
                    "values compatible with the installed game version."
                )

            if not self.accessToken:
                raise ConfigurationError("CreateStarBattle5 requires accessToken (must be logged in)")

            ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
            email = self.info.get("@Email", "unknown@unknown.com")
        
            from sdk.security import checksum_create_star_battle5
        
            checksum = checksum_create_star_battle5(
                client_hp=str(clientHp),
                client_date_time=ts,
                access_token=self.accessToken,
                search_number=str(searchNumber),
                value=str(value),
                device_key=self.device.key,
                email=email,
                checksum_key=checksum_key,
                savy_checksum=savy_checksum,
            )

            url = f"{self.baseUrl}/BattleService/CreateStarBattle5?clientHp={clientHp}&clientDateTime={ts}&checksum={checksum}&accessToken={self.accessToken}&searchNumber={searchNumber}&value={value}"
            logging.debug(redact_secrets(f"{url=}"))
            r = self.request(url, "POST")
            if r and "errorMessage=" in r.text:
                logging.warning(f'[{self.info["@Name"]}] CreateStarBattle5 failed: {r.text[:200]}')
                return False
        
            if r:
                self.createStarBattle5Result = xmltodict.parse(r.content, xml_attribs=True)
                # Extract battleId from response for subsequent calls
                try:
                    battle_id = self.createStarBattle5Result["BattleService"]["CreateStarBattle5"]["@battleId"]
                    self.lastBattleId = battle_id
                    logging.info(f'[{self.info["@Name"]}] Created battle: {battle_id}')
                except (KeyError, TypeError):
                    pass
                return True
            return False

    def verifyBattle2(
        self,
        battleId: str,
        clientOutcomeType: int,
        clientEndFrame: int,
        clientResultString: str,
        attackingShipHp: int,
        syncStatus: int = 0,
        battleSyncEntity: str = "",
        syncErrorType: int = 0,
        description: str = "",
        score: int = 0,
    ) -> bool:
        """Verify battle result with the server.
        
        Uses VerifyBattle2 endpoint with checksum.
        Requires checksum_key and savy_checksum configuration settings.
        """
        checksum_key = self.settings.get("checksum_key")
        savy_checksum = self.settings.get("savy_checksum")

        if not checksum_key or not savy_checksum:
            raise ConfigurationError(
                "VerifyBattle2 requires checksum_key and savy_checksum configuration "
                "values compatible with the installed game version."
            )

        ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
        # VerifyBattle2 checksum: battleId + clientOutcomeType + clientEndFrame + clientResultString + attackingShipHp + syncStatus + battleSyncEntity + syncErrorType + description + score + checksumKey
        preimage = (
            battleId
            + str(clientOutcomeType)
            + str(clientEndFrame)
            + clientResultString
            + str(attackingShipHp)
            + str(syncStatus)
            + battleSyncEntity
            + str(syncErrorType)
            + description
            + str(score)
            + checksum_key
        )
        encrypted = preimage + savy_checksum
        checksum = hashlib.md5(encrypted.encode("utf-8")).hexdigest()
        
        url = (
            f"{self.baseUrl}/BattleService/VerifyBattle2?"
            f"battleId={battleId}&clientOutcomeType={clientOutcomeType}&clientEndFrame={clientEndFrame}"
            f"&clientResultString={urllib.parse.quote(clientResultString)}&attackingShipHp={attackingShipHp}"
            f"&checksum={checksum}&syncStatus={syncStatus}&battleSyncEntity={urllib.parse.quote(battleSyncEntity)}"
            f"&syncErrorType={syncErrorType}&description={urllib.parse.quote(description)}&score={score}"
            f"&accessToken={self.accessToken}"
        )
        logging.debug(redact_secrets(f"{url=}"))
        r = self.request(url, "POST")
        if r and "errorMessage=" in r.text:
            logging.warning(f'[{self.info["@Name"]}] VerifyBattle2 failed: {r.text[:200]}')
            return False
        
        if r:
            self.verifyBattle2Result = xmltodict.parse(r.content, xml_attribs=True)
        return True

    def finaliseBattle15(
        self,
        battleId: str,
        clientOutcomeType: int,
        clientEndFrame: int,
        clientResultString: str,
        attackingShipHp: int,
        clientVersion: str = "0.999.59",
    ) -> bool:
        """Finalise battle with the server (FinaliseBattle15 endpoint).
        
        Uses the templated FinaliseBattle15 endpoint with checksum.
        This is the final step to complete a battle.
        Requires checksum_key and savy_checksum configuration settings.
        """
        checksum_key = self.settings.get("checksum_key")
        savy_checksum = self.settings.get("savy_checksum")

        if not checksum_key or not savy_checksum:
            raise ConfigurationError(
                "FinaliseBattle15 requires checksum_key and savy_checksum configuration "
                "values compatible with the installed game version."
            )

        if not battleId or str(battleId) == "0":
            logging.warning(f'[{self.info["@Name"]}] FinaliseBattle15 not sent: no valid battleId.')
            return False

        ts = "{0:%Y-%m-%dT%H:%M:%S}".format(DotNet.validDateTime())
        # FinaliseBattle15 checksum (from static analysis of IL2CPP metadata):
        # preimage = battleId + clientOutcomeType + clientEndFrame + clientResultString + attackingShipHp + clientVersion + accessToken + checksumKey
        # encrypted = preimage + savyChecksum
        # checksum = MD5(encrypted)
        access_token = self.accessToken or ""
        preimage = (
            battleId
            + str(clientOutcomeType)
            + str(clientEndFrame)
            + clientResultString
            + str(attackingShipHp)
            + clientVersion
            + access_token
            + checksum_key
        )
        encrypted = preimage + savy_checksum
        checksum = hashlib.md5(encrypted.encode("utf-8")).hexdigest()
        
        # URL template: /BattleService/{0}?battleId={1}&clientOutcomeType={2}&clientEndFrame={3}&clientResultString={4}&attackingShipHp={5}&checksum={6}&clientVersion={7}&accessToken={8}
        # Where {0} = "FinaliseBattle15"
        url = (
            f"{self.baseUrl}/BattleService/FinaliseBattle15?"
            f"battleId={battleId}&clientOutcomeType={clientOutcomeType}&clientEndFrame={clientEndFrame}"
            f"&clientResultString={urllib.parse.quote(clientResultString)}&attackingShipHp={attackingShipHp}"
            f"&checksum={checksum}&clientVersion={urllib.parse.quote(clientVersion)}&accessToken={self.accessToken}"
        )
        logging.debug(redact_secrets(f"{url=}"))
        r = self.request(url, "POST")
        parsed = _parse_reply(r)
        if parsed is None:
            body = getattr(r, "text", "") or ""
            logging.warning(f'[{self.info["@Name"]}] FinaliseBattle15 failed: {body[:200]}')
            return False
        self.finaliseBattle15Result = parsed
        logging.info(f'[{self.info["@Name"]}] Battle finalised successfully: {battleId}')
        return True

    def getShipHpFraction(self) -> float:
            """Return the ship's current HP as a fraction of max (0.0-1.0).

            Ship design is the authoritative source for max HP. The ship data
            provides current HP (@Hp), while the ship design provides max HP.
            """
            logging.debug(f"[{self.info.get('@Name', '')}] Getting ship HP fraction...")
        
            # Get current HP from ship data
            if not hasattr(self, "shipByUserId") or not self.shipByUserId:
                if not self.getShipByUserId():
                    logging.warning(f"[{self.info.get('@Name', '')}] getShipByUserId() failed")
                    return -1.0
        
            try:
                ship = self.shipByUserId["ShipService"]["GetShipByUserId"]["Ship"]
            except (KeyError, TypeError) as e:
                logging.warning(f"[{self.info.get('@Name', '')}] Ship data structure error: {e}")
                return -1.0

            # Get current HP from ship data
            cur = ship.get("@Hp")
            if cur is None:
                logging.warning(f"[{self.info.get('@Name', '')}] No @Hp in ship data")
                return -1.0
            try:
                cur_i = int(cur)
            except (ValueError, TypeError):
                logging.warning(f"[{self.info.get('@Name', '')}] Invalid @Hp value: {cur}")
                return -1.0

            # Get max HP from ship design
            ship_design_id = ship.get("@ShipDesignId")
            if not ship_design_id:
                logging.warning(f"[{self.info.get('@Name', '')}] No @ShipDesignId in ship data")
                return -1.0

            # Ensure ship designs are loaded
            if not hasattr(self, "shipDesigns") or not self.shipDesigns:
                logging.warning(f"[{self.info.get('@Name', '')}] Loading ship designs...")
                if not self.listAllDesigns4():
                    logging.warning(f"[{self.info.get('@Name', '')}] Failed to load ship designs")
                    return -1.0
                logging.debug(f"[{self.info.get('@Name', '')}] Ship designs loaded successfully")

            designs = self.shipDesigns.get("ShipDesign", [])
            if isinstance(designs, dict):
                designs = [designs]
        
            for design in designs:
                if design.get("@ShipDesignId") == ship.get("@ShipDesignId"):
                    # Look for max HP fields in ship design
                    for hp_field in ["@MaxHp", "@Hp", "@HullHp", "@HullMaxHp", "@HpMax"]:
                        mx = design.get(hp_field)
                        if mx is not None:
                            try:
                                mx_i = int(mx)
                                if mx_i > 0:
                                    cur_i = int(ship.get("@Hp", 0))
                                    logging.debug(f"[{self.info.get('@Name', '')}] Ship HP from design: {cur_i}/{mx_i} = {cur_i/mx_i:.2%} (from {hp_field})")
                                    return cur_i / mx_i
                            except (ValueError, TypeError):
                                continue
        
            logging.warning(f"[{self.info.get('@Name', '')}] No max HP found in ship design")
            return -1.0

    def getShipHp(self) -> int:
        """Return the ship's current HP as an integer, or -1 if unavailable."""
        if not hasattr(self, "shipByUserId") or not self.shipByUserId:
            if not self.getShipByUserId():
                return -1
        try:
            ship = self.shipByUserId["ShipService"]["GetShipByUserId"]["Ship"]
            return int(ship.get("@Hp", -1))
        except (KeyError, TypeError, ValueError):
            return -1

    def runBattleEndToEnd(self, clientHp: int = 0, sleep=None, clock=None) -> bool:
        """Execute one complete ship battle end-to-end. Each battle takes at least BATTLE_FINALISE_WAIT_SECONDS.

        Flow, stopping at the first step that fails (nothing more is sent after it):
        1. Ship HP must be 100%, from a fresh GetShipByUserId read (never the cached ship). A failed read: no battle.
        2. Trophies before the battle, from a fresh login (readTrophies). Unreadable: no battle.
        3. Rearm (rebuildAmmo). The first refused RebuildAmmo3 category stops the rearm: no battle (CreateBattle9 is
           never sent).
        4. HeartBeat4 (forced), then CreateBattle9. A refusal, or a reply without a battleId: stop. No placeholder or
           earlier battleId is ever sent.
        5. AcceptBattle5. A refusal: stop, with no wait and no FinaliseBattle15.
        6. Wait BATTLE_FINALISE_WAIT_SECONDS after the successful AcceptBattle5, with a forced HeartBeat4 about every
           BATTLE_WAIT_HEARTBEAT_SECONDS. Ctrl+C (KeyboardInterrupt) here sends no FinaliseBattle15: a WARNING says the
           battle was left unfinalised and the KeyboardInterrupt propagates to the caller.
        7. FinaliseBattle15.
        8. Trophies after the battle (also when FinaliseBattle15 failed, since the battle may still have counted).

        self.lastBattleTrophies holds (before, after) for the caller (None for an unread or unreadable value); both are
        logged at INFO. Returns True only when CreateBattle9, AcceptBattle5 and FinaliseBattle15 all succeeded.

        ``sleep`` and ``clock`` default to time.sleep and time.monotonic, looked up at call time (tests and FakePss
        replace them). The wait ends by the clock, so a sleep that returns early never shortens it.

        The checksum formulas come from static analysis of the IL2CPP binary and are verified against captures.
        """
        sleep = sleep or time.sleep
        clock = clock or time.monotonic
        name = self.info.get("@Name", "")
        self.lastBattleId = None
        self.lastBattleTrophies = (None, None)
        logging.info(f'[{name}] Starting end-to-end battle flow...')

        # Step 1: Pre-flight - only battle at full ship HP, judged on a fresh ship read (a cached ship may predate the
        # damage of an earlier battle in this run)
        try:
            ship_read = self.getShipByUserId()
        except Exception as e:
            logging.warning(f'[{name}] Could not read the ship: {redact_secrets(str(e))}; cannot confirm 100% HP. '
                            'Aborting battle.')
            return False
        if not ship_read:
            logging.warning(f'[{name}] Could not read the ship; cannot confirm 100% HP. Aborting battle.')
            return False
        hp_fraction = self.getShipHpFraction()
        if hp_fraction < 0:
            logging.warning(f'[{name}] Ship HP unavailable; cannot confirm 100%. Aborting battle.')
            return False
        if hp_fraction < 1.0:
            logging.info(f'[{name}] Ship HP at {hp_fraction:.0%}; not 100%. Skipping battle.')
            return False
        logging.info(f'[{name}] Ship HP at 100%; proceeding to battle.')

        # Determine actual ship HP for CreateBattle9 clientHp parameter.
        # The official client sends the ship's current HP (e.g. 4000), not a max value.
        # If clientHp was explicitly passed (non-zero), use it; otherwise use ship's actual HP.
        actual_client_hp = clientHp if clientHp > 0 else self.getShipHp()
        if actual_client_hp <= 0:
            logging.warning(f'[{name}] Could not determine ship HP; defaulting to 4000')
            actual_client_hp = 4000
        logging.info(f'[{name}] Using clientHp={actual_client_hp} for battle')

        # Step 2: trophies before the battle (after the HP gate: no login is spent on a battle that is skipped)
        before = self.readTrophies()
        self.lastBattleTrophies = (before, None)
        if before is None:
            logging.warning(f"[{name}] Could not read the account's trophies before the battle; "
                            "not starting the battle.")
            return False
        if before <= 0:
            logging.info(f"[{name}] Trophy count is not positive ({before}); not starting the battle.")
            return False
        logging.info(f'[{name}] Trophies before the battle: {before}')

        # Step 3: rearm ship (restock all ammo categories); any refused category aborts the battle
        logging.info(f'[{name}] Rearming ship before battle...')
        if not self.rebuildAmmo():
            logging.error(f'[{name}] Failed to rearm ship; aborting battle.')
            return False
        logging.info(f'[{name}] Ship rearmed successfully.')

        # Step 4: create the battle. Force=True: we just authenticated and lastHeartBeat may be stale.
        self.heartbeat(force=True)
        if not self.createBattle9(clientHp=actual_client_hp):
            logging.warning(f'[{name}] CreateBattle9 failed; stopping this battle (nothing more is sent).')
            return False
        battle_id = self.lastBattleId
        if not battle_id or str(battle_id) == "0":
            logging.warning(f'[{name}] CreateBattle9 gave no battleId; stopping this battle (nothing more is sent).')
            return False
        logging.info(f'[{name}] Battle created: {battle_id}')

        # Filter: only attack difficulty of even or lower ships
        if not self._battle_difficulty_ok():
            logging.info(f'[{name}] Battle {battle_id} difficulty is not even or lower; skipping this battle.')
            return False
        # Filter: only attack ships with medium or higher of either resources
        if not self._battle_resources_ok():
            logging.info(f'[{name}] Battle {battle_id} has no medium-or-higher resource reward; skipping this battle.')
            return False

        # Step 5: accept the battle
        if not self.acceptBattle5(battleId=battle_id, itemDesignId=0):
            logging.warning(f'[{name}] AcceptBattle5 failed for battle {battle_id}; stopping this battle '
                            '(no wait, no FinaliseBattle15).')
            return False
        logging.info(f'[{name}] Battle {battle_id} accepted.')

        # Step 6: the owner's wait, which begins only after the successful AcceptBattle5
        try:
            self._waitBeforeFinalise(battle_id, sleep, clock)
        except KeyboardInterrupt:
            logging.warning(f'[{name}] Interrupted during the wait: battle {battle_id} was left unfinalised '
                            '(FinaliseBattle15 was not sent). The next CreateBattle9 may be refused until the '
                            'server clears this battle.')
            raise

        # Step 7: finalise. Parameters verified against mitmproxy capture:
        # - clientEndFrame: real client sends 2400-2600 (battle frame count); use 2428
        # - clientResultString: real client sends empty string ""
        # - attackingShipHp: real client sends actual ship HP (e.g. 4000); use our actual_client_hp
        finalised = self.finaliseBattle15(
            battleId=battle_id,
            clientOutcomeType=1,
            clientEndFrame=2428,
            clientResultString="",
            attackingShipHp=actual_client_hp,
            clientVersion="0.999.59",
        )
        if not finalised:
            logging.warning(f'[{name}] FinaliseBattle15 failed for battle {battle_id}.')

        # Step 8: trophies after the battle
        after = self.readTrophies()
        self.lastBattleTrophies = (before, after)
        if after is None:
            logging.warning(f"[{name}] Could not read the account's trophies after the battle.")
        else:
            logging.info(f'[{name}] Trophies after the battle: {after} (before: {before})')

        if finalised:
            logging.info(f'[{name}] End-to-end battle flow completed')
        else:
            logging.info(f'[{name}] End-to-end battle flow stopped after FinaliseBattle15 failed')
        return bool(finalised)

    def _createBattleBattleRecord(self):
        """Return the Battle dict from the last CreateBattle9 reply, or None."""
        result = getattr(self, "createBattle9Result", None)
        if not isinstance(result, dict):
            return None
        battle_service = result.get("BattleService", result)
        if not isinstance(battle_service, dict):
            return None
        wrapper = battle_service.get("CreateBattle9") or battle_service.get("CreateBattle") or {}
        if not isinstance(wrapper, dict):
            return None
        battle = wrapper.get("Battle")
        if isinstance(battle, list):
            battle = battle[0] if battle else None
        if isinstance(battle, dict):
            return battle
        # Some replies nest the battle differently; fall back to a top-level Battle.
        top = result.get("Battle")
        if isinstance(top, dict):
            return top
        if isinstance(top, list) and top:
            return top[0] if isinstance(top[0], dict) else None
        return None

    @staticmethod
    def _int_or_none(value):
        try:
            if value is None:
                return None
            # xmltodict keeps attributes as strings
            return int(str(value).strip())
        except (TypeError, ValueError):
            return None

    def _battle_difficulty_value(self, battle=None):
        """Return a normalized difficulty label: 'even', 'lower', 'higher', or None."""
        if battle is None:
            battle = self._createBattleBattleRecord()
        if not isinstance(battle, dict):
            # Allow a directly-provided difficulty on self
            battle = {}
        # Explicit label fields
        for key in ("@Difficulty", "@PotentialTrophyReward", "@TrophyDifficulty", "@difficulty"):
            val = battle.get(key)
            if val is not None:
                text = str(val).strip().upper()
                if text in ("EVEN", "0", "POTENTIALTROPHYREWARD.EVEN"):
                    return "even"
                if text in ("LOWER", "1", "POTENTIALTROPHYREWARD.LOWER"):
                    return "lower"
                if text in ("HIGHER", "2", "POTENTIALTROPHYREWARD.HIGHER"):
                    return "higher"
                # numeric enum
                try:
                    n = int(text)
                    if n == 0:
                        return "even"
                    if n == 1:
                        return "lower"
                    if n == 2:
                        return "higher"
                except ValueError:
                    pass
        # Compute from WinTrophyResult / LoseTrophyResult (default path, 1.3x band)
        win = self._int_or_none(battle.get("@WinTrophyResult"))
        lose = self._int_or_none(battle.get("@LoseTrophyResult"))
        if win is not None and lose is not None:
            if win < 1:
                return None
            # 1.3x band -> EVEN
            if win * 1.3 > lose and lose * 1.3 > win:
                return "even"
            if win >= lose:
                return "higher"
            return "lower"
        return None

    def _battle_difficulty_ok(self):
        """True when the battle's difficulty is even or lower (or unknown)."""
        value = self._battle_difficulty_value()
        if value is None:
            # Unknown difficulty: do not block (preserve existing behaviour)
            return True
        return value in ("even", "lower")

    @staticmethod
    def _resource_tier(ratio):
        # ratio = win result / capacity
        if ratio is None:
            return None
        try:
            r = float(ratio)
        except (TypeError, ValueError):
            return None
        if r <= 0.03:
            return 0  # BARREN
        if r <= 0.06:
            return 1  # POOR
        if r <= 0.09:
            return 2  # MEDIUM
        if r <= 0.20:
            return 3  # WEALTHY
        return 4  # JACKPOT

    def _capacity_for(self, kind, battle=None):
        # kind: 'mineral' or 'gas'
        if battle is None:
            battle = self._createBattleBattleRecord() or {}
        if not isinstance(battle, dict):
            battle = {}
        # Explicit capacity fields
        if kind == "mineral":
            for key in ("@MineralCapacity", "@AttackingShipMineralCapacity", "@AttackerMineralCapacity", "@mineral_capacity"):
                v = self._int_or_none(battle.get(key))
                if v is not None and v > 0:
                    return v
        else:
            for key in ("@GasCapacity", "@AttackingShipGasCapacity", "@AttackerGasCapacity", "@gas_capacity"):
                v = self._int_or_none(battle.get(key))
                if v is not None and v > 0:
                    return v
        # Fall back to ship data capacity computation
        try:
            ship = self._shipRecord() if hasattr(self, "_shipRecord") else None
        except Exception:
            ship = None
        if isinstance(ship, dict):
            # capacity from design + storage rooms
            design_id = ship.get("@ShipDesignId")
            designs = getattr(self, "shipDesigns", None)
            base = 0
            if isinstance(designs, dict):
                ds = designs.get("ShipDesign", [])
                if isinstance(ds, dict):
                    ds = [ds]
                for d in ds or []:
                    if isinstance(d, dict) and d.get("@ShipDesignId") == design_id:
                        if kind == "mineral":
                            base = self._int_or_none(d.get("@MineralCapacity")) or 0
                        else:
                            base = self._int_or_none(d.get("@GasCapacity")) or 0
                        break
            # storage rooms
            rooms = ship.get("Rooms")
            if isinstance(rooms, dict):
                rooms = rooms.get("Room", [])
            if isinstance(rooms, dict):
                rooms = [rooms]
            for room in rooms or []:
                if not isinstance(room, dict):
                    continue
                # Need room design capacity; skip without design catalog (complex)
            if base and base > 0:
                return base
        return None

    def _resource_tier_for(self, kind, battle=None):
        if battle is None:
            battle = self._createBattleBattleRecord() or {}
        if not isinstance(battle, dict):
            battle = {}
        # Explicit tier fields
        tier_keys = {
            "mineral": ("@MineralTier", "@MineralResource", "@PotentialResourceRewardMineral", "@mineral_tier"),
            "gas": ("@GasTier", "@GasResource", "@PotentialResourceRewardGas", "@gas_tier"),
        }
        for key in tier_keys[kind]:
            val = battle.get(key)
            if val is not None:
                text = str(val).strip().upper()
                mapping = {"BARREN": 0, "POOR": 1, "MEDIUM": 2, "WEALTHY": 3, "JACKPOT": 4}
                if text in mapping:
                    return mapping[text]
                try:
                    return int(text)
                except ValueError:
                    pass
        # Compute from win result / capacity
        win_key = "@WinMineralsResult" if kind == "mineral" else "@WinGasResult"
        win = self._int_or_none(battle.get(win_key))
        cap = self._capacity_for(kind, battle)
        if win is not None and cap is not None and cap > 0:
            return self._resource_tier(win / cap)
        # If a ratio is directly provided
        for key in ("@MineralRatio", "@GasRatio"):
            if key.lower().endswith("mineralratio") and kind != "mineral":
                continue
            if key.lower().endswith("gasratio") and kind != "gas":
                continue
            r = battle.get(key)
            if r is not None:
                try:
                    return self._resource_tier(float(r))
                except (TypeError, ValueError):
                    pass
        return None

    def _battle_resources_ok(self):
        """True when mineral or gas reward tier is medium (2) or higher (or unknown)."""
        mineral_tier = self._resource_tier_for("mineral")
        gas_tier = self._resource_tier_for("gas")
        if mineral_tier is None and gas_tier is None:
            # Unknown: do not block
            return True
        if mineral_tier is not None and mineral_tier >= 2:
            return True
        if gas_tier is not None and gas_tier >= 2:
            return True
        return False

    def _waitBeforeFinalise(self, battle_id, sleep, clock) -> None:
        """Wait BATTLE_FINALISE_WAIT_SECONDS by ``clock``, with a forced heartbeat each time ``clock`` reaches the next
        BATTLE_WAIT_HEARTBEAT_SECONDS mark (the last one as the wait ends).

        Both the end of the wait and the heartbeats follow the clock, never the number of sleeps: a sleep that returns
        early neither shortens the wait nor sends extra HeartBeat4 requests. A KeyboardInterrupt from ``sleep``
        propagates."""
        name = self.info.get("@Name", "")
        logging.info(f'[{name}] Waiting {BATTLE_FINALISE_WAIT_SECONDS} s before FinaliseBattle15 for battle '
                     f'{battle_id}, with a heartbeat about every {BATTLE_WAIT_HEARTBEAT_SECONDS} s.')
        started = clock()
        next_heartbeat = started + BATTLE_WAIT_HEARTBEAT_SECONDS
        while True:
            now = clock()
            if now >= next_heartbeat:
                self._battleWaitHeartbeat(battle_id)
                next_heartbeat = now + BATTLE_WAIT_HEARTBEAT_SECONDS
            remaining = BATTLE_FINALISE_WAIT_SECONDS - (now - started)
            if remaining <= 0:
                break
            sleep(min(next_heartbeat - now, remaining))
        logging.info(f'[{name}] Wait over; finalising battle {battle_id}.')

    def _battleWaitHeartbeat(self, battle_id) -> None:
        """One forced HeartBeat4 during the wait. A failure is logged and the wait goes on: abandoning it would leave
        the battle unfinalised. Forced, because the unforced throttle reads the wall clock."""
        name = self.info.get("@Name", "")
        try:
            accepted = self.heartbeat(force=True)
        except Exception as e:
            logging.warning(f'[{name}] Heartbeat during the wait for battle {battle_id} raised: '
                            f'{redact_secrets(str(e))}; still waiting to finalise.')
            return
        if not accepted:
            logging.warning(f'[{name}] Heartbeat during the wait for battle {battle_id} was not accepted; '
                            'still waiting to finalise.')

    # --- Fleet coordination methods ---
    # These are fleet-level actions that coordinate across multiple accounts.
    # They are called by the fleet orchestrator, not by individual account runs.
    # None is implemented yet: each logs and returns False, so no caller (or
    # journal) can mistake a placeholder for a completed coordination.

    def _fleetNotImplemented(self, description: str) -> bool:
        logging.warning(f"[Fleet] {description}: not implemented; nothing was done")
        return False

    def fleetPoolResources(self, action: str, resource_type: str, amount: int) -> bool:
        """Contribute to or withdraw from the fleet resource pool (not implemented).

        Args:
            action: "contribute" or "withdraw"
            resource_type: "minerals", "gas", "starbux"
            amount: Amount to contribute/withdraw
        """
        return self._fleetNotImplemented(f"pool resources: {action} {amount} {resource_type}")

    def fleetMarketplaceSync(self) -> bool:
        """Coordinate marketplace buy/sell across fleet accounts (not implemented)."""
        return self._fleetNotImplemented("marketplace sync")

    def fleetBattleCoordinate(self, target_fleet: str, battle_type: str) -> bool:
        """Schedule and coordinate a fleet battle (not implemented)."""
        return self._fleetNotImplemented(f"battle coordinate: {battle_type} vs {target_fleet}")

    def fleetShareCrewXp(self, source_account: str, target_account: str, character_id: str) -> bool:
        """Share crew training XP across fleet accounts (not implemented)."""
        return self._fleetNotImplemented(f"share crew XP: {source_account} -> {target_account} for {character_id}")
