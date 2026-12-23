import sys
import getpass
import os
from configparser import ConfigParser
from configparser import NoSectionError
import smtplib
from email.message import EmailMessage
import argparse
import logging
import io
import time
from pathlib import Path
from sdk.client import Client, _extract_collection
from sdk.device import Device
from sdk.redaction import redact_secrets


logfilepath = "tachikoma.log"
log_capture_string = io.StringIO()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(logfilepath),
        logging.StreamHandler(sys.stdout),
        logging.StreamHandler(log_capture_string),
    ],
)


def email_logfile(filename, client, email=None, password=None, recipient=None):
    if email and password and recipient:
        pass
    else:
        try:
            config = ConfigParser()
            config.read("./config.secrets")
            email = config.get("MAIL_CONFIG", "SENDER_EMAIL")
            password = config.get("MAIL_CONFIG", "SENDER_PASSWD")
            recipient = config.get("MAIL_CONFIG", "RECIPIENT_EMAIL")
        except NoSectionError:
            logging.error(
                "Unable to email log file because email authentication is not properly setup."
            )
            return None

    try:
        with open(filename, "rb") as f:
            logs = f.read()
    except:
        with open(logfilepath, "rb") as f:
            logs = f.read()

    if not logs:
        return False

    # Use a copy of the log capture to avoid closing the global buffer
    log_content = log_capture_string.getvalue()
    subject = f"Pixel Starships Automation Log: {client.user.name if hasattr(client, 'user') else ''}"
    if send_email(email, password, recipient, subject, log_content):
        logging.info("Log file emailed successfully")
        return True
    return False


def send_email(email, password, recipient, subject, body):
    """Send one plain-text message through the SMTP server the log delivery uses.

    Returns ``True`` once the server accepted it, ``False`` after logging why it failed.
    """
    message = EmailMessage()
    message["from"] = email
    message["to"] = recipient
    message["subject"] = subject
    message.set_content(body)

    try:
        # Add timeout to prevent hanging
        session = smtplib.SMTP("smtp.gmail.com", 587, timeout=30)
        session.ehlo()
        session.starttls()
        session.login(email, password)
        session.send_message(message)
        session.quit()
    except smtplib.SMTPAuthenticationError as e:
        logging.error(f"SMTP authentication failed: {e}")
        return False
    except smtplib.SMTPException as e:
        logging.error(f"SMTP error: {e}")
        return False
    except TimeoutError:
        logging.error("SMTP connection timed out")
        return False
    except Exception as e:
        logging.exception(f"Unexpected error sending email: {e}")
        return False
    return True


def read_auth_file(path: str) -> str:
    """Read authentication string from file, stripping whitespace."""
    content = Path(path).read_text().strip()
    return content


PROGRESSION_JOURNAL_DEFAULT = "tachikoma-progression.log"  # JSONL; *.log is gitignored


def run_progression_dry_run(client, account_alias, journal_path):
    """Plan with baseline-v1 and journal a dry run. Makes no mutating call.

    Reads design data and a fresh snapshot through read-only Client methods,
    plans, and records each planned action as a dry-run journal event.
    Returns a process exit code.
    """
    from sdk.execution import ActionRunner
    from sdk.journal import GameplayJournal
    from sdk.policy import DesignData, PolicyConfig, get_policy
    from sdk.scheduler import DailyScheduler
    from sdk.state import ClientSnapshotProvider

    client.listRoomDesigns2()
    client.listAllResearchDesigns2()
    design = DesignData.from_records(
        _extract_collection(getattr(client, "roomDesigns", None), "RoomDesign"),
        _extract_collection(getattr(client, "allResearchDesigns", None), "ResearchDesign"),
    )
    provider = ClientSnapshotProvider(client, account_alias, source="run.py --progression-dry-run")
    runner = ActionRunner(account_alias, client, provider, GameplayJournal(journal_path))
    report = DailyScheduler(runner, get_policy("baseline-v1"), design, PolicyConfig()).run(execute=False)

    print(f"Progression dry run for {account_alias} ({report.plan.policy}, observed {report.plan.observed_at})")
    if provider.failed_reads:
        print("  reads that returned no data: " + ", ".join(provider.failed_reads))
    print(f"  planned actions: {len(report.plan.requests)}")
    for index, request in enumerate(report.plan.requests, start=1):
        params = ", ".join(f"{key}={value}" for key, value in request.params.items())
        print(f"    {index}. {request.action_id}({params}): {request.reason}")
    print(f"  rejected candidates: {len(report.plan.rejected)}")
    for rejection in report.plan.rejected:
        print(f"    - {rejection.candidate}: {rejection.reason}")
    for skip in report.skipped:
        print(f"  skipped {skip.request.action_id}: {skip.reason}")
    if report.stop_reason:
        print(f"  stopped: {report.stop_reason}")
    print(f"  journal: {journal_path}")
    return 0


class TrainingJournalError(Exception):
    """--training-journal-dir cannot be used: a bad --account-alias, or a directory or file that cannot be created."""


def open_training_journal(journal_dir, account_alias):
    """Create journal_dir and an empty <alias>.jsonl in it (kept if present); return a GameplayJournal on it.

    Runs before any login, so an unusable directory fails the run early, and the file exists even when nothing
    is journaled (the training report refuses a missing journal). A refused alias is never repeated in an error; a
    file-system error names the journal path, which holds the alias only once it has been validated.
    """
    from sdk.journal import GameplayJournal
    from sdk.state.snapshot import ACCOUNT_ALIAS_PATTERN

    # fullmatch, not match: the pattern ends in $, which also accepts a trailing newline. The alias is never
    # repeated, so an e-mail address given as an alias cannot reach a CI log.
    if not isinstance(account_alias, str) or not ACCOUNT_ALIAS_PATTERN.fullmatch(account_alias):
        raise TrainingJournalError("--account-alias must be a lowercase alias (a-z, 0-9, '_' or '-', starting with a "
                                   "letter or digit, at most 64 characters) to name a training journal")
    # Path("") is the working directory: an empty DIR (an unset variable in a workflow) would journal into it.
    if not str(journal_dir).strip():
        raise TrainingJournalError("--training-journal-dir needs a directory, not an empty value")
    directory = Path(journal_dir)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise TrainingJournalError(
            f"cannot create training journal directory {directory}: {error.strerror or error}"
        ) from None
    path = directory / f"{account_alias}{TRAINING_JOURNAL_SUFFIX}"
    try:
        with path.open("a", encoding="utf-8"):
            pass
    except OSError as error:
        raise TrainingJournalError(f"cannot create training journal {path}: {error.strerror or error}") from None
    return GameplayJournal(path)


# Native checksum settings every game client gets (RebuildAmmo3, UserEmailPasswordAuthorize4).
CLIENT_CHECKSUM_SETTINGS = {"checksum_key": "5343", "savy_checksum": "Savvy!s0d@"}
FLEET_JOURNAL_DIR_DEFAULT = "tachikoma-fleet-journals"  # holds <alias>.log files; *.log is gitignored
TRAINING_JOURNAL_SUFFIX = ".jsonl"  # not gitignored: give --training-journal-dir a directory outside the checkout


def _md_cell(value):
    return "n/a" if value is None else str(value).replace("|", "\\|").replace("\n", " ")


def run_fleet_dry_run(registry_path, journal_dir=None, concurrent=None, identity_salt_env=None, out=None,
                      environ=None, client_cls=None, device_cls=None, clock=None):
    """Dry-run every enabled registry account and print the fleet report and alerts.

    Each account logs in with the credentials its ``credentials_secret`` names
    in the environment (see ``sdk.fleet.factory``), reads design data and
    snapshots with read-only calls, and journals its plan to
    ``<journal_dir>/<alias>.log``. There is no execute path: the orchestrator
    always runs with ``execute=False``. One account's failure is recorded and
    the others still run. The plan events of an account whose dry run
    completed are journaled with a dry-run stamp (policy id, registry stamp,
    dry-run id), which ``--fleet-execute`` requires (SPEC-05, S05-R3). Returns
    0 once the fleet ran, or 2 when the registry, the identity salt or the
    journal directory is missing or invalid.
    """
    from datetime import datetime, timezone

    from sdk.fleet.accounts import RegistryError, load_registry
    from sdk.fleet.concurrent import ConcurrentFleetOrchestrator
    from sdk.fleet.factory import EnvironmentAccountFactory, LogScrubber, registry_stamp
    from sdk.fleet.orchestrator import FleetOrchestrator
    from sdk.state.snapshot import SnapshotInputError, identity_salt_key

    out = out or sys.stdout
    environ = os.environ if environ is None else environ
    clock = clock or (lambda: datetime.now(timezone.utc))
    journal_dir = Path(journal_dir or FLEET_JOURNAL_DIR_DEFAULT)

    if not Path(registry_path).is_file():
        print(f"error: registry not found: {registry_path}", file=sys.stderr)
        return 2
    try:
        registry = load_registry(registry_path)
    except RegistryError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    identity_salt = None
    if identity_salt_env:
        identity_salt = environ.get(identity_salt_env) or None
        if identity_salt is None:
            print(f"error: identity salt variable {identity_salt_env} is not set", file=sys.stderr)
            return 2
        try:
            identity_salt_key(identity_salt)
        except SnapshotInputError as error:  # the message never repeats the salt
            print(f"error: {identity_salt_env}: {error}", file=sys.stderr)
            return 2

    try:
        journal_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        print(f"error: cannot create fleet journal directory {journal_dir}: {error.strerror}", file=sys.stderr)
        return 2

    # Credential values, the salt and display names are scrubbed from every log record while the
    # fleet runs (the client logs request URLs and player names), and from the printed reasons.
    scrubber = LogScrubber()
    scrubber.add_secrets([identity_salt])
    factory_options = {"device_cls": device_cls} if device_cls is not None else {}
    # Each account's plan events are held until its outcome is known; only a completed dry run is stamped.
    factory = EnvironmentAccountFactory(
        journal_dir, client_cls=client_cls or Client, environ=environ,
        client_settings=CLIENT_CHECKSUM_SETTINGS, identity_salt=identity_salt, log_scrubber=scrubber,
        dry_run_registry_stamp=registry_stamp(registry), **factory_options,
    )
    if concurrent is not None:
        orchestrator = ConcurrentFleetOrchestrator(registry, factory, max_workers=concurrent, clock=clock)
    else:
        orchestrator = FleetOrchestrator(registry, factory, clock=clock)
    fleet_run = None
    try:
        with scrubber.installed():
            fleet_run = orchestrator.run(execute=False)  # dry run only: this command has no execute path
    finally:
        factory.commit_dry_runs({run.alias: run.status for run in (fleet_run.accounts if fleet_run else ())})
    assert fleet_run.dry_run

    journals = _read_fleet_journals(registry, factory)
    if journals is None:
        return 2
    lines = [
        f"# Fleet dry run ({fleet_run.mode})",
        "",
        f"Registry: {registry_path} ({len(registry.enabled())} of {len(registry)} accounts enabled). "
        f"Journals: {journal_dir}. Dry run only: no action was executed.",
        "",
        # Reasons from later steps carry only redact_secrets; scrub them like the factory's errors.
        *_fleet_accounts_section(fleet_run, factory, journals, lambda text: scrubber.scrub(text, names=False)),
        *_fleet_report_sections(registry, journals, fleet_run, clock()),
    ]
    out.write("\n".join(lines) + "\n")
    return 0


CREW_PLAN_SOURCE = "run.py --crew-plan"


def run_crew_plan(registry_path, identity_salt_env=None, out=None, environ=None, client_cls=None, device_cls=None,
                  clock=None):
    """Print training-v2's crew plan for every enabled registry account (SPEC-14, S14-R3); never changes an account.

    Each account logs in as ``--fleet-dry-run`` does (credentials from the environment variable its
    ``credentials_secret`` names, an ephemeral device), reads design data and one snapshot with read-only calls,
    plans with its policy's ``crew_plan`` (the same decisions the dry run journals) and reads the Prestige recipes of
    the original named targets (``Client.prestigeCharacterTo``). Nothing is journaled and no file is written. An
    account whose policy plans no crew roles gets one line saying so. Spend journaled earlier in the budget period is
    not counted (there is no journal; each header says so), and ``max_actions`` limits the requests as
    ``max_requests``. ``clock`` (tests), when given, is every snapshot's clock: it sets ``observed_at`` and the training
    phases judged at it. A failed recipe read prints ``recipes unavailable`` and logs a warning naming only the
    character design id and the error type. Returns 0 when
    every enabled account was planned, 1 when any account failed to log in, read or pass the game identity check,
    and 2 when the registry or the identity salt is missing or invalid.
    """
    from sdk.fleet.accounts import RegistryError, game_identity_refusal, load_registry
    from sdk.fleet.factory import EnvironmentAccountFactory, LogScrubber
    from sdk.fleet.orchestrator import budgeted_policy_config, error_reason
    from sdk.policy import PolicyConfig, get_policy
    from sdk.policy.training import crew_plan_lines, prestige_target_ids
    from sdk.state.snapshot import SnapshotInputError, identity_salt_key

    out = out or sys.stdout
    environ = os.environ if environ is None else environ
    if not Path(registry_path).is_file():
        print(f"error: registry not found: {registry_path}", file=sys.stderr)
        return 2
    try:
        registry = load_registry(registry_path)
    except RegistryError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    identity_salt = None
    if identity_salt_env:
        identity_salt = environ.get(identity_salt_env) or None
        if identity_salt is None:
            print(f"error: identity salt variable {identity_salt_env} is not set", file=sys.stderr)
            return 2
        try:
            identity_salt_key(identity_salt)
        except SnapshotInputError as error:  # the message never repeats the salt
            print(f"error: {identity_salt_env}: {error}", file=sys.stderr)
            return 2

    scrubber = LogScrubber()
    scrubber.add_secrets([identity_salt])
    factory_options = {"device_cls": device_cls} if device_cls is not None else {}
    factory = EnvironmentAccountFactory(
        Path("."), client_cls=client_cls or Client, environ=environ, client_settings=CLIENT_CHECKSUM_SETTINGS,
        identity_salt=identity_salt, log_scrubber=scrubber, source=CREW_PLAN_SOURCE, **factory_options,
    )
    lines, failed = [], False
    seen = {}  # accepted game identity -> alias: accounts never mix
    declared = registry.declared_identities()
    with scrubber.installed():
        for profile in registry.enabled():  # one at a time, in alias order
            policy = get_policy(profile.policy_id)
            if not hasattr(policy, "crew_plan"):
                lines.append(f"Crew plan for account '{profile.alias}': policy {profile.policy_id} plans no crew roles")
                continue
            try:
                session = factory.open_preview(profile, clock=clock)
                snapshot = session.snapshot_provider()
                refusal = game_identity_refusal(profile.alias, profile.expected_game_identity,
                                                snapshot.game_identity, seen, declared)
                if refusal is not None:
                    raise PermissionError(refusal)
                if snapshot.game_identity is not None:
                    seen[snapshot.game_identity] = profile.alias
                config, _ = budgeted_policy_config(profile, {}, PolicyConfig(max_requests=profile.max_actions))
                preview = policy.crew_plan(snapshot, session.design, config)
                replies = {}
                for target in prestige_target_ids(session.design, policy.crew_policy):
                    try:
                        replies[target] = session.client.prestigeCharacterTo(target)
                    except Exception as error:  # a failed read leaves the target's recipes unavailable
                        logging.warning("Crew plan: the Prestige recipe read for character design %s failed (%s); "
                                        "recipes unavailable.", target, type(error).__name__)
                        replies[target] = None
                lines.extend(crew_plan_lines(profile.alias, policy, snapshot, session.design, preview, replies))
            except Exception as error:  # one account's failure must not stop the others
                failed = True
                lines.append((f"Crew plan for account '{profile.alias}': error: ", error_reason(error)))
    # Reasons are scrubbed once the scrubber knows every account's credential values, as the dry run scrubs them.
    out.write("".join(f"{line}\n" if isinstance(line, str) else f"{line[0]}{scrubber.scrub(line[1], names=False)}\n"
                      for line in lines))
    return 1 if failed else 0


