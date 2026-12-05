from __future__ import annotations

import hashlib
import json
import posixpath
import subprocess
import tempfile
from dataclasses import dataclass, field, replace
from operator import itemgetter
from pathlib import Path
from typing import Any, Callable, Collection, Mapping, Optional, Sequence

from pydantic import BaseModel, ValidationError

from automation.ontology import resolver
from automation.schemas import models
from automation.schemas.models import Handoff, SliceQueue


@dataclass
class ValidationResult:
    is_valid: bool
    errors: list[str]


@dataclass
class ValidationReplayResult:
    command: str
    success: bool
    exit_code: Optional[int]
    reason: str


@dataclass
class ValidationOwnership:
    command: str
    tier: str
    reason: str


@dataclass
class BlockedSliceReport:
    slice_id: str
    status: str
    entry_condition: str
    recommended_unblocker: str
    notes: str


@dataclass
class CompletionDecision:
    queue_status: str
    decision: str
    should_continue: bool
    stop_reason: str
    next_slice_id: Optional[str]
    recommended_next_slice: str
    required_validation_failures: list[str]
    dirty_paths_outside_scope: list[str]
    files_touched_outside_scope: list[str]
    changed_file_count: int
    supervisor_validation_replays: list[ValidationReplayResult] = field(default_factory=list)
    missing_manual_proofs: list[str] = field(default_factory=list)
    missing_proof_level: bool = False


# The proof ladder, each level's rank from 0 (doc-only). It comes from the vocabulary through the
# generated automation/ontology/ladder.py, so it can't drift from terms.json.
PROOF_LADDER = resolver.PROOF_LADDER


def meets_proof_level(achieved: str, required: str) -> bool:
    """Whether *achieved* is at or above *required* on ``PROOF_LADDER``: ``resolver.meets``.

    Nothing required is always met, and an achieved level off the ladder never meets anything. An
    unknown *required* level ranks as ``doc-only``, so any known level meets it: the queue schema
    keeps an unknown level out of a validated queue.
    """
    return resolver.meets(achieved, required)


def verified_commits(head: str, handoff_commit_parent: Optional[str]) -> set[str]:
    """The commits a handoff may name as verified.

    That is *head*, and the commit before it when *head* changed only the handoff
    (``handoff_commit_parent``): a runner that commits its own handoff moves HEAD one commit
    past the work, and a handoff can't name the commit that contains it.
    """
    return {head} | ({handoff_commit_parent} if handoff_commit_parent else set())


@dataclass(frozen=True)
class ProofFile:
    """What the supervisor saw on disk for one proof path a handoff named.

    ``problem`` is a location problem (``"invalid path"``, ``"outside approved proof root"`` or
    ``"missing file"``), or empty. ``sha256`` is the digest of the file's bytes, or None when the file
    could not be read.
    """

    problem: str = ""
    sha256: Optional[str] = None


# Observed proof files, keyed by each path string exactly as the handoff wrote it.
ProofFacts = Mapping[str, ProofFile]


def counted_proofs(
    slice_record: dict[str, Any], handoff: dict[str, Any], post_run_commit_sha: str, handoff_commit_parent: Optional[str]
) -> dict[str, dict[str, Any]]:
    """The provided proof that counts for each required proof type, by type.

    A proof counts when it names this slice and one of ``verified_commits``; of several that count
    for one type, the last wins.
    """
    proof_commits = verified_commits(post_run_commit_sha, handoff_commit_parent)
    required_proofs = slice_record.get("manual_proof", [])
    return {
        proof.get("proof_type"): proof
        for proof in handoff.get("provided_proofs", [])
        if proof.get("proof_type") in required_proofs
        and proof.get("slice_id") == slice_record.get("slice_id")
        and proof.get("commit_sha") in proof_commits
    }


def observe_proof_files(
    proof_root: Path,
    slice_record: dict[str, Any],
    handoff: dict[str, Any],
    post_run_commit_sha: str,
    handoff_commit_parent: Optional[str] = None,
) -> dict[str, ProofFile]:
    """Look at the file of each proof that counts (``counted_proofs``), and nothing else.

    This is the file-reading half of the proof check; ``check_manual_proofs`` decides from what it
    returns. A path resolves against *proof_root*, symlinks followed, and is in the approved place
    only inside ``<proof_root, resolved>/automation/proofs/<slice_id>``. That directory itself is not
    resolved, so a symlinked ``automation/proofs`` doesn't move the approved place. A file is read
    only when its proof records a sha256 to compare it with.
    """
    return {
        path: _observe_proof_file(proof_root, slice_record.get("slice_id", ""), path, bool(proof.get("sha256", "")))
        for proof in counted_proofs(slice_record, handoff, post_run_commit_sha, handoff_commit_parent).values()
        for path in [proof.get("path", "")]
        if isinstance(path, str)
    }


def _observe_proof_file(proof_root: Path, slice_id: str, path: str, read_contents: bool) -> ProofFile:
    try:
        resolved = (proof_root / path).resolve()
    except Exception:
        return ProofFile(problem="invalid path")
    try:
        resolved.relative_to(proof_root.resolve() / "automation" / "proofs" / slice_id)
    except ValueError:
        return ProofFile(problem="outside approved proof root")
    if not resolved.exists():
        return ProofFile(problem="missing file")
    if not read_contents:
        return ProofFile()
    try:
        return ProofFile(sha256=hashlib.sha256(resolved.read_bytes()).hexdigest())
    except Exception:
        return ProofFile()


def check_manual_proofs(
    slice_record: dict[str, Any],
    handoff: dict[str, Any],
    post_run_commit_sha: str,
    handoff_commit_parent: Optional[str],
    proof_facts: ProofFacts,
) -> tuple[list[str], bool]:
    """Missing proofs, and whether the proof level falls short, decided from *proof_facts* alone.

    The proof that counts for each type is ``counted_proofs``'. *proof_facts* come from
    ``observe_proof_files`` over the same arguments, and a proof path without a fact fails closed as
    a missing file.
    """
    proof_commits = verified_commits(post_run_commit_sha, handoff_commit_parent)
    required_proofs = slice_record.get("manual_proof", [])
    missing_proofs: list[str] = []

    if required_proofs:
        verified_sha = handoff.get("verified_commit_sha", "")
        if not verified_sha:
            missing_proofs.append("Missing verified_commit_sha (required when the slice requires manual proof)")
        elif verified_sha not in proof_commits:
            missing_proofs.append("Invalid verified_commit_sha (does not match supervisor-observed HEAD)")

    provided_by_type = counted_proofs(slice_record, handoff, post_run_commit_sha, handoff_commit_parent)
    for required in required_proofs:
        if required not in provided_by_type:
            missing_proofs.append(required)
            continue
        problem = _proof_problem(provided_by_type[required], proof_facts)
        if problem:
            missing_proofs.append(f"{required} ({problem})")

    required_level = slice_record.get("required_proof_level", "")
    missing_level = bool(required_level) and not meets_proof_level(handoff.get("proof_level", ""), required_level)
    return missing_proofs, missing_level


