"""Account factory for ``run.py --fleet-dry-run`` (R5).

``EnvironmentAccountFactory`` builds one account's ``AccountContext`` for the
fleet orchestrators: it reads the account's credentials from the environment,
logs in with the existing ``Client.login`` flow, reads design data with
read-only calls, and returns the account's own client, snapshot provider,
journal and design data.

Credential convention. A profile's ``credentials_secret`` (for example
``PSS_ACCOUNT_1``) names environment variables in one of two forms, the same
two forms ``run.py`` accepts for a single account:

- ``<NAME>``: the authentication string that ``--auth-file`` holds
  (``name|deviceKey|refreshToken|language[|accessToken|userId]``);
- ``<NAME>_EMAIL`` and ``<NAME>_PASSWORD``: the e-mail and password that
  ``--login-email`` and ``--password-file`` take. The daily workflow's
  ``PSS_ACCOUNT_<n>_EMAIL`` / ``PSS_ACCOUNT_<n>_PASSWORD`` secrets use this
  form with ``credentials_secret`` ``PSS_ACCOUNT_<n>``.

Exactly one form must be complete. Both forms set, only one of the pair set,
or nothing set ends that account with ``error``; the error names the variables,
never their values. Prefer the auth-string form: the e-mail form starts from a
fresh device every run, so each run repeats a guest ``DeviceLogin17`` and the
unverified ``UserEmailPasswordAuthorize4`` call; such accounts get a note.

Secrets. Values are never logged, printed, journaled or put in error text.
Any exception raised while logging in or reading designs is re-raised with
``scrub``: the account's credential values (raw and URL-encoded), URL query
strings, raw user ids and e-mail addresses are removed. ``LogScrubber`` does
the same for log records while a fleet run is in progress, and drops the
client's below-warning chatter (login banners carry display names).

Isolation. Each account gets a device that never reads or writes the shared
``./.device`` file (so one account's refresh token can never be loaded by
another), and its own HTTP session instead of the session ``Client`` shares
at class level. The sessions still share ``Client``'s retrying HTTP adapter
(its connection pool) and the module-level rate limiter.

Design data. Hull (``ShipDesign``) records come from ``listAllDesigns4``, the
read-only call that populates ``client.shipDesigns``. The call is deprecated
by the game server, so hull designs usually stay empty: when it fails or
returns nothing, they stay empty and the reason is recorded in
``notes()``; only the ``hull-reserve-v1`` policy reads them. Room and
research designs come from ``listRoomDesigns2`` and
``listAllResearchDesigns2``, as in ``run.py --progression-dry-run``. Those
calls run after ``listAllDesigns4``, so their payloads are the ones parsed.
``listAllDesigns4`` also stores the item designs (``client.itemDesigns``); live
ship items carry no type, so the snapshot provider tells minerals and gas apart
by their designs' ``@ItemType`` (``item_resource_kinds``). Without item designs
minerals and gas stay unobserved.

Server game version. Every login records ``server_game_version`` for the
account; ``game_versions()`` returns them for the run record.

Dry-run plan stamps (SPEC-05, S05-R3). With ``dry_run_registry_stamp`` the
factory gives each account a ``DryRunJournal``: it holds the account's dry-run
events until ``commit_dry_runs`` learns how the account's dry run ended. Events
of an account whose dry run *completed* are written with a stamp in
``evidence`` (``dry_run_policy``, ``dry_run_registry``, ``dry_run_id``); any
other account's events are written unchanged. ``latest_dry_run`` reads the
stamps back for ``run.py --fleet-execute``.

Execute gate (SPEC-05, S05-R1 and S05-R4 to S05-R6). ``ExecuteFleetOrchestrator``
and ``ConcurrentExecuteFleetOrchestrator`` run the fleet orchestrators' own
per-account steps under an ``ExecutionGate`` built from an owner-written
``Authorization``: the plan keeps only authorized actions (in ``canary`` mode
only the first canary-safe one, or else one ``collect_all_resources`` when the
authorization allows it), budgets are the tighter of the registry's
and the authorization's caps with starbux at 0, ``GatedActionRunner`` refuses
an action outside the authorization or one whose cap would be exceeded, and
the fleet halts when more than ``halt_share`` of its accounts stopped.

Baselines (SPEC-04, S04-R1 and S04-R3). ``EnvironmentAccountFactory.open_baseline``
logs one account in the same way, reads no design data, takes one snapshot
with the provider's read-only calls and returns it with
``server_game_version``: the version in the server's latest-version setting
(``GetLatestVersion3``, which ``Client.login`` reads into ``latestVersion``),
never the client's declared ``ClientVersion``. ``run.py --baseline`` writes it.

Captures (SPEC-03, S03-R1). ``EnvironmentAccountFactory.open_reads`` logs one
account in the same way and makes no other call; ``run.py --capture-reads``
then makes only the read-only calls in ``sdk.state.capture.CAPTURE_READS``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence
from urllib.parse import quote, quote_plus

from sdk.actions import Idempotency, check_preconditions, get_spec
from sdk.actions.catalog import training_start_verified
from sdk.client import _extract_collection
from sdk.device import Device
from sdk.execution import ActionRunner, UncertainPriorAttemptError
from sdk.execution.runner import COST_KINDS, planned_cost
from sdk.fleet.accounts import REGISTRY_VERSION, AccountProfile, AccountRegistry
from sdk.fleet.attempts import NOT_AUTHORIZED, STATE_MISSING, TrainingAttempts, guarded_training, start_refusal
from sdk.fleet.authorization import (
    BATTLE_ACTION_ID,
    HULL_UPGRADE_ACTION_ID,
    PLACE_ACTION_ID,
    Authorization,
    HullUpgrade,
    Placement,
    check_authorization,
    hull_upgrade_refusal_reason,
    placement_refusal_reason,
)
from sdk.fleet.concurrent import ConcurrentFleetOrchestrator
from sdk.fleet.orchestrator import (
    AccountContext,
    AccountRun,
    FleetClaims,
    FleetOrchestrator,
    FleetRun,
    budgeted_policy_config,
    error_reason,
    spent_in_period,
)
from sdk.journal import GameplayEvent, GameplayJournal, new_attempt_id
from sdk.policy import (
    ZERO_COST_ACTIONS,
    ActionRequest,
    DesignData,
    Plan,
    PolicyConfig,
    ProgressionPolicy,
    Rejection,
    get_policy,
)
from sdk.policy.placement import ShipLayout, first_free, placement_refusal
from sdk.policy.progression import FleetV1, _cap_requests, next_hull_design
from sdk.redaction import redact_secrets
from sdk.scheduler import DailyScheduler, ScheduleReport, SchedulerConfig
from sdk.state import AccountSnapshot, ClientSnapshotProvider, Completeness
from sdk.state.client_provider import item_resource_kinds
from sdk.state.profile_reads import ProfileObservation, user_record
from sdk.state.snapshot import SnapshotInputError, game_identity_fingerprint

EMAIL_SUFFIX = "_EMAIL"
PASSWORD_SUFFIX = "_PASSWORD"
JOURNAL_SUFFIX = ".log"  # covered by the repository's *.log ignore rule
REDACTED = "***REDACTED***"
AUTH_SECRET_FIELDS = (1, 2, 4, 5)  # device key, refresh token, access token, user id
SOURCE = "run.py --fleet-dry-run"


class CredentialError(RuntimeError):
    """An account's credentials are missing or ambiguous in the environment. Never holds a value."""


class LoginError(RuntimeError):
    """``Client.login`` reported failure."""


class AccountOpenError(RuntimeError):
    """Logging in or reading design data raised; the message is scrubbed of credential values."""


class Credentials:
    """One account's credential values. ``repr`` and ``str`` never show them."""

    __slots__ = ("auth_string", "email", "password")

    def __init__(self, *, auth_string: Optional[str] = None, email: Optional[str] = None,
                 password: Optional[str] = None) -> None:
        self.auth_string = auth_string
        self.email = email
        self.password = password

    def values(self) -> tuple[str, ...]:
        """Every secret value: the whole auth string and each of its secret fields, or the e-mail and password."""
        parts = (self.auth_string or "").split("|")
        # Auth string fields: name|deviceKey|refreshToken|language[|accessToken|userId]. The name
        # (an account label) and the language are not secret.
        fields = [parts[index].strip() for index in AUTH_SECRET_FIELDS if index < len(parts)]
        return tuple(value for value in (self.auth_string, *fields, self.email, self.password) if value)

    def __repr__(self) -> str:
        form = "auth-string" if self.auth_string else "email-password"
        return f"Credentials(<{form}, redacted>)"

    __str__ = __repr__


def _env(environ: Mapping[str, str], name: str) -> str:
    value = environ.get(name)
    return value.strip() if isinstance(value, str) else ""


