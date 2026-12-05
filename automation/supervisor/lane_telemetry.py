"""What a lane's telemetry says (SPEC-014 "Telemetry and status", RA-LANE-009), as pure functions.

``run_lanes`` records one ``boundroom.lanes.run`` span per run, holding one ``boundroom.lane``
span per lane; a child lane's span sits under its parent lane's. Each slice lane's span holds the
spans ``run_next.slice_steps`` records for its slice, unchanged. This module decides the lane
spans' attributes and the lane metrics' points from the controller's facts: an admission, the
lanes in flight, a lane's attempt record and how it ended. It reads no clock, file or
environment, so each rule is an output-based test (``test_lane_telemetry.py``).

Every attribute is an id, a fixed word or a reason code. No path, prompt, objective, command or
message text is put on a lane span: a reason's text can quote a path under the user's home.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from automation.supervisor import lane_admission, lane_recovery, telemetry

LANES_SPAN = "boundroom.lanes.run"
LANE_SPAN = "boundroom.lane"
# A lane span's outcome, besides a queue status the lane's slice was recorded with: a slice the
# run refused before claiming it, a lane an interrupt or an error stopped, and a lane whose
# record holds no verdict.
REFUSED = "refused"
INTERRUPTED = "interrupted"
UNRECORDED = "unrecorded"
NO_INTEGRATION = "none"


@dataclass(frozen=True)
class LaneEnd:
    """What a lane's span gets as it ends: its attributes, and the ERROR status's reason code, if any."""

    attributes: dict[str, Any]
    error: Optional[str] = None


def hold_results(held: Sequence[lane_admission.Hold]) -> dict[str, int]:
    """``boundroom.lanes.admission``'s hold points for one admission: how many slices it held, by reason.

    Its ``admitted`` points are counted one by one, as each admitted slice's lane starts, because a
    slice admitted beside one whose lane stops the run never starts.
    """
    counts: dict[str, int] = {}
    for hold in held:
        counts[hold.reason] = counts.get(hold.reason, 0) + 1
    return counts


@dataclass
class LiveCounts:
    """The lanes in flight now, by kind: what ``boundroom.lanes.active`` reads each time metrics are collected.

    The controller replaces ``counts`` whole on each change, and the collection may read it from
    the live export's thread. Only this small object is registered with the meter, so a finished
    run's controller isn't kept alive by it.
    """

    counts: dict[str, int] = field(default_factory=lambda: {"slice": 0, "child": 0})

    def points(self) -> list[tuple[float, dict[str, str]]]:
        return [(count, {"kind": kind}) for kind, count in self.counts.items()]


def raised_peaks(peaks: Mapping[str, int], in_flight: Mapping[str, int]) -> dict[str, int]:
    """The kinds of lane whose count in flight now is above the run's peak so far, with the new peak.

    ``boundroom.lanes.active`` is set to these, so at flush, when nothing is in flight any more,
    it holds the most lanes of each kind that were in flight at once.
    """
    return {kind: count for kind, count in in_flight.items() if count > peaks.get(kind, 0)}


def slice_lane_start(slice_id: str) -> dict[str, Any]:
    """A slice lane's attributes as it starts. Its attempt id is chosen later, before the claim."""
    return {"slice_id": slice_id, "lane_kind": "slice"}


def child_lane_start(slice_id: str, child_id: str, attempt_id: str, parent_attempt_id: str) -> dict[str, Any]:
    """A child lane's attributes as it starts: its own slice id (``<parent>.<child>``) and attempt, and its parent's."""
    return {
        "slice_id": slice_id,
        "lane_kind": "child",
        "child_id": child_id,
        "attempt_id": attempt_id,
        "parent_attempt_id": parent_attempt_id,
    }


def lane_end(
    record: Optional[lane_recovery.AttemptRecord],
    *,
    queue_status: Optional[str] = None,
    reason_code: Optional[str] = None,
) -> LaneEnd:
    """A lane span's closing attributes, from its last attempt record and what the controller knows of its end.

    ``queue_status`` is the lane's outcome when the controller knows it (a child's verdict, an
    interrupt); otherwise it is the status the record was closed with, ``failed`` when the lane
    failed under the supervisor with ``reason_code`` before its record could close, ``refused``
    when there is no record because the run refused the slice before claiming it, and
    ``unrecorded`` for an open record with neither. A ``failed`` or interrupted lane gets the
    ERROR status, described by its reason code.
    """
    if queue_status is None:
        if record is not None and record.closure is not None:
            queue_status = record.closure.queue_status
        elif reason_code:
            queue_status = "failed"
        else:
            queue_status = REFUSED if record is None else UNRECORDED
    attributes: dict[str, Any] = {"outcome": queue_status, "integration": NO_INTEGRATION}
    if record is not None:
        attributes["attempt_id"] = record.attempt_id
        if record.integration is not None:
            attributes["integration"] = str(record.integration.method)
            if record.integration.outcome is not None:
                attributes["integration_outcome"] = str(record.integration.outcome)
    if reason_code:
        attributes["reason_code"] = telemetry.reason_code(reason_code)
    error = None
    if queue_status == "failed":
        error = reason_code or "failed"
    elif queue_status == INTERRUPTED:
        error = INTERRUPTED
    return LaneEnd(attributes, error)
