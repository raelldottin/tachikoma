"""Which queued slices may start a lane now (SPEC-014 RA-LANE-003).

``admit`` is the rule SPEC-014 "How many lanes run" states, as a pure function: it reads only
its arguments, with no clock, environment, Git, subprocess or file access, so every case is an
output-based test. The lane controller, ``run_lanes``, calls it each time a lane starts or ends
(RA-LANE-006).

    lanes started now = min(free lane slots under the ceiling,
                            slices admissible now,
                            lanes left in this run's autonomous budget)

- **Running.** The lanes in flight are the ones the caller passes, plus any slice the queue marks
  ``in_progress`` that the caller didn't pass, so a slice left ``in_progress`` keeps its paths.
- **Eligible.** A slice is eligible when ``policy.slice_is_eligible`` says so (queued, every
  dependency ``done``) and no lane is already running it. That is the per-slice part of
  ``policy.select_next_slice`` and ``policy.next_slice_eligibility``. The rest of
  ``next_slice_eligibility`` judges a finished lane's handoff (the run limit, the recommended next
  slice); the run limit is the budget here, and a handoff's recommendation closes admission in the
  controller, not here.
- **Queue order.** Eligible slices are considered in ``policy.eligible_slices`` order (priority
  number, the earlier slice in the queue on a tie), whose first slice is the one
  ``select_next_slice`` returns, so with nothing running the first slice admitted is that one.
- **Overlap.** Two ``allowed_paths`` lists overlap when a prefix of one contains a prefix of the
  other, by the rule ``policy.path_matches_prefix`` uses, ignoring case: on a case-insensitive file
  system ``docs/A/`` and ``docs/a/`` are one directory, and two lanes writing it could conflict. An
  empty list, or an entry that normalizes to ``.``, claims the whole repository.
- **Supervisor-owned paths.** No slice may change a path under the policy's
  ``supervisor_owned_paths`` (the queue, the handoffs): the scope gate fails it, except for the run's
  own handoff, whose name is unique to its slice and attempt (``policy.make_handoff_filename``). So an
  ``allowed_paths`` entry at or under one of them claims nothing a lane could collide on, and
  overlap leaves it out. A slice that lists only such entries claims
  nothing at all, not the whole repository its now-empty list would otherwise mean. An entry that
  contains an owned path, such as ``automation/`` around ``automation/handoffs/``, is still claimed.
- **Holding.** An eligible slice blocked by a running lane, or by a slice held before it, is held
  and reserves its paths, so no later slice may start on paths it needs. A slice that claims the
  whole repository therefore lets running lanes drain, then runs alone.
- **Exclusive.** A slice with ``"exclusive": true`` runs alone: it waits for every running lane,
  and nothing starts beside it. The schema has the field since RA-LANE-005; absent, it is read
  as false.

SPEC-014 writes the signature as ``admit(queue, running, held, limits)``. Holds are recomputed from
queue order on every call, so they are an output here, not an input the caller must keep in step.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Optional, Sequence

from automation.ontology import resolver
from automation.supervisor import policy

HoldReason = Literal["overlap", "held", "exclusive", "ceiling", "budget"]


@dataclass(frozen=True)
class Lane:
    """What a lane, running or about to start, claims: its slice's paths and whether it runs alone."""

    slice_id: str
    allowed_paths: tuple[str, ...]
    exclusive: bool = False

    @classmethod
    def for_slice(cls, slice_record: dict[str, Any]) -> Lane:
        return cls(
            slice_id=slice_record["slice_id"],
            allowed_paths=tuple(slice_record["allowed_paths"]),
            exclusive=bool(slice_record.get("exclusive", False)),
        )


@dataclass(frozen=True)
class Limits:
    """The ceiling on lanes running at once, and how many more lanes this run may start."""

    ceiling: int
    budget: int

    def __post_init__(self) -> None:
        if self.ceiling < 1:
            raise ValueError(f"the lane ceiling must be at least 1, not {self.ceiling}")
        if self.budget < 0:
            raise ValueError(f"the remaining autonomous budget cannot be negative, not {self.budget}")


@dataclass(frozen=True)
class Hold:
    """An eligible slice that doesn't start now, why, and the slice whose lane or hold blocks it.

    ``held_by`` is a running lane's slice for ``overlap`` and ``exclusive``, an earlier held slice
    for ``held``, and None for ``ceiling`` and ``budget``.
    """

    slice_id: str
    reason: HoldReason
    held_by: Optional[str] = None


