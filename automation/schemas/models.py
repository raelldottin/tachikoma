"""Canonical contract models for the supervisor queue and the agent handoff.

These Pydantic models are the *single source of truth*. The JSON Schema files next to
this module are generated from them by ``automation/schemas/generate.py``; they are
checked in only so non-Python consumers (editors, other languages, CI linters) can read
the contract without importing this package. ``make schemas-check`` — and
``automation/tests/test_schema_generation.py`` — fail if the checked-in files drift.

Validation happens at the door: ``policy.load_queue`` and ``policy.load_handoff`` parse
raw JSON through these models and then hand the *original* dictionaries to the rest of
the harness, which stays dict-based.
"""

from __future__ import annotations

import os
import posixpath
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from automation.ontology import resolver


def _without_logfire_plugin() -> None:
    """Keep pydantic from importing Logfire just because it is installed (SPEC-006 UD-1).

    Logfire registers a pydantic plugin, and pydantic loads every installed plugin the first time
    a model is built, so an installed telemetry extra would import the SDK on every run, with
    telemetry off. The plugin is switched off only while pydantic loads its plugins, which it does
    once per process, and the environment is restored, so no agent or child process inherits it.
    """
    key = "PYDANTIC_DISABLE_PLUGINS"
    previous = os.environ.get(key)
    if previous in ("__all__", "1", "true"):
        return
    os.environ[key] = ",".join(filter(None, (previous, "logfire-plugin")))
    try:

        class _LoadsPluginsOnce(BaseModel):
            pass

    finally:
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous


_without_logfire_plugin()

SliceStatus = Literal["queued", "in_progress", "blocked", "deferred", "done", "failed"]
HandoffStatus = Literal["done", "blocked", "failed"]
RepoCleanStatus = Literal["clean", "dirty", "unknown"]
GitMirrorStatus = Literal["mirrored", "not-mirrored", "not-relevant", "not-checked"]
ProofLevel = Literal[
    "doc-only",
    "domain-tested",
    "build-tested",
    "running-app-smoke",
    "flow-verified",
    "screenshot-verified",
    "device-verified",
    "testflight-verified",
]

NonEmptyStr = Annotated[str, Field(min_length=1)]
StrList = list[NonEmptyStr]
NonEmptyStrList = Annotated[StrList, Field(min_length=1)]
Sha256 = Annotated[str, Field(min_length=64, max_length=64)]

# "Optional" in these contracts means the key may be *absent*, never that its value may
# be null: harness code reads optional keys with ``.get(key, "")``. Pydantic does not
# validate defaults, so a default of None makes the key optional without widening the
# accepted type.
Omittable = Field(default=None)

# The schema's cap on a queue's lane ceiling (SPEC-014 "How many lanes run").
MAX_LANES = 8
# The schema's caps on a slice's delegation and on a lane plan (SPEC-014 "A dynamic workflow inside a slice").
MAX_CHILDREN = 16
MAX_OBJECTIVE_CHARS = 4000
MAX_CHILD_PATH_CHARS = 200
# A child id names the child's lane, its attempt and its branch, so it is a short, plain component:
# letters, digits and hyphens, no dot or underscore.
CHILD_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9-]{0,39}$"


class Contract(BaseModel):
    """Contract documents reject unknown keys: a typo is a contract violation.

    ``strict`` keeps validation JSON-shaped: ``"3"`` is not an integer and ``true`` is
    not a ``1``, exactly as the hand-written schemas these models replaced required.
    """

    model_config = ConfigDict(extra="forbid", strict=True)


# Why each field a repository's telemetry block may not hold is refused (SPEC-006 UD-7). A file a
# slice can edit must not decide where the agent's activity is sent, or turn the sending on.
REPOSITORY_TELEMETRY_REFUSALS = {
    "endpoint": "the repository can't choose a telemetry destination",
    "file_dir": "the repository can't choose a telemetry destination",
    "headers": "the repository can't hold telemetry credentials",
    "required": "the repository can't require telemetry",
    "resource_attributes": "the repository can't label the operator's telemetry",
}