def _proof_problem(proof: dict[str, Any], proof_facts: ProofFacts) -> str:
    """Why one provided proof doesn't count, or "" when it does: location, then metadata, then content."""
    path = proof.get("path", "")
    if not isinstance(path, str):
        return "invalid path"
    observed = proof_facts.get(path, ProofFile(problem="missing file"))
    if observed.problem:
        return observed.problem
    expected_sha256 = proof.get("sha256", "")
    if not expected_sha256:
        return "missing sha256 in metadata"
    if observed.sha256 is None:
        return "could not read file for sha256"
    if observed.sha256 != expected_sha256:
        return "sha256 mismatch"
    return ""


def verify_manual_proofs(
    slice_record: dict[str, Any],
    handoff: dict[str, Any],
    post_run_commit_sha: str,
    handoff_commit_parent: Optional[str] = None,
    *,
    proof_root: Optional[Path] = None,
) -> tuple[list[str], bool]:
    """Missing proofs, and whether the proof level falls short, checked against the files under *proof_root*.

    A proof names the commit it verified, one of ``verified_commits``. Without *proof_root*, the
    proof root is the current directory, as it always was.
    """
    proof_facts = observe_proof_files(
        Path.cwd() if proof_root is None else proof_root, slice_record, handoff, post_run_commit_sha, handoff_commit_parent
    )
    return check_manual_proofs(slice_record, handoff, post_run_commit_sha, handoff_commit_parent, proof_facts)


SUPERVISOR_VALIDATION_REPLAY_COMMANDS: dict[str, list[str]] = {
    "make architecture": ["make", "architecture"],
    "git diff --check": ["git", "diff", "--check"],
}

RUN_REPORT_ONLY_VALIDATION_PREFIX_REASONS: tuple[tuple[str, str], ...] = (
    ("make test-domain ", "Domain-targeted tests are currently run-reported and not replayed by the supervisor."),
)

NEVER_SUPERVISOR_OWNED_VALIDATION_PREFIX_REASONS: tuple[tuple[str, str], ...] = (
    ("manual ", "Manual validation steps are never supervisor-owned and should not be replayed."),
    ("open ", "UI-launch steps are never supervisor-owned and should not be replayed."),
)


class ConfigError(Exception):
    """Raised when supervisor or context input is missing or malformed in a user-fixable way.

    Catch this at CLI entry points to print a friendly message and exit non-zero instead of
    surfacing a Python traceback to a consumer who is bootstrapping the reusable automation.
    """


def load_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError as error:
        raise ConfigError(f"missing file: {path}") from error
    except json.JSONDecodeError as error:
        raise ConfigError(f"invalid JSON in {path}: {error}") from error


def write_json(path: Path, payload: Any) -> bytes:
    """Write *payload* to *path* atomically, and return the bytes written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as handle:
        handle.write(data)
        temp_path = Path(handle.name)
    temp_path.replace(path)
    return data


def validate_document(document: Any, model: type[BaseModel]) -> ValidationResult:
    """Validate a raw document against its canonical contract model.

    The document itself is never rewritten: the harness stays dict-based, so validation
    is a gate at the door rather than a parsing layer the rest of the code depends on.
    """
    try:
        model.model_validate(document)
    except ValidationError as error:
        return ValidationResult(is_valid=False, errors=[_format_error(item) for item in error.errors()])
    return ValidationResult(is_valid=True, errors=[])


def _location(location: Sequence[Any]) -> str:
    parts = ["$"]
    for item in location:
        parts.append(f"[{item}]" if isinstance(item, int) else f".{item}")
    return "".join(parts)


def _format_error(error: Mapping[str, Any]) -> str:
    """Render a Pydantic error the way the supervisor and its agents already read them."""
    location = tuple(error["loc"])
    kind = error["type"]
    context = error.get("ctx", {})

    if kind == "missing":
        return f"{_location(location[:-1])}: missing required property {str(location[-1])!r}"

    path = _location(location)
    if kind == "extra_forbidden":
        return f"{path}: additional property not allowed"
    if kind == "too_short":
        return f"{path}: expected at least {context.get('min_length')} items, found {context.get('actual_length')}"
    if kind == "string_too_short":
        return f"{path}: expected string length >= {context.get('min_length')}, found {len(error['input'])}"
    return f"{path}: {error['msg']}, found {error['input']!r}"


def load_queue(queue_path: Path, *, lane_slice_ids: Collection[str] = ()) -> dict[str, Any]:
    """The queue at *queue_path*, valid against its schema and the integrity rules.

    *lane_slice_ids* are the slices of open lane attempts, which may be ``in_progress`` beside each
    other (``validate_queue_integrity``, SPEC-014). A caller that reads the queue while lanes may run
    passes them, from the attempt records under the lane root (``lane_recovery.open_slice_ids``);
    without them, at most one slice may be ``in_progress``.
    """
    if not queue_path.exists():
        raise ConfigError(
            f"queue file not found: {queue_path}\n"
            "hint: copy automation/examples/example-slices.json to that path "
            "and edit it for this repository's slices."
        )
    return check_queue(load_json(queue_path), lane_slice_ids=lane_slice_ids)


def check_queue(queue_data: Any, *, lane_slice_ids: Collection[str] = ()) -> dict[str, Any]:
    """*queue_data* if it is valid against the queue schema and the integrity rules, else ``ValueError`` (``load_queue``)."""
    validation = validate_document(queue_data, SliceQueue)
    if not validation.is_valid:
        raise ValueError("Invalid queue file:\n- " + "\n- ".join(validation.errors))

    integrity_errors = validate_queue_integrity(queue_data, lane_slice_ids=lane_slice_ids)
    if integrity_errors:
        raise ValueError("Queue integrity failure:\n- " + "\n- ".join(integrity_errors))

    return queue_data


def load_handoff(handoff_path: Path) -> dict[str, Any]:
    handoff = load_json(handoff_path)
    validation = validate_document(handoff, Handoff)
    if not validation.is_valid:
        raise ValueError("Invalid handoff file:\n- " + "\n- ".join(validation.errors))
    return handoff


def validate_queue_integrity(queue_data: dict[str, Any], *, lane_slice_ids: Collection[str] = ()) -> list[str]:
    """What breaks the queue's integrity rules.

    At most one slice may be ``in_progress``, unless every ``in_progress`` slice is one of
    *lane_slice_ids*: the slices of the lane attempts ``run_lanes`` has open (SPEC-014 "Recovery").
    """
    errors: list[str] = []
    slices = queue_data.get("slices", [])
    slice_ids: list[str] = [slice_record["slice_id"] for slice_record in slices]

    if len(slice_ids) != len(set(slice_ids)):
        errors.append("slice_id values must be unique")

    active = [slice_record["slice_id"] for slice_record in slices if slice_record["status"] == "in_progress"]
    if len(active) > 1 and not set(active) <= set(lane_slice_ids):
        errors.append(
            "at most one slice may be in_progress, unless each is a lane attempt's"
            if lane_slice_ids
            else "at most one slice may be in_progress"
        )

    known_ids = set(slice_ids)
    for slice_record in slices:
        missing = [dep for dep in slice_record["depends_on"] if dep not in known_ids]
        if missing:
            errors.append(f"slice {slice_record['slice_id']!r} depends on unknown slice IDs: {missing}")
        if slice_record["status"] in {"blocked", "deferred"}:
            entry_condition = slice_record.get("entry_condition", "").strip()
            if not entry_condition:
                errors.append(
                    f"slice {slice_record['slice_id']!r} is {slice_record['status']!r} but is missing an explicit entry_condition"
                )
            recommended_unblocker = slice_record.get("recommended_unblocker", "").strip()
            if recommended_unblocker and recommended_unblocker not in known_ids:
                errors.append(f"slice {slice_record['slice_id']!r} recommends unknown unblocker {recommended_unblocker!r}")

    return errors


def find_slice(queue_data: dict[str, Any], slice_id: str) -> Optional[dict[str, Any]]:
    for slice_record in queue_data["slices"]:
        if slice_record["slice_id"] == slice_id:
            return slice_record
    return None


def active_slice(queue_data: dict[str, Any]) -> Optional[dict[str, Any]]:
    for slice_record in queue_data["slices"]:
        if slice_record["status"] == "in_progress":
            return slice_record
    return None


def dependencies_satisfied(slice_record: dict[str, Any], queue_data: dict[str, Any]) -> bool:
    """Whether every slice *slice_record* depends on is ``done``: ``resolver.waiting_on`` names none."""
    return not resolver.waiting_on(queue_data, slice_record["depends_on"])


def slice_is_eligible(slice_record: dict[str, Any], queue_data: dict[str, Any]) -> bool:
    """Whether a slice may run next on its own merits: it is queued and every dependency is done."""
    return slice_record["status"] == "queued" and dependencies_satisfied(slice_record, queue_data)


def eligible_slices(queue_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Every eligible slice, by priority number, the earlier slice in the queue on a tie."""
    candidates = [slice_record for slice_record in queue_data["slices"] if slice_is_eligible(slice_record, queue_data)]
    # sorted is stable, so a tie keeps queue order.
    return sorted(candidates, key=itemgetter("priority"))