PROVISION_SOURCE = "run.py --fleet-provision-training"
RESOLVE_SOURCE = "run.py --fleet-resolve-training"


def _training_store_setup(command, registry_path, alias, journal_dir, identity_salt_env, environ):
    """The checks --fleet-provision-training and --fleet-resolve-training share, all before any login.

    Returns ``(registry, profile, identity_salt, attempts)``, or the exit code 2 after printing why: the registry is
    missing or invalid, ``alias`` is not in it, its policy keeps no training attempt store (only training-v2 does),
    the identity salt is unset or too short, or the profile declares no ``expected_game_identity``. Authorization,
    legacy daily run settings, ``enabled`` and dry runs are not checked: they govern execution, not the store.
    """
    from sdk.fleet.accounts import RegistryError, load_registry
    from sdk.fleet.attempts import TrainingAttempts, guarded_training
    from sdk.policy import get_policy
    from sdk.state.snapshot import SnapshotInputError, identity_salt_key

    def refuse(reason):
        print(f"error: {command} refused before any login:", file=sys.stderr)
        print(f"  - {reason}", file=sys.stderr)
        return 2

    if not Path(registry_path).is_file():
        return refuse(f"registry not found: {registry_path}")
    try:
        registry = load_registry(registry_path)
    except RegistryError as error:
        return refuse(str(error))
    if alias not in registry:
        return refuse(f"account {alias!r} is not in the registry")
    profile = registry.get(alias)
    try:
        policy = get_policy(profile.policy_id)
    except Exception as error:  # an unknown policy id: no store either
        return refuse(f"account {alias!r}: {type(error).__name__}: {error}")
    if not guarded_training(policy):
        return refuse(f"account {alias!r} uses policy {profile.policy_id}, which keeps no training attempt store")
    if not identity_salt_env:
        return refuse(f"--identity-salt-env NAME is required: {command} checks the account's game identity")
    identity_salt = environ.get(identity_salt_env) or None
    if identity_salt is None:
        return refuse(f"identity salt variable {identity_salt_env} is not set")
    try:
        identity_salt_key(identity_salt)
    except SnapshotInputError as error:  # the message never repeats the salt
        return refuse(f"{identity_salt_env}: {error}")
    if profile.expected_game_identity is None:
        return refuse(f"account {alias!r} declares no expected_game_identity; the store is keyed by it")
    return registry, profile, identity_salt, TrainingAttempts.for_journal_dir(journal_dir)


def _training_store_failure(command, alias, reason):
    print(f"error: {command} stopped for account {alias!r}:", file=sys.stderr)
    print(f"  - account {alias!r}: {reason}", file=sys.stderr)
    return 1


def run_fleet_provision_training(registry_path, alias, journal_dir=None, identity_salt_env=None, out=None,
                                 environ=None, client_cls=None, device_cls=None, clock=None):
    """Provision the virgin training attempt store of one training-v2 account (SPEC-14 step 4).

    Before any login (exit 2 on failure) the shared checks of ``_training_store_setup`` run. An existing readable
    store of the declared identity is left as it is (exit 0, no login). An unreadable store, one of another identity
    or an established store that is missing is refused (exit 1): established state is never recreated. Otherwise the
    account logs in (no snapshot, no mutating request), its game identity must be the declared one, and the store is
    created under the account's lock as ``<journal dir>/training-attempts/<alias>.json`` (exit 0); any failure there
    exits 1.
    """
    from datetime import datetime, timezone

    from sdk.fleet.accounts import game_identity_refusal
    from sdk.fleet.attempts import (STATE_UNREADABLE, StoreMissing, TrainingStateError, journal_witnesses_store,
                                    state_reason)
    from sdk.fleet.factory import EnvironmentAccountFactory, LogScrubber
    from sdk.fleet.orchestrator import error_reason
    from sdk.journal import JournalError, read_events

    command = "--fleet-provision-training"
    out = out or sys.stdout
    environ = os.environ if environ is None else environ
    clock = clock or (lambda: datetime.now(timezone.utc))
    journal_dir = Path(journal_dir or FLEET_JOURNAL_DIR_DEFAULT)
    setup = _training_store_setup(command, registry_path, alias, journal_dir, identity_salt_env, environ)
    if isinstance(setup, int):
        return setup
    registry, profile, identity_salt, attempts = setup
    location = attempts.location(alias)
    try:
        state = attempts.store.load(alias, identity=profile.expected_game_identity)
    except StoreMissing as error:
        if error.established:
            return _training_store_failure(command, alias, state_reason(location, error))
        state = None
    except TrainingStateError as error:
        return _training_store_failure(command, alias, state_reason(location, error))
    if state is not None:
        reason = attempts.preflight(alias, profile.expected_game_identity)
        if reason is not None:
            return _training_store_failure(command, alias, reason)
        if attempts.store.established(profile.expected_game_identity):
            out.write(f"Training attempt store of account {alias!r} already provisioned: {location}; nothing "
                      "changed\n")
            return 0
        # A readable store of the declared identity whose establishment marker is missing (a crash between the two
        # writes, say): the marker is written again under the lock. No login: the store already names the identity.
        try:
            attempts.provision(alias, profile.expected_game_identity, clock())
        except TrainingStateError as error:
            return _training_store_failure(command, alias, state_reason(location, error))
        except OSError as error:
            return _training_store_failure(command, alias, f"{type(error).__name__}: the establishment marker could "
                                                           "not be written")
        out.write(f"Training attempt store of account {alias!r} already provisioned: {location}; its missing "
                  "establishment marker was written again\n")
        return 0
    journal_path = journal_dir / f"{alias}.log"
    try:  # the account journal is a second witness: a start made under the store means it was established
        witnessed = journal_witnesses_store(read_events(journal_path), alias, profile.policy_id)
    except JournalError as error:
        return _training_store_failure(command, alias, f"{STATE_UNREADABLE}: account journal {journal_path} "
                                                       f"cannot be read ({error})")
    if witnessed:
        return _training_store_failure(command, alias, state_reason(location, StoreMissing("journal",
                                                                                           journal_witness=True)))

    scrubber = LogScrubber()
    scrubber.add_secrets([identity_salt])
    factory_options = {"device_cls": device_cls} if device_cls is not None else {}
    factory = EnvironmentAccountFactory(
        journal_dir, client_cls=client_cls or Client, environ=environ, client_settings=CLIENT_CHECKSUM_SETTINGS,
        identity_salt=identity_salt, log_scrubber=scrubber, source=PROVISION_SOURCE, **factory_options,
    )
    try:
        with scrubber.installed():
            session = factory.open_reads(profile)  # login only: no snapshot, no mutating request
        refusal = game_identity_refusal(alias, profile.expected_game_identity, session.game_identity, {},
                                        registry.declared_identities())
        if refusal is None and session.game_identity is None:
            refusal = "its game identity was not observed"
        if refusal is not None:
            return _training_store_failure(command, alias, f"{refusal}; nothing provisioned")
        created = attempts.provision(alias, session.game_identity, clock(), events=lambda: read_events(journal_path),
                                     policy_id=profile.policy_id)
    except TrainingStateError as error:
        return _training_store_failure(command, alias, state_reason(location, error))
    except Exception as error:  # a login or file system failure: nothing was provisioned
        return _training_store_failure(command, alias, scrubber.scrub(error_reason(error), names=False))
    if not created:
        out.write(f"Training attempt store of account {alias!r} already provisioned: {location}; nothing changed\n")
        return 0
    out.write(f"Provisioned the training attempt store of account {alias!r} (game identity {session.game_identity}): "
              f"{location}\n")
    return 0


def run_fleet_resolve_training(registry_path, alias, journal_dir=None, identity_salt_env=None, out=None,
                               environ=None, client_cls=None, device_cls=None, clock=None):
    """Record the operator's reconciliation of a training-v2 account's pending or unresolved attempts (SPEC-14).

    Before any login (exit 2 on failure) the shared checks of ``_training_store_setup`` run. A missing, unreadable
    or foreign store exits 1; a store with nothing pending or unresolved exits 0 without logging in. Otherwise it
    takes the account lock of the declared identity (``locked`` exits 1 before any login), then logs in and takes one
    read-only snapshot (no mutating request); its game identity must be the declared one. Each blocking attempt is
    classified from that roster read (``sdk.fleet.attempts.classify_resolution``: started, other course or not
    running) and all of them are persisted together, linked to their journal events; without authoritative evidence
    for every one (a read not newer than the attempt, a roster read that is not complete, a member missing, an unknown
    training state or course) nothing is persisted and the command exits 1. Nothing is journaled: the attempt's
    journal outcome stays as it was observed.
    """
    from datetime import datetime, timezone

    from sdk.fleet.accounts import game_identity_refusal
    from sdk.fleet.attempts import BLOCKING, ResolutionRefused, TrainingStateError, state_reason
    from sdk.fleet.factory import EnvironmentAccountFactory, LogScrubber
    from sdk.fleet.orchestrator import error_reason
    from sdk.journal import read_events

    command = "--fleet-resolve-training"
    out = out or sys.stdout
    environ = os.environ if environ is None else environ
    clock = clock or (lambda: datetime.now(timezone.utc))
    journal_dir = Path(journal_dir or FLEET_JOURNAL_DIR_DEFAULT)
    setup = _training_store_setup(command, registry_path, alias, journal_dir, identity_salt_env, environ)
    if isinstance(setup, int):
        return setup
    registry, profile, identity_salt, attempts = setup
    location = attempts.location(alias)
    reason = attempts.preflight(alias, profile.expected_game_identity)
    if reason is not None:
        return _training_store_failure(command, alias, reason)
    try:
        state = attempts.store.load(alias, identity=profile.expected_game_identity)
    except TrainingStateError as error:
        return _training_store_failure(command, alias, state_reason(location, error))
    if not any(attempt.state in BLOCKING for attempt in state.attempts):
        out.write(f"No unresolved training attempt for account {alias!r}; nothing changed\n")
        return 0

    scrubber = LogScrubber()
    scrubber.add_secrets([identity_salt])
    factory_options = {"device_cls": device_cls} if device_cls is not None else {}
    factory = EnvironmentAccountFactory(
        journal_dir, client_cls=client_cls or Client, environ=environ, client_settings=CLIENT_CHECKSUM_SETTINGS,
        identity_salt=identity_salt, log_scrubber=scrubber, source=RESOLVE_SOURCE, **factory_options,
    )
    def observe():
        """The fresh roster read, taken under the account lock: read-only calls only, the declared identity's."""
        with scrubber.installed():
            snapshot = factory.open_preview(profile, clock=clock).snapshot_provider()
        refusal = game_identity_refusal(alias, profile.expected_game_identity, snapshot.game_identity, {},
                                        registry.declared_identities())
        if refusal is None and snapshot.game_identity is None:
            refusal = "its game identity was not observed"
        if refusal is not None:
            raise ResolutionRefused(f"{refusal}; nothing resolved")
        return snapshot

    try:
        resolutions = attempts.resolve(alias, profile.expected_game_identity, observe, clock,
                                       events=lambda: read_events(journal_dir / f"{alias}.log"))
    except TrainingStateError as error:
        return _training_store_failure(command, alias, state_reason(location, error))
    except ResolutionRefused as error:
        return _training_store_failure(command, alias, str(error))
    except Exception as error:  # a login or file system failure: nothing was resolved
        return _training_store_failure(command, alias,
                                       f"{scrubber.scrub(error_reason(error), names=False)}; nothing resolved")
    if not resolutions:
        out.write(f"No unresolved training attempt for account {alias!r}; nothing changed\n")
        return 0
    for attempt, evidence in resolutions:
        observed = [f"observed {evidence['observed_phase']}"]
        if evidence["observed_course_id"] is not None:
            observed.append(f"course {evidence['observed_course_id']}")
        if evidence["observed_end"] is not None:
            observed.append(f"ends {evidence['observed_end']}")
        out.write(f"Resolved training attempt {attempt.intent_id[:8]} of account {alias!r}: character "
                  f"{attempt.character_id}, course {attempt.training_design_id}: {evidence['verdict']} "
                  f"({', '.join(observed)})\n")
    return 0


BASELINE_SOURCE = "run.py --baseline"