@dataclass(frozen=True)
class Admission:
    """The slices to start now, in queue order, and every other eligible slice with its hold."""

    start: tuple[str, ...]
    held: tuple[Hold, ...]


def paths_overlap(first: Sequence[str], second: Sequence[str]) -> bool:
    """Whether two lanes' allowed paths overlap: ``resolver.overlaps``, which folds case and reads an
    empty list, or a ``.`` entry, as the whole repository."""
    return resolver.overlaps(first, second)


def contested_paths(allowed_paths: Sequence[str], supervisor_owned_paths: Sequence[str]) -> Optional[tuple[str, ...]]:
    """The entries of *allowed_paths* another lane could collide on: those the scope gate doesn't
    count as supervisor-owned (``resolver.in_owned``, ignoring case), since no slice may change an
    owned path. None when every entry is owned, so the slice claims nothing; an empty
    *allowed_paths* stays empty, the whole repository.

    An owned entry that comes out as ``.`` (``**``), which the queue schema refuses, frees nothing.
    """
    owned = [entry for entry in supervisor_owned_paths if resolver.owned_prefix(entry) != "."]
    kept = tuple(path for path in allowed_paths if not resolver.in_owned(owned, path))
    return None if allowed_paths and not kept else kept


def eligible_slices(queue_data: dict[str, Any], running_slice_ids: Sequence[str] = ()) -> list[dict[str, Any]]:
    """The eligible slices no lane is running, in the order ``select_next_slice`` ranks them."""
    running = set(running_slice_ids)
    return [record for record in policy.eligible_slices(queue_data) if record["slice_id"] not in running]


def lanes_in_flight(queue_data: dict[str, Any], running: Sequence[Lane]) -> list[Lane]:
    """The lanes passed in, then every slice the queue marks ``in_progress`` that isn't among them.

    A slice left ``in_progress`` (by ``run_next``, or by a run that stopped before recording its
    verdict) still owns its paths, so it is counted as a running lane until someone resolves it.
    """
    known = {lane.slice_id for lane in running}
    return [
        *running,
        *(
            Lane.for_slice(record)
            for record in queue_data["slices"]
            if record["status"] == "in_progress" and record["slice_id"] not in known
        ),
    ]


def _blocker(
    candidate: Lane, lanes: Sequence[Lane], reserved: Sequence[Lane], claims: dict[Lane, Optional[tuple[str, ...]]]
) -> Optional[Hold]:
    def overlap(one: Lane, other: Lane) -> bool:
        mine, theirs = claims[one], claims[other]
        return mine is not None and theirs is not None and paths_overlap(mine, theirs)

    for lane in lanes:
        if lane.exclusive or candidate.exclusive:
            return Hold(candidate.slice_id, "exclusive", lane.slice_id)
    for lane in lanes:
        if overlap(candidate, lane):
            return Hold(candidate.slice_id, "overlap", lane.slice_id)
    # A slice is held only after some lane blocked it, so lanes is never empty here and an
    # exclusive candidate has already been held by the first loop.
    for slice_held in reserved:
        if slice_held.exclusive or overlap(candidate, slice_held):
            return Hold(candidate.slice_id, "held", slice_held.slice_id)
    return None


def admit(queue_data: dict[str, Any], running: Sequence[Lane], limits: Limits) -> Admission:
    """Which eligible slices start a lane now, given the lanes in flight and the run's limits."""
    lanes = lanes_in_flight(queue_data, running)
    owned = queue_data.get("policy", {}).get("supervisor_owned_paths", [])
    # Each lane's contested paths, worked out once per call rather than once per pair compared.
    claims = {lane: contested_paths(lane.allowed_paths, owned) for lane in lanes}
    reserved: list[Lane] = []
    free_slots = limits.ceiling - len(lanes)
    start: list[str] = []
    held: list[Hold] = []
    for slice_record in eligible_slices(queue_data, [lane.slice_id for lane in lanes]):
        candidate = Lane.for_slice(slice_record)
        claims[candidate] = contested_paths(candidate.allowed_paths, owned)
        blocker = _blocker(candidate, lanes, reserved, claims)
        if blocker is not None:
            held.append(blocker)
            reserved.append(candidate)
        elif len(start) >= limits.budget:
            held.append(Hold(candidate.slice_id, "budget"))
        elif len(start) >= free_slots:
            held.append(Hold(candidate.slice_id, "ceiling"))
        else:
            start.append(candidate.slice_id)
            lanes.append(candidate)
    return Admission(start=tuple(start), held=tuple(held))