def select_next_slice(queue_data: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The queued slice with met dependencies and the lowest priority number; the earlier one on a tie."""
    return next(iter(eligible_slices(queue_data)), None)


def blocked_slice_reports(queue_data: dict[str, Any]) -> list[BlockedSliceReport]:
    reports: list[BlockedSliceReport] = []
    for slice_record in queue_data["slices"]:
        if slice_record["status"] not in {"blocked", "deferred"}:
            continue
        reports.append(
            BlockedSliceReport(
                slice_id=slice_record["slice_id"],
                status=slice_record["status"],
                entry_condition=slice_record.get("entry_condition", "").strip(),
                recommended_unblocker=slice_record.get("recommended_unblocker", "").strip(),
                notes=slice_record.get("notes", "").strip(),
            )
        )
    return reports


def set_slice_status(queue_data: dict[str, Any], slice_id: str, status: str) -> dict[str, Any]:
    updated = json.loads(json.dumps(queue_data))
    for slice_record in updated["slices"]:
        if slice_record["slice_id"] == slice_id:
            slice_record["status"] = status
            return updated
    raise KeyError(f"Unknown slice_id: {slice_id}")


def _git_paths(output: str) -> list[str]:
    """The paths of a ``-z`` listing: NUL-separated and never quoted, whatever their characters."""
    return [normalize_repo_path(path) for path in output.split("\0") if path.strip()]


def git_dirty_paths(repo_root: Path) -> list[str]:
    """Paths changed in the worktree or the index, or untracked and not ignored. Both sides of a rename are listed."""
    commands = [
        ["git", "diff", "--name-only", "--relative", "--no-renames", "-z"],
        ["git", "diff", "--name-only", "--relative", "--no-renames", "-z", "--cached"],
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
    ]
    dirty_paths: list[str] = []

    for command in commands:
        try:
            result = subprocess.run(command, cwd=repo_root, check=True, capture_output=True, text=True)
        except FileNotFoundError as error:
            raise ConfigError(
                f"git executable not found on PATH: {error}\nhint: install Git, or ensure git is on PATH for this process."
            ) from error
        except subprocess.CalledProcessError as error:
            if not (repo_root / ".git").exists():
                raise ConfigError(
                    f"not a Git repository: {repo_root}\n"
                    "hint: run 'git init -b main' in this directory, "
                    "commit the bootstrap, then re-run."
                ) from error
            stderr_text = (error.stderr or "").strip() or "(empty)"
            raise ConfigError(f"git command failed in {repo_root}: {' '.join(command)}\nstderr: {stderr_text}") from error
        dirty_paths.extend(_git_paths(result.stdout))

    return sorted(set(dirty_paths))


def git_head(repo_root: Path) -> str:
    """The commit HEAD is at: the base a slice's own commits are measured from."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"], cwd=repo_root, check=True, capture_output=True, text=True
        )
    except (OSError, subprocess.CalledProcessError) as error:
        stderr_text = (getattr(error, "stderr", "") or "").strip() or str(error)
        raise ConfigError(
            f"cannot read HEAD in {repo_root}: {stderr_text}\nhint: a slice needs a repository with at least one commit."
        ) from error
    return result.stdout.strip()