class RepositoryTelemetry(Contract):
    """The queue policy's optional ``telemetry`` block, which can only reduce telemetry (SPEC-006)."""

    mode: Annotated[Literal["off"], Omittable]
    capture: Annotated[Literal["metadata"], Omittable]
    runner: Annotated[Literal["off", "metadata"], Omittable]
    environment: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$"), Omittable]

    @model_validator(mode="before")
    @classmethod
    def _refuse_widening(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        for field, reason in REPOSITORY_TELEMETRY_REFUSALS.items():
            if field in data:
                raise ValueError(f"telemetry.{field}: {reason} (SPEC-006 UD-7)")
        if data.get("mode", "off") != "off":
            raise ValueError("telemetry.mode: the repository can only turn telemetry off (SPEC-006 UD-7)")
        if data.get("capture", "metadata") != "metadata":
            raise ValueError("telemetry.capture: the repository can't raise capture above metadata (SPEC-006 UD-7)")
        if data.get("runner", "off") not in ("off", "metadata"):
            raise ValueError("telemetry.runner: the repository can't raise runner telemetry above metadata (SPEC-006 UD-7)")
        return data


def owned_entry_prefix(entry: str) -> str:
    """A supervisor-owned entry as the path prefix it owns: ``a/``, ``a/**``, ``a/*`` and ``a`` are all ``a``.

    ``policy.owned_entry_prefix`` is this function, and both are ``resolver.owned_prefix``. An entry that
    owns the whole repository comes out as ``.``.
    """
    return resolver.owned_prefix(entry)


def outside_repository(entry: str) -> bool:
    """Whether a path entry names a place outside the repository: absolute, home-anchored, or climbing out with ``..``.

    Scope is repository-relative: Git reports changed paths relative to the worktree, and every lane
    runs in a worktree of its own at another absolute path. So such an entry can never be inside a
    slice's scope, while the runner profile would hand it to Claude Code, which reads ``/x`` and ``//x``
    and ``~/x`` as places outside the repository (owner decision on #323).
    """
    stripped = entry.strip()
    if stripped.startswith("/") or stripped == "~" or stripped.startswith("~/"):
        return True
    resolved = posixpath.normpath(PurePosixPath(stripped).as_posix()) if stripped else stripped
    return resolved == ".." or resolved.startswith("../")


def _inside_repository(entries: list[str]) -> list[str]:
    """Refuse a path entry outside the repository (``outside_repository``), naming each one."""
    outside = [entry for entry in entries if outside_repository(entry)]
    if outside:
        raise ValueError(
            f"an entry outside the repository can never be in a slice's scope: {', '.join(repr(entry) for entry in outside)}; "
            "write it relative to the repository's root"
        )
    return entries


def _no_whole_repository(entries: list[str]) -> list[str]:
    """Refuse an owned entry that names the whole repository, such as ``.``, ``./`` or ``/**``.

    Every path a slice changes would then be the supervisor's, so no slice could pass.
    """
    whole = [entry for entry in entries if owned_entry_prefix(entry) == "."]
    if whole:
        raise ValueError(
            f"an entry that names the whole repository can't be supervisor-owned: {', '.join(repr(entry) for entry in whole)}; "
            "no slice could change anything"
        )
    return entries


# Repository-relative paths, such as a slice's allowed paths. An entry outside the repository is refused
# (``_inside_repository``), a rule the generated JSON Schema doesn't express.
RepoPaths = Annotated[NonEmptyStrList, AfterValidator(_inside_repository)]
# The paths no slice may change. An entry naming the whole repository is refused (``_no_whole_repository``),
# and so is one outside it, rules the generated JSON Schema doesn't express.
OwnedPaths = Annotated[NonEmptyStrList, AfterValidator(_no_whole_repository), AfterValidator(_inside_repository)]


class QueuePolicy(Contract):
    consecutive_autonomous_limit: Annotated[int, Field(ge=1)]
    handoff_timeout_seconds: Annotated[int, Field(ge=1)]
    agent_command_template: str
    supervisor_owned_paths: OwnedPaths
    telemetry: Annotated[RepositoryTelemetry, Omittable]
    # SPEC-014 supervised lanes. Each is optional, and a queue without them runs as it always has.
    # The most lanes run_lanes may run at once; absent means 1. A flag can lower it, never raise it.
    max_lanes: Annotated[int, Field(ge=1, le=MAX_LANES), Omittable]
    # Commands run in a fresh lane worktree before its runner starts, outside the runner's sandbox.
    lane_setup: Annotated[StrList, Omittable]
    # Commands run at a lane's merge commit before its slice is marked done; required when max_lanes is above 1.
    integration_validations: Annotated[StrList, Omittable]
    # Whether a Claude Code runner's attribution (a Co-Authored-By trailer, pull request text and a session link)
    # is left to Claude Code. Absent or true: Claude Code's own settings decide, whose default adds it and which the
    # project or user may change. False: the per-slice settings turn it off, as Boundroom's example queue does.
    # Set in the queue's policy or a Kanban overlay's. A runner can't change it only while that file is under
    # supervisor_owned_paths: the queue usually is, an overlay only if the queue lists it.
    runner_attribution: Annotated[bool, Omittable]


class Delegation(Contract):
    """A slice's opt-in to supervisor-controlled delegation (SPEC-014): the most a lane plan may ask for."""

    # The most child lanes the slice's plans may run in all, a revision's included.
    max_children: Annotated[int, Field(ge=1, le=MAX_CHILDREN)]
    # The most of its child lanes that run at once, never above the run's ceiling.
    max_lanes: Annotated[int, Field(ge=1, le=MAX_LANES)]
    # Each child runner's timeout, as handoff_timeout_seconds is the slice runner's.
    child_timeout_seconds: Annotated[int, Field(ge=1)]


class SliceRecord(Contract):
    slice_id: NonEmptyStr
    title: NonEmptyStr
    status: SliceStatus
    priority: Annotated[int, Field(ge=0)]
    domain: NonEmptyStr
    allowed_paths: RepoPaths
    required_validations: StrList
    depends_on: StrList
    max_files_changed: Annotated[int, Field(ge=1)]
    notes: str
    entry_condition: str = ""
    recommended_unblocker: str = ""
    manual_proof: StrList = Field(default_factory=list)
    required_proof_level: Annotated[ProofLevel, Omittable]
    # SPEC-014: an exclusive slice runs in a lane alone, for resources the path overlap rule can't see.
    exclusive: Annotated[bool, Omittable]
    # SPEC-014: the slice's runner may hand run_lanes a lane plan, within these limits. Absent, it may not.
    delegation: Annotated[Delegation, Omittable]


class SliceQueue(Contract):
    model_config = ConfigDict(extra="forbid", strict=True, title="Automation Slice Queue")

    version: Annotated[int, Field(ge=1)]
    policy: QueuePolicy
    slices: list[SliceRecord]


class ContractStatusChange(Contract):
    contract: NonEmptyStr
    before: NonEmptyStr
    after: NonEmptyStr
    proof: StrList


class ProvidedProof(BaseModel):
    """Manual-proof records stay open: which extra fields a proof carries is the
    proving repository's business, not this contract's."""

    model_config = ConfigDict(strict=True)

    proof_type: NonEmptyStr
    path: NonEmptyStr
    commit_sha: NonEmptyStr
    created_at: NonEmptyStr
    slice_id: NonEmptyStr
    sha256: Sha256


class Handoff(Contract):
    model_config = ConfigDict(extra="forbid", strict=True, title="Automation Handoff")

    slice_id: NonEmptyStr
    status: HandoffStatus
    summary: NonEmptyStr
    files_touched: StrList
    validations_passed: StrList
    validations_failed: StrList
    proof_level: ProofLevel
    missing_proof_levels: list[ProofLevel]
    contract_status_changes: list[ContractStatusChange]
    residual_risks: NonEmptyStrList
    recommended_next_slice: str
    recommended_next_reason: str
    repo_clean_status: RepoCleanStatus
    git_mirror_status: GitMirrorStatus
    dirty_paths_outside_scope: StrList
    timestamp: NonEmptyStr
    open_questions: StrList = Field(default_factory=list)
    provided_proofs: list[ProvidedProof] = Field(default_factory=list)
    verified_commit_sha: Annotated[NonEmptyStr, Omittable]
    # SPEC-014: a lane plan, for run_lanes to check against lane-plan.schema.json and the plan rules, and to
    # run as child lanes. Any object is accepted here, so a plan that breaks its own schema fails as
    # lane_plan_invalid under run_lanes, and run_next, which runs no plan, ignores it.
    lane_plan: Annotated[
        dict[str, Any],
        Field(description="A lane plan (lane-plan.schema.json). Only run_lanes reads it; run_next ignores it."),
        Omittable,
    ]


class ChildPlan(Contract):
    """One child lane of a lane plan. Every field is a model's, and run_lanes checks each against the parent slice."""

    child_id: Annotated[str, Field(pattern=CHILD_ID_PATTERN)]
    # Text a model wrote. The child's prompt quotes it as data; it grants nothing.
    objective: Annotated[str, Field(min_length=1, max_length=MAX_OBJECTIVE_CHARS)]
    allowed_paths: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=MAX_CHILD_PATH_CHARS)]], Field(min_length=1, max_length=16)
    ]
    depends_on: Annotated[list[Annotated[str, Field(pattern=CHILD_ID_PATTERN)]], Field(max_length=MAX_CHILDREN)]
    max_files_changed: Annotated[int, Field(ge=1)]
    required_validations: StrList


class LanePlan(Contract):
    """What a delegating slice's runner hands run_lanes in its handoff's ``lane_plan`` (SPEC-014)."""

    model_config = ConfigDict(extra="forbid", strict=True, title="Lane Plan")

    children: Annotated[list[ChildPlan], Field(min_length=1, max_length=MAX_CHILDREN)]
    # Children after which the parent's runner revises the plan, once, before any other child starts.
    revise_after: Annotated[list[Annotated[str, Field(pattern=CHILD_ID_PATTERN)]], Field(min_length=1), Omittable]


# (model, generated file) pairs: the only place the mapping is declared.
CONTRACTS: tuple[tuple[type[BaseModel], str], ...] = (
    (SliceQueue, "slice.schema.json"),
    (Handoff, "handoff.schema.json"),
    (LanePlan, "lane-plan.schema.json"),
)