def resolve_credentials(secret_name: str, environ: Mapping[str, str]) -> Credentials:
    """Read the credentials ``secret_name`` names from ``environ`` (see the module docstring)."""
    email_name, password_name = secret_name + EMAIL_SUFFIX, secret_name + PASSWORD_SUFFIX
    auth_string = _env(environ, secret_name)
    email, password = _env(environ, email_name), _env(environ, password_name)
    if auth_string and (email or password):
        raise CredentialError(
            f"both {secret_name} and {email_name}/{password_name} are set; set only one credential form")
    if auth_string:
        return Credentials(auth_string=auth_string)
    if email and password:
        return Credentials(email=email, password=password)
    if email or password:
        missing = password_name if email else email_name
        raise CredentialError(f"{missing} is not set; {email_name} and {password_name} must be set together")
    raise CredentialError(
        f"no credentials in the environment: set {secret_name} (auth string) or {email_name} and {password_name}")


# A URL query string (``?key=value&...``). Error text from requests/urllib3 and the client's own
# logs carry whole request URLs, whose query strings hold e-mails, passwords and user ids.
QUERY_PATTERN = re.compile(r"\?(?=[^\s'\"<>{}]*=)[^\s'\"<>{}]*")
USER_ID_PATTERN = re.compile(r"(?i)(user_?id['\"]?\s*[=:]\s*['\"]?)\d+")
# Ids and display names in dumped payloads: ``{'@Id': '7', '@Name': 'x'}`` (parsed XML) and
# ``Id="7" Name="x"`` (raw XML). ``\b`` keeps compound names such as ``RoomName`` untouched.
PAYLOAD_FIELD_PATTERN = re.compile(r"""(['"]@?(?:Id|UserId|Name)['"]\s*:\s*)(['"])[^'"]*\2""")
XML_FIELD_PATTERN = re.compile(r"""\b((?:Id|UserId|Name)\s*=\s*)(['"])[^'"]*\2""")
ENCODED_EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]+%40[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_HEX_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")
# Shorter values are not replaced literally: replacing "1" would mangle every number and, by what
# it leaves behind, reveal the value. Short values still go through the field-level rules
# (query strings, ``password=``, ids).
MIN_SECRET_LENGTH = 4


def _encoded_forms(value: str) -> set[str]:
    """``value`` as it may appear in text: raw, percent-encoded and form-encoded, either hex case."""
    forms = {value, quote(value, safe=""), quote(value), quote_plus(value), quote_plus(value, safe="")}
    for form in list(forms):
        forms.add(_HEX_ESCAPE.sub(lambda match: match.group(0).lower(), form))
        forms.add(_HEX_ESCAPE.sub(lambda match: match.group(0).upper(), form))
    return forms


def scrub(text: str, secrets: Iterable[str]) -> str:
    """``text`` without any form of ``secrets``, URL query strings, raw user ids or e-mail addresses.

    Each value in ``secrets`` of at least ``MIN_SECRET_LENGTH`` characters is
    replaced raw and in its URL-encoded forms. Every URL query string becomes
    ``?***REDACTED***``; ``userId=<digits>``-style ids, ``Id`` / ``UserId`` /
    ``Name`` values in dumped payloads and percent-encoded e-mail addresses are
    replaced; and ``redact_secrets`` then removes the remaining secret-shaped text.
    """
    forms = set()
    for value in secrets:
        if value and len(value) >= MIN_SECRET_LENGTH:
            forms |= _encoded_forms(value)
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, REDACTED)
    text = QUERY_PATTERN.sub("?" + REDACTED, text)
    text = USER_ID_PATTERN.sub(lambda match: match.group(1) + REDACTED, text)
    text = PAYLOAD_FIELD_PATTERN.sub(lambda match: f"{match.group(1)}{match.group(2)}{REDACTED}{match.group(2)}", text)
    text = XML_FIELD_PATTERN.sub(lambda match: f"{match.group(1)}{match.group(2)}{REDACTED}{match.group(2)}", text)
    text = ENCODED_EMAIL_PATTERN.sub("***REDACTED_EMAIL***", text)
    return redact_secrets(text)


CLIENT_MODULE = os.path.join("sdk", "client.py")
# A leading ``[label]`` in a client log line. The client prefixes most lines with the player's
# display name; snake_case method labels such as ``[authorize_email_password]`` are kept.
CLIENT_PREFIX_PATTERN = re.compile(r"^\[(?![a-z][a-z0-9]*(?:_[a-z0-9]+)+\])[^\]]*\]")