def git_handoff_commit_parent(repo_root: Path, base_sha: str, handoff: Optional[str], head: str = "HEAD") -> Optional[str]:
    """*head*'s parent, when *head* is a commit after *base_sha* that changed only *handoff*; else None."""
    if not handoff:
        return None
    parent = subprocess.run(["git", "rev-parse", "--verify", "-q", f"{head}^"], cwd=repo_root, capture_output=True, text=True)
    if parent.returncode != 0:
        return None
    parent_sha = parent.stdout.strip()
    descends = subprocess.run(
        ["git", "merge-base", "--is-ancestor", base_sha, parent_sha],
        cwd=repo_root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    changed = subprocess.run(
        ["git", "diff", "--name-only", "--relative", "--no-renames", "-z", parent_sha, head],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if descends.returncode != 0 or changed.returncode != 0:
        return None
    paths = set(_git_paths(changed.stdout))
    return parent_sha if paths == {normalize_repo_path(handoff)} else None


def git_committed_paths(repo_root: Path, base_sha: str) -> list[str]:
    """Paths the commits made since *base_sha* changed: what a slice committed, not only what it left dirty.

    The runner prompt asks the runner to commit, so the working tree alone hides a slice's changes. Both
    sides of a rename are listed. Refuses when HEAD no longer descends from *base_sha* (a reset or a
    rewrite), because the supervisor can then no longer tell which changes are the slice's.
    """
    ancestry = subprocess.run(
        ["git", "merge-base", "--is-ancestor", base_sha, "HEAD"], cwd=repo_root, capture_output=True, text=True
    )
    if ancestry.returncode != 0:
        detail = ancestry.stderr.strip() or "it is not an ancestor"
        raise ConfigError(f"HEAD no longer descends from the commit the slice started at ({base_sha}): {detail}")
    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", "--relative", "--no-renames", "-z", base_sha, "HEAD"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as error:
        raise ConfigError(f"cannot list the slice's commits since {base_sha}: {(error.stderr or '').strip()}") from error
    return sorted(set(_git_paths(result.stdout)))


def normalize_repo_path(path: str) -> str:
    """*path* as every path rule reads it: ``resolver.normalize``."""
    return resolver.normalize(path)


def path_matches_prefix(path: str, prefix: str) -> bool:
    """Whether *path* is *prefix* or under it, exactly as written: ``resolver.in_allowed`` with one prefix."""
    return resolver.in_allowed((prefix,), path)


def out_of_scope_paths(
    dirty_paths: list[str], allowed_paths: list[str], supervisor_owned_paths: list[str], handoff: Optional[str] = None
) -> list[str]:
    """Paths outside the slice's allowed paths and the supervisor's own. The run's *handoff* is never
    out of scope, wherever its directory is.

    Both lists are read as allowed paths are (``resolver.in_allowed``): exactly, so a supervisor-owned
    ``a/**`` here is the literal prefix ``a/**``, unlike ``scope_violations``' ownership.
    """
    own_handoff = normalize_repo_path(handoff) if handoff else None
    unexpected = {
        path
        for path in dirty_paths
        if normalize_repo_path(path) != own_handoff
        and not resolver.in_allowed(supervisor_owned_paths, path)
        and not resolver.in_allowed(allowed_paths, path)
    }
    return sorted(unexpected)


def owned_entry_prefix(entry: str) -> str:
    """A supervisor-owned entry as the prefix ``path_matches_prefix`` matches (``a/``, ``a/**``, ``a/*`` and ``a`` alike).

    ``a/*`` owns all of ``a`` here, more than its glob says, so a scope check never owns less than
    the runner profile's ``Edit(a/*)`` deny rule does. The queue schema refuses an entry that comes
    out as ``.``, the whole repository (``automation.schemas.models.owned_entry_prefix``, this rule).
    """
    return models.owned_entry_prefix(entry)


def _resolved_repo_path(path: str) -> str:
    """*path* as ``normalize_repo_path`` gives it, with ``..`` steps resolved, so ``docs/../a`` is ``a``."""
    normalized = normalize_repo_path(path)
    return posixpath.normpath(normalized) if normalized else normalized


def scope_violations(
    changed_paths: Collection[str],
    allowed_paths: Collection[str],
    supervisor_owned_paths: Collection[str],
    handoff: Optional[str],
    supervisor_writes: Collection[str] = (),
) -> list[str]:
    """The paths a run changed that it may not: outside its allowed paths, or supervisor-owned.

    A supervisor-owned path is a file no slice may change (the settings reference), so a path under
    one is out of scope even inside the slice's allowed paths, and wherever it is: under the entry
    that holds the handoff or any other. There are two exceptions. The run's own *handoff* may be
    written wherever it is. *supervisor_writes* are the paths the supervisor itself wrote in this
    worktree during the run and found as it wrote them: ``run_next``'s queue file, which a claim
    rewrites. The supervisor never commits, so a caller passes them for uncommitted paths only.

    Ownership ignores case and ``..`` steps (``resolver.in_owned``), so ``Automation/Queue/x`` and
    ``docs/../automation/queue/x`` are still the supervisor's, and a path that leaves the repository is
    out of scope. Git never reports such paths; a handoff's own lists may. Allowed paths are read
    exactly, against the resolved path (``resolver.in_allowed``).
    """
    own_handoff = normalize_repo_path(handoff) if handoff else None
    written = {normalize_repo_path(path).casefold() for path in supervisor_writes}
    violations: set[str] = set()
    for path in changed_paths:
        normalized = normalize_repo_path(path)
        if normalized == own_handoff:
            continue
        if resolver.in_owned(supervisor_owned_paths, path):
            if normalized.casefold() not in written:
                violations.add(normalized)
            continue
        resolved = _resolved_repo_path(normalized)
        outside = resolved == ".." or resolved.startswith(("../", "/"))
        if outside or not resolver.in_allowed(allowed_paths, resolved):
            violations.add(normalized)
    return sorted(violations)


def owned_digests(root: Path, paths: Collection[str], supervisor_owned_paths: Collection[str]) -> dict[str, Optional[str]]:
    """The SHA-256 of each of *paths* under a supervisor-owned path, in the worktree at *root*; None for one that isn't a file.

    ``introduced_paths`` compares names, so an owned path already dirty before a run, such as a
    queue file an earlier slice's verdict left uncommitted, would hide a runner's edit to it. The
    supervisor takes these digests before the runner starts and again after, and judges a path
    whose digest changed as changed by the run. A path is supervisor-owned here exactly when the scope
    gate calls it so (``resolver.in_owned``).
    """
    digests: dict[str, Optional[str]] = {}
    for path in paths:
        if not resolver.in_owned(supervisor_owned_paths, path):
            continue
        normalized = normalize_repo_path(path)
        target = root / normalized
        try:
            digests[normalized] = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
        except OSError:
            digests[normalized] = None
    return digests


def changed_owned_paths(before: Mapping[str, Optional[str]], after: Mapping[str, Optional[str]]) -> list[str]:
    """The paths whose ``owned_digests`` differ between *before* and *after*."""
    return sorted(path for path, digest in before.items() if after.get(path) != digest)


@dataclass(frozen=True)
class QueueEdits:
    """What changed in the queue file while a slice ran, other than by the supervisor's own writes.

    ``protected`` are changes the slice's verdict depends on, which fail it; ``notes`` are the
    others, which the decision report records. ``resets`` are the changes, noted or protected, that
    change what the run could start next (``run_resets``): they stop the run, and the next run reads
    the edited queue. A note that resets nothing lets the run go on (owner decision on #323).
    """

    notes: tuple[str, ...] = ()
    protected: tuple[str, ...] = ()
    resets: tuple[str, ...] = ()

    def report(self) -> dict[str, list[str]]:
        return {"notes": list(self.notes), "protected": list(self.protected)}


QueueChange = tuple[Optional[Mapping[str, Any]], Optional[Mapping[str, Any]]]


def review_queue_edits(changes: Sequence[QueueChange], slice_id: str) -> QueueEdits:
    """Sort the changes someone else made to the queue file while *slice_id* ran into protected ones and notes.

    Each change is the queue as the supervisor last saw it and the queue as it then found it; None is
    a file that wasn't valid JSON. Protected, because the slice's verdict or this run depends on them:

    - the queue's ``version`` and ``policy``, which hold the owned paths, the agent command and the
      run's limits;
    - the running slice's own entry, which must stay exactly what the claim wrote: its contract and its status;
    - the status of each slice it depends on;
    - a file that isn't a valid JSON queue.

    Any other change, to another slice's entry or a slice added or removed, is a note. A note can't
    change this slice's verdict, which is judged against the policy and the entry as the claim wrote
    them. ``resets`` are the changes that would steer the rest of the run (``run_resets``), which
    ``stop_for_queue_edits`` stops.
    """
    notes: list[str] = []
    protected: list[str] = []
    for before, after in changes:
        if not isinstance(before, Mapping) or not isinstance(after, Mapping):
            protected.append("the queue file wasn't a valid JSON queue")
            continue
        for key in ("version", "policy"):
            if before.get(key) != after.get(key):
                protected.append(f"the queue's {key}")
        entries_before = _entries(before)
        entries_after = _entries(after)
        running = entries_before.get(slice_id)
        if running is not None and entries_after.get(slice_id) != running:
            protected.append(f"slice {slice_id}'s entry, which the claim wrote")
        for dependency in (running or {}).get("depends_on", []):
            was, now = entries_before.get(dependency, {}), entries_after.get(dependency, {})
            if was.get("status") != now.get("status"):
                protected.append(f"the status of slice {dependency}, which slice {slice_id} depends on")
        others = (set(entries_before) | set(entries_after)) - {slice_id}
        added = sorted(other for other in others if other not in entries_before)
        removed = sorted(other for other in others if other not in entries_after)
        changed = sorted(
            other
            for other in others
            if other in entries_before and other in entries_after and entries_before[other] != entries_after[other]
        )
        notes += [f"slice {other} added" for other in added]
        notes += [f"slice {other} removed" for other in removed]
        notes += [f"slice {other} changed" for other in changed]
        # The queue's order breaks ties between slices of one priority, so a new order is a change too.
        kept = [slice_id for slice_id in entries_before if slice_id in entries_after]
        if kept != [slice_id for slice_id in entries_after if slice_id in entries_before]:
            notes.append("the slices' order changed")
    return QueueEdits(tuple(dict.fromkeys(notes)), tuple(dict.fromkeys(protected)), run_resets(changes))


# The statuses of the slices a run may still start: queued ones, and in-progress ones, which a lane holds
# or which stop the run (an in-progress slice the queue gains is one more lane in flight to admission).
_RUN_STATUSES = frozenset({"queued", "in_progress"})


def run_resets(changes: Sequence[QueueChange]) -> tuple[str, ...]:
    """The changes someone else made to the queue file that change what the run could start next, each listed once.

    A run selects and admits slices from the queue as it reads it, so it must not go on from a queue
    a runner could have changed to steer it: a runner can make any edit a person can, and no worker
    may chain work (AGENTS.md). Such a change resets the run: nothing more starts in it, and the next
    run reads the edited queue fresh. Owner decision on #323 (2026-11-30). A change resets the run when it:

    - changes, adds or removes a slice the run could still select or that holds a lane: one that is
      queued or in progress before or after the change, the running slice included;
    - changes, adds or removes a slice that such a slice depends on, by its entry before or after the change;
    - changes the queue's ``version`` or ``policy``;
    - adds or removes any slice, or changes the slices' order: order breaks ties between slices of
      one priority, and a slice's place decides which earlier handoff the next prompt quotes;
    - leaves no valid queue: not JSON, or not valid against the schema or the integrity rules, which
      the run's next read would refuse.

    Any other change, such as a note on a done slice no queued one depends on, can't change which slice
    starts next or how it is judged, so the run goes on past it.
    """
    resets: list[str] = []
    for before, after in changes:
        if not isinstance(before, Mapping) or not isinstance(after, Mapping):
            resets.append("the queue file wasn't a valid JSON queue")
            continue
        resets += [f"the queue's {key}" for key in ("version", "policy") if before.get(key) != after.get(key)]
        entries_before, entries_after = _entries(before), _entries(after)
        live = {
            slice_id
            for entries in (entries_before, entries_after)
            for slice_id, item in entries.items()
            if item.get("status") in _RUN_STATUSES
        }
        needed = live | {
            dependency
            for entries in (entries_before, entries_after)
            for slice_id in live
            for dependency in _dependencies(entries.get(slice_id))
        }
        for slice_id in sorted(needed):
            was, now = entries_before.get(slice_id), entries_after.get(slice_id)
            if was != now:
                resets.append(f"slice {slice_id} {'added' if was is None else 'removed' if now is None else 'changed'}")
        # Any slice added or removed: the next slice's prompt quotes the handoff of the slice before it in the queue
        # (build_context.find_previous_handoff), so even a done slice's place in the queue steers what a runner reads.
        for slice_id in sorted((set(entries_before) ^ set(entries_after)) - needed):
            resets.append(f"slice {slice_id} {'added' if slice_id in entries_after else 'removed'}")
        kept = [slice_id for slice_id in _slice_ids(before) if slice_id in entries_after]
        if kept != [slice_id for slice_id in _slice_ids(after) if slice_id in entries_before]:
            resets.append("the slices' order changed")
        if not _valid_queue(after):
            resets.append("the queue file isn't a valid queue")
    return tuple(dict.fromkeys(resets))


def _dependencies(entry: Optional[Mapping[str, Any]]) -> list[str]:
    depends_on = (entry or {}).get("depends_on", [])
    return [item for item in depends_on if isinstance(item, str)] if isinstance(depends_on, list) else []


def _slice_ids(queue: Mapping[str, Any]) -> list[Any]:
    slices = queue.get("slices")
    return [item.get("slice_id") for item in slices if isinstance(item, Mapping)] if isinstance(slices, list) else []


def _valid_queue(queue: Mapping[str, Any]) -> bool:
    """Whether *queue* passes the schema and the integrity rules, with any number of slices in progress.

    How many may be in progress depends on the lanes in flight, which this pure check can't see; a
    change to an in-progress slice resets the run anyway.
    """
    if not validate_document(queue, SliceQueue).is_valid:
        return False
    in_progress = [item["slice_id"] for item in queue["slices"] if item["status"] == "in_progress"]
    return not validate_queue_integrity(dict(queue), lane_slice_ids=in_progress)


def restore_protected(current: Optional[Mapping[str, Any]], baseline: Mapping[str, Any], slice_id: str) -> dict[str, Any]:
    """*current* with what ``review_queue_edits`` protects for *slice_id* put back as it was in *baseline*.

    A protected change fails the slice, and isn't left for the next run to read: the version, the
    policy, the slice's own entry and its dependencies' statuses come back from *baseline*, the queue
    as the claim left it. Every other change in *current* is kept. A *current* that isn't a JSON
    object is replaced by *baseline*.
    """
    if not isinstance(current, Mapping):
        return dict(baseline)
    restored: dict[str, Any] = {**current, "version": baseline.get("version"), "policy": baseline.get("policy")}
    before = _entries(baseline)
    running = before.get(slice_id)
    dependencies = set((running or {}).get("depends_on", []))
    slices: list[Any] = []
    for item in current.get("slices", []) if isinstance(current.get("slices"), list) else []:
        item_id = item.get("slice_id") if isinstance(item, Mapping) else None
        if item_id == slice_id and running is not None:
            continue  # put back below, where it was
        if item_id in dependencies and item_id in before:
            item = {**item, "status": before[item_id].get("status")}
        slices.append(item)
    if running is not None:
        order = [entry.get("slice_id") for entry in baseline.get("slices", []) if isinstance(entry, Mapping)]
        position = sum(
            1 for item in slices if isinstance(item, Mapping) and item.get("slice_id") in order[: order.index(slice_id)]
        )
        slices.insert(position, dict(running))
    restored["slices"] = slices
    return restored


def _entries(queue: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    slices = queue.get("slices")
    if not isinstance(slices, list):
        return {}
    return {item["slice_id"]: item for item in slices if isinstance(item, Mapping) and isinstance(item.get("slice_id"), str)}


def stop_for_queue_edits(decision: CompletionDecision, edits: QueueEdits, slice_id: str) -> CompletionDecision:
    """*decision*, but stopping for review where it would go on, when a change while the slice ran resets the run.

    The next slice would be chosen from a queue someone else changed to alter what the run starts,
    which a runner could have done, so a person looks first and the next run reads the edited queue
    (``run_resets``). A note that resets nothing leaves *decision* as it is, so the run goes on (owner
    decision on #323, 2026-11-30). The verdict itself is unchanged either way.
    """
    if not edits.resets or not decision.should_continue:
        return decision
    return replace(
        decision,
        decision="stop_for_review",
        should_continue=False,
        next_slice_id=None,
        stop_reason=(
            f"The queue file was changed outside the supervisor while slice {slice_id} ran ("
            + "; ".join(edits.resets)
            + "), which changes what this run could start next; stop for human review before the run goes on, "
            "and the next run reads the edited queue."
        ),
    )


def introduced_paths(before_paths: list[str], after_paths: list[str]) -> list[str]:
    before = {normalize_repo_path(path) for path in before_paths}
    after = {normalize_repo_path(path) for path in after_paths}
    return sorted(after - before)


def count_paths_within_scope(dirty_paths: list[str], allowed_paths: list[str], supervisor_owned_paths: list[str]) -> int:
    count = 0
    for path in dirty_paths:
        if any(path_matches_prefix(path, prefix) for prefix in supervisor_owned_paths):
            continue
        if any(path_matches_prefix(path, prefix) for prefix in allowed_paths):
            count += 1
    return count


def normalize_paths(paths: list[str]) -> list[str]:
    return sorted({normalize_repo_path(path) for path in paths if path.strip()})


def required_validation_failures(
    required_validations: list[str], validations_passed: list[str], validations_failed: list[str]
) -> list[str]:
    passed = set(validations_passed)
    failed = set(validations_failed)
    missing: list[str] = []
    for command in required_validations:
        if command in failed or command not in passed:
            missing.append(command)
    return missing


def classify_validation_ownership(command: str) -> ValidationOwnership:
    normalized = command.strip()
    if normalized in SUPERVISOR_VALIDATION_REPLAY_COMMANDS:
        return ValidationOwnership(
            command=normalized,
            tier="supervisor_replayable",
            reason="The supervisor replays this exact allowlisted command before continuation.",
        )

    for prefix, reason in NEVER_SUPERVISOR_OWNED_VALIDATION_PREFIX_REASONS:
        if normalized.startswith(prefix):
            return ValidationOwnership(command=normalized, tier="never_supervisor_owned", reason=reason)

    for prefix, reason in RUN_REPORT_ONLY_VALIDATION_PREFIX_REASONS:
        if normalized.startswith(prefix):
            return ValidationOwnership(command=normalized, tier="run_report_only", reason=reason)

    return ValidationOwnership(
        command=normalized,
        tier="run_report_only",
        reason="This command is currently run-reported only and not replayed by the supervisor.",
    )


def classify_validation_ownerships(commands: list[str]) -> list[ValidationOwnership]:
    classifications: list[ValidationOwnership] = []
    seen_commands: set[str] = set()
    for command in commands:
        normalized = command.strip()
        if not normalized or normalized in seen_commands:
            continue
        seen_commands.add(normalized)
        classifications.append(classify_validation_ownership(normalized))
    return classifications


def supervisor_replayable_validations(required_validations: list[str]) -> list[str]:
    replayable: list[str] = []
    for command in required_validations:
        if command not in SUPERVISOR_VALIDATION_REPLAY_COMMANDS:
            continue
        if command in replayable:
            continue
        replayable.append(command)
    return replayable


def replay_argv(command: str, base_sha: str = "") -> list[str]:
    """The argv the supervisor runs for an allowlisted validation.

    With *base_sha*, ``git diff --check`` compares that commit with the working tree, so it checks
    what the slice committed as well as what it left uncommitted. Without it, it checks only the
    unstaged diff, which is empty once the runner has committed.
    """
    argv = list(SUPERVISOR_VALIDATION_REPLAY_COMMANDS[command])
    if command == "git diff --check" and base_sha:
        argv.append(base_sha)
    return argv


def default_validation_replay_runner(repo_root: Path, argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=repo_root, check=False, capture_output=True, text=True)


def replay_validation_commands(
    repo_root: Path,
    required_validations: list[str],
    validations_passed: list[str],
    runner: Optional[Callable[[Path, list[str]], subprocess.CompletedProcess[str]]] = None,
    base_sha: str = "",
) -> list[ValidationReplayResult]:
    execute = runner or default_validation_replay_runner
    passed = set(validations_passed)
    results: list[ValidationReplayResult] = []

    for command in supervisor_replayable_validations(required_validations):
        if command not in passed:
            continue
        argv = replay_argv(command, base_sha)
        try:
            result = execute(repo_root, argv)
        except OSError as error:
            results.append(
                ValidationReplayResult(
                    command=command, success=False, exit_code=None, reason=f"Supervisor replay could not execute: {error}"
                )
            )
            continue

        if result.returncode == 0:
            results.append(ValidationReplayResult(command=command, success=True, exit_code=0, reason="Supervisor replay passed."))
            continue

        results.append(
            ValidationReplayResult(
                command=command,
                success=False,
                exit_code=result.returncode,
                reason=f"Supervisor replay exited with code {result.returncode}.",
            )
        )

    return results


def validation_replay_failures(replay_results: list[ValidationReplayResult]) -> list[str]:
    failures: list[str] = []
    for replay in replay_results:
        if replay.success:
            continue
        failures.append(replay.command)
    return sorted(set(failures))


def next_slice_eligibility(
    queue_data: dict[str, Any], current_slice_id: str, recommended_next_slice: str, completed_autonomous_runs: int, run_limit: int
) -> CompletionDecision:
    queue_if_current_done = set_slice_status(queue_data, current_slice_id, "done")
    highest_priority_next = select_next_slice(queue_if_current_done)
    normalized_recommendation = recommended_next_slice.strip()

    if completed_autonomous_runs >= run_limit:
        return CompletionDecision(
            queue_status="done",
            decision="stop_for_review",
            should_continue=False,
            stop_reason="Consecutive autonomous run limit reached; stop for human review.",
            next_slice_id=None,
            recommended_next_slice=normalized_recommendation,
            required_validation_failures=[],
            dirty_paths_outside_scope=[],
            files_touched_outside_scope=[],
            changed_file_count=0,
            missing_manual_proofs=[],
            missing_proof_level=False,
        )

    if normalized_recommendation:
        if normalized_recommendation == current_slice_id:
            return CompletionDecision(
                queue_status="done",
                decision="stop_for_review",
                should_continue=False,
                stop_reason="The handoff recommended the current slice again instead of a queued successor.",
                next_slice_id=None,
                recommended_next_slice=normalized_recommendation,
                required_validation_failures=[],
                dirty_paths_outside_scope=[],
                files_touched_outside_scope=[],
                changed_file_count=0,
            )

        recommended_record = find_slice(queue_if_current_done, normalized_recommendation)
        if recommended_record is None:
            return CompletionDecision(
                queue_status="done",
                decision="stop_for_review",
                should_continue=False,
                stop_reason=("The handoff recommended a next slice that is not present in automation/queue/slices.json."),
                next_slice_id=None,
                recommended_next_slice=normalized_recommendation,
                required_validation_failures=[],
                dirty_paths_outside_scope=[],
                files_touched_outside_scope=[],
                changed_file_count=0,
            )

        if recommended_record["status"] != "queued":
            return CompletionDecision(
                queue_status="done",
                decision="stop_for_review",
                should_continue=False,
                stop_reason=(
                    f"The handoff recommended slice {normalized_recommendation!r}, "
                    f"but its queue status is {recommended_record['status']!r} instead of 'queued'."
                ),
                next_slice_id=None,
                recommended_next_slice=normalized_recommendation,
                required_validation_failures=[],
                dirty_paths_outside_scope=[],
                files_touched_outside_scope=[],
                changed_file_count=0,
            )

        if not dependencies_satisfied(recommended_record, queue_if_current_done):
            return CompletionDecision(
                queue_status="done",
                decision="stop_for_review",
                should_continue=False,
                stop_reason=(
                    f"The handoff recommended slice {normalized_recommendation!r}, but its dependencies are not yet satisfied."
                ),
                next_slice_id=None,
                recommended_next_slice=normalized_recommendation,
                required_validation_failures=[],
                dirty_paths_outside_scope=[],
                files_touched_outside_scope=[],
                changed_file_count=0,
            )

        if highest_priority_next is None:
            return CompletionDecision(
                queue_status="done",
                decision="stop_for_review",
                should_continue=False,
                stop_reason=(
                    f"The handoff recommended slice {normalized_recommendation!r}, "
                    "but there is no eligible queued next slice after marking the current one done."
                ),
                next_slice_id=None,
                recommended_next_slice=normalized_recommendation,
                required_validation_failures=[],
                dirty_paths_outside_scope=[],
                files_touched_outside_scope=[],
                changed_file_count=0,
            )

        if highest_priority_next["slice_id"] != normalized_recommendation:
            return CompletionDecision(
                queue_status="done",
                decision="stop_for_review",
                should_continue=False,
                stop_reason=(
                    f"The handoff recommended slice {normalized_recommendation!r}, but the "
                    f"highest-priority eligible queued slice is {highest_priority_next['slice_id']!r}."
                ),
                next_slice_id=None,
                recommended_next_slice=normalized_recommendation,
                required_validation_failures=[],
                dirty_paths_outside_scope=[],
                files_touched_outside_scope=[],
                changed_file_count=0,
            )

        return CompletionDecision(
            queue_status="done",
            decision="continue",
            should_continue=True,
            stop_reason="Continuation allowed into the recommended eligible next slice.",
            next_slice_id=normalized_recommendation,
            recommended_next_slice=normalized_recommendation,
            required_validation_failures=[],
            dirty_paths_outside_scope=[],
            files_touched_outside_scope=[],
            changed_file_count=0,
            missing_manual_proofs=[],
            missing_proof_level=False,
        )

    if highest_priority_next is None:
        return CompletionDecision(
            queue_status="done",
            decision="stop",
            should_continue=False,
            stop_reason="No eligible queued next slice remains after the current slice completed.",
            next_slice_id=None,
            recommended_next_slice="",
            required_validation_failures=[],
            dirty_paths_outside_scope=[],
            files_touched_outside_scope=[],
            changed_file_count=0,
            missing_manual_proofs=[],
            missing_proof_level=False,
        )

    return CompletionDecision(
        queue_status="done",
        decision="continue",
        should_continue=True,
        stop_reason="Continuation allowed into the highest-priority eligible queued slice.",
        next_slice_id=highest_priority_next["slice_id"],
        recommended_next_slice="",
        required_validation_failures=[],
        dirty_paths_outside_scope=[],
        files_touched_outside_scope=[],
        changed_file_count=0,
    )


def latest_handoff_for_slice(handoff_dir: Path, slice_id: str) -> Optional[dict[str, Any]]:
    matches: list[tuple[str, dict[str, Any]]] = []
    for candidate in sorted(handoff_dir.glob("*.json")):
        try:
            payload = load_handoff(candidate)
        except (ValueError, ConfigError, OSError):
            # load_json raises ConfigError for invalid JSON. A file that can't be read is skipped, so one bad
            # handoff can't stop every later run before it claims a slice.
            payload = load_legacy_handoff_for_context(candidate)
            if payload is None:
                continue
        if payload["slice_id"] != slice_id:
            continue

        matches.append((f"{payload.get('timestamp', '')}:{candidate.name}", payload))

    # The latest key wins; of equal keys (a timestamp with a colon can make two), max keeps the first.
    latest = max(matches, key=lambda match: match[0], default=None)
    return latest[1] if latest else None


def load_legacy_handoff_for_context(handoff_path: Path) -> Optional[dict[str, Any]]:
    try:
        payload = load_json(handoff_path)
    except (OSError, ConfigError):
        return None

    if not isinstance(payload, dict):
        return None

    required_legacy_keys = {
        "slice_id",
        "status",
        "summary",
        "files_touched",
        "validations_passed",
        "validations_failed",
        "recommended_next_slice",
        "recommended_next_reason",
        "timestamp",
    }
    if not required_legacy_keys.issubset(payload):
        return None
    if "residual_risks" not in payload and "risks" not in payload:
        return None

    return payload


def make_handoff_filename(slice_id: str, timestamp_token: str) -> str:
    safe_slice_id = "".join(character if character.isalnum() or character in {"-", "_"} else "-" for character in slice_id)
    return f"{timestamp_token}-{safe_slice_id}.json"


def evaluate_completion(
    queue_data: dict[str, Any],
    slice_record: dict[str, Any],
    handoff: dict[str, Any],
    dirty_paths_before_run: list[str],
    dirty_paths_after_run: list[str],
    completed_autonomous_runs: int,
    run_limit: int,
    validation_replays: Optional[list[ValidationReplayResult]] = None,
    post_run_commit_sha: str = "",
    committed_paths: Optional[list[str]] = None,
    handoff_path: Optional[str] = None,
    handoff_commit_parent: Optional[str] = None,
    *,
    proof_facts: Optional[ProofFacts] = None,
    supervisor_writes: Collection[str] = (),
) -> CompletionDecision:
    """Judge a finished run: the first gate that fails decides, and a run that passes them all
    goes to the queue rules (``next_slice_eligibility``).

    *proof_facts* are the proof files ``observe_proof_files`` saw. With them this is a pure
    function of its arguments; without them, the proof gate looks under the current directory.
    *supervisor_writes* are the supervisor-owned paths the supervisor itself wrote in this worktree
    during the run, and found as it wrote them (``scope_violations``); none by default.
    """
    validation_replays = validation_replays or []
    supervisor_owned_paths = queue_data["policy"]["supervisor_owned_paths"]
    allowed_paths = slice_record["allowed_paths"]
    # What the run changed, as the supervisor sees it: paths it left dirty, plus paths its commits
    # changed (``git_committed_paths``), which the working tree no longer shows.
    left_dirty = introduced_paths(dirty_paths_before_run, dirty_paths_after_run)
    committed = normalize_paths(committed_paths or [])
    introduced_dirty_paths = sorted(set(left_dirty) | set(committed))
    validation_failures = sorted(
        set(
            required_validation_failures(
                slice_record["required_validations"], handoff["validations_passed"], handoff["validations_failed"]
            )
            + validation_replay_failures(validation_replays)
        )
    )
    # A supervisor-owned path is out of scope wherever it is, apart from the handoff, and apart from
    # what the supervisor wrote itself, which it never commits.
    unexpected_dirty_paths = sorted(
        set(scope_violations(left_dirty, allowed_paths, supervisor_owned_paths, handoff_path, supervisor_writes))
        | set(scope_violations(committed, allowed_paths, supervisor_owned_paths, handoff_path))
    )
    files_touched = normalize_paths(handoff["files_touched"])
    files_touched_outside_scope = scope_violations(
        files_touched, allowed_paths, supervisor_owned_paths, handoff_path, supervisor_writes
    )
    # Claiming the slice rewrote the queue, so a runner that reports everything `git status` shows
    # outside its scope also reports the supervisor's own writes. Judge the report by the same scope
    # rule as files_touched.
    # A runner may also honestly report an owned path that was dirty before it started and that it
    # didn't change: the caller removes from *dirty_paths_before_run* the owned paths that changed.
    reported_paths = normalize_paths(handoff["dirty_paths_outside_scope"])
    already_dirty = [*supervisor_writes, *normalize_paths(dirty_paths_before_run)]
    reported_out_of_scope = scope_violations(reported_paths, allowed_paths, supervisor_owned_paths, handoff_path, already_dirty)
    changed_file_count = max(
        count_paths_within_scope(introduced_dirty_paths, allowed_paths, supervisor_owned_paths),
        len(set(files_touched)),
    )

    if handoff["status"] == "blocked":
        return CompletionDecision(
            queue_status="blocked",
            decision="stop_blocked",
            should_continue=False,
            stop_reason="Slice reported blocked status.",
            next_slice_id=None,
            recommended_next_slice=handoff["recommended_next_slice"].strip(),
            required_validation_failures=validation_failures,
            dirty_paths_outside_scope=unexpected_dirty_paths or reported_out_of_scope,
            files_touched_outside_scope=files_touched_outside_scope,
            changed_file_count=changed_file_count,
            supervisor_validation_replays=validation_replays,
            missing_manual_proofs=[],
            missing_proof_level=False,
        )

    if handoff["status"] == "failed":
        return CompletionDecision(
            queue_status="failed",
            decision="stop_failed",
            should_continue=False,
            stop_reason="Slice reported failed status.",
            next_slice_id=None,
            recommended_next_slice=handoff["recommended_next_slice"].strip(),
            required_validation_failures=validation_failures,
            dirty_paths_outside_scope=unexpected_dirty_paths or reported_out_of_scope,
            files_touched_outside_scope=files_touched_outside_scope,
            changed_file_count=changed_file_count,
            supervisor_validation_replays=validation_replays,
            missing_manual_proofs=[],
            missing_proof_level=False,
        )

    if validation_failures:
        return CompletionDecision(
            queue_status="failed",
            decision="stop_failed",
            should_continue=False,
            stop_reason="Required validations were missing, failed, or did not pass supervisor replay.",
            next_slice_id=None,
            recommended_next_slice=handoff["recommended_next_slice"].strip(),
            required_validation_failures=validation_failures,
            dirty_paths_outside_scope=unexpected_dirty_paths or reported_out_of_scope,
            files_touched_outside_scope=files_touched_outside_scope,
            changed_file_count=changed_file_count,
            supervisor_validation_replays=validation_replays,
            missing_manual_proofs=[],
            missing_proof_level=False,
        )

    if unexpected_dirty_paths or reported_out_of_scope or files_touched_outside_scope:
        return CompletionDecision(
            queue_status="failed",
            decision="stop_failed",
            should_continue=False,
            stop_reason="Files changed outside the slice's allowed_paths were detected.",
            next_slice_id=None,
            recommended_next_slice=handoff["recommended_next_slice"].strip(),
            required_validation_failures=validation_failures,
            dirty_paths_outside_scope=sorted(set(unexpected_dirty_paths + reported_out_of_scope)),
            files_touched_outside_scope=files_touched_outside_scope,
            changed_file_count=changed_file_count,
            supervisor_validation_replays=validation_replays,
            missing_manual_proofs=[],
            missing_proof_level=False,
        )

    if changed_file_count > slice_record["max_files_changed"]:
        return CompletionDecision(
            queue_status="failed",
            decision="stop_failed",
            should_continue=False,
            stop_reason=(f"Slice exceeded max_files_changed ({changed_file_count} > {slice_record['max_files_changed']})."),
            next_slice_id=None,
            recommended_next_slice=handoff["recommended_next_slice"].strip(),
            required_validation_failures=validation_failures,
            dirty_paths_outside_scope=[],
            files_touched_outside_scope=[],
            changed_file_count=changed_file_count,
            supervisor_validation_replays=validation_replays,
            missing_manual_proofs=[],
            missing_proof_level=False,
        )

    if handoff["status"] == "done":
        if proof_facts is None:
            missing_proofs, missing_level = verify_manual_proofs(
                slice_record, handoff, post_run_commit_sha, handoff_commit_parent
            )
        else:
            missing_proofs, missing_level = check_manual_proofs(
                slice_record, handoff, post_run_commit_sha, handoff_commit_parent, proof_facts
            )
        if missing_proofs or missing_level:
            return CompletionDecision(
                queue_status="failed",
                decision="stop_failed",
                should_continue=False,
                stop_reason="Slice reported done, but required manual proof or proof level was missing.",
                next_slice_id=None,
                recommended_next_slice=handoff["recommended_next_slice"].strip(),
                required_validation_failures=validation_failures,
                dirty_paths_outside_scope=sorted(set(unexpected_dirty_paths + reported_out_of_scope)),
                files_touched_outside_scope=files_touched_outside_scope,
                changed_file_count=changed_file_count,
                supervisor_validation_replays=validation_replays,
                missing_manual_proofs=missing_proofs,
                missing_proof_level=missing_level,
            )

    next_decision = next_slice_eligibility(
        queue_data=queue_data,
        current_slice_id=slice_record["slice_id"],
        recommended_next_slice=handoff["recommended_next_slice"],
        completed_autonomous_runs=completed_autonomous_runs,
        run_limit=run_limit,
    )
    next_decision.required_validation_failures = []
    next_decision.dirty_paths_outside_scope = []
    next_decision.files_touched_outside_scope = []
    next_decision.changed_file_count = changed_file_count
    next_decision.supervisor_validation_replays = validation_replays
    next_decision.missing_manual_proofs = []
    next_decision.missing_proof_level = False
    return next_decision