def run_baseline(registry_path, output_dir, concurrent=None, identity_salt_env=None, summary_path=None,
                 out=None, environ=None, client_cls=None, device_cls=None, clock=None):
    """Write one read-only baseline per enabled registry account (SPEC-04, S04-R1, S04-R3, S04-R6).

    Each enabled account logs in with the credentials its ``credentials_secret``
    names in the environment (``sdk.fleet.factory``), takes one snapshot with
    the snapshot provider's read-only calls, and is written with
    ``sdk.state.baseline.write_baseline`` to ``<output_dir>/<alias>-<UTC time>.json``.
    The game version is the server's latest-version setting
    (``sdk.fleet.factory.server_game_version``), ``None`` when not observed.
    There is no execute path: no orchestrator, policy or action runner is
    built. Two aliases that logged in to the same game account (by
    ``game_identity``) or an identity that differs from the profile's
    ``expected_game_identity`` are refused, and a file that already exists
    for the same alias and time is never overwritten. One account's failure
    is reported and the others are still written.

    Prints the accounts table and a Markdown summary of every baseline in
    ``output_dir`` (alias, observed time, game version, hull bracket, missing
    sections); with ``summary_path`` the summary is also written there.
    Returns 0 when every enabled account was written, 1 when any was not or
    the summary could not be written, and 2 when the registry, the identity
    salt or the output directory is missing or invalid.
    """
    from concurrent.futures import ThreadPoolExecutor

    from sdk.fleet.accounts import RegistryError, load_registry
    from sdk.fleet.factory import EnvironmentAccountFactory, LogScrubber
    from sdk.fleet.orchestrator import FleetClaims, error_reason
    from sdk.state.baseline import BaselineError, BaselineExistsError, scan_text, write_baseline
    from sdk.state.snapshot import SnapshotInputError, identity_salt_key

    out = out or sys.stdout
    environ = os.environ if environ is None else environ
    output_dir = Path(output_dir)

    if not Path(registry_path).is_file():
        print(f"error: registry not found: {registry_path}", file=sys.stderr)
        return 2
    try:
        registry = load_registry(registry_path)
    except RegistryError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    identity_salt = None
    if identity_salt_env:
        identity_salt = environ.get(identity_salt_env) or None
        if identity_salt is None:
            print(f"error: identity salt variable {identity_salt_env} is not set", file=sys.stderr)
            return 2
        try:
            identity_salt_key(identity_salt)
        except SnapshotInputError as error:  # the message never repeats the salt
            print(f"error: {identity_salt_env}: {error}", file=sys.stderr)
            return 2

    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        print(f"error: cannot create baseline directory {output_dir}: {error.strerror}", file=sys.stderr)
        return 2
    if summary_path is not None and Path(summary_path).suffix.lower() == ".json":
        print("error: --baseline-summary must not be a .json file (baseline files are .json)", file=sys.stderr)
        return 2

    scrubber = LogScrubber()
    scrubber.add_secrets([identity_salt])
    factory_options = {"device_cls": device_cls} if device_cls is not None else {}
    factory = EnvironmentAccountFactory(
        output_dir, client_cls=client_cls or Client, environ=environ,
        client_settings=CLIENT_CHECKSUM_SETTINGS, identity_salt=identity_salt, log_scrubber=scrubber,
        source=BASELINE_SOURCE, **factory_options,
    )

    def observe(profile):
        try:
            return factory.open_baseline(profile, clock=clock), None
        except Exception as error:  # one account's failure must not stop the others
            return None, error_reason(error)

    enabled = registry.enabled()
    with scrubber.installed():
        if concurrent is not None and len(enabled) > 1:
            with ThreadPoolExecutor(max_workers=concurrent) as pool:
                observed = list(pool.map(observe, enabled))
        else:
            observed = [observe(profile) for profile in enabled]

    # Accounts never mix: identities are claimed in alias order, as in the fleet orchestrators.
    claims = FleetClaims(registry)
    results = {}  # alias -> (status, file name, game version, reason)
    for profile, (observation, reason) in zip(enabled, observed):
        if observation is None:
            results[profile.alias] = ("error", None, None, reason)
            continue
        refusal = claims.claim_snapshot(profile.alias, observation.snapshot)
        if refusal is not None:
            results[profile.alias] = ("refused", None, observation.game_version, refusal)
            continue
        try:
            path = write_baseline(observation.snapshot, output_dir, observation.game_version)
        except (BaselineExistsError, BaselineError, OSError) as error:
            results[profile.alias] = ("error", None, observation.game_version, error_reason(error))
            continue
        failed = (f"reads that returned no data: {', '.join(observation.failed_reads)}"
                  if observation.failed_reads else None)
        results[profile.alias] = ("written", path.name, observation.game_version, failed)

    notes = factory.notes()
    lines = [
        "# Account baselines",
        "",
        f"Registry: {registry_path} ({len(enabled)} of {len(registry)} accounts enabled). "
        f"Baselines: {output_dir}. Read-only: no action was executed.",
        "",
        "## Accounts",
        "",
        "| Account | Status | Baseline | Game version | Notes |",
        "| --- | --- | --- | --- | --- |",
    ]
    for alias in registry.aliases():
        status, name, version, reason = results.get(alias, ("disabled", None, None, None))
        reason = "; ".join(filter(None, [reason and scrubber.scrub(reason, names=False), *notes.get(alias, ())]))
        lines.append(f"| {alias} | {status} | {_md_cell(name)} | {_md_cell(version)} | {_md_cell(reason or None)} |")
    summary = baseline_summary(output_dir)
    lines += ["", "## Summary", "", summary.rstrip("\n")]

    code = 0 if all(results[profile.alias][0] == "written" for profile in enabled) else 1
    if summary_path is not None:
        findings = scan_text(summary)
        target = Path(summary_path)
        if findings:
            lines += ["", "Summary not written: it fails the secret scan."]
            code = 1
        else:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(summary, encoding="utf-8")
            except OSError as error:
                lines += ["", f"Summary not written: {error.strerror}."]
                code = 1
            else:
                lines += ["", f"Summary written: {target}"]
    out.write("\n".join(lines) + "\n")
    return code


def baseline_summary(directory):
    """Markdown table of every baseline file in ``directory`` (SPEC-04, S04-R6), oldest first per alias.

    Columns: alias, observation time (UTC), game version, hull bracket and the
    sections whose completeness is ``missing``. A file that does not load is
    listed by name with the reason, which never repeats a refused value.
    """
    from sdk.reports.battles import hull_bracket
    from sdk.state.baseline import load_baseline_file
    from sdk.state.snapshot import SECTIONS, Completeness

    lines = [
        "| Account | Observed (UTC) | Game version | Hull bracket | Missing sections |",
        "| --- | --- | --- | --- | --- |",
    ]
    unreadable = []
    rows = []
    for path in sorted(Path(directory).glob("*.json")):
        try:
            loaded = load_baseline_file(path)
        except (ValueError, TypeError, OSError) as error:  # BaselineError is a ValueError
            unreadable.append(f"- {_md_cell(path.name)}: {_md_cell(type(error).__name__)}: {_md_cell(str(error))}")
            continue
        snapshot = loaded.snapshot
        missing = [name for name in SECTIONS if snapshot.section(name) is Completeness.MISSING]
        rows.append((snapshot.account_alias, snapshot.observed_at,
                     f"| {snapshot.account_alias} | {snapshot.observed_at.strftime('%Y-%m-%dT%H:%M:%SZ')} | "
                     f"{_md_cell(loaded.game_version)} | {hull_bracket(snapshot.hull_level)} | "
                     f"{', '.join(missing) or 'none'} |"))
    lines += [row for _, _, row in sorted(rows, key=lambda item: (item[0], item[1]))]
    if not rows:
        lines.append("| n/a | n/a | n/a | n/a | n/a |")
    if unreadable:
        lines += ["", "Files that are not valid baselines:", "", *unreadable]
    return "\n".join(lines) + "\n"


CAPTURE_FIXTURES_DIR = Path(__file__).resolve().parent / "tests" / "fixtures"