class LogScrubber(logging.Filter):
    """Handler filter that keeps credentials and account details out of the log during a fleet run.

    Every record is scrubbed with ``scrub`` using the credential values,
    salt and display names registered so far. Records from ``sdk/client.py``
    below ``WARNING`` (login banners, progress lines) are dropped, and the
    display-name prefix of the others becomes ``[account]``. ``installed``
    attaches the filter to every handler of a logger and removes it after.
    """

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._secrets: set[str] = set()
        self._names: set[str] = set()

    def add_secrets(self, values: Iterable[Optional[str]]) -> None:
        with self._lock:
            self._secrets.update(value for value in values if isinstance(value, str) and value)

    def add_names(self, names: Iterable[Any]) -> None:
        """Display names to remove from log records (not from ``scrub(names=False)`` text)."""
        with self._lock:
            self._names.update(str(name) for name in names
                               if name is not None and len(str(name).strip()) >= MIN_SECRET_LENGTH)

    def scrub(self, text: str, *, names: bool = True) -> str:
        """``scrub`` with the registered values; ``names=False`` leaves display names alone."""
        with self._lock:
            secrets = tuple(self._secrets | self._names) if names else tuple(self._secrets)
        return scrub(text, secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        from_client = str(record.pathname or "").endswith(CLIENT_MODULE)
        if from_client and record.levelno < logging.WARNING:
            return False
        try:
            message = record.getMessage()
        except Exception:  # a malformed record still must not leak
            message = str(record.msg)
        if from_client:
            message = CLIENT_PREFIX_PATTERN.sub("[account]", message)
        record.msg, record.args = self.scrub(message), None
        if record.exc_info:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
        if record.exc_text:
            record.exc_text = self.scrub(record.exc_text)
        if record.stack_info:
            record.stack_info = self.scrub(record.stack_info)
        return True

    @contextmanager
    def installed(self, logger: Optional[logging.Logger] = None):
        handlers = list((logger or logging.getLogger()).handlers)
        for handler in handlers:
            handler.addFilter(self)
        try:
            yield self
        finally:
            for handler in handlers:
                handler.removeFilter(self)


class EphemeralDevice(Device):
    """A ``Device`` that never reads or writes the shared ``./.device`` file.

    With an authentication string it parses that string as ``Device`` does;
    without one it starts with a fresh random key and no refresh token. A
    refresh token acquired during login stays in memory only.
    """

    def load(self):
        if not self.authentication_string:
            return False
        return super().load()

    def save(self):
        return None

    def reset(self):
        return None


def isolate_session(client: Any) -> None:
    """Give ``client`` its own HTTP session when it still uses the class-level shared one."""
    shared = getattr(type(client), "session", None)
    if shared is None or getattr(client, "session", None) is not shared or not hasattr(shared, "adapters"):
        return
    import requests

    session = requests.Session()
    for prefix, adapter in shared.adapters.items():
        session.mount(prefix, adapter)
    client.session = session


def _read_design_list(client: Any, method: str, attribute: str, tag: str) -> tuple[list, Optional[str]]:
    """The ``tag`` records one read-only design list call leaves in ``client.<attribute>``, or [] and a note.

    The attribute is read only after the call reports success: a failed call leaves an earlier reply in place.
    """
    try:
        loaded = getattr(client, method)()
    except Exception as error:  # training designs are optional; training-v1's rejection then says why
        return [], f"{tag} records unavailable ({method} raised {type(error).__name__})"
    records = _extract_collection(getattr(client, attribute, None), tag) if loaded else []
    if not records:
        return [], f"{tag} records unavailable ({method} returned no data)"
    return records, None


def read_design_data(client: Any, *, training: bool = False) -> tuple[DesignData, tuple[str, ...]]:
    """Room, research and hull designs from read-only calls, and notes on what was not available.

    The training, character and item designs training-v1 plans with come from the same ``listAllDesigns4`` reply,
    and only with ``training`` (the account's policy models training): otherwise they stay empty, so an account
    that plans no training pays nothing to convert them. With ``training``, a TrainingDesign or CharacterDesign list
    that reply did not give is read with ``listAllTrainingDesigns2`` / ``listAllCharacterDesigns2``, the reads
    ``run.py``'s training uses; one that still gives none stays empty with a note, and training-v1's rejection says
    why.
    """
    notes = []
    ship_designs: list = []
    training_designs: list = []
    character_designs: list = []
    item_designs: list = []
    try:
        loaded = client.listAllDesigns4()
    except Exception as error:  # hull designs are optional; the other designs are not
        loaded = False
        notes.append(f"hull designs unavailable (listAllDesigns4 raised {type(error).__name__})")
    else:
        if loaded is False:
            notes.append("hull designs unavailable (listAllDesigns4 returned no data)")
    if loaded is not False:
        ship_designs = _extract_collection(getattr(client, "shipDesigns", None), "ShipDesign")
        if not ship_designs and not notes:
            notes.append("hull designs unavailable (no ShipDesign records)")
    if loaded is not False and training:  # only an account whose policy models training pays for the conversion
        training_designs = _extract_collection(getattr(client, "trainingDesigns", None), "TrainingDesign")
        character_designs = _extract_collection(getattr(client, "characterDesigns", None), "CharacterDesign")
        item_designs = _extract_collection(getattr(client, "itemDesigns", None), "ItemDesign")
    client.listRoomDesigns2()
    client.listAllResearchDesigns2()
    if training and not training_designs:
        training_designs, note = _read_design_list(client, "listAllTrainingDesigns2", "trainingDesigns",
                                                   "TrainingDesign")
        notes.extend([note] if note else [])
    if training and not character_designs:
        character_designs, note = _read_design_list(client, "listAllCharacterDesigns2", "allCharacterDesigns",
                                                    "CharacterDesign")
        notes.extend([note] if note else [])
    design = DesignData.from_records(
        _extract_collection(getattr(client, "roomDesigns", None), "RoomDesign"),
        _extract_collection(getattr(client, "allResearchDesigns", None), "ResearchDesign"),
        ship_designs, training_designs=training_designs, character_designs=character_designs,
        item_designs=item_designs,
    )
    return design, tuple(notes)


def course_design_reader(client: Any) -> Callable[[], tuple[Any, Any]]:
    """A ``ClientSnapshotProvider`` design reader (S14-R2): the TrainingDesign and RoomDesign lists, read fresh on each
    call with ``listAllTrainingDesigns2`` and ``listRoomDesigns2`` (read-only GETs). Each payload is the client's
    attribute only after its read reported success (a failed read can leave an earlier reply there), else None."""

    def read() -> tuple[Any, Any]:
        training = getattr(client, "trainingDesigns", None) if client.listAllTrainingDesigns2() else None
        rooms = getattr(client, "roomDesigns", None) if client.listRoomDesigns2() else None
        return training, rooms

    return read


EMAIL_FORM_NOTE = ("e-mail login: fresh device, guest DeviceLogin17 and unverified UserEmailPasswordAuthorize4 "
                   "on every run; prefer the auth-string form")


class EnvironmentAccountFactory:
    """``AccountFactory`` that logs each account in from its environment credentials.

    ``client_cls`` and ``device_cls`` are injectable so tests never construct a
    real client. ``client_settings`` are passed to every client (``run.py``
    passes its checksum settings); e-mail logins also get
    ``allow_email_password_login``. ``identity_salt`` is handed to each
    ``ClientSnapshotProvider`` and never stored anywhere else. With a
    ``log_scrubber``, each account's credential values are registered with it
    before login, and its display names after login. With
    ``dry_run_registry_stamp`` (``--fleet-dry-run`` passes ``registry_stamp``),
    each account's journal is a ``DryRunJournal``; call ``commit_dry_runs``
    after the run to write the held events.
    """

    def __init__(
        self,
        journal_dir: Path | str,
        *,
        client_cls: Callable[..., Any],
        device_cls: Callable[..., Any] = EphemeralDevice,
        environ: Optional[Mapping[str, str]] = None,
        client_settings: Optional[Mapping[str, Any]] = None,
        identity_salt: Optional[bytes | str] = None,
        log_scrubber: Optional[LogScrubber] = None,
        source: str = SOURCE,
        dry_run_registry_stamp: Optional[str] = None,
    ) -> None:
        self.journal_dir = Path(journal_dir)
        self.client_cls = client_cls
        self.device_cls = device_cls
        self.environ = os.environ if environ is None else environ
        self.client_settings = dict(client_settings or {})
        self._identity_salt = identity_salt
        self.log_scrubber = log_scrubber
        self.source = source
        self.dry_run_registry_stamp = dry_run_registry_stamp
        self._lock = threading.Lock()
        self._notes: dict[str, list[str]] = {}
        self._dry_run_journals: dict[str, DryRunJournal] = {}
        self._game_versions: dict[str, Optional[str]] = {}

    def journal_path(self, alias: str) -> Path:
        return self.journal_dir / f"{alias}{JOURNAL_SUFFIX}"

    def notes(self) -> dict[str, tuple[str, ...]]:
        """Per alias, operator notes: the e-mail login form, and design data that could not be read."""
        with self._lock:
            return {alias: tuple(items) for alias, items in self._notes.items()}

    def game_versions(self) -> dict[str, Optional[str]]:
        """Per alias that logged in, ``server_game_version`` at login (``None`` when not observed)."""
        with self._lock:
            return dict(self._game_versions)

    def _note(self, alias: str, items: Iterable[str]) -> None:
        with self._lock:
            self._notes.setdefault(alias, []).extend(items)

    def _login(self, credentials: Credentials) -> Any:
        settings = dict(self.client_settings)
        if self.environ.get("TACHIKOMA_TRIAL_LOGIN_COOLDOWN") == "1":
            settings["device_login_cooldown"] = True
        if credentials.auth_string:
            device = self.device_cls(language="en", authentication_string=credentials.auth_string)
        else:
            device = self.device_cls(language="en")
            settings["allow_email_password_login"] = True
        client = self.client_cls(device=device, settings=settings)
        isolate_session(client)
        if credentials.email:
            ok = client.login(email=credentials.email, password=credentials.password)
        else:
            ok = client.login()
        if self.log_scrubber is not None:
            info = getattr(client, "info", None)
            self.log_scrubber.add_names([
                info.get("@Name") if isinstance(info, dict) else None,
                getattr(getattr(client, "user", None), "name", None),
            ])
        if not ok:
            raise LoginError("login failed")
        return client

    def _open(self, profile: AccountProfile, read_designs: bool,
              clock: Optional[Callable[[], datetime]] = None,
              profile_observed_at: Optional[datetime] = None) -> tuple[Any, ClientSnapshotProvider, Any]:
        """Log ``profile`` in; return its client, snapshot provider and (if read) design data.

        With ``profile_observed_at``, the provider's first snapshot may use the login ``User`` record
        (``client.info``) as the profile, observed at that time (S03-R3). With ``read_designs``, the
        provider maps ship items to minerals and gas through the item designs read with them.
        """
        credentials = resolve_credentials(profile.credentials_secret, self.environ)
        if self.log_scrubber is not None:
            self.log_scrubber.add_secrets(credentials.values())
        if credentials.email:
            self._note(profile.alias, [EMAIL_FORM_NOTE])
        design, notes, resource_kinds, policy = None, (), None, None
        try:
            client = self._login(credentials)
            with self._lock:
                self._game_versions[profile.alias] = server_game_version(client)
            if read_designs:
                policy = get_policy(profile.policy_id)
                design, notes = read_design_data(client, training=getattr(policy, "models_training", False))
                # Live ship items carry no type, so minerals and gas are told apart by their item designs.
                resource_kinds = item_resource_kinds(
                    _extract_collection(getattr(client, "itemDesigns", None), "ItemDesign"))
        except LoginError:
            raise
        except Exception as error:  # never let a credential value reach the AccountRun reason
            raise AccountOpenError(
                f"{type(error).__name__}: {scrub(str(error), credentials.values())}") from None
        self._note(profile.alias, notes)
        options = {"clock": clock} if clock is not None else {}
        record = user_record(getattr(client, "info", None)) if profile_observed_at is not None else None
        if record is not None:
            options["profile_observation"] = ProfileObservation(record, profile_observed_at)
        if resource_kinds is not None:
            options["resource_item_designs"] = resource_kinds
        if getattr(policy, "reads_course_designs", False):  # training-v2 only: courses and room design facts
            options["design_reader"] = course_design_reader(client)
        provider = ClientSnapshotProvider(client, profile.alias, source=self.source,
                                          identity_salt=self._identity_salt, **options)
        return client, provider, design

    def __call__(self, profile: AccountProfile) -> AccountContext:
        client, provider, design = self._open(profile, read_designs=True)
        return AccountContext(client, provider, self._journal(profile), design)

    def open_baseline(self, profile: AccountProfile,
                      clock: Optional[Callable[[], datetime]] = None) -> "BaselineObservation":
        """Log ``profile`` in and take one snapshot with read-only calls (SPEC-04, S04-R1).

        Reads no design data and opens no journal. The game version comes from
        ``server_game_version`` (S04-R3). Errors are raised as for ``__call__``;
        reads that returned no data are listed in ``failed_reads``.
        """
        # The login response holds the profile (S03-R3); it was sent no earlier than this.
        login_started = (clock or (lambda: datetime.now(timezone.utc)))()
        client, provider, _ = self._open(profile, read_designs=False, clock=clock,
                                         profile_observed_at=login_started)
        snapshot = provider()
        return BaselineObservation(snapshot, server_game_version(client), provider.failed_reads)

    def open_reads(self, profile: AccountProfile) -> "ReadSession":
        """Log ``profile`` in and make no other call (SPEC-03 captures, ``run.py --capture-reads``).

        Returns the logged-in client, its game identity (``None`` without an
        identity salt or for an unknown id) and ``server_game_version``.
        Reads no design data, takes no snapshot and opens no journal. Errors
        are raised as for ``__call__``.
        """
        client, _, _ = self._open(profile, read_designs=False)
        identity = None
        if self._identity_salt is not None:
            try:
                identity = game_identity_fingerprint(getattr(getattr(client, "user", None), "id", None),
                                                     self._identity_salt)
            except SnapshotInputError:  # unknown id: identity stays unobserved
                identity = None
        return ReadSession(client, identity, server_game_version(client))

    def open_preview(self, profile: AccountProfile, *,
                     clock: Optional[Callable[[], datetime]] = None) -> "PreviewSession":
        """Log ``profile`` in and read its design data, as the dry run does, but open no journal (``--crew-plan``).

        The snapshot provider is the dry run's (with training-v2's design reader); ``clock``, when given, is its clock,
        so it sets each snapshot's ``observed_at`` and every training phase judged at it. Errors are raised as for
        ``__call__``.
        """
        client, provider, design = self._open(profile, read_designs=True, clock=clock)
        return PreviewSession(client, provider, design, server_game_version(client))

    def _journal(self, profile: AccountProfile) -> GameplayJournal:
        path = self.journal_path(profile.alias)
        if self.dry_run_registry_stamp is None:
            journal = GameplayJournal(path)
        else:
            journal = DryRunJournal(path, policy_id=profile.policy_id, registry_stamp=self.dry_run_registry_stamp)
            with self._lock:
                self._dry_run_journals[profile.alias] = journal
        self._attach_reconciled(profile, journal)
        return journal

    def _attach_reconciled(self, profile: AccountProfile, journal: GameplayJournal) -> None:
        """Give a training-v2 account's journal the read-only view of its operator reconciliations
        (``reconciled_attempts``: no lock, the store only read, never raising), so a runner without the execute guard
        (the dry run's) lifts the same journaled uncertainty the executor does. The journal's events stay as they are,
        so budgets still charge an uncertain spend. Other policies' journals get nothing."""
        try:
            guarded = guarded_training(get_policy(profile.policy_id))
        except Exception:  # an unknown policy fails later, where it did before
            return
        if guarded:
            attempts, alias = TrainingAttempts.for_journal_dir(self.journal_dir), profile.alias
            journal.reconciled_attempts = lambda: attempts.reconciled(alias)  # type: ignore[attr-defined]

    def commit_dry_runs(self, statuses: Mapping[str, str]) -> None:
        """Write every held dry-run event; ``statuses`` maps alias to its ``AccountRun.status``.

        Only an account whose status is ``completed`` gets the dry-run stamp.
        """
        with self._lock:
            journals = dict(self._dry_run_journals)
        for alias, journal in sorted(journals.items()):
            journal.commit(completed=statuses.get(alias) == "completed")


# --- Baselines (SPEC-04, S04-R1 and S04-R3) -----------------------------------------------------

# Attributes of the ``GetLatestVersion3`` ``Setting`` record that may name the current game version, in
# the order they are tried. The live server (G1 capture, 2026-11-12) returns none of the first three; it
# returns ``RecommendedVersion`` (``1.0``), so that is tried last. When none is present the client
# version is unobserved. ``MinimumClientVersion`` is deliberately not one of them: the oldest version
# the server accepts is not the version the observation was made on.
SERVER_VERSION_ATTRIBUTES = ("@LatestVersion", "@LatestClientVersion", "@LatestVersionIOS", "@RecommendedVersion")
# The server's settings data counter. The client version above stayed ``1.0`` live, so the counter is
# what tells two observations on different game data apart. Digits only; anything else is not recorded.
SERVER_DATA_VERSION_ATTRIBUTE = "@ServerSettingVersion"
SERVER_DATA_VERSION_PATTERN = re.compile(r"^[0-9]{1,12}$")
# A version string such as ``0.999.60``; anything else from the server is not recorded.
GAME_VERSION_PATTERN = re.compile(r"^[0-9]+(?:\.[0-9]+){1,3}[A-Za-z0-9]{0,4}$")


@dataclass(frozen=True)
class ReadSession:
    """A logged-in client for read-only captures, its game identity and the server's game version."""

    client: Any
    game_identity: Optional[str]
    game_version: Optional[str]


@dataclass(frozen=True)
class PreviewSession:
    """A logged-in client, its snapshot provider, its design data and the server's game version (``--crew-plan``)."""

    client: Any
    snapshot_provider: ClientSnapshotProvider
    design: DesignData
    game_version: Optional[str]


@dataclass(frozen=True)
class BaselineObservation:
    """One account's baseline snapshot and the server's game version (``None`` when not observed)."""

    snapshot: AccountSnapshot
    game_version: Optional[str]
    failed_reads: tuple[str, ...] = ()


def server_game_version(client: Any) -> Optional[str]:
    """The game version in the server's latest-version setting the client already read, or ``None``.

    ``Client.login`` calls ``getLatestVersion3`` (``SettingService/GetLatestVersion3``, read-only) and
    stores the parsed reply in ``client.latestVersion``; its ``SettingService/GetLatestSetting/Setting``
    record is the one ``listRoomDesigns2`` and ``listAllDesigns4`` take their design versions from.

    The result is the first ``SERVER_VERSION_ATTRIBUTES`` value that looks like a version, followed by
    ``+settings.<n>`` when the record's ``ServerSettingVersion`` counter is all digits (``1.0+settings.42``),
    or ``settings.<n>`` alone when only the counter is present. This makes no call, and never falls back
    to the ``ClientVersion`` the client declares at login.
    """
    setting = getattr(client, "latestVersion", None)
    for key in ("SettingService", "GetLatestSetting", "Setting"):
        setting = setting.get(key) if isinstance(setting, Mapping) else None
    if not isinstance(setting, Mapping):
        return None
    version = None
    for attribute in SERVER_VERSION_ATTRIBUTES:
        value = setting.get(attribute)
        if isinstance(value, str) and GAME_VERSION_PATTERN.match(value.strip()):
            version = value.strip()
            break
    counter = setting.get(SERVER_DATA_VERSION_ATTRIBUTE)
    counter = counter.strip() if isinstance(counter, str) else None
    if counter and SERVER_DATA_VERSION_PATTERN.match(counter):
        return f"{version}+settings.{counter}" if version else f"settings.{counter}"
    return version


# --- Dry-run plan stamps (SPEC-05, S05-R3) ------------------------------------------------------

DRY_RUN_POLICY = "dry_run_policy"
DRY_RUN_REGISTRY = "dry_run_registry"
DRY_RUN_ID = "dry_run_id"
DRY_RUN_MAX_AGE = timedelta(hours=24)
DRY_RUN_PLANNED_PREFIX = "dry run: would call "
# Journal redaction treats 40+ character alphanumeric runs as tokens, so the stamp keeps 16 hex digits.
REGISTRY_STAMP_LENGTH = 16


def registry_hash(registry: AccountRegistry) -> str:
    """``sha256:`` plus the hex SHA-256 of the registry's canonical JSON (profiles in alias order)."""
    payload = {"version": REGISTRY_VERSION,
               "accounts": [registry.get(alias).to_dict() for alias in registry.aliases()]}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def registry_stamp(registry: AccountRegistry) -> str:
    """The first 16 hex digits of ``registry_hash``, as journaled in a dry-run stamp."""
    return registry_hash(registry).split(":", 1)[1][:REGISTRY_STAMP_LENGTH]


class DryRunJournal(GameplayJournal):
    """An account's journal during ``--fleet-dry-run``.

    Dry-run events are validated when appended (so a secret-shaped value is
    still refused at once) but held until ``commit``. ``read`` includes the
    held events, so the scheduler sees the same history as with a plain
    journal. ``commit(completed=True)`` writes them stamped in ``evidence``
    with the policy id, the registry stamp and a new dry-run id;
    ``commit(completed=False)`` writes them unchanged, as a plain journal
    would have. Events that are not dry-run events are written at once.
    """

    def __init__(self, path: Path | str, *, policy_id: str, registry_stamp: str) -> None:
        super().__init__(path)
        self.policy_id = policy_id
        self.registry_stamp = registry_stamp
        self._held: list[GameplayEvent] = []
        self._held_lock = threading.Lock()

    def append(self, event: GameplayEvent) -> None:
        if not event.dry_run:
            super().append(event)
            return
        event.to_json_line()  # validate and refuse secret-shaped values now, as a plain append would
        with self._held_lock:
            self._held.append(event)

    def read(self) -> list[GameplayEvent]:
        with self._held_lock:
            held = list(self._held)
        return super().read() + held

    def commit(self, *, completed: bool) -> int:
        """Write the held events; return how many were written."""
        with self._held_lock:
            held, self._held = self._held, []
        stamp = ({DRY_RUN_POLICY: self.policy_id, DRY_RUN_REGISTRY: self.registry_stamp,
                  DRY_RUN_ID: new_attempt_id()} if completed else None)
        for event in held:
            super().append(replace(event, evidence={**event.evidence, **stamp}) if stamp else event)
        return len(held)


@dataclass(frozen=True)
class DryRunPlan:
    """An account's latest completed, stamped dry run."""

    alias: str
    policy_id: str
    dry_run_id: str
    finished_at: datetime
    events: tuple[GameplayEvent, ...]

    def would_call(self) -> tuple[GameplayEvent, ...]:
        """The planned actions that passed their preconditions, in plan order."""
        return tuple(event for event in self.events if event.reason.startswith(DRY_RUN_PLANNED_PREFIX))


def _finished(event: GameplayEvent) -> datetime:
    return datetime.fromisoformat(event.finished_at)


def latest_dry_run(events: Iterable[GameplayEvent], profile: AccountProfile, stamp: str, now: datetime,
                   max_age: timedelta = DRY_RUN_MAX_AGE) -> tuple[Optional[DryRunPlan], Optional[str]]:
    """The account's latest stamped dry run, or ``None`` and why it does not qualify.

    A dry run is recognised by its stamp: dry-run events of ``profile.alias``
    whose ``evidence`` holds a ``dry_run_id``, written by ``--fleet-dry-run``
    only for an account whose dry run completed. The latest batch (by its
    last ``finished_at``) qualifies when it names ``profile.policy_id`` and
    the current registry ``stamp``, and finished within ``max_age`` before
    ``now`` (not after it). An older batch never stands in for the latest.
    """
    batches: dict[str, list[GameplayEvent]] = {}
    for event in events:
        evidence = event.evidence or {}
        if event.dry_run and not event.attempted and event.account_alias == profile.alias \
                and isinstance(evidence.get(DRY_RUN_ID), str):
            batches.setdefault(evidence[DRY_RUN_ID], []).append(event)
    if not batches:
        return None, "no completed --fleet-dry-run plan in its journal"
    dry_run_id, batch = max(batches.items(), key=lambda item: max(_finished(event) for event in item[1]))
    finished_at = max(_finished(event) for event in batch)
    evidence = batch[0].evidence
    if evidence.get(DRY_RUN_POLICY) != profile.policy_id:
        return None, f"its latest dry run did not use policy {profile.policy_id!r}"
    if evidence.get(DRY_RUN_REGISTRY) != stamp:
        return None, "its latest dry run was of a different registry"
    if finished_at > now:
        return None, "its latest dry run is dated in the future"
    if now - finished_at > max_age:
        hours = int(max_age.total_seconds() // 3600)
        return None, f"its latest dry run is older than {hours} hours"
    return DryRunPlan(profile.alias, profile.policy_id, dry_run_id, finished_at, tuple(batch)), None


# --- Execute gate (SPEC-05, S05-R1, S05-R4 to S05-R6) -------------------------------------------

EXECUTE_SOURCE = "run.py --fleet-execute"
CANARY, FULL, PLACE, UPGRADE_SHIP = "canary", "full", "place", "upgrade-ship"
CAP_KINDS = ("minerals", "gas")
DEFAULT_HALT_SHARE = 0.0  # any stopped account halts the fleet (S05-Q2 safe default)
# A battle rearms first (RebuildAmmo3) at a cost the repo does not record, so it may only start while at least
# this much of each capped mineral and gas budget is left this period. It is a floor, not an estimate.
BATTLE_REARM_ALLOWANCE = 1
# ZERO_COST_ACTIONS (defined once, in sdk.policy.training): actions with no mineral or gas price, so a planned cost
# is never positive. Under caps the gate accepts one without a positive planned cost only when the request declares
# an explicit 0 for every capped kind (training-v1 does); without that declaration it is refused like any other
# uncosted not-idempotent action.


def declares_zero_cost(expected_cost: Optional[Mapping[str, Any]]) -> bool:
    """Whether ``expected_cost`` names every kind in CAP_KINDS with the integer 0, and nothing but zeros.

    Read from the raw mapping: ``planned_cost`` drops zero amounts. Every key must be a ``COST_KINDS`` kind and every
    amount the int 0 (not a bool, float or string).
    """
    if not isinstance(expected_cost, Mapping) or not expected_cost:
        return False
    named = set()
    for kind, amount in expected_cost.items():
        name = COST_KINDS.get(str(kind).lower())
        if name is None or isinstance(amount, bool) or not isinstance(amount, int) or amount != 0:
            return False
        named.add(name)
    return set(CAP_KINDS) <= named


class ExecutionRefusedError(UncertainPriorAttemptError):
    """The gate refused an action before any call.

    It subclasses the runner's refusal so that ``DailyScheduler`` stops the
    account through its existing refusal path and keeps the results so far.
    """


class ExecutionGate:
    """What an authorized execute run may do: actions, time, mode and per-account budgets."""

    def __init__(self, authorization: Authorization, registry: AccountRegistry, mode: str,
                 clock: Callable[[], datetime], placement: Optional[Placement] = None,
                 hull_upgrade: Optional[HullUpgrade] = None) -> None:
        if mode not in (CANARY, FULL, PLACE, UPGRADE_SHIP):
            raise ValueError("mode must be canary, full, place or upgrade-ship")
        if (mode == PLACE) != (placement is not None):
            raise ValueError("a placement is given when, and only when, the mode is place")
        if (mode == UPGRADE_SHIP) != (hull_upgrade is not None):
            raise ValueError("a hull upgrade is given when, and only when, the mode is upgrade-ship")
        self.authorization = authorization
        self.registry = registry
        self.mode = mode
        self.clock = clock
        self.placement = placement
        self.hull_upgrade = hull_upgrade

    @property
    def canary(self) -> bool:
        return self.mode == CANARY

    @property
    def placing(self) -> bool:
        return self.mode == PLACE

    @property
    def upgrading_ship(self) -> bool:
        return self.mode == UPGRADE_SHIP

    def refusal(self, alias: str, action_id: str,
                events: Optional[Callable[[], Iterable[GameplayEvent]]] = None) -> Optional[str]:
        """Why ``alias`` may not run ``action_id`` now, or ``None``.

        ``events`` reads the account's journal. A battle is checked against the
        authorization's battle cap with those events (S08-R2), and is refused
        when there is no reader or the journal cannot be read: the cap fails closed.
        """
        battle_events = None
        if action_id == BATTLE_ACTION_ID:
            if events is None:
                return "the battle cap cannot be checked without the account's journal; refusing"
            try:
                battle_events = list(events())
            except Exception as error:  # an unreadable journal must never leave the cap unchecked
                return f"cannot read the journal to check the battle cap ({type(error).__name__}); refusing"
        reasons = check_authorization(self.authorization, self.registry, self.clock(), [alias], [action_id],
                                      self.mode, battle_events=battle_events)
        if self.placing:  # place mode runs only the one placement the authorization names (S13-R7)
            if action_id != PLACE_ACTION_ID:
                reasons.append(f"place mode runs only {PLACE_ACTION_ID}")
            else:
                reason = placement_refusal_reason(self.authorization, alias, self.placement)
                if reason is not None:
                    reasons.append(reason)
        elif action_id == PLACE_ACTION_ID:  # never from a policy plan, whatever the actions list says
            reasons.append(f"{PLACE_ACTION_ID} runs only in place mode")
        if self.upgrading_ship:  # upgrade-ship mode runs only the one hull upgrade the authorization names
            if action_id != HULL_UPGRADE_ACTION_ID:
                reasons.append(f"upgrade-ship mode runs only {HULL_UPGRADE_ACTION_ID}")
            else:
                reason = hull_upgrade_refusal_reason(self.authorization, alias, self.hull_upgrade)
                if reason is not None and reason not in reasons:
                    reasons.append(reason)
        elif action_id == HULL_UPGRADE_ACTION_ID:  # never from a policy plan, whatever the actions list says
            reasons.append(f"{HULL_UPGRADE_ACTION_ID} runs only in upgrade-ship mode")
        return "; ".join(reasons) if reasons else None

    def params_refusal(self, action_id: str, params: Mapping[str, Any]) -> Optional[str]:
        """Why ``params`` are not the authorized placement or hull upgrade, or ``None``.

        In place mode, a ``place_room`` request's design must be the placement's; for a row-and-column
        placement the position must be too. A ``first-free`` placement's position is the one the placement
        check chose on this run's snapshot. In upgrade-ship mode, an ``upgrade_ship`` request's hull design
        must be the authorized one.
        """
        if self.upgrading_ship and action_id == HULL_UPGRADE_ACTION_ID:
            if str(params.get("ship_design_id")).strip() != str(self.hull_upgrade.ship_design_id):
                return "the request's hull design is not the authorized hull upgrade's"
            return None
        if not self.placing or action_id != PLACE_ACTION_ID:
            return None
        placement = self.placement
        if str(params.get("room_design_id")) != str(placement.room_design_id):
            return "the request's room design is not the authorized placement's"
        if not placement.first_free and (params.get("row"), params.get("column")) != (placement.row, placement.column):
            return "the request's position is not the authorized placement's"
        return None

    def budgets(self, profile: AccountProfile) -> dict[str, int]:
        """Per-period budgets: the tighter of the registry's and the authorization's, starbux always 0."""
        budgets = {"starbux": 0}
        for kind in CAP_KINDS:
            cap = self.authorization.cap(profile.alias, kind)
            limit = profile.budget(kind)
            budgets[kind] = cap if limit is None else min(limit, cap)
        return budgets

    def profile(self, profile: AccountProfile) -> AccountProfile:
        """``profile`` with the gate's budgets."""
        return replace(profile, budgets=self.budgets(profile))

    def max_actions(self, profile: AccountProfile) -> int:
        """Actions the scheduler may execute: one in canary, place and upgrade-ship mode, else ``max_actions``.

        The policy still plans up to ``max_actions`` requests, so that the
        canary is chosen from the whole plan, not from its first request.
        """
        return 1 if self.canary or self.placing or self.upgrading_ship else profile.max_actions


def _candidate(action_id: str, params: Mapping[str, Any]) -> str:
    return " ".join([action_id, *(str(value) for value in params.values())])


# The canary's own request when the plan keeps no canary-safe one (baseline-v1 plans a collection only
# after a room upgrade). It is safe to retry and costs nothing, so a canary still proves the execute path.
CANARY_FALLBACK_ACTION = "collect_all_resources"
CANARY_NOT_SAFE = "canary: not safe to retry"
CANARY_NOT_CANARY_SAFE = "canary: safe to retry, but not canary-safe"
CANARY_NOT_FIRST = "canary: only the first safe-to-retry action runs"


def _safe_to_retry(action_id: str) -> bool:
    return get_spec(action_id).idempotency is Idempotency.SAFE_TO_RETRY


def _canary_safe(action_id: str) -> bool:
    """A canary may run the action: safe to retry and marked ``canary_safe`` in the catalog."""
    return _safe_to_retry(action_id) and get_spec(action_id).canary_safe


def _canary_refusal(action_id: str) -> str:
    if _canary_safe(action_id):
        return CANARY_NOT_FIRST
    return CANARY_NOT_CANARY_SAFE if _safe_to_retry(action_id) else CANARY_NOT_SAFE


# training-v2's start under --fleet-execute (SPEC-14 step 4) is reconciled with the strict S14-R5 verdict: verified
# only for an observed idle crew member now running the requested course. training-v1 keeps the catalog's verdict.
STRICT_ADD_TRAINING = replace(get_spec("add_training"), postcondition=training_start_verified)
TRAINING_START = "add_training"


class AuthorizedPolicy:
    """A progression policy whose plan keeps only what the gate allows.

    Requests the authorization does not allow, and any request with a planned
    starbux cost, move to ``rejected``. In canary mode only the first
    remaining canary-safe request is kept; when none remains and the policy
    did not plan ``collect_all_resources`` itself, a single
    ``collect_all_resources`` request is planned instead, if the gate allows it
    for the account and its preconditions hold. ``journal`` supplies the events
    the battle cap is checked with.

    A policy that runs its training starts under the attempt store and account lock (``guarded_training``:
    training-v2) is planned with the authorization applied first: fleet-v1's requests the gate refuses are rejected
    before the crew plan counts action slots and funds, and before ``max_requests`` caps the plan. Its refused start
    reads ``not_authorized: ...`` and a starbux-priced one ``premium_currency: ...``. With ``training_block`` (an
    unresolved attempt, SPEC-14 S14-R5) every start is rejected with that reason, and the reason is recorded even
    when no start was planned; the progression requests still run.
    """

    def __init__(self, policy: ProgressionPolicy, gate: ExecutionGate,
                 journal: Optional[GameplayJournal] = None, *, training_block: Optional[str] = None) -> None:
        self.policy = policy
        self.gate = gate
        self.journal = journal
        self.name = policy.name
        self.training_block = training_block

    def _refusal(self, snapshot: AccountSnapshot, request: ActionRequest, guarded: bool,
                 events: Optional[Callable[[], Iterable[GameplayEvent]]]) -> Optional[str]:
        """Why the gate rejects ``request``, as the plan records it, or ``None``."""
        start = guarded and request.action_id == TRAINING_START
        refusal = self.gate.refusal(snapshot.account_alias, request.action_id, events)
        if refusal is not None:
            return f"{NOT_AUTHORIZED}: {refusal}" if start else f"not authorized: {refusal}"
        if planned_cost(request.expected_cost).get("starbux"):
            return ("premium_currency: " if start else "") + "starbux spending is disabled in execute runs"
        return None

    def _guarded_plan(self, snapshot: AccountSnapshot, design: DesignData, config: PolicyConfig,
                      events: Optional[Callable[[], Iterable[GameplayEvent]]]) -> Plan:
        """training-v2's plan (fleet-v1 uncapped, then the crew plan, then the cap) over the authorized base only."""
        base = FleetV1.plan(self.policy, snapshot, design, replace(config, max_requests=None))
        allowed, refused = [], []
        for request in base.requests:
            why = self._refusal(snapshot, request, True, events)
            if why is None:
                allowed.append(request)
            else:
                refused.append(Rejection(_candidate(request.action_id, request.params), why))
        preview = self.policy.crew_plan(snapshot, design, config, replace(base, requests=tuple(allowed)))
        kept, rejected = _cap_requests(allowed + list(preview.requests),
                                       list(base.rejected) + refused + list(preview.rejected), config.max_requests)
        return replace(base, requests=tuple(kept), rejected=tuple(rejected))

    def plan(self, snapshot: AccountSnapshot, design: DesignData, config: PolicyConfig) -> Plan:
        events = self.journal.read if self.journal is not None else None
        guarded = guarded_training(self.policy)
        plan = (self._guarded_plan(snapshot, design, config, events) if guarded
                else self.policy.plan(snapshot, design, config))
        kept, rejected = [], list(plan.rejected)
        block = self.training_block if guarded else None
        for request in plan.requests:
            label = _candidate(request.action_id, request.params)
            if block is not None and request.action_id == TRAINING_START:
                rejected.append(Rejection(label, block))
                continue
            refusal = self._refusal(snapshot, request, guarded, events)
            if refusal is not None:
                rejected.append(Rejection(label, refusal))
            else:
                kept.append(request)
        if block is not None and all(request.action_id != TRAINING_START for request in plan.requests):
            rejected.append(Rejection("training", block))
        if self.gate.canary:
            first = next((index for index, request in enumerate(kept) if _canary_safe(request.action_id)), None)
            canary = kept[first] if first is not None else None
            rejected += [Rejection(_candidate(request.action_id, request.params), _canary_refusal(request.action_id))
                         for index, request in enumerate(kept) if index != first]
            # A collection the policy planned and the checks above rejected (for a starbux cost, say) is
            # never planned again here.
            if canary is None and all(request.action_id != CANARY_FALLBACK_ACTION for request in plan.requests):
                canary = self._canary_fallback(snapshot, events, rejected)
            kept = [canary] if canary is not None else []
        return replace(plan, requests=tuple(kept), rejected=tuple(rejected))

    def _canary_fallback(self, snapshot: AccountSnapshot, events: Optional[Callable[[], Iterable[GameplayEvent]]],
                         rejected: list) -> Optional[ActionRequest]:
        """The canary's ``collect_all_resources`` request when the plan kept no canary-safe one, or ``None``.

        Nothing is planned when the gate refuses the action for this account. A
        failed precondition (such as resources not observed) is a rejection, and so
        are minerals and gas both unobserved: the collection could then never be
        verified, so the canary would make a live call it cannot reconcile.
        """
        action_id = CANARY_FALLBACK_ACTION
        if self.gate.refusal(snapshot.account_alias, action_id, events) is not None:
            return None
        failures = check_preconditions(get_spec(action_id), snapshot, {})
        if not failures and snapshot.resources.minerals is None and snapshot.resources.gas is None:
            failures = ["minerals and gas not observed; the collection could not be verified"]
        if failures:
            rejected.append(Rejection(_candidate(action_id, {}), "; ".join(failures)))
            return None
        return ActionRequest(action_id, {}, "canary: the plan kept no safe-to-retry action, so collect resources")


def ship_layout(client: Any) -> ShipLayout:
    """The hull, room and purchase records ``read_design_data`` left on ``client``, as a ``ShipLayout``."""
    return ShipLayout.from_records(
        _extract_collection(getattr(client, "shipDesigns", None), "ShipDesign"),
        _extract_collection(getattr(client, "roomDesigns", None), "RoomDesign"),
        _extract_collection(getattr(client, "roomDesignPurchases", None), "RoomDesignPurchase"),
    )


class PlacementPolicy:
    """Place mode's plan (SPEC-13): at most one ``place_room`` request, for the authorized placement only.

    It never comes from the account's progression policy, so no policy can place a room (S13-R7). The
    position is the authorized row and column, or for ``first-free`` the first position the placement check
    accepts on this fresh snapshot. The request carries the room's mineral or gas price as its planned cost,
    so the gated runner checks it against the caps; a starbux or other price is refused by the check.
    """

    name = "placement"

    def __init__(self, gate: ExecutionGate, layout: ShipLayout) -> None:
        if not gate.placing:
            raise ValueError("PlacementPolicy needs a gate in place mode")
        self.gate = gate
        self.layout = layout

    def plan(self, snapshot: AccountSnapshot, design: DesignData, config: PolicyConfig) -> Plan:
        placement = self.gate.placement
        label = placement.describe()

        def rejected(reason: str) -> Plan:
            return Plan(self.name, snapshot.account_alias, snapshot.observed_at.isoformat(), (),
                        (Rejection(label, reason),))

        refusal = self.gate.refusal(snapshot.account_alias, PLACE_ACTION_ID)
        if refusal is not None:
            return rejected(f"not authorized: {refusal}")
        # Every placed room must be observed: a room record the snapshot had to skip (one without @RoomId)
        # would leave its cells looking free. A partial room list is refused, never placed around.
        if snapshot.section("rooms") is not Completeness.COMPLETE:
            return rejected("the ship's rooms were not all observed, so free cells cannot be told apart")
        design_id = str(placement.room_design_id)
        if placement.first_free:
            position = first_free(snapshot, self.layout, design_id)
            if position is None:
                reason = placement_refusal(snapshot, self.layout, design_id, 0, 0) or "no free position fits"
                return rejected(f"no position accepted: {reason}")
        else:
            position = (placement.row, placement.column)
        reason = placement_refusal(snapshot, self.layout, design_id, *position)
        if reason is not None:
            return rejected(reason)
        spec = self.layout.rooms[design_id]
        row, column = position
        request = ActionRequest(
            PLACE_ACTION_ID, {"room_design_id": design_id, "row": row, "column": column},
            f"place: {label}" + (f", resolved to row {row}, column {column}" if placement.first_free else ""),
            expected_cost={spec.price_kind: spec.price_amount},
        )
        return Plan(self.name, snapshot.account_alias, snapshot.observed_at.isoformat(), (request,), ())


class HullUpgradePolicy:
    """Upgrade-ship mode's plan: at most one ``upgrade_ship`` request, for the authorized hull design only.

    It never comes from the account's progression policy, so no policy plan upgrades a hull. The next hull is
    resolved from the design data and this run's fresh snapshot (``next_hull_design``) and must be the
    authorized design. The request carries the hull's mineral (and any gas) cost as its planned cost, so the
    gated runner checks it against the caps. Refused here: a hull with a starbux price or an unparseable gas
    price, one with no mineral or gas price to check against the caps, and unobserved minerals (or gas) or
    fewer than the price.
    """

    name = "hull-upgrade"

    def __init__(self, gate: ExecutionGate) -> None:
        if not gate.upgrading_ship:
            raise ValueError("HullUpgradePolicy needs a gate in upgrade-ship mode")
        self.gate = gate

    def plan(self, snapshot: AccountSnapshot, design: DesignData, config: PolicyConfig) -> Plan:
        upgrade = self.gate.hull_upgrade
        label = upgrade.describe()

        def rejected(reason: str) -> Plan:
            return Plan(self.name, snapshot.account_alias, snapshot.observed_at.isoformat(), (),
                        (Rejection(label, reason),))

        refusal = self.gate.refusal(snapshot.account_alias, HULL_UPGRADE_ACTION_ID)
        if refusal is not None:
            return rejected(f"not authorized: {refusal}")
        target, why = next_hull_design(snapshot, design)
        if target is None:
            return rejected(f"no hull upgrade resolved: {why}")
        if target.design_id != str(upgrade.ship_design_id):
            return rejected(f"the ship's next hull is design {target.design_id} ({why}), not the authorized {label}")
        if target.starbux_cost != 0:
            return rejected(f"hull design {target.design_id} has a starbux price (or one that cannot be read); "
                            "starbux is never spent")
        if target.gas_cost is None:
            return rejected(f"hull design {target.design_id} has a gas price that cannot be read")
        cost = {"mineral": target.mineral_cost, "gas": target.gas_cost}
        if not any(cost.values()):
            return rejected(f"hull design {target.design_id} has no mineral or gas price, so the caps cannot be "
                            "checked")
        observed = {"mineral": snapshot.resources.minerals, "gas": snapshot.resources.gas}
        for kind, amount in cost.items():
            if not amount:
                continue
            if observed[kind] is None:
                return rejected(f"{kind} was not observed, so the hull's price cannot be checked")
            if observed[kind] < amount:
                return rejected(f"not enough {kind}s: {observed[kind]} observed, the hull costs {amount}")
        request = ActionRequest(HULL_UPGRADE_ACTION_ID, {"ship_design_id": target.design_id},
                                f"upgrade-ship: {label}, {why}",
                                expected_cost={kind: amount for kind, amount in cost.items() if amount})
        return Plan(self.name, snapshot.account_alias, snapshot.observed_at.isoformat(), (request,), ())


class GatedActionRunner(ActionRunner):
    """``ActionRunner`` that refuses, before any call, what the gate does not allow.

    Refused: every action once ``halted()`` returns a fleet halt reason (so a
    running account stops between actions when another account halted the
    fleet); an action outside the authorization (account, action, time, mode,
    or the battle cap checked with this journal's events); any planned
    starbux cost; a non-idempotent action other than a battle that carries no
    planned cost (or one whose amounts all truncate to 0) while the account
    has caps, because its spend could not be
    checked (except an action in ``ZERO_COST_ACTIONS`` whose request declares
    an explicit 0 for every capped kind: ``declares_zero_cost``); a battle
    while any capped mineral or gas budget has less than
    ``BATTLE_REARM_ALLOWANCE`` left this period (``Client.runBattleEndToEnd``
    first rearms with ``rebuildAmmo``, ``RebuildAmmo3``, whose cost the repo
    does not record, so a battle has no planned cost and is held to this
    allowance and its battle cap instead; its observed spend is charged
    afterwards like any other); and an action whose planned cost plus the
    spend already charged this period would exceed a budget. A refusal is
    journaled as ``skipped`` and raised as ``ExecutionRefusedError``. A retry
    after an uncertain attempt is never allowed.
    """

    def __init__(self, gate: ExecutionGate, budgets: Mapping[str, int], period: timedelta, *args: Any,
                 halted: Callable[[], Optional[str]] = lambda: None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.gate = gate
        self.budgets = dict(budgets)
        self.period = period
        self.halted = halted

    def _refusal(self, action_id: str, expected_cost: Optional[Mapping[str, Any]]) -> Optional[str]:
        planned = planned_cost(expected_cost)
        halt = self.halted()
        if halt is not None:
            return halt
        refusal = self.gate.refusal(self.account_alias, action_id, self.journal.read)
        if refusal is not None:
            return refusal
        if planned.get("starbux"):
            return "starbux spending is disabled in execute runs"
        # planned_cost truncates with int(), so {"minerals": 0.5} plans {"minerals": 0}: an all-zero planned cost is
        # no planned cost.
        if (not any(planned.values()) and action_id != BATTLE_ACTION_ID
                and get_spec(action_id).idempotency is Idempotency.NOT_IDEMPOTENT
                and any(self.budgets.get(kind) is not None for kind in CAP_KINDS)
                and not (action_id in ZERO_COST_ACTIONS and declares_zero_cost(expected_cost))):
            return "a non-idempotent action without a planned cost cannot be checked against the caps"
        spent = spent_in_period(self.journal, self.account_alias, self.clock() - self.period)
        if action_id == BATTLE_ACTION_ID:
            for kind in CAP_KINDS:
                limit = self.budgets.get(kind)
                if limit is not None and limit - spent.get(kind, 0) < BATTLE_REARM_ALLOWANCE:
                    return (f"a battle may rearm at an unrecorded {kind} cost, and {max(limit - spent.get(kind, 0), 0)} "
                            f"{kind} of the cap is left (it needs at least {BATTLE_REARM_ALLOWANCE})")
        for kind, amount in sorted(planned.items()):
            limit = self.budgets.get(kind)
            if limit is not None and spent.get(kind, 0) + amount > limit:
                return f"{kind} cap would be exceeded ({spent.get(kind, 0)} spent + {amount} planned > {limit})"
        return None

    def run(self, action_id: str, params: Optional[Mapping[str, Any]] = None, *, dry_run: bool = False,
            allow_after_uncertain: bool = False, expected_cost: Optional[Mapping[str, Any]] = None):
        refusal = self._refusal(action_id, expected_cost) or self.gate.params_refusal(
            action_id, dict(params or {}))
        if refusal is not None:
            self._record(self.spec_for(action_id), self.clock(), dict(params or {}), outcome="skipped",
                         reason=f"execute gate refused: {refusal}", attempted=False,
                         error_class="ExecutionRefusedError", dry_run=dry_run)
            raise ExecutionRefusedError(refusal)
        return super().run(action_id, params, dry_run=dry_run, allow_after_uncertain=False,
                           expected_cost=expected_cost)


class _ExecuteGateMixin:
    """The execute gate on top of a fleet orchestrator's own per-account steps.

    ``_run_scheduler`` is the orchestrator's, with the gate's budgets,
    ``AuthorizedPolicy`` and ``GatedActionRunner``; each account's
    ``ScheduleReport`` is kept in ``reports``. Every account that ends
    ``stopped`` or ``error`` counts as stopped; once more than ``halt_share``
    of the enabled accounts stopped, ``_stop_requested`` holds, so accounts not
    yet started are ``not-run``, and every running account's
    ``GatedActionRunner`` refuses its next action, so it stops between actions
    as with the stop file (in concurrent mode, an action already in flight
    finishes). The fleet run's reasons then name the halt, not the stop file,
    and the halt is the fleet's ``stop_reason``.

    training-v2 (SPEC-14 step 4, ``guarded_training``): once the account's identity is verified (login, journal
    claim and first snapshot make no mutating request), ``attempts`` takes the account's non-blocking lock, keyed by
    that identity, in every execute mode; in ``full`` mode it also reads its attempt store; the whole scheduler run (planning, progression
    actions, the training start and its settlement) happens under the lock, which is released however the run ends.
    An account whose lock another dispatch holds ends ``locked`` with no account write; it does not count as stopped,
    so it never halts the fleet. A missing or unreadable store, or one of another identity, ends it ``error``. The
    runner then uses ``STRICT_ADD_TRAINING`` and the dispatch's guard: the start is rechecked on the runner's fresh
    read, its intent is written before it is sent and settled once journaled, and an unresolved attempt pauses every
    start.
    """

    def __init__(self, registry: AccountRegistry, factory: Callable[[AccountProfile], AccountContext], *,
                 gate: ExecutionGate, halt_share: float = DEFAULT_HALT_SHARE,
                 attempts: Optional[TrainingAttempts] = None, **kwargs: Any) -> None:
        if isinstance(halt_share, bool) or not isinstance(halt_share, (int, float)) or not 0 <= halt_share < 1:
            raise ValueError("halt_share must be at least 0 and below 1")
        super().__init__(registry, factory, **kwargs)
        self.gate = gate
        self.halt_share = halt_share
        self.attempts = attempts
        self._gate_lock = threading.Lock()
        self.reports: dict[str, ScheduleReport] = {}
        self._stopped: set[str] = set()
        self.halt_reason: Optional[str] = None

    def _finish(self, profile: AccountProfile, started: float, status: str, reason: Optional[str],
                **fields: Any) -> AccountRun:
        run = super()._finish(profile, started, status, reason, **fields)
        if status in ("stopped", "error"):
            enabled = max(len(self.registry.enabled()), 1)
            with self._gate_lock:
                self._stopped.add(profile.alias)
                if self.halt_reason is None and len(self._stopped) / enabled > self.halt_share:
                    self.halt_reason = (f"fleet halted: {len(self._stopped)} of {enabled} accounts stopped "
                                        f"(more than {self.halt_share:.0%})")
        return run

    def _halted(self) -> Optional[str]:
        with self._gate_lock:
            return self.halt_reason

    def _stop_requested(self) -> bool:
        return super()._stop_requested() or self._halted() is not None

    def _guarded(self, profile: AccountProfile) -> bool:
        """Whether this account's execute run takes the training lock (training-v2, whatever the mode)."""
        try:
            return guarded_training(get_policy(profile.policy_id))
        except Exception:  # an unknown policy fails inside the scheduler run, as before
            return False

    def _run_scheduler(self, profile: AccountProfile, context: AccountContext, execute: bool,
                       started: float, claims: Optional[FleetClaims] = None) -> AccountRun:
        if not execute or not self._guarded(profile):
            return self._run_gated(profile, context, execute, started, claims)
        identity = claims.identity(profile.alias) if claims is not None else None
        if self.attempts is None:
            return self._finish(profile, started, "error",
                                f"{STATE_MISSING}: this run was given no training attempt store", game_identity=identity)
        # Every execute mode takes the account lock, so no other dispatch spends while a start is rechecked and sent;
        # only full mode (the one that starts training) reads the store and guards the start.
        full = self.gate.mode == FULL
        take = self.attempts.dispatch if full else self.attempts.hold
        with take(profile.alias, identity) as dispatch:  # the account lock is taken here
            if dispatch.locked:
                return self._finish(profile, started, "locked", dispatch.refusal, game_identity=identity)
            if dispatch.refusal is not None:
                return self._finish(profile, started, "error", dispatch.refusal, game_identity=identity)
            return self._run_gated(profile, context, execute, started, claims, dispatch=dispatch if full else None)
        # ... and released when the block exits, however it exits (never settled there)

    def _training_recheck(self, profile: AccountProfile, context: AccountContext, policy: ProgressionPolicy):
        """The start's recheck on the runner's fresh read: the same start at the same price must still be planned.

        Pure over the runner's ``before`` snapshot (no extra request): the policy's crew plan is computed again from it,
        with the caps less everything charged this period so far (earlier actions of this run included) and the action
        slots less those this run already used (one journal event per runner call since the dispatch began), and must
        still start the same course for the same crew member at the same authoritative price and currency. Earlier
        actions' spend is already in the fresh read and the charged spend, so nothing is reserved for them again.
        """
        gated = self.gate.profile(profile)
        journaled_before = len(context.journal.read())

        def recheck(before: AccountSnapshot, params: Mapping[str, Any],
                    expected_cost: Optional[Mapping[str, Any]]) -> Optional[str]:
            spent_now = spent_in_period(context.journal, profile.alias, self.clock() - self.period)
            config_now, _ = budgeted_policy_config(gated, spent_now, self.base_policy_config)
            if config_now.max_requests is not None:
                used = max(len(context.journal.read()) - journaled_before, 0)
                config_now = replace(config_now, max_requests=max(config_now.max_requests - used, 0))
            nothing = Plan(policy.name, profile.alias, before.observed_at.isoformat(), (), ())
            return start_refusal(policy.crew_plan(before, context.design, config_now, nothing), params, expected_cost)

        return recheck

    def _run_gated(self, profile: AccountProfile, context: AccountContext, execute: bool, started: float,
                   claims: Optional[FleetClaims] = None, dispatch: Any = None) -> AccountRun:
        identity = claims.identity(profile.alias) if claims is not None else None
        try:
            gated = self.gate.profile(profile)
            spent = spent_in_period(context.journal, profile.alias, self.clock() - self.period)
            policy_config, remaining = budgeted_policy_config(gated, spent, self.base_policy_config)
            provider = (claims.pinned_provider(profile.alias, context.snapshot_provider) if claims is not None
                        else context.snapshot_provider)
            guard_options: dict[str, Any] = {}
            training_block = None
            if dispatch is not None:
                recheck = self._training_recheck(profile, context, get_policy(profile.policy_id))
                guard_options = {"specs": {TRAINING_START: STRICT_ADD_TRAINING},
                                 "attempt_guard": dispatch.guard(recheck, self.clock)}
                training_block = dispatch.block_reason()
            runner = GatedActionRunner(self.gate, gated.budgets, self.period, profile.alias, context.client,
                                       provider, context.journal, clock=self.clock, halted=self._halted,
                                       **guard_options)
            if self.gate.placing:
                policy = PlacementPolicy(self.gate, ship_layout(context.client))
            elif self.gate.upgrading_ship:
                policy = HullUpgradePolicy(self.gate)
            else:
                policy = AuthorizedPolicy(get_policy(profile.policy_id), self.gate, context.journal,
                                          training_block=training_block)
            scheduler = DailyScheduler(
                runner, policy, context.design,
                policy_config,
                SchedulerConfig(max_actions=self.gate.max_actions(gated), period=self.period,
                                stop_file=self.stop_file),
                clock=self.clock,
            )
            report = scheduler.run(execute=execute)
        except Exception as error:  # one account's failure must not stop the others
            return self._finish(profile, started, "error", error_reason(error))
        with self._gate_lock:
            self.reports[profile.alias] = report
        attempted = sum(1 for result in report.results if result.attempted)
        verified = sum(1 for result in report.results if result.outcome == "verified")
        return self._finish(
            profile, started, "completed" if report.completed else "stopped", report.stop_reason,
            attempted=attempted, verified=verified, planned=len(report.plan.requests),
            spent_this_period=spent, budget_remaining=remaining, game_identity=identity,
        )

    def run(self, *, execute: bool = False) -> FleetRun:
        with self._gate_lock:
            self.reports, self._stopped, self.halt_reason = {}, set(), None
        fleet_run = super().run(execute=execute)
        if self.halt_reason is None or (self.stop_file is not None and self.stop_file.exists()):
            return fleet_run
        stop_text = f"fleet stop file present: {self.stop_file}"

        def relabel(reason: Optional[str]) -> Optional[str]:
            return reason.replace(stop_text, self.halt_reason) if reason else reason

        accounts = tuple(replace(run, reason=relabel(run.reason)) if run.status == "not-run" else run
                         for run in fleet_run.accounts)
        # The halt is the fleet's stop reason even when no account was left to skip.
        return replace(fleet_run, accounts=accounts, stop_reason=relabel(fleet_run.stop_reason) or self.halt_reason)


class ExecuteFleetOrchestrator(_ExecuteGateMixin, FleetOrchestrator):
    """``FleetOrchestrator`` under an ``ExecutionGate``."""


class ConcurrentExecuteFleetOrchestrator(_ExecuteGateMixin, ConcurrentFleetOrchestrator):
    """``ConcurrentFleetOrchestrator`` under an ``ExecutionGate``."""


def canary_choice(actions: Sequence[str], gate: ExecutionGate, alias: str,
                  events: Optional[Callable[[], Iterable[GameplayEvent]]] = None) -> Optional[str]:
    """The action a canary run would take from ``actions`` (plan order), or ``None``.

    As in ``AuthorizedPolicy``: the first authorized canary-safe action, else
    ``collect_all_resources`` when the gate allows it (its preconditions are
    checked only by the execute run, against a fresh snapshot).
    """
    for action_id in actions:
        if _canary_safe(action_id) and gate.refusal(alias, action_id, events) is None:
            return action_id
    if gate.refusal(alias, CANARY_FALLBACK_ACTION, events) is None:
        return CANARY_FALLBACK_ACTION
    return None