def run_capture_reads(registry_path, output_dir, identity_salt_env=None, out=None, environ=None, client_cls=None,
                      device_cls=None, clock=None):
    """Write sanitized captures of read-only responses for every enabled registry account (SPEC-03, S03-R1).

    Each enabled account logs in with the credentials its ``credentials_secret``
    names in the environment (``sdk.fleet.factory``), then makes only the
    read-only calls in ``sdk.state.capture.CAPTURE_READS``; the profile and the
    server settings are the responses the login already holds. Every response
    is sanitized and scanned with the S03-R2 rules before anything is written
    (``sdk.state.capture``); one that does not scan clean is withheld and only
    the rule is reported. Files go to ``<output_dir>/<alias>/<endpoint>.xml``
    (or ``.json``) with ``manifest.json`` beside them. ``output_dir`` must be
    new or empty and outside ``tests/fixtures/``: the owner reviews the files
    and copies them there. With ``identity_salt_env``, two aliases logged in
    to the same game account, or an identity that differs from the profile's
    ``expected_game_identity``, are refused before any read.

    Returns 0 when every endpoint of every enabled account was written, 1 when
    any was not, and 2 when the registry, the identity salt or the output
    directory is missing or invalid.
    """
    import json
    from dataclasses import replace
    from datetime import datetime, timezone

    from sdk.fleet.accounts import RegistryError, game_identity_refusal, load_registry
    from sdk.fleet.factory import EnvironmentAccountFactory, LogScrubber
    from sdk.fleet.orchestrator import error_reason
    from sdk.state.capture import (
        CAPTURE_SOURCE, MANIFEST_NAME, README_COLUMNS, build_manifest, capture_account, describe_findings,
        scan_capture_text, table_row, write_capture,
    )
    from sdk.state.snapshot import SnapshotInputError, identity_salt_key

    out = out or sys.stdout
    environ = os.environ if environ is None else environ
    clock = clock or (lambda: datetime.now(timezone.utc))
    output_dir = Path(output_dir)

    if not Path(registry_path).is_file():
        print(f"error: registry not found: {registry_path}", file=sys.stderr)
        return 2
    try:
        registry = load_registry(registry_path)
    except RegistryError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    identity_salt = None
    if identity_salt_env:
        identity_salt = environ.get(identity_salt_env) or None
        if identity_salt is None:
            print(f"error: identity salt variable {identity_salt_env} is not set", file=sys.stderr)
            return 2
        try:
            identity_salt_key(identity_salt)
        except SnapshotInputError as error:  # the message never repeats the salt
            print(f"error: {identity_salt_env}: {error}", file=sys.stderr)
            return 2

    resolved = output_dir.resolve()
    if resolved == CAPTURE_FIXTURES_DIR or CAPTURE_FIXTURES_DIR in resolved.parents:
        print("error: --output must be outside tests/fixtures/; review the captures, then copy them there",
              file=sys.stderr)
        return 2
    if output_dir.exists() and (not output_dir.is_dir() or any(output_dir.iterdir())):
        print(f"error: --output {output_dir} must be a new or empty directory; captures are never overwritten",
              file=sys.stderr)
        return 2
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        print(f"error: cannot create capture directory {output_dir}: {error.strerror}", file=sys.stderr)
        return 2

    scrubber = LogScrubber()
    scrubber.add_secrets([identity_salt])
    factory_options = {"device_cls": device_cls} if device_cls is not None else {}
    factory = EnvironmentAccountFactory(
        output_dir, client_cls=client_cls or Client, environ=environ,
        client_settings=CLIENT_CHECKSUM_SETTINGS, identity_salt=identity_salt, log_scrubber=scrubber,
        source=CAPTURE_SOURCE, **factory_options,
    )

    enabled = registry.enabled()
    accounts = {}  # alias -> {"status", "game_version", "reason"}
    results = []
    seen = {}  # accepted game identity -> alias: accounts never mix
    declared = registry.declared_identities()
    with scrubber.installed():
        for profile in enabled:  # one at a time, in alias order: the first alias wins a contested identity
            try:
                session = factory.open_reads(profile)
            except Exception as error:  # one account's failure must not stop the others
                accounts[profile.alias] = {"status": "error", "game_version": None,
                                           "reason": scrubber.scrub(error_reason(error))}
                continue
            refusal = game_identity_refusal(profile.alias, profile.expected_game_identity, session.game_identity,
                                            seen, declared)
            if refusal is not None:
                accounts[profile.alias] = {"status": "refused", "game_version": session.game_version,
                                           "reason": refusal}
                continue
            if session.game_identity is not None:
                seen[session.game_identity] = profile.alias
            captured = capture_account(profile.alias, session.client, game_version=session.game_version,
                                       scrub_text=scrubber.scrub, clock=clock)
            for result in captured:
                if result.status == "captured":
                    try:
                        write_capture(output_dir, result)
                    except OSError as error:
                        result = replace(result, status="error", text=None,
                                         reason=f"not written: {type(error).__name__}")
                    else:
                        result = replace(result, status="written")
                results.append(result)
            accounts[profile.alias] = {"status": "logged in", "game_version": session.game_version, "reason": None}

    # Scrub every reason again now that the scrubber knows every account's credential values.
    results = [replace(result, reason=result.reason and scrubber.scrub(result.reason)) for result in results]
    for account in accounts.values():
        account["reason"] = account["reason"] and scrubber.scrub(account["reason"])
    notes = factory.notes()
    lines = [
        "# Read captures",
        "",
        f"Registry: {registry_path} ({len(enabled)} of {len(registry)} accounts enabled). Captures: {output_dir}. "
        "Read-only: no action was executed. Every file was sanitized and scanned before it was written.",
        "",
        "## Accounts",
        "",
        "| Account | Login | Game version | Written | Not written | Notes |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for alias in registry.aliases():
        account = accounts.get(alias, {"status": "disabled", "game_version": None, "reason": None})
        mine = [result for result in results if result.alias == alias]
        written = sum(1 for result in mine if result.status == "written")
        reason = "; ".join(filter(None, [account["reason"], *notes.get(alias, ())]))
        lines.append(f"| {alias} | {account['status']} | {_md_cell(account['game_version'])} | {written} | "
                     f"{len(mine) - written} | {_md_cell(reason or None)} |")
    lines += ["", "## Endpoints", "", "| Account | Endpoint | Status | File | Scan | Reason |",
              "| --- | --- | --- | --- | --- | --- |"]
    for result in results:
        lines.append(f"| {result.alias} | {result.read.endpoint} | {result.status} | "
                     f"{_md_cell(result.relative_path if result.status == 'written' else None)} | "
                     f"{_md_cell(result.scan)} | {_md_cell(result.reason)} |")
    if not results:
        lines.append("| n/a | n/a | n/a | n/a | n/a | n/a |")

    code = 0 if (all(accounts.get(profile.alias, {}).get("status") == "logged in" for profile in enabled)
                 and all(result.status == "written" for result in results)) else 1
    manifest = build_manifest(results, clock(), accounts)
    manifest_text = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
    findings = scan_capture_text(manifest_text, MANIFEST_NAME)
    if findings:
        lines += ["", f"Manifest not written: it fails the scan ({describe_findings(findings)})."]
        code = 1
    else:
        try:
            with (output_dir / MANIFEST_NAME).open("x", encoding="utf-8") as handle:
                handle.write(manifest_text)
        except OSError as error:
            lines += ["", f"Manifest not written: {type(error).__name__}."]
            code = 1
        else:
            lines += ["", f"Manifest written: {output_dir / MANIFEST_NAME}"]
    rows = [table_row(result) for result in results if result.status == "written"]
    if rows:
        lines += ["", "## Rows for tests/fixtures/live_sanitized/README.md", "",
                  "Review each file (names the scan cannot recognise, ids such as ShipId or BattleId), copy it into "
                  "tests/fixtures/live_sanitized/, run the S03-R2 scan, and fill in Reviewed by.", "",
                  "| " + " | ".join(README_COLUMNS) + " |", "| " + " | ".join("---" for _ in README_COLUMNS) + " |",
                  *rows]
    out.write("\n".join(lines) + "\n")
    return code


def _read_fleet_journals(registry, factory):
    """Every registered alias's journal that exists, or ``None`` after printing why one is unreadable."""
    from sdk.journal import JournalError, read_events

    try:
        return {alias: read_events(factory.journal_path(alias)) for alias in registry.aliases()
                if factory.journal_path(alias).is_file()}
    except JournalError as error:
        print(f"error: {error}", file=sys.stderr)
        return None


def _fleet_accounts_section(fleet_run, factory, journals, scrub_reason):
    """The accounts table of a fleet run, with each reason passed through ``scrub_reason``."""
    notes = factory.notes()
    lines = [
        "## Accounts",
        "",
        "| Account | Status | Planned | Game identity | Journal | Notes |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for run in fleet_run.accounts:
        journal = factory.journal_path(run.alias).name if run.alias in journals else None
        reason = "; ".join(filter(None, [run.reason and scrub_reason(run.reason), *notes.get(run.alias, ())])) or None
        lines.append(f"| {run.alias} | {run.status} | {run.planned} | {_md_cell(run.game_identity)} | "
                     f"{_md_cell(journal)} | {_md_cell(reason)} |")
    if fleet_run.stop_reason:
        lines += ["", f"Fleet stopped: {_md_cell(scrub_reason(fleet_run.stop_reason))}"]
    return lines


def _fleet_report_sections(registry, journals, fleet_run, now, evaluated=None):
    """The fleet report and alerts sections, with the isolation audit applied.

    ``evaluated`` is an ``(audit, alerts)`` pair already computed for these journals; without it
    both are computed here at ``now``.
    """
    from sdk.reports import alerts as alert_report
    from sdk.reports import fleet as fleet_report

    audit, alerts = evaluated or _evaluate_fleet_alerts(registry, journals, now)
    report = fleet_report.compute_fleet_report(journals, fleet_run=fleet_run, audit=audit)
    return ["", "## Fleet report", "", fleet_report.to_markdown(report).rstrip("\n"),
            "", "## Alerts", "", alert_report.to_markdown(alerts).rstrip("\n")]


def _evaluate_fleet_alerts(registry, journals, now):
    """The isolation audit of ``journals`` (owner alias -> events) and the default alert rules over both."""
    from sdk.fleet.audit import audit_fleet
    from sdk.reports.alerts import evaluate_alerts

    audit = audit_fleet(registry, journals)
    return audit, evaluate_alerts(journals, now=now, audit=audit)


def _alerts_record(alerts, scrub_text):
    """The run record's ``alerts`` entry: every field of the report, free text scrubbed (S11-R1, S11-R4)."""
    from dataclasses import asdict

    record = asdict(alerts)
    record["by_severity"] = alerts.by_severity()
    for alert in record["alerts"]:
        alert["message"] = scrub_text(alert["message"])
        alert["evidence"]["details"] = [scrub_text(detail) for detail in alert["evidence"]["details"]]
    return record


def _alert_summary(mode, fleet_run, alerts, record_path, dashboard_path, post_run_error):
    """Subject and body of the one summary e-mail of a --fleet-execute run (S11-R3), not yet scrubbed."""
    from sdk.reports.alerts import SEVERITIES

    if alerts is None:
        subject = f"Tachikoma fleet execute ({mode}): alerts not evaluated"
    else:
        counts = alerts.by_severity()
        subject = f"Tachikoma fleet execute ({mode}): " + ", ".join(f"{counts[s]} {s}" for s in SEVERITIES)
    lines = [
        f"Fleet execute ({mode}, {fleet_run.mode}) from {fleet_run.started_at} to {fleet_run.finished_at}.",
        "Accounts: " + ", ".join(f"{run.alias} {run.status}" for run in fleet_run.accounts) + ".",
    ]
    if fleet_run.stop_reason:
        lines.append(f"Fleet stopped: {fleet_run.stop_reason}")
    # File names only: the scrubber takes a long path for a token, and the operator knows the directories.
    lines += [f"Run record: {record_path.name}", f"Dashboard: {dashboard_path.name if dashboard_path else 'not written'}",
              ""]
    if alerts is None:
        lines.append(f"Alerts were not evaluated: {post_run_error}")
    else:
        lines.append(f"Alerts at {alerts.evaluated_at} ({alerts.accounts_checked} accounts, "
                     f"{alerts.events_checked} events checked):")
        for severity in SEVERITIES:
            matching = [alert for alert in alerts.alerts if alert.severity == severity]
            lines += ["", f"{severity.capitalize()} ({len(matching)})"]
            lines += [f"- {alert.account_alias} / {alert.rule_id}: {alert.message}" for alert in matching] or ["- none"]
        if alerts.rules_not_evaluated:
            lines += ["", "Not evaluated: " + ", ".join(alerts.rules_not_evaluated)]
    return subject, "\n".join(lines) + "\n"


FLEET_STOP_FILE = "STOP"  # <journal dir>/STOP halts --fleet-execute between actions and accounts
RUN_RECORD_DIR = "runs"  # <journal dir>/runs/<UTC time>.json: one record per --fleet-execute run
RUN_RECORD_VERSION = 1
EXECUTE_MODES = ("canary", "full", "place", "upgrade-ship")
DASHBOARD_DEFAULT = "dashboard.html"  # <journal dir>/dashboard.html: written after each --fleet-execute run


def _dashboard_path_problems(path, explicit, protected):
    """Why ``path`` cannot take the post-run dashboard: a missing directory, or a file it would replace."""
    if path.is_dir():
        return [f"dashboard path is a directory: {path}"]
    if explicit and not path.parent.is_dir():
        return [f"dashboard directory not found: {path.parent}"]
    resolved = path.resolve()
    if any(resolved == Path(other).resolve() for other in protected):
        return [f"dashboard path would overwrite a journal, the registry, the authorization or the stop file: {path}"]
    return []


def _read_smtp_settings(smtp_email, smtp_password_file, recipient):
    """``(password, problem)`` for the summary e-mail: all three settings or none, as the log delivery needs.

    With none, ``(None, None)``: nothing is sent. The problem never repeats the password.
    """
    given = [value for value in (smtp_email, smtp_password_file, recipient) if value is not None]
    if not given:
        return None, None
    if len(given) < 3:
        return None, "incomplete SMTP configuration: --smtp-email, --smtp-password-file and --recipient go together"
    try:
        password = Path(smtp_password_file).read_text().strip()
    except (OSError, UnicodeDecodeError) as error:
        return None, f"cannot read the SMTP password file: {getattr(error, 'strerror', None) or type(error).__name__}"
    if not password:
        return None, "the SMTP password file is empty"
    return password, None


def _write_fleet_dashboard(registry, journals, path):
    """Write the offline dashboard (``run.py --report dashboard``) of ``journals`` to ``path`` atomically."""
    from sdk.reports import dashboard

    events = [event for alias in sorted(journals) for event in journals[alias]]
    board = dashboard.build_dashboard(events, registry=registry,
                                      journal_names=[f"{alias}.log" for alias in sorted(journals)])
    return dashboard.write_dashboard(dashboard.render_html(board), path)


def _write_run_record(directory, started_at, record):
    """Write ``record`` as ``<directory>/<UTC time>.json`` without replacing an existing record.

    The name is claimed atomically (a hard link, or an exclusive create where links are unsupported), so two runs that
    start in the same second get ``<stem>.json`` and ``<stem>-2.json`` instead of one replacing the other.
    """
    import errno
    import json
    import tempfile
    from datetime import datetime

    stem = datetime.fromisoformat(started_at).strftime("%Y%m%dT%H%M%SZ")
    text = json.dumps(record, indent=2, sort_keys=True) + "\n"
    handle, temporary = tempfile.mkstemp(dir=directory, prefix=".run-", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        link = getattr(os, "link", None)
        suffix = 1
        while True:
            target = directory / (f"{stem}.json" if suffix == 1 else f"{stem}-{suffix}.json")
            try:
                if link is None:
                    with open(target, "x", encoding="utf-8") as stream:
                        stream.write(text)
                else:
                    link(temporary, target)
                return target
            except FileExistsError:
                suffix += 1
            except OSError as error:
                if link is None or error.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV):
                    raise
                link = None
    finally:
        Path(temporary).unlink(missing_ok=True)


def parse_place_room(text):
    """``DESIGN@ROW,COLUMN`` or ``DESIGN@first-free`` as an authorization ``Placement`` (SPEC-13)."""
    from sdk.fleet.authorization import FIRST_FREE, AuthorizationError, parse_placement

    design, separator, where = str(text).partition("@")
    if not separator:
        raise ValueError(f"--place-room must be DESIGN@ROW,COLUMN or DESIGN@{FIRST_FREE}")
    try:
        if where == FIRST_FREE:
            return parse_placement({"room_design_id": int(design), "position": FIRST_FREE}, "--place-room")
        row, comma, column = where.partition(",")
        if not comma:
            raise ValueError(f"--place-room must be DESIGN@ROW,COLUMN or DESIGN@{FIRST_FREE}")
        return parse_placement({"room_design_id": int(design), "row": int(row), "column": int(column)},
                               "--place-room")
    except (AuthorizationError, ValueError) as error:
        raise ValueError(str(error) if isinstance(error, AuthorizationError) else
                         f"--place-room must be DESIGN@ROW,COLUMN or DESIGN@{FIRST_FREE} with whole numbers") from None


def parse_upgrade_ship(text):
    """``DESIGN_ID`` (a positive whole number) as an authorization ``HullUpgrade``."""
    from sdk.fleet.authorization import AuthorizationError, parse_hull_upgrade

    try:
        return parse_hull_upgrade({"ship_design_id": int(str(text).strip())}, "--upgrade-ship")
    except (AuthorizationError, ValueError):
        raise ValueError("--upgrade-ship must be a hull (ship) design id, a positive whole number") from None


def run_fleet_execute(registry_path, authorization_path, mode=None, journal_dir=None, concurrent=None,
                      identity_salt_env=None, plan_only=False, out=None, environ=None, client_cls=None,
                      device_cls=None, clock=None, halt_share=None, dashboard_out=None, smtp_email=None,
                      smtp_password_file=None, recipient=None, place_room=None, upgrade_ship=None):
    """Execute every enabled registry account's plan under an owner-written authorization (SPEC-05).

    This is the only code path that calls a fleet orchestrator's
    ``run(execute=True)``. Before any login it refuses (exit code 2) when the
    registry or authorization is missing or invalid, the authorization does
    not cover the current time, the mode or every enabled account, the
    identity salt is unset or too short, an enabled profile declares no
    ``expected_game_identity``, an enabled account has no completed
    ``--fleet-dry-run`` of the same registry and policy within 24 hours, the
    fleet stop file ``<journal dir>/STOP`` exists, the dashboard path is
    unusable, the SMTP settings are incomplete or the SMTP password file is
    unreadable or empty, or the run record directory cannot be created.
    ``plan_only`` prints what the run would do from the dry-run plans and
    returns 0 without logging in, writing a dashboard or sending e-mail.

    Otherwise each account runs under ``sdk.fleet.factory.ExecutionGate``:
    ``canary`` mode (the default) executes at most one action per account,
    the first authorized safe-to-retry action of its plan; ``full`` executes
    the authorized part of the plan. ``place`` mode (SPEC-13) needs
    ``place_room`` (``DESIGN@ROW,COLUMN`` or ``DESIGN@first-free``), exactly
    one enabled account, and an authorization whose ``placements`` name that
    account, design and position; it skips the dry-run requirement, plans no
    progression policy, and runs at most that one ``place_room``, checked
    against a fresh snapshot. ``upgrade-ship`` mode is the same for one hull
    upgrade: it needs ``upgrade_ship`` (a hull design id), exactly one enabled
    account and an authorization whose ``hull_upgrades`` name that account and
    design; the live run resolves the ship's race-matched next hull from the
    design data and a fresh snapshot, refuses on any ambiguity or a different
    design, and runs at most that one ``upgrade_ship`` with the hull's mineral
    cost checked against the minerals cap. Starbux is never spent. Once every
    account has finished (SPEC-11), the alerts are evaluated over the
    journals and the isolation audit, the dashboard is written to
    ``dashboard_out`` (default ``<journal dir>/dashboard.html``), and both go
    into the run record under ``<journal dir>/runs/``. With all three SMTP
    settings, one scrubbed summary e-mail of the alerts is sent after the
    record is written; without them nothing is sent. The command prints the
    accounts table, the reconciliation, the fleet report and the alerts, and
    returns 0 when every enabled account completed, the fleet did not stop,
    the alerts and dashboard were produced and no critical alert fired,
    otherwise 1.
    """
    from datetime import datetime, timezone

    from sdk.compat import DECLARED_CLIENT_VERSION
    from sdk.fleet.accounts import RegistryError, load_registry
    from sdk.fleet.authorization import (
        AuthorizationError,
        authorization_hash,
        check_authorization,
        load_authorization,
        hull_upgrade_refusal_reason,
        placement_refusal_reason,
        training_authorization_refusals,
    )
    from sdk.fleet.attempts import DRY_RUN_STALE, EXECUTION_SKIP_CODES, TrainingAttempts, guarded_training
    from sdk.training.strategy import CREW_SKIP_CODES
    from sdk.fleet.factory import (
        DEFAULT_HALT_SHARE,
        EXECUTE_SOURCE,
        ConcurrentExecuteFleetOrchestrator,
        EnvironmentAccountFactory,
        ExecuteFleetOrchestrator,
        ExecutionGate,
        LogScrubber,
        canary_choice,
        latest_dry_run,
        registry_hash,
        registry_stamp,
    )
    from sdk.journal import JournalError, read_events
    from sdk.policy import get_policy
    from sdk.state.snapshot import SnapshotInputError, identity_salt_key

    out = out or sys.stdout
    environ = os.environ if environ is None else environ
    clock = clock or (lambda: datetime.now(timezone.utc))
    journal_dir = Path(journal_dir or FLEET_JOURNAL_DIR_DEFAULT)
    mode = mode or "canary"
    halt_share = DEFAULT_HALT_SHARE if halt_share is None else halt_share

    def refuse(reasons):
        print("error: --fleet-execute refused before any login:", file=sys.stderr)
        for reason in reasons:
            print(f"  - {reason}", file=sys.stderr)
        return 2

    if mode not in EXECUTE_MODES:
        return refuse([f"mode must be one of: {', '.join(EXECUTE_MODES)}"])
    placement = None
    if (mode == "place") != (place_room is not None):
        return refuse(["--place-room is required with --mode place, and only used with it"])
    if place_room is not None:
        try:
            placement = parse_place_room(place_room)
        except ValueError as error:
            return refuse([str(error)])
    hull_upgrade = None
    if (mode == "upgrade-ship") != (upgrade_ship is not None):
        return refuse(["--upgrade-ship is required with --mode upgrade-ship, and only used with it"])
    if upgrade_ship is not None:
        try:
            hull_upgrade = parse_upgrade_ship(upgrade_ship)
        except ValueError as error:
            return refuse([str(error)])
    if isinstance(halt_share, bool) or not isinstance(halt_share, (int, float)) or not 0 <= halt_share < 1:
        return refuse(["halt share must be at least 0 and below 1"])
    if not Path(registry_path).is_file():
        return refuse([f"registry not found: {registry_path}"])
    try:
        registry = load_registry(registry_path)
    except RegistryError as error:
        return refuse([str(error)])
    if not Path(authorization_path).is_file():
        return refuse([f"authorization not found: {authorization_path}"])
    try:
        authorization = load_authorization(authorization_path)
    except AuthorizationError as error:
        return refuse([f"invalid authorization: {error}"])

    if not identity_salt_env:
        return refuse(["--identity-salt-env NAME is required: the identity check is mandatory in execute mode"])
    identity_salt = environ.get(identity_salt_env) or None
    if identity_salt is None:
        return refuse([f"identity salt variable {identity_salt_env} is not set"])
    try:
        identity_salt_key(identity_salt)
    except SnapshotInputError as error:  # the message never repeats the salt
        return refuse([f"{identity_salt_env}: {error}"])

    now = clock()
    enabled = registry.enabled()
    single_action = ["place_room"] if placement else ["upgrade_ship"] if hull_upgrade else []
    reasons = list(check_authorization(authorization, registry, now, [profile.alias for profile in enabled],
                                       single_action, mode))
    if placement is not None:
        if len(enabled) != 1:
            reasons.append(f"place mode needs exactly one enabled account; the registry enables {len(enabled)}")
        for profile in enabled:
            why = placement_refusal_reason(authorization, profile.alias, placement)
            if why is not None:
                reasons.append(why)
    if hull_upgrade is not None:
        if len(enabled) != 1:
            reasons.append(f"upgrade-ship mode needs exactly one enabled account; the registry enables {len(enabled)}")
        for profile in enabled:
            why = hull_upgrade_refusal_reason(authorization, profile.alias, hull_upgrade)
            if why is not None and why not in reasons:  # check_authorization may have said it already
                reasons.append(why)
    stamp = registry_stamp(registry)
    plans, journal_events = {}, {}
    # training-v2 (SPEC-14 step 4): in full mode each account's training attempt store must be readable and its own
    # before any login, and every refusal line names one workflow code. The live dispatch checks it again under the
    # account lock.
    attempts = TrainingAttempts.for_journal_dir(journal_dir)
    guarded = {profile.alias for profile in enabled
               if mode == "full" and guarded_training(get_policy(profile.policy_id))}
    reasons += training_authorization_refusals(authorization, registry, sorted(guarded), mode)
    skip_codes = CREW_SKIP_CODES | EXECUTION_SKIP_CODES
    for profile in enabled:
        if profile.alias in guarded:
            why = attempts.preflight(profile.alias, profile.expected_game_identity)
            if why is not None:
                reasons.append(f"account {profile.alias!r}: {why}")
        if profile.expected_game_identity is None:
            reasons.append(f"account {profile.alias!r} declares no expected_game_identity; "
                           "execute mode needs one for every enabled account")
        try:
            events = read_events(journal_dir / f"{profile.alias}.log")
        except JournalError as error:
            reasons.append(f"account {profile.alias!r}: {error}")
            continue
        journal_events[profile.alias] = events
        if placement is not None or hull_upgrade is not None:
            continue  # a placement or hull upgrade is checked against the run's own fresh snapshot, not a dry run
        plan, why = latest_dry_run(events, profile, stamp, now)
        if plan is None:
            reasons.append(f"account {profile.alias!r}: {why}; run --fleet-dry-run with this registry first"
                           + (f" ({DRY_RUN_STALE})" if profile.alias in guarded else ""))
        else:
            plans[profile.alias] = plan
    stop_file = journal_dir / FLEET_STOP_FILE
    if stop_file.exists():
        reasons.append(f"fleet stop file present: {stop_file}")
    dashboard_path = Path(dashboard_out) if dashboard_out else journal_dir / DASHBOARD_DEFAULT
    reasons += _dashboard_path_problems(dashboard_path, dashboard_out is not None, [
        *(journal_dir / f"{alias}.log" for alias in registry.aliases()), registry_path, authorization_path, stop_file])
    smtp_password, smtp_problem = _read_smtp_settings(smtp_email, smtp_password_file, recipient)
    if smtp_problem:
        reasons.append(smtp_problem)
    if reasons:
        return refuse(reasons)

    gate = ExecutionGate(authorization, registry, mode, clock, placement=placement, hull_upgrade=hull_upgrade)
    single = placement or hull_upgrade  # place and upgrade-ship mode: one authorized action, no dry-run plan
    if plan_only and single is not None:
        column, check = (("Placement", "Whether the room fits is checked") if placement is not None else
                         ("Hull upgrade", "Whether it is the ship's next hull, and its price, are checked"))
        rows = []
        for profile in enabled:
            budgets = gate.budgets(profile)
            rows.append(f"| {profile.alias} | {single.describe()} | {budgets['minerals']} | {budgets['gas']} |")
        out.write("\n".join([
            f"# Fleet execute plan ({mode}), plan only",
            "",
            f"Registry: {registry_path} ({len(enabled)} of {len(registry)} accounts enabled). "
            f"Authorization by {authorization.owner!r}, valid until {authorization.expires.isoformat()}. "
            "Plan only: nothing was logged in and no action was executed.",
            "",
            f"The authorization allows this {column.lower()}. {check} by the live run against "
            + ("a fresh read of the ship." if placement is not None else
               "the design data and a fresh read of the ship."),
            "",
            f"| Account | {column} | Minerals cap | Gas cap |",
            "| --- | --- | --- | --- |",
            *rows,
        ]) + "\n")
        return 0
    if plan_only:
        lines = [
            f"# Fleet execute plan ({mode}), plan only",
            "",
            f"Registry: {registry_path} ({len(enabled)} of {len(registry)} accounts enabled). "
            f"Authorization by {authorization.owner!r}, valid until {authorization.expires.isoformat()}. "
            "Plan only: nothing was logged in and no action was executed.",
            "",
            "From each account's latest dry run. The execute run plans again from a fresh snapshot, "
            "so its plan can differ.",
            "",
            "| Account | Dry run finished | Would run | Not authorized | Minerals cap | Gas cap |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for profile in enabled:
            planned = [event.action_id for event in plans[profile.alias].would_call()]
            def events(alias=profile.alias):  # the account's journal events, for the battle cap
                return journal_events[alias]

            refused = [action for action in planned if gate.refusal(profile.alias, action, events) is not None]
            allowed = [action for action in planned if action not in refused]
            if gate.canary:
                choice = canary_choice(planned, gate, profile.alias, events)
                allowed = [choice] if choice else []
            budgets = gate.budgets(profile)
            lines.append(f"| {profile.alias} | {plans[profile.alias].finished_at.isoformat()} | "
                         f"{', '.join(allowed) or 'nothing'} | {', '.join(refused) or 'none'} | "
                         f"{budgets['minerals']} | {budgets['gas']} |")
        out.write("\n".join(lines) + "\n")
        return 0

    runs_dir = journal_dir / RUN_RECORD_DIR
    try:
        runs_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        return refuse([f"cannot create run record directory {runs_dir}: {error.strerror}"])

    # The dry run's scrubbing: credential values, the salt and display names never reach a log record,
    # and every printed or recorded reason is scrubbed too.
    scrubber = LogScrubber()
    scrubber.add_secrets([identity_salt])
    factory_options = {"device_cls": device_cls} if device_cls is not None else {}
    factory = EnvironmentAccountFactory(
        journal_dir, client_cls=client_cls or Client, environ=environ,
        client_settings=CLIENT_CHECKSUM_SETTINGS, identity_salt=identity_salt, log_scrubber=scrubber,
        source=EXECUTE_SOURCE, **factory_options,
    )
    options = {"gate": gate, "halt_share": halt_share, "stop_file": stop_file, "clock": clock, "attempts": attempts}
    if concurrent is not None:
        orchestrator = ConcurrentExecuteFleetOrchestrator(registry, factory, max_workers=concurrent, **options)
    else:
        orchestrator = ExecuteFleetOrchestrator(registry, factory, **options)
    with scrubber.installed():
        fleet_run = orchestrator.run(execute=True)  # the only execute path (SPEC-05, S05-R1)

    def scrub_text(text):
        return scrubber.scrub(text) if text else text

    # The server's game version each account saw at login (pattern-checked, so it holds no secret).
    game_versions = factory.game_versions()
    observed_versions = set(game_versions.values())
    common_server_version = observed_versions.pop() if len(observed_versions) == 1 else None
    record_accounts = []
    for run in fleet_run.accounts:
        report = orchestrator.reports.get(run.alias)
        plan = plans.get(run.alias)
        record_accounts.append({
            "alias": run.alias,
            "status": run.status,
            "reason": scrub_text(run.reason),
            "policy_version": registry.get(run.alias).policy_id,
            "game_version": game_versions.get(run.alias),
            "dry_run_id": plan.dry_run_id if plan else None,
            "dry_run_finished_at": plan.finished_at.isoformat() if plan else None,
            "game_identity": run.game_identity,
            "planned": run.planned,
            "attempted": run.attempted,
            "verified": run.verified,
            "spent_this_period": dict(run.spent_this_period),
            "budget_remaining": dict(run.budget_remaining),
            "results": [{"attempt_id": result.event.attempt_id, "action_id": result.action_id,
                         "attempted": result.attempted, "outcome": result.outcome,
                         "reason": scrub_text(result.reason)}
                        for result in (report.results if report else ())],
            # Why planned candidates were not run: unaffordable, not authorized, over the battle cap, ...
            "rejected": [{"candidate": rejection.candidate, "reason": scrub_text(rejection.reason)}
                         for rejection in (report.plan.rejected if report else ())],
        })

    # SPEC-11: every account has finished. Evaluate the alerts over the journals and the audit and
    # write the dashboard beside the journals; a failure here is recorded, never a lost run record.
    journals = _read_fleet_journals(registry, factory)
    evaluated, dashboard_written, post_run_errors = None, False, []
    if journals is None:
        post_run_errors.append("a journal could not be read, so no alert was evaluated and no dashboard written")
    else:
        try:
            evaluated = _evaluate_fleet_alerts(registry, journals, clock())
        except Exception as error:
            post_run_errors.append(scrub_text(f"alerts not evaluated: {type(error).__name__}: {error}"))
        try:
            _write_fleet_dashboard(registry, journals, dashboard_path)
            dashboard_written = True
        except Exception as error:
            post_run_errors.append(scrub_text(f"dashboard not written: {type(error).__name__}: {error}"))
    alerts = evaluated[1] if evaluated else None
    critical = alerts.by_severity()["critical"] if alerts else 0
    record = {
        "version": RUN_RECORD_VERSION,
        "kind": "fleet-execute",
        "mode": mode,
        "orchestrator": fleet_run.mode,
        "started_at": fleet_run.started_at,
        "finished_at": fleet_run.finished_at,
        "authorization_hash": authorization_hash(authorization),
        "authorization": {"owner": authorization.owner, "not_before": authorization.not_before.isoformat(),
                          "expires": authorization.expires.isoformat(), "actions": list(authorization.actions)},
        # SPEC-13: the requested placement (place mode only); each result's reason gives the position used.
        "placement": placement.to_dict() if placement is not None else None,
        # The requested hull upgrade (upgrade-ship mode only); each result's reason gives the resolved hull.
        "hull_upgrade": hull_upgrade.to_dict() if hull_upgrade is not None else None,
        "registry_hash": registry_hash(registry),
        "policy_versions": {profile.alias: profile.policy_id for profile in enabled},
        # The client version this build identifies as, and the server's game version when every account
        # that logged in observed the same one (None when they differ or none was observed).
        "game_version": {"client": DECLARED_CLIENT_VERSION, "server": common_server_version},
        "halt_share": halt_share,
        "stop_reason": scrub_text(fleet_run.stop_reason),
        "accounts": record_accounts,
        # SPEC-11 (S11-R1): the post-run alerts (None when not evaluated) and the dashboard written.
        "alerts": _alerts_record(alerts, scrub_text) if alerts else None,
        "dashboard": str(dashboard_path) if dashboard_written else None,
        "post_run_errors": post_run_errors,
    }
    record_path = _write_run_record(runs_dir, fleet_run.started_at, record)

    # S11-R3: one summary e-mail, only with all three SMTP settings, scrubbed like every other output.
    delivery = "disabled (no SMTP settings)"
    if smtp_password is not None:
        scrubber.add_secrets([smtp_email, smtp_password, recipient])
        subject, body = _alert_summary(mode, fleet_run, alerts, record_path,
                                       dashboard_path if dashboard_written else None, "; ".join(post_run_errors))
        with scrubber.installed():
            sent = send_email(smtp_email, smtp_password, recipient, scrub_text(subject), scrub_text(body))
        delivery = "sent" if sent else "failed (see the log)"

    lines = [
        f"# Fleet execute ({mode}, {fleet_run.mode})",
        "",
        f"Registry: {registry_path} ({len(enabled)} of {len(registry)} accounts enabled). "
        f"Journals: {journal_dir}. Run record: {record_path}.",
        "",
        *_fleet_accounts_section(fleet_run, factory, journals or {}, scrub_text),
        "",
        "## Reconciliation",
        "",
        "| Account | Action | Attempted | Outcome | Reason |",
        "| --- | --- | --- | --- | --- |",
    ]
    for entry in record_accounts:
        if not entry["results"]:
            lines.append(f"| {entry['alias']} | none | no | n/a | {_md_cell(entry['reason'] or 'no action ran')} |")
        for result in entry["results"]:
            lines.append(f"| {entry['alias']} | {result['action_id']} | {'yes' if result['attempted'] else 'no'} | "
                         f"{result['outcome']} | {_md_cell(result['reason'])} |")
    # training-v2 (SPEC-14): why each crew member or role started no course, one skip code per line (no free text):
    # the plan's skips, then the starts the run skipped (the recheck under the lock, the intent write, the store), then
    # an account the run never planned (locked, or its store unusable).
    def leading_code(reason):
        code = (reason or "").split(":", 1)[0].strip()
        return code if code in skip_codes else None

    training_rows = []
    for entry in record_accounts:
        alias = entry["alias"]
        if alias not in guarded:
            continue
        rows = []
        for item in entry["rejected"]:
            candidate, code = item["candidate"], leading_code(item["reason"])
            if (candidate == "training" or candidate.startswith(("training ", "add_training "))) and code:
                rows.append(f"| {alias} | {_md_cell(candidate)} | {code} |")
        report = orchestrator.reports.get(alias)
        for result in (report.results if report else ()):
            code = leading_code(result.reason)
            if result.action_id == "add_training" and not result.attempted and code:
                character = (result.event.params or {}).get("character_id")
                rows.append(f"| {alias} | {_md_cell(f'add_training {character}')} | {code} |")
        # A start refused in a way that stops the account (the intent write failed, the store reread under the lock
        # refused it) is not among the results; the scheduler's stop reason names it. A sent start is never a skip.
        refused = "runner refused add_training: "
        stop = report.stop_reason if report else None
        sent = any(result.action_id == "add_training" and result.attempted for result in (report.results if report
                                                                                           else ()))
        if stop and stop.startswith(refused) and leading_code(stop[len(refused):]) and not sent:
            planned = next((request for request in report.plan.requests if request.action_id == "add_training"), None)
            character = planned.params.get("character_id") if planned is not None else None
            rows.append(f"| {alias} | {_md_cell(f'add_training {character}')} | {leading_code(stop[len(refused):])} |")
        if not rows and entry["status"] in ("locked", "error") and leading_code(entry["reason"]):
            rows.append(f"| {alias} | training | {leading_code(entry['reason'])} |")
        training_rows += rows
    if training_rows:
        lines += ["", "## Training starts", "", "| Account | Candidate | Skip |", "| --- | --- | --- |",
                  *training_rows]
    if evaluated:  # alert text is scrubbed like the record and the e-mail (S11-R4)
        lines += [scrub_text(line) for line in _fleet_report_sections(registry, journals, fleet_run, None, evaluated)]
    lines += ["", "## After the run", "",
              f"- Dashboard: {dashboard_path if dashboard_written else 'not written'}",
              f"- Summary e-mail: {delivery}"]
    lines += [f"- Error: {_md_cell(error)}" for error in post_run_errors]
    if critical:
        lines.append(f"- {critical} critical alert{'s' if critical != 1 else ''}: exit code 1")
    out.write("\n".join(lines) + "\n")
    completed = all(run.status in ("completed", "disabled") for run in fleet_run.accounts)
    # S11-R2: a critical alert fails the run only now, after every account has finished.
    clean = completed and fleet_run.stop_reason is None and not post_run_errors and not critical
    return 0 if clean else 1


def positive_int(text):
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


MAX_BATTLE_LOOPS = 100
MAX_BATTLE_INTERVAL_SECONDS = 3600
DEFAULT_BATTLE_INTERVAL_SECONDS = 60
UNLIMITED_BATTLE_LOOPS = "unlimited"


def battle_loops_value(text):
    """--battle-loops: how many end-to-end battles one run may fight, 1 to MAX_BATTLE_LOOPS, or exactly
    UNLIMITED_BATTLE_LOOPS to fight until a battle does not complete, a battle drops trophies (or its trophies cannot be read
    afterwards), a battle raises, or the user presses Ctrl+C."""
    if text == UNLIMITED_BATTLE_LOOPS:
        return UNLIMITED_BATTLE_LOOPS
    value = positive_int(text)
    if value > MAX_BATTLE_LOOPS:
        raise argparse.ArgumentTypeError(f"must be at most {MAX_BATTLE_LOOPS}")
    return value


def battle_interval_value(text):
    """--battle-interval: whole seconds between two battles, 0 to MAX_BATTLE_INTERVAL_SECONDS."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {text!r}") from None
    if not 0 <= value <= MAX_BATTLE_INTERVAL_SECONDS:
        raise argparse.ArgumentTypeError(f"must be from 0 to {MAX_BATTLE_INTERVAL_SECONDS} seconds")
    return value


def run_battle_loop(client, loops, interval_seconds, sleep=None):
    """Fight up to ``loops`` end-to-end battles (or, with UNLIMITED_BATTLE_LOOPS, until one stops the loop),
    pausing ``interval_seconds`` between two of them.

    A battle that returns False ends the loop without failing the run: ship HP not 100%, trophies unreadable before
    the battle, a rearm category refused, or CreateBattle9, AcceptBattle5 or FinaliseBattle15 failed; when its
    trophies before and after (client.lastBattleTrophies) are both readable and dropped, the drop is logged as a
    WARNING too (a battle whose FinaliseBattle15 failed may still have counted). A battle that completes ends the loop
    the same way when its trophies dropped, or cannot be read after it; a single battle still logs the drop. A
    battle that raises ends the loop and fails
    the run. Ctrl+C (KeyboardInterrupt) during a battle or a pause ends the loop without failing the run, so the
    daily steps still run; Ctrl+C during a battle's 300 s wait leaves that battle unfinalised (the flow logs a
    WARNING). A second Ctrl+C stops run.py as usual. Returns True when the run should be marked failed. ``sleep``
    defaults to time.sleep, looked up at call time.
    """
    sleep = sleep or time.sleep
    unlimited = loops == UNLIMITED_BATTLE_LOOPS
    completed = 0
    number = 0
    try:
        while unlimited or number < loops:
            number += 1
            if number > 1 and interval_seconds:
                sleep(interval_seconds)
            if unlimited:
                logging.info(f"Battle {number} (unlimited loop)")
            elif loops > 1:
                logging.info(f"Battle {number} of {loops}")
            try:
                res = client.runBattleEndToEnd()
            except Exception as e:
                logging.error(f"runBattleEndToEnd failed: {redact_secrets(str(e))}")
                if unlimited or number < loops:
                    logging.info(f"Stopping the battle loop after battle {number}{_battle_total(loops)}: "
                                 "the battle raised")
                return True
            if res is False:
                # FinaliseBattle15 may have failed after an accepted battle that still cost trophies: report a drop.
                _battle_trophy_drop(client, number)
                logging.info("The battle did not complete; not marking run as failed")
                if unlimited or number < loops:
                    logging.info(f"Stopping the battle loop after battle {number}{_battle_total(loops)}: "
                                 "the battle did not complete")
                return False
            completed = number
            stop = _battle_trophy_stop(client, number)
            if stop is not None:
                if unlimited or number < loops:
                    logging.warning(f"Stopping the battle loop after battle {number}{_battle_total(loops)}: {stop}; "
                                    "not marking run as failed")
                return False
    except KeyboardInterrupt:
        logging.info(f"Battle loop stopped by the user after {completed} completed battle(s)")
    return False


def _battle_trophy_stop(client, number):
    """Why the loop must stop after battle ``number`` judging by client.lastBattleTrophies, or None to carry on.

    The trophies after the battle unreadable (or the before value missing): stop, since the battle cannot be shown
    to have been safe. Fewer trophies after than before: stop. Equal or more: carry on. Logs the WARNING itself.
    """
    before, after = _battle_trophies(client)
    if before is None or after is None:
        logging.warning(f"Could not read the trophies after battle {number}; cannot confirm it was safe.")
        return "the trophies after the battle could not be read"
    return _battle_trophy_drop(client, number)


def _battle_trophy_drop(client, number):
    """'trophies dropped from B to A' (after logging that WARNING) when client.lastBattleTrophies shows both values
    readable and fewer trophies after battle ``number`` than before; None otherwise (logs nothing)."""
    before, after = _battle_trophies(client)
    if before is None or after is None or after >= before:
        return None
    logging.warning(f"Trophies dropped from {before} to {after} in battle {number}.")
    return f"trophies dropped from {before} to {after}"


def _battle_trophies(client):
    """client.lastBattleTrophies as (before, after), each a trophy count or None when missing or unreadable."""
    trophies = getattr(client, "lastBattleTrophies", None)
    pair = trophies if isinstance(trophies, tuple) and len(trophies) == 2 else (None, None)
    # bools are not trophy counts
    return tuple(value if isinstance(value, int) and not isinstance(value, bool) else None for value in pair)


def _battle_total(loops):
    """' of N' for a numbered loop, '' for an unlimited one."""
    return "" if loops == UNLIMITED_BATTLE_LOOPS else f" of {loops}"


def halt_share_value(text):
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not 0 <= value < 1:
        raise argparse.ArgumentTypeError("must be at least 0 and below 1")
    return value


REPORT_KINDS = ("progression", "pvp", "fleet", "dashboard", "training")
REPORT_FORMATS = ("markdown", "json")


def run_offline_report(kind, journal_paths, registry_path=None, report_format="markdown", out=None,
                       output_path=None):
    """Print a report built from local journal files. Needs no login.

    Never constructs a Device or Client and makes no network call. For the
    fleet report and the dashboard, events are grouped by their own
    ``account_alias`` across all given journals; the registry is only read for
    those two. The dashboard is written atomically to ``output_path`` as one
    self-contained HTML file and the path is printed. Returns a process exit
    code: 0 on success, 2 when a journal or registry is missing or invalid
    (for ``training``, also a record without a time zone), or the dashboard
    cannot be written.
    """
    from sdk.fleet.accounts import RegistryError, load_registry
    from sdk.journal import JournalError, read_events

    out = out or sys.stdout
    events = []
    try:
        for journal_path in journal_paths:
            path = Path(journal_path)
            if not path.is_file():
                print(f"error: journal not found: {journal_path}", file=sys.stderr)
                return 2
            events.extend(read_events(path))
        registry = None
        if registry_path is not None and kind in ("fleet", "dashboard"):
            if not Path(registry_path).is_file():
                print(f"error: registry not found: {registry_path}", file=sys.stderr)
                return 2
            registry = load_registry(registry_path)
    except (JournalError, RegistryError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    if kind == "dashboard":
        from sdk.reports import dashboard

        target = Path(output_path)
        resolved = target.resolve()
        if any(resolved == Path(journal_path).resolve() for journal_path in journal_paths):
            print(f"error: --output would overwrite a journal: {output_path}", file=sys.stderr)
            return 2
        if registry_path is not None and resolved == Path(registry_path).resolve():
            print(f"error: --output would overwrite the registry: {output_path}", file=sys.stderr)
            return 2
        board = dashboard.build_dashboard(events, registry=registry,
                                          journal_names=[Path(journal_path).name for journal_path in journal_paths])
        try:
            dashboard.write_dashboard(dashboard.render_html(board), target)
        except OSError as error:
            print(f"error: cannot write dashboard: {error}", file=sys.stderr)
            return 2
        out.write(f"{output_path}\n")
        return 0

    if kind == "progression":
        from sdk.reports import progression

        metrics = progression.compute_progression_metrics(events)
        text = progression.to_json(metrics) if report_format == "json" else progression.to_markdown(metrics)
    elif kind == "pvp":
        from sdk.reports import pvp
        from sdk.reports.battles import battles_from_events

        rows = pvp.compute_scorecard(battles_from_events(events))
        text = pvp.to_json(rows) if report_format == "json" else pvp.to_markdown(rows)
    elif kind == "training":
        from datetime import datetime, timezone

        from sdk.reports import training

        try:
            report = training.build_training_report(events, now=datetime.now(timezone.utc))
        except training.TrainingReportError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        text = training.to_json(report) if report_format == "json" else training.render_markdown(report)
    else:
        from sdk.fleet.audit import audit_fleet
        from sdk.reports import fleet

        journals = {}
        for event in events:
            journals.setdefault(event.account_alias, []).append(event)
        audit = audit_fleet(registry, journals) if registry is not None else None
        report = fleet.compute_fleet_report(journals, audit=audit)
        text = fleet.to_json(report) if report_format == "json" else fleet.to_markdown(report)

    out.write(text if text.endswith("\n") else text + "\n")
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Automate trivial tasks in Pixel Starships Mobile Starategy Sci-Fi MMORPG"
    )
    parser.add_argument(
        "--auth-file",
        dest="auth_file",
        default=None,
        help="path to file containing authentication string (safer than CLI arg)",
    )
    parser.add_argument(
        "--login-email",
        dest="login_email",
        default=None,
        help="email for game login (password will be prompted)",
    )
    parser.add_argument(
        "--device-key",
        dest="device_key",
        default=None,
        help="permanent device key to use (if not provided, generates new one)",
    )
    parser.add_argument(
        "--smtp-email",
        dest="smtp_email",
        default=None,
        help="email for SMTP log delivery (with --fleet-execute: the alert summary e-mail)",
    )
    parser.add_argument(
        "--smtp-password-file",
        dest="smtp_password_file",
        default=None,
        help="path to file containing SMTP password",
    )
    parser.add_argument(
        "--recipient", "-r",
        dest="recipient",
        default=None,
        help="recipient email for log delivery",
    )
    parser.add_argument(
        "--password-file",
        dest="password_file",
        default=None,
        help="path to file containing game password (for CI automation)",
    )
    parser.add_argument(
        "--run-battle",
        dest="run_battle",
        action="store_true",
        default=False,
        help="run one end-to-end ship battle (CreateBattle9 -> AcceptBattle5 -> 300 s wait -> FinaliseBattle15)",
    )
    parser.add_argument(
        "--battle-loops",
        dest="battle_loops",
        type=battle_loops_value,
        default=None,
        help="with --run-battle: fight up to N end-to-end battles in this run (1 to 100, default 1), or 'unlimited' "
        "to keep fighting; the loop stops early when a battle does not complete, for example when ship HP is below "
        "100%%, when trophies drop, when a battle raises, or on Ctrl+C",
    )
    parser.add_argument(
        "--battle-interval",
        dest="battle_interval",
        type=battle_interval_value,
        default=None,
        help="with --run-battle: seconds to wait between two battles (0 to 3600, default 60)",
    )
    parser.add_argument(
        "--progression-dry-run",
        dest="progression_dry_run",
        action="store_true",
        default=False,
        help="log in, plan the day with baseline-v1 and journal it without changing the account, then exit",
    )
    parser.add_argument(
        "--account-alias",
        "--account",  # the older abbreviation of --account-alias, and the alias option of the training store commands
        dest="account_alias",
        default=None,
        metavar="ALIAS",
        help="lowercase account alias used in the progression and training journals (default: primary); with "
        "--fleet-provision-training or --fleet-resolve-training, the registry account alias (required there)",
    )
    parser.add_argument(
        "--progression-journal",
        dest="progression_journal",
        default=PROGRESSION_JOURNAL_DEFAULT,
        help=f"progression journal path (default: {PROGRESSION_JOURNAL_DEFAULT})",
    )
    parser.add_argument(
        "--training-journal-dir",
        dest="training_journal_dir",
        default=None,
        metavar="DIR",
        help="daily run only: create DIR and DIR/<--account-alias>.jsonl before login and hand that journal to crew "
        "training; refused with --report, --progression-dry-run and the fleet, baseline and capture commands",
    )
    parser.add_argument(
        "--report",
        dest="report",
        choices=REPORT_KINDS,
        default=None,
        help="print an offline report from --journal files and exit (dashboard writes HTML to --output; "
        "training reports crew training outcomes from the journals alone); never logs in or touches the network",
    )
    parser.add_argument(
        "--journal",
        dest="journals",
        action="append",
        default=[],
        metavar="PATH",
        help="journal file to read for --report (repeatable)",
    )
    parser.add_argument(
        "--registry",
        dest="registry",
        default=None,
        metavar="PATH",
        help="account registry JSON: required by --fleet-dry-run, --fleet-execute, --baseline, --capture-reads "
        "and --crew-plan; adds the isolation audit to --report fleet",
    )
    parser.add_argument(
        "--report-format",
        dest="report_format",
        choices=REPORT_FORMATS,
        default="markdown",
        help="output format for --report (default: markdown); not used by the dashboard",
    )
    parser.add_argument(
        "--output",
        dest="output",
        default=None,
        metavar="PATH",
        help="HTML file to write for --report dashboard (required there; replaced atomically), or the "
        "directory --baseline writes <alias>-<UTC time>.json files to (required there; never overwritten), or "
        "the new or empty directory --capture-reads writes its captures and manifest to (required there)",
    )
    parser.add_argument(
        "--fleet-dry-run",
        dest="fleet_dry_run",
        action="store_true",
        default=False,
        help="dry-run every enabled --registry account (credentials from the environment variables its "
        "credentials_secret names), journal each plan, print the fleet report and alerts, then exit; "
        "never changes an account",
    )
    parser.add_argument(
        "--fleet-execute",
        dest="fleet_execute",
        action="store_true",
        default=False,
        help="execute every enabled --registry account's plan under --authorization (canary by default), "
        "then print the reconciliation, evaluate the alerts, write the dashboard and a run record, and with "
        "the SMTP flags e-mail one alert summary; refused before any login without a valid authorization, "
        "--identity-salt-env, an expected_game_identity per account and a dry run in the last 24 hours",
    )
    parser.add_argument(
        "--authorization",
        dest="authorization",
        default=None,
        metavar="PATH",
        help="with --fleet-execute: the owner-written authorization JSON (docs/baseline/fleet-accounts.md)",
    )
    parser.add_argument(
        "--mode",
        dest="mode",
        choices=EXECUTE_MODES,
        default=None,
        help="with --fleet-execute: canary (default; at most one safe-to-retry action per account), full, "
        "place (one authorized room placement; needs --place-room) or upgrade-ship (one authorized hull upgrade; "
        "needs --upgrade-ship)",
    )
    parser.add_argument(
        "--place-room",
        dest="place_room",
        default=None,
        metavar="DESIGN@ROW,COLUMN",
        help="with --fleet-execute --mode place: the room design and position to place, as DESIGN@ROW,COLUMN or "
        "DESIGN@first-free; the authorization's placements must name it",
    )
    parser.add_argument(
        "--upgrade-ship",
        dest="upgrade_ship",
        default=None,
        metavar="DESIGN_ID",
        help="with --fleet-execute --mode upgrade-ship: the hull (ship) design id to upgrade to; the "
        "authorization's hull_upgrades must name it and it must be the ship's race-matched next hull",
    )
    parser.add_argument(
        "--plan-only",
        dest="plan_only",
        action="store_true",
        default=False,
        help="with --fleet-execute: print what the run would do from the dry-run plans, without logging in",
    )
    parser.add_argument(
        "--halt-share",
        dest="halt_share",
        type=halt_share_value,
        default=None,
        metavar="SHARE",
        help="with --fleet-execute: halt the fleet once more than this share (0 to below 1) of the enabled "
        "accounts stopped (default: 0, so any stopped account halts the rest)",
    )
    parser.add_argument(
        "--dashboard-out",
        dest="dashboard_out",
        default=None,
        metavar="PATH",
        help=f"with --fleet-execute: HTML dashboard written after the run (default: <journal dir>/"
        f"{DASHBOARD_DEFAULT}); replaced atomically",
    )
    parser.add_argument(
        "--baseline",
        dest="baseline",
        action="store_true",
        default=False,
        help="log in to every enabled --registry account (credentials from the environment variables its "
        "credentials_secret names), take one read-only snapshot each, write one baseline file per alias to "
        "--output DIR with the server's game version, print a summary table, then exit; never changes an "
        "account",
    )
    parser.add_argument(
        "--baseline-summary",
        dest="baseline_summary",
        default=None,
        metavar="PATH",
        help="with --baseline: also write the Markdown summary table of every baseline in --output to PATH",
    )
    parser.add_argument(
        "--capture-reads",
        dest="capture_reads",
        action="store_true",
        default=False,
        help="log in to every enabled --registry account (credentials from the environment variables its "
        "credentials_secret names), make only read-only calls (profile, server settings, ship, crew, items, "
        "FindUserRanking, ListPvPBattles2), sanitize and scan each response, write the clean ones and a "
        "manifest to --output DIR (new or empty, outside tests/fixtures/), then exit; never changes an account "
        "(SPEC-03 captures)",
    )
    parser.add_argument(
        "--crew-plan",
        dest="crew_plan",
        action="store_true",
        default=False,
        help="log in to every enabled --registry account (credentials from the environment variables its "
        "credentials_secret names), read design data and one snapshot with read-only calls, print the training-v2 "
        "crew plan (roles, facilities, course or skip code per crew, Prestige routes), then exit; journals nothing "
        "and never changes an account (SPEC-14)",
    )
    parser.add_argument(
        "--concurrent",
        dest="concurrent",
        type=positive_int,
        default=None,
        metavar="N",
        help="with --fleet-dry-run, --fleet-execute or --baseline: run up to N accounts at once (default: one at "
        "a time)",
    )
    parser.add_argument(
        "--fleet-journal-dir",
        dest="fleet_journal_dir",
        default=None,
        metavar="DIR",
        help=f"with --fleet-dry-run or --fleet-execute: directory for the per-account <alias>.log journals "
        f"(default: {FLEET_JOURNAL_DIR_DEFAULT})",
    )
    parser.add_argument(
        "--identity-salt-env",
        dest="identity_salt_env",
        default=None,
        metavar="NAME",
        help="with --fleet-dry-run, --baseline, --capture-reads, --crew-plan, --fleet-execute, "
        "--fleet-provision-training or --fleet-resolve-training (required for the last three): environment variable "
        "holding the game identity salt",
    )
    parser.add_argument(
        "--fleet-provision-training",
        dest="fleet_provision_training",
        action="store_true",
        default=False,
        help="create the empty training attempt store of the training-v2 --registry account named by --account "
        "(<--fleet-journal-dir>/training-attempts/<alias>.json) after logging in and checking its game identity; "
        "needed once before its first --fleet-execute, never recreates a missing or unreadable store and never "
        "changes the game account (SPEC-14)",
    )
    parser.add_argument(
        "--fleet-resolve-training",
        dest="fleet_resolve_training",
        action="store_true",
        default=False,
        help="record the operator's reconciliation of the --account's pending or unresolved training attempt from a "
        "fresh read-only roster read, under the account lock, so training starts resume; changes nothing without "
        "authoritative evidence and never changes the game account (SPEC-14)",
    )
    args = parser.parse_args()

    # The fleet and baseline commands are handled before any SMTP setup or single-account login.
    single_account_flags = (
        ("--report", args.report), ("--journal", args.journals), ("--output", args.output),
        ("--progression-dry-run", args.progression_dry_run), ("--run-battle", args.run_battle),
        ("--battle-loops", args.battle_loops is not None), ("--battle-interval", args.battle_interval is not None),
        ("--auth-file", args.auth_file), ("--login-email", args.login_email),
        ("--password-file", args.password_file), ("--device-key", args.device_key),
        ("--training-journal-dir", args.training_journal_dir is not None),
    )
    # --fleet-execute takes the SMTP flags for its one alert summary e-mail (SPEC-11); the dry run does not.
    smtp_flags = (
        ("--smtp-email", args.smtp_email), ("--smtp-password-file", args.smtp_password_file),
        ("--recipient", args.recipient),
    )
    if args.fleet_provision_training or args.fleet_resolve_training:
        # Operator commands for one training-v2 account's attempt store (SPEC-14 step 4): only --registry,
        # --fleet-journal-dir, --identity-salt-env and --account apply.
        command = "--fleet-provision-training" if args.fleet_provision_training else "--fleet-resolve-training"
        other_flags = (
            ("--fleet-provision-training", args.fleet_provision_training and args.fleet_resolve_training),
            ("--crew-plan", args.crew_plan), ("--capture-reads", args.capture_reads), ("--baseline", args.baseline),
            ("--baseline-summary", args.baseline_summary), ("--fleet-dry-run", args.fleet_dry_run),
            ("--fleet-execute", args.fleet_execute), ("--authorization", args.authorization), ("--mode", args.mode),
            ("--plan-only", args.plan_only), ("--place-room", args.place_room), ("--upgrade-ship", args.upgrade_ship),
            ("--halt-share", args.halt_share is not None), ("--dashboard-out", args.dashboard_out),
            ("--concurrent", args.concurrent is not None), *single_account_flags, *smtp_flags,
        )
        conflicting = [flag for flag, value in other_flags if value]
        if conflicting:
            parser.error(f"{command} cannot be combined with {', '.join(conflicting)}")
        if not args.registry or args.account_alias is None:
            parser.error(f"{command} needs --registry PATH and --account ALIAS")
        handler = run_fleet_provision_training if args.fleet_provision_training else run_fleet_resolve_training
        sys.exit(handler(args.registry, args.account_alias, args.fleet_journal_dir, args.identity_salt_env))
    if args.account_alias is None:  # elsewhere --account-alias (or --account) defaults to "primary", as it always did
        args.account_alias = "primary"
    if args.crew_plan:
        # Read-only: only --registry and --identity-salt-env apply (SPEC-14, S14-R3).
        other_flags = (
            ("--capture-reads", args.capture_reads), ("--baseline", args.baseline),
            ("--baseline-summary", args.baseline_summary), ("--fleet-dry-run", args.fleet_dry_run),
            ("--fleet-execute", args.fleet_execute), ("--authorization", args.authorization), ("--mode", args.mode),
            ("--plan-only", args.plan_only), ("--place-room", args.place_room), ("--upgrade-ship", args.upgrade_ship),
            ("--halt-share", args.halt_share is not None), ("--dashboard-out", args.dashboard_out),
            ("--fleet-journal-dir", args.fleet_journal_dir), ("--concurrent", args.concurrent is not None),
            *single_account_flags, *smtp_flags,
        )
        conflicting = [flag for flag, value in other_flags if value]
        if conflicting:
            parser.error(f"--crew-plan cannot be combined with {', '.join(conflicting)}")
        if not args.registry:
            parser.error("--crew-plan needs --registry PATH")
        sys.exit(run_crew_plan(args.registry, args.identity_salt_env))
    if args.capture_reads:
        # Read-only: only --registry, --output and --identity-salt-env apply (SPEC-03, S03-R1).
        other_flags = (
            ("--baseline", args.baseline), ("--baseline-summary", args.baseline_summary),
            ("--fleet-dry-run", args.fleet_dry_run), ("--fleet-execute", args.fleet_execute),
            ("--authorization", args.authorization), ("--mode", args.mode), ("--plan-only", args.plan_only),
            ("--place-room", args.place_room), ("--upgrade-ship", args.upgrade_ship),
            ("--halt-share", args.halt_share is not None), ("--dashboard-out", args.dashboard_out),
            ("--fleet-journal-dir", args.fleet_journal_dir), ("--concurrent", args.concurrent is not None),
            *(item for item in single_account_flags if item[0] != "--output"), *smtp_flags,
        )
        conflicting = [flag for flag, value in other_flags if value]
        if conflicting:
            parser.error(f"--capture-reads cannot be combined with {', '.join(conflicting)}")
        if not args.registry or not args.output:
            parser.error("--capture-reads needs --registry PATH and --output DIR")
        sys.exit(run_capture_reads(args.registry, args.output, args.identity_salt_env))
    if args.baseline:
        # Read-only: none of the execute, dry-run, report or single-account flags apply (SPEC-04, S04-R1).
        other_flags = (
            ("--fleet-dry-run", args.fleet_dry_run), ("--fleet-execute", args.fleet_execute),
            ("--authorization", args.authorization), ("--mode", args.mode), ("--plan-only", args.plan_only),
            ("--place-room", args.place_room), ("--upgrade-ship", args.upgrade_ship),
            ("--halt-share", args.halt_share is not None), ("--dashboard-out", args.dashboard_out),
            ("--fleet-journal-dir", args.fleet_journal_dir),
            *(item for item in single_account_flags if item[0] != "--output"), *smtp_flags,
        )
        conflicting = [flag for flag, value in other_flags if value]
        if conflicting:
            parser.error(f"--baseline cannot be combined with {', '.join(conflicting)}")
        if not args.registry or not args.output:
            parser.error("--baseline needs --registry PATH and --output DIR")
        sys.exit(run_baseline(args.registry, args.output, args.concurrent, args.identity_salt_env,
                              args.baseline_summary))
    if args.baseline_summary:
        parser.error("--baseline-summary is only used with --baseline")
    if args.fleet_execute:
        conflicting = [flag for flag, value in (("--fleet-dry-run", args.fleet_dry_run), *single_account_flags)
                       if value]
        if conflicting:
            parser.error(f"--fleet-execute cannot be combined with {', '.join(conflicting)}")
        if not args.registry or not args.authorization:
            parser.error("--fleet-execute needs --registry PATH and --authorization PATH")
        if not args.identity_salt_env:
            parser.error("--fleet-execute needs --identity-salt-env NAME: the identity check is mandatory")
        sys.exit(run_fleet_execute(args.registry, args.authorization, args.mode, args.fleet_journal_dir,
                                   args.concurrent, args.identity_salt_env, args.plan_only,
                                   halt_share=args.halt_share, dashboard_out=args.dashboard_out,
                                   smtp_email=args.smtp_email, smtp_password_file=args.smtp_password_file,
                                   recipient=args.recipient, place_room=args.place_room,
                                   upgrade_ship=args.upgrade_ship))
    if (args.authorization or args.mode or args.plan_only or args.halt_share is not None or args.place_room
            or args.upgrade_ship):
        parser.error("--authorization, --mode, --plan-only, --place-room, --upgrade-ship and --halt-share are only "
                     "used with --fleet-execute")
    if args.dashboard_out:
        parser.error("--dashboard-out is only used with --fleet-execute")
    if args.fleet_dry_run:
        conflicting = [flag for flag, value in (*single_account_flags, *smtp_flags) if value]
        if conflicting:
            parser.error(f"--fleet-dry-run cannot be combined with {', '.join(conflicting)}")
        if not args.registry:
            parser.error("--fleet-dry-run needs --registry PATH")
        sys.exit(run_fleet_dry_run(args.registry, args.fleet_journal_dir, args.concurrent,
                                   args.identity_salt_env))
    if args.concurrent is not None or args.fleet_journal_dir or args.identity_salt_env:
        parser.error("--concurrent, --fleet-journal-dir and --identity-salt-env are only used with --fleet-dry-run "
                     "or --fleet-execute (--concurrent and --identity-salt-env also with --baseline, "
                     "--identity-salt-env also with --capture-reads and --crew-plan, --fleet-journal-dir and "
                     "--identity-salt-env also with --fleet-provision-training and --fleet-resolve-training)")

    if args.training_journal_dir is not None and (args.report or args.progression_dry_run):
        parser.error("--training-journal-dir is only used by the daily run; it cannot be combined with --report or "
                     "--progression-dry-run")

    # Offline reports read local journals only: handled before any SMTP setup,
    # Device/Client construction, credential prompt, login or network access.
    if args.report:
        if not args.journals:
            parser.error("--report needs at least one --journal PATH")
        if args.report == "dashboard" and not args.output:
            parser.error("--report dashboard needs --output PATH")
        if args.output and args.report != "dashboard":
            parser.error("--output is only used with --report dashboard, --baseline or --capture-reads")
        sys.exit(run_offline_report(args.report, args.journals, args.registry, args.report_format,
                                    output_path=args.output))
    if args.journals or args.registry or args.output:
        parser.error("--journal, --registry and --output are only used with --report")
    for flag, value in (("--battle-loops", args.battle_loops), ("--battle-interval", args.battle_interval)):
        if value is not None and not args.run_battle:
            parser.error(f"{flag} needs --run-battle")

    # The training journal is opened before SMTP setup, Device/Client construction and login: a bad alias or an
    # unwritable directory exits 2 without touching the network.
    training_journal = None
    if args.training_journal_dir is not None:  # an empty DIR is refused, not read as "no journal"
        try:
            training_journal = open_training_journal(args.training_journal_dir, args.account_alias)
        except TrainingJournalError as error:
            print(f"error: {error}", file=sys.stderr)
            sys.exit(2)

    # Validate SMTP configuration before Device/Client creation or network activity
    smtp_email = args.smtp_email
    smtp_password_file = args.smtp_password_file
    recipient = args.recipient

    smtp_args = [smtp_email, smtp_password_file, recipient]
    smtp_count = sum(1 for a in smtp_args if a is not None)

    smtp_password = None
    smtp_enabled = False

    if smtp_count == 0:
        logging.info("Email log delivery is disabled.")
        smtp_enabled = False
    elif smtp_count == 3:
        pw_path = Path(smtp_password_file)
        # Handle both regular files and file descriptors (process substitution)
        try:
            pw_content = pw_path.read_text().strip()
            if pw_content:
                smtp_password = pw_content
                smtp_enabled = True
            else:
                logging.error("SMTP password file empty; email delivery was not attempted.")
                sys.exit(2)
        except Exception as e:
            logging.error(f"Failed to read SMTP password file: {e}; email delivery was not attempted.")
            sys.exit(2)
    else:
        logging.error("Incomplete SMTP configuration; email delivery was not attempted.")
        sys.exit(2)

    # Load authentication string from file if provided
    auth_string = None
    if args.auth_file:
        auth_string = read_auth_file(args.auth_file)

    if auth_string:
        device = Device(language="en", authentication_string=auth_string)
    else:
        # Clear any persisted .device file to start fresh BEFORE creating Device
        # This ensures each account gets a unique device key
        if args.login_email or args.device_key:
            try:
                os.unlink(Device.DB)
            except FileNotFoundError:
                pass

        device = Device(language="en")
        if args.device_key:
            device.set_device_key(args.device_key.upper())

    # Enable email/password login if email provided
    settings = {}
    if args.login_email:
        settings["allow_email_password_login"] = True
    
    # Add checksum settings for RebuildAmmo3 and other native checksums
    settings.update(CLIENT_CHECKSUM_SETTINGS)

    client = Client(device=device, settings=settings)

    if args.login_email:
        if args.password_file:
            pw_path = Path(args.password_file)
            if pw_path.is_file():
                password = pw_path.read_text().strip()
            else:
                logging.error("Password file not found")
                sys.exit(2)
        else:
            password = getpass.getpass("Game password: ")
        if not client.login(email=args.login_email, password=password):
            logging.warning("[authenticate] failed to login")
            sys.exit(1)
    else:
        if not client.login():
            logging.warning("[authenticate] failed to login")
            sys.exit(1)

    if args.progression_dry_run:
        sys.exit(run_progression_dry_run(client, args.account_alias, args.progression_journal))

    # Run battle if requested
    runtime_failed = False
    if args.run_battle:
        battle_interval = DEFAULT_BATTLE_INTERVAL_SECONDS if args.battle_interval is None else args.battle_interval
        runtime_failed = run_battle_loop(client, args.battle_loops or 1, battle_interval)

    # Send heartbeat to keep session alive (official client sends every 60s)
    try:
        client.heartbeat()
    except Exception as e:
        logging.debug(f"heartbeat failed: {redact_secrets(str(e))}")

    # Purchase Scorched Pod if affordable
    try:
        res = client.purchaseScorchedPodIfAffordable()
        if res is False:
            logging.info("Scorched Pod not purchased (not found, insufficient Starbux, or error)")
    except Exception as e:
        logging.error(f"purchaseScorchedPodIfAffordable failed: {redact_secrets(str(e))}")
        runtime_failed = True

    # Run the normal automation loop
    while client:
        try:
            client.grabFlyingStarbux()
        except Exception as e:
            logging.error(f"grabFlyingStarbux failed: {redact_secrets(str(e))}")
            # grabFlyingStarbux only works with mobile app running - expected to fail in CI
            # not marking run as failed
            pass

        if getattr(client, "freeStarbuxToday", 0) >= getattr(client, "freeStarbuxMax", 0):
            try:
                res = client.collectTaskReward()
                if res is False:
                    logging.info("collectTaskReward returned False (expected if storage full)")
            except Exception as e:
                logging.error(f"collectTaskReward failed: {redact_secrets(str(e))}")
                runtime_failed = True

        # These operations should only run once per account, not in a loop
        # Run them once and then break out of the loop for CI
        if not getattr(client, "_automation_done", False):
            try:
                res = client.getCrewInfo()
                if res is False:
                    runtime_failed = True
            except Exception as e:
                logging.error(f"getCrewInfo failed: {redact_secrets(str(e))}")
                runtime_failed = True

            try:
                res = client.upgradeResearches()
                if res is False:
                    runtime_failed = True
            except Exception as e:
                logging.error(f"upgradeResearches failed: {redact_secrets(str(e))}")
                runtime_failed = True

            try:
                res = client.upgradeRooms()
                if res is False:
                    runtime_failed = True
            except Exception as e:
                logging.error(f"upgradeRooms failed: {redact_secrets(str(e))}")
                runtime_failed = True

            try:
                res = client.speedUpBoostGauge()
                if res is False:
                    runtime_failed = True
            except Exception as e:
                logging.error(f"speedUpBoostGauge failed: {redact_secrets(str(e))}")
                runtime_failed = True

            try:
                res = client.collectDailyReward()
                if res is False:
                    runtime_failed = True
            except Exception as e:
                logging.error(f"collectDailyReward failed: {redact_secrets(str(e))}")
                runtime_failed = True

            try:
                client.buyDropshipMineralCrew()
            except Exception as e:
                logging.error(f"buyDropshipMineralCrew failed: {redact_secrets(str(e))}")
                # the dropship crew purchase is not fatal

            try:
                client.collectAvailableMarkers()
            except Exception as e:
                logging.error(f"collectAvailableMarkers failed: {redact_secrets(str(e))}")
                # marker collection failure is not fatal

            try:
                client.collectMiningDronesWithTravel()
            except Exception as e:
                logging.error(f"collectMiningDronesWithTravel failed: {redact_secrets(str(e))}")
                # mining drone collection failure is not fatal

            try:
                res = client.listActiveMarketplaceMessages()
                if res is False:
                    runtime_failed = True
            except Exception as e:
                logging.error(f"listActiveMarketplaceMessages failed: {redact_secrets(str(e))}")
                runtime_failed = True

            try:
                res = client.getMessages()
                if res is False:
                    runtime_failed = True
            except Exception as e:
                logging.error(f"getMessages failed: {redact_secrets(str(e))}")
                runtime_failed = True

            try:
                client.infoBux()
            except Exception as e:
                logging.error(f"infoBux failed: {redact_secrets(str(e))}")

            if training_journal is not None:  # read by manageTraining (Unit 9); without the flag nothing is set
                client.training_journal = training_journal
                client.training_account_alias = args.account_alias
            try:
                res = client.manageTraining()
                if res is False:
                    runtime_failed = True
            except Exception as e:
                logging.error(f"manageTraining failed: {redact_secrets(str(e))}")
                runtime_failed = True

            try:
                client.analyzeShipLayout()
            except Exception as e:
                logging.error(f"analyzeShipLayout failed: {redact_secrets(str(e))}")

            client._automation_done = True

        # In CI, we only run once per account
        break

    try:
        client.getResourceTotals()
    except Exception as e:
        logging.error(f"getResourceTotals failed: {redact_secrets(str(e))}")

    try:
        res = client.upgradeCharacters()
        if res is False:
            runtime_failed = True
    except Exception as e:
        logging.error(f"upgradeCharacters failed: {redact_secrets(str(e))}")
        runtime_failed = True

    char_name = client.info.get("@Name", "") if isinstance(getattr(client, "info", None), dict) else ""
    logging.info(f'[{char_name}] Finished...')

    # Send log file via SMTP only if SMTP is enabled
    if smtp_enabled:
        try:
            email_result = email_logfile(logfilepath, client, smtp_email, smtp_password, recipient)
            if email_result is False:
                logging.warning("email_logfile returned False")
        except Exception as e:
            logging.exception(f"email_logfile raised exception: {e}")
            runtime_failed = True

    if runtime_failed:
        sys.exit(1)
    else:
        sys.exit(0)


if __name__ == "__main__":
    main()