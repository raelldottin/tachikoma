"""Run the A-E effectiveness experiment and compare the lanes.

One instance is attempted once per (lane, repeat). Layout:

    <run-dir>/<lane>/r<repeat>/<instance>/submission.tar.gz   graded artefact
    <run-dir>/<lane>/r<repeat>/<instance>/run.json            provenance + process metrics
    <run-dir>/<lane>/r<repeat>/<instance>/rpi/                phase artifacts (C-E)
    <run-dir>/<lane>/r<repeat>/effectiveness-report.json      ProgramBench score for that cell
    <run-dir>/lane-comparison.json|md                         the comparison

Each ``<lane>/r<repeat>`` directory is exactly the shape ``programbench eval`` and
``score_run_dir`` already expect, so scoring is reused unchanged and the primary metric
stays ProgramBench correctness.

Lanes are interleaved per instance rather than run lane-by-lane: running all of A then
all of B would let provider load or time of day masquerade as a lane effect.
"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import groupby
from operator import attrgetter
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from automation.supervisor import telemetry as telemetry_module
from automation.supervisor.telemetry import Telemetry

from . import tracing
from .adapter import AGENT_SESSIONS_DIR, AgentAdapter, SupervisorAgentAdapter
from .diagnosis import diagnose_sessions
from .evalrunner import EvalRunner
from .instances import task_spec
from .jspace import JSpaceUnavailable
from .judge import STOP, StopGate, summarize_rounds
from .run import REPORT_FILENAME, score_and_write
from .scoring import EffectivenessReport
from .delegation import CLEANROOM_UNSUPPORTED, child_sessions_dirs
from .strategies import (
    ALL_LANES,
    DELEGATION_LANES,
    PHASE_CENSORED,
    PHASE_TREATMENT_INVALID,
    TREATMENT_INVALID,
    TREATMENT_VALID,
    build_strategy,
    phase_state,
)

PROVENANCE_FILENAME = "run.json"
COMPARISON_FILENAME = "lane-comparison.json"
COMPARISON_MARKDOWN = "lane-comparison.md"

# Recorded so a result can be reproduced. Anything key-like is redacted, never stored.
PROVENANCE_ENV_KEYS = (
    "BOUNDROOM_AGENT_RUNNER",
    "BOUNDROOM_CLAUDE_PERMISSION_MODE",
    "REPO_AUTOMATION_AGENT_RUNNER",  # pre-0.3.0 names (SPEC-005); run_agent.sh refuses them since v0.7.0
    "REPO_AUTOMATION_CLAUDE_PERMISSION_MODE",
    "OPENAI_BASE_URL",
    "OPENAI_MODEL",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_BASE_URL",
    "HERMES_INFERENCE_PROVIDER",
    "HERMES_INFERENCE_MODEL",
    "HERMES_REVISION",
)
_SECRET_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD")

# Whether a cell's outcome is comparable at all. A provider that refused to serve produces a
# low score for a reason that has nothing to do with the lane's treatment, and subtracting one
# such cell from another reports an outage as an effect: run 35701448042 rendered a rate limit
# as "D - C = -74.8% mean pass". Non-valid cells keep their score as a diagnostic and leave the
# deltas.
VALID = "valid"
PROVIDER_DEGRADED = "provider_degraded"
PROVIDER_UNAVAILABLE = "provider_unavailable"
# Worst-first: one refused cell decides the lane.
_VALIDITY_ORDER = (PROVIDER_UNAVAILABLE, PROVIDER_DEGRADED, VALID)

# Hermes' two terminal lines for a call it gave up on, from agent/turn_recovery.py: the first
# is the 429 path, the second the exhausted-transport path (5xx, connect/read timeouts). Both
# mean the provider declined to answer.
#
# Read from the session's own log, never inferred from a missing usage report: a session killed
# at its phase ceiling also writes no usage, and returncode 124 is an experiment outcome, not a
# provider failure. Only an explicit line counts.
_PROVIDER_FAILURE_MARKERS = (
    ("rate_limit", "Rate limited after "),
    ("unavailable", "API failed after "),
)
SESSION_LOG_SUFFIX = ".log"
_EVIDENCE_CHARS = 200

AdapterFactory = Callable[[str], AgentAdapter]


@dataclass(frozen=True)
class Cell:
    """One (lane, repeat, instance) attempt."""

    lane: str
    repeat: int
    instance_id: str

    def directory(self, run_dir: Path) -> Path:
        return Path(run_dir) / self.lane / f"r{self.repeat}" / self.instance_id


def interleave(instances: Sequence[str], lanes: Sequence[str], repeats: int) -> list[Cell]:
    """Deterministically rotate lane order per instance and repeat.

    Rotation rather than shuffling keeps the schedule reproducible from the arguments
    alone, while still preventing any lane from systematically occupying the same slot.
    """
    cells: list[Cell] = []
    for repeat in range(1, repeats + 1):
        for index, instance_id in enumerate(instances):
            offset = (index + repeat - 1) % len(lanes)
            rotated = list(lanes[offset:]) + list(lanes[:offset])
            cells.extend(Cell(lane, repeat, instance_id) for lane in rotated)
    return cells


def _repo_sha(repo_root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()
    except (subprocess.CalledProcessError, OSError):  # pragma: no cover - non-git checkout.
        return "unknown"


def _utc_now() -> datetime:
    """The default clock for a cell's ``started_at``/``finished_at``."""
    return datetime.now(timezone.utc)


def _environment_fingerprint(
    environ: Optional[Mapping[str, str]] = None, keys: Sequence[str] = PROVENANCE_ENV_KEYS
) -> dict[str, str]:
    """The ``keys`` set in ``environ`` (the process environment by default), key-like names redacted."""
    environ = os.environ if environ is None else environ
    fingerprint = {}
    for key in keys:
        value = environ.get(key)
        if value is None:
            continue
        fingerprint[key] = "<redacted>" if any(marker in key.upper() for marker in _SECRET_MARKERS) else value
    return fingerprint


def default_adapter_factory(
    repo_root: Path,
    agent_command_template: Optional[str] = None,
    timeout_seconds: int = 1800,
    env: Optional[Mapping[str, str]] = None,
    cleanroom: bool = False,
    telemetry: Optional[Telemetry] = None,
) -> AdapterFactory:
    """Build one adapter per lane; everything except the strategy is held fixed.

    ``env`` included: every lane is authorized the same variables, or the difference between
    two lanes would be what they could reach rather than how they were prompted. So is
    ``telemetry``: one handle, so every lane is traced, or not, the same way (SPEC-006).
    """

    def factory(lane: str) -> AgentAdapter:
        return SupervisorAgentAdapter(
            repo_root=repo_root,
            agent_command_template=agent_command_template,
            timeout_seconds=timeout_seconds,
            env=env,
            strategy=build_strategy(lane),
            cleanroom=cleanroom,
            telemetry=telemetry,
        )

    return factory


def _telemetry_record(telemetry: Optional[dict[str, Any]]) -> dict[str, Any]:
    """The experiment's telemetry settings for a cell's run.json; off when the cell ran untraced."""
    return dict(telemetry) if telemetry is not None else tracing.untraced().settings.report()


def skip_cell(
    cell: Cell,
    run_dir: Path,
    repo_root: Path,
    reason: str,
    telemetry: Optional[dict[str, Any]] = None,
    *,
    now: Callable[[], datetime] = _utc_now,
    environ: Optional[Mapping[str, str]] = None,
    repo_sha: Optional[str] = None,
) -> dict[str, Any]:
    """Record a cell that could not be administered, without writing a submission.

    A lane whose treatment cannot be resolved is reported as unrun. Substituting a
    different treatment would silently rename one lane into another.

    ``now``, ``environ`` and ``repo_sha`` are where the record's time, environment and commit
    come from: the clock, the process environment and ``repo_root``'s HEAD unless given.
    """
    instance_dir = cell.directory(run_dir)
    instance_dir.mkdir(parents=True, exist_ok=True)
    at = now().isoformat()
    provenance: dict[str, Any] = {
        "lane": cell.lane,
        "instance_id": cell.instance_id,
        "repeat": cell.repeat,
        "repo_automation_sha": repo_sha if repo_sha is not None else _repo_sha(repo_root),
        "environment": _environment_fingerprint(environ),
        "started_at": at,
        "finished_at": at,
        "returncode": None,
        "skipped": True,
        "skip_reason": reason,
        "strategy": None,
        "telemetry": _telemetry_record(telemetry),
    }
    (instance_dir / PROVENANCE_FILENAME).write_text(json.dumps(provenance, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return provenance


def _agent_sessions(instance_dir: Path) -> list[dict[str, Any]]:
    """What each agent session spent, and what it was allowed to do while spending it.

    Declared settings say what was asked for; the usage report says which model actually
    answered and how many calls it took. Both are kept, because they can disagree.

    Keyed on either file, not on the usage report: a session killed at its budget never
    writes one, and keying on usage alone deleted those sessions from the record. Lane D
    of run 35650966066 reported no agent sessions at all while having run two.

    Lanes F and G's children report in their own directories (``delegation.child_sessions_dirs``);
    a child's session is named by its path under the cell's directory, so it can't be taken for
    the planning session's or a sibling's.
    """
    reports = {"usage": ".usage.json", "controls": ".controls.json"}
    sessions: list[dict[str, Any]] = []
    for sessions_dir, prefix in _sessions_dirs(instance_dir):
        stems = sorted({path.name[: -len(suffix)] for suffix in reports.values() for path in sessions_dir.glob(f"*{suffix}")})
        for stem in stems:
            session: dict[str, Any] = {"session": prefix + stem}
            for key, suffix in reports.items():
                try:
                    session[key] = json.loads((sessions_dir / f"{stem}{suffix}").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    session[key] = None
            session["provider_failure"] = _provider_failure(sessions_dir / f"{stem}{SESSION_LOG_SUFFIX}")
            sessions.append(session)
    return sessions


def _sessions_dirs(instance_dir: Path) -> list[tuple[Path, str]]:
    """The cell's reports directory, then each child's, with the prefix that names a session in it.

    The cell's sessions are named by their stem, as always; a child's by its path under the cell's
    directory, ``lanes/<child_id>/agent-sessions/<stem>``.
    """
    children = [(path, f"{path.relative_to(instance_dir).as_posix()}/") for path in child_sessions_dirs(instance_dir)]
    return [(instance_dir / AGENT_SESSIONS_DIR, ""), *children]


def _session_diagnoses(instance_dir: Path, phases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every session's diagnosis, each reports directory judged on its own, named as in ``agent_sessions``.

    One directory per child, so a session's window is bounded only by the next session in its own
    directory: F's children run at once, and one child's launch says nothing about a sibling's end.
    """
    return [
        {**record, "session": prefix + str(record["session"])}
        for sessions_dir, prefix in _sessions_dirs(instance_dir)
        for record in diagnose_sessions(sessions_dir, phases)
    ]


def _provider_failure(log_path: Path) -> Optional[dict[str, str]]:
    """The line where the provider refused this session, or None.

    The log is kept on the runner rather than uploaded, so carry the sentence itself: a
    classification nobody can check against its evidence is just an assertion.
    """
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for kind, marker in _PROVIDER_FAILURE_MARKERS:
        index = text.find(marker)
        if index >= 0:
            return {"kind": kind, "evidence": text[index:].splitlines()[0][:_EVIDENCE_CHARS]}
    return None


def classify_provider_validity(sessions: Sequence[dict[str, Any]]) -> str:
    """Is this cell's outcome a treatment result, or a provider one?

    ``valid``                every session was either served or ended for an experiment-local
                             reason (its phase ceiling, a failed build, a bad submission).
    ``provider_degraded``    some session was served, another was refused - the lane ran on
                             part of its treatment.
    ``provider_unavailable`` nothing was ever served and the provider is on record refusing.
    """
    if not any(session.get("provider_failure") for session in sessions):
        return VALID
    served = any((session.get("usage") or {}).get("model") for session in sessions)
    return PROVIDER_DEGRADED if served else PROVIDER_UNAVAILABLE


def run_cell(
    cell: Cell,
    run_dir: Path,
    adapter: AgentAdapter,
    repo_root: Path,
    telemetry: Optional[dict[str, Any]] = None,
    *,
    now: Callable[[], datetime] = _utc_now,
    environ: Optional[Mapping[str, str]] = None,
    repo_sha: Optional[str] = None,
) -> dict[str, Any]:
    """Attempt one cell and write its provenance record.

    ``telemetry`` is the experiment's settings report, the same dict for every cell, so each
    run.json shows the lanes were traced alike (SPEC-006 lane invariance). ``now``, ``environ``
    and ``repo_sha`` are as for ``skip_cell``.
    """
    instance_dir = cell.directory(run_dir)
    instance_dir.mkdir(parents=True, exist_ok=True)
    started_at = now().isoformat()

    result = adapter.produce_submission(task_spec(cell.instance_id), instance_dir / "submission.tar.gz")

    sessions = _agent_sessions(instance_dir)
    strategy = result.strategy.to_dict() if result.strategy is not None else None
    provenance: dict[str, Any] = {
        "lane": cell.lane,
        "instance_id": cell.instance_id,
        "repeat": cell.repeat,
        "repo_automation_sha": repo_sha if repo_sha is not None else _repo_sha(repo_root),
        "environment": _environment_fingerprint(environ),
        "started_at": started_at,
        "finished_at": now().isoformat(),
        "returncode": result.returncode,
        "agent_sessions": sessions,
        # Read after the fact from what each session already left on disk, so it costs the
        # cell nothing: a killed --oneshot phase leaves a 0-byte log and no usage report, and
        # this is the only record of how far it got. Matched to phases by slice id, with
        # containers attributed by creation time, because lane B's witness, like every lane's but
        # F's and G's, spans the whole lane; F and G give each session a witness and receipt of its own.
        "session_diagnoses": _session_diagnoses(instance_dir, (strategy or {}).get("phases") or []),
        "provider_validity": classify_provider_validity(sessions),
        # Two separate questions about the same cell: whether the provider served it, and
        # whether the lane administered its own treatment. Either one being no is enough to
        # keep the cell out of the deltas, for different reasons.
        "treatment_validity": strategy.get("treatment_validity", TREATMENT_VALID) if strategy else TREATMENT_VALID,
        # What the agent's sandbox was observed to be, or null when the cell ran on the
        # local filesystem: the difference decides whether the cell is a ProgramBench
        # inference result at all, so it belongs in the cell's own provenance.
        "cleanroom": result.cleanroom.to_dict() if result.cleanroom is not None else None,
        "strategy": strategy,
        "telemetry": _telemetry_record(telemetry),
    }
    (instance_dir / PROVENANCE_FILENAME).write_text(json.dumps(provenance, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return provenance


def cell_dirs(run_dir: Path, lanes: Sequence[str], repeats: int, first: int = 1) -> list[Path]:
    """Every ``<lane>/r<repeat>`` directory, from ``first`` to ``repeats``, that exists under ``run_dir``."""
    dirs = []
    for lane in lanes:
        for repeat in range(first, repeats + 1):
            candidate = Path(run_dir) / lane / f"r{repeat}"
            if candidate.is_dir():
                dirs.append(candidate)
    return dirs


def _mean(values: Iterable[float]) -> float:
    values = list(values)
    return sum(values) / len(values) if values else 0.0


def _stdev(values: Sequence[float]) -> float:
    return statistics.stdev(values) if len(values) > 1 else 0.0


def _load_provenance(cell_dir: Path) -> list[dict[str, Any]]:
    records = []
    for instance_dir in sorted(p for p in cell_dir.iterdir() if p.is_dir()):
        record = instance_dir / PROVENANCE_FILENAME
        if record.is_file():
            records.append(json.loads(record.read_text(encoding="utf-8")))
    return records


def summarize_lane(run_dir: Path, lane: str, repeats: int, reports: Sequence[EffectivenessReport]) -> dict[str, Any]:
    """Aggregate a lane's repeats: primary outcome, efficiency, process, stability."""
    resolve_rates = [report.resolve_rate for report in reports]
    near_rates = [report.near_resolve_rate for report in reports]
    pass_fractions = [report.mean_pass_fraction for report in reports]
    macro_fractions = [report.mean_branch_macro_pass_fraction for report in reports]

    provenance: list[dict[str, Any]] = []
    for repeat in range(1, repeats + 1):
        cell_dir = Path(run_dir) / lane / f"r{repeat}"
        if cell_dir.is_dir():
            provenance.extend(_load_provenance(cell_dir))

    strategies = [record["strategy"] for record in provenance if record.get("strategy")]
    skipped = [record for record in provenance if record.get("skipped")]
    # A lane whose treatment never resolved has no outcome to compare; carry the count so a
    # skipped lane cannot be read as a treatment that simply performed badly.
    jspace = next((strategy["jspace"] for strategy in strategies if strategy.get("jspace")), None)
    compaction_ratios = [
        value
        for strategy in strategies
        for key, value in (strategy.get("compaction") or {}).items()
        if key.endswith("_compression_ratio") and value is not None
    ]
    # Read back from the phases rather than from the lane's own verdict, so an artifact
    # directory scored after the fact classifies the same way the run did.
    phase_states = [
        (phase.get("phase"), phase_state(phase.get("returncode"), phase.get("artifact_valid")))
        for strategy in strategies
        for phase in strategy.get("phases") or []
    ]
    not_administered = any(state == PHASE_TREATMENT_INVALID for _, state in phase_states) or any(
        record.get("treatment_validity", TREATMENT_VALID) == TREATMENT_INVALID for record in provenance
    )

    summary = {
        "lane": lane,
        "repeats": len(reports),
        "attempts": len(provenance) - len(skipped),
        "skipped": len(skipped),
        # Worst cell decides: one repeat the provider refused is enough to stop the lane from
        # standing in a comparison, even if another repeat ran clean.
        "provider_validity": min(
            (record.get("provider_validity", VALID) for record in provenance),
            key=_VALIDITY_ORDER.index,
            default=VALID,
        ),
        # A required phase artifact that never arrived means the lane after it ran on
        # something other than its treatment. Like a refused cell, it keeps its score as a
        # diagnostic and leaves the comparison.
        "treatment_validity": TREATMENT_INVALID if not_administered else TREATMENT_VALID,
        "jspace": jspace,
        "primary": {
            "resolve_rate": round(_mean(resolve_rates), 4),
            "near_resolve_rate": round(_mean(near_rates), 4),
            "mean_pass_fraction": round(_mean(pass_fractions), 4),
        },
        # Not the score: how much of the score is an artefact of how it was weighted, and
        # whether the lane's phases ran to a conclusion or were cut off at their ceilings.
        # A pooled delta smaller than the pooled-to-balanced gap is not a treatment effect,
        # and a censored lane reports the budget as much as it reports the treatment.
        "measurement": {
            "branch_macro_pass_fraction": round(_mean(macro_fractions), 4),
            "executions": sum(report.executions for report in reports),
            "unique_tests": sum(report.unique_tests for report in reports),
            # Administration and validity, kept apart: a phase killed at its ceiling ran and
            # ran out of road, a phase with no artifact never handed the next one anything.
            "censored_phases": sorted(name for name, state in phase_states if state == PHASE_CENSORED),
            "invalid_phases": sorted(name for name, state in phase_states if state == PHASE_TREATMENT_INVALID),
        },
        "efficiency": {
            "wall_clock_seconds": round(sum(strategy["seconds"] for strategy in strategies), 3),
            "agent_invocations": sum(strategy["agent_invocations"] for strategy in strategies),
            "mean_seconds_per_attempt": round(_mean(strategy["seconds"] for strategy in strategies), 3),
        },
        "process": {
            "phase_failures": sum(strategy["phase_failures"] for strategy in strategies),
            "nonzero_returncodes": sum(1 for record in provenance if record.get("returncode")),
            "mean_compression_ratio": round(_mean(compaction_ratios), 4) if compaction_ratios else None,
        },
        "stability": {
            "resolve_rate_stdev": round(_stdev(resolve_rates), 4),
            "mean_pass_fraction_stdev": round(_stdev(pass_fractions), 4),
        },
    }
    # Only a lane whose cells delegated (F, G) has this key, so A-E summaries stay as they were.
    delegations = [strategy["delegation"] for strategy in strategies if strategy.get("delegation")]
    if delegations:
        summary["delegation"] = summarize_delegation(delegations)
    return summary


def _rate(part: int, whole: int) -> Optional[float]:
    return round(part / whole, 4) if whole else None


def summarize_delegation(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Lanes F and G across their cells: how often the plan was valid, overlaps, and true wall time against session time.

    ``wall_seconds`` adds up each cell's measured wall time; ``session_seconds`` adds up its sessions'
    times, which parallel children push above the wall time. ``wall_ceiling_seconds`` is lane B's
    ceiling, cell by cell, and ``session_budget_seconds`` the session time the cells were granted.
    The plan-valid rate is over the cells that ran a planning session: a cleanroom cell never did.
    A field a record lacks counts as nothing, so a partial run.json still compares.
    """

    def total(key: str) -> float:
        return sum(record.get(key) or 0 for record in records)

    planned_cells = [record for record in records if record.get("outcome") != CLEANROOM_UNSUPPORTED]
    valid = sum(1 for record in planned_cells if record.get("plan_valid"))
    planned = int(total("children_planned"))
    held = sum(len(record.get("children_held_by_overlap") or ()) for record in records)
    outcomes: dict[str, int] = {}
    for record in records:
        outcome = str(record.get("outcome"))
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    return {
        "cells": len(records),
        "plans_valid": valid,
        "plan_valid_rate": _rate(valid, len(planned_cells)),
        "outcomes": dict(sorted(outcomes.items())),
        "children_planned": planned,
        "children_run": int(total("children_run")),
        "children_done": int(total("children_done")),
        "children_held_by_overlap": held,
        "overlap_hold_rate": _rate(held, planned),
        "max_concurrent_children": max((record.get("max_concurrent_children") or 0 for record in records), default=0),
        "wall_seconds": round(total("wall_seconds"), 3),
        "mean_wall_seconds": round(_mean(record.get("wall_seconds") or 0 for record in records), 3),
        "session_seconds": round(total("session_seconds"), 3),
        "wall_ceiling_seconds": int(total("wall_ceiling_seconds")),
        "session_budget_seconds": int(total("session_budget_seconds")),
    }


def _macro(summary: dict[str, Any]) -> float:
    return (summary.get("measurement") or {}).get("branch_macro_pass_fraction", 0.0)


def _exclusion_reason(before: dict[str, Any], after: dict[str, Any]) -> Optional[str]:
    """Why this pair cannot be subtracted, or None if it can.

    Both sides have to be outcomes the provider actually produced, under treatments the
    lanes actually administered. Subtracting a refused cell from a served one measures the
    outage; subtracting a cell that never got its research artifact measures the gap.
    """
    pair = (before, after)
    if any(summary.get("provider_validity", VALID) != VALID for summary in pair):
        return "no provider-valid pair"
    if any(summary.get("treatment_validity", TREATMENT_VALID) != TREATMENT_VALID for summary in pair):
        return "required phase artifact missing: the treatment was not administered"
    return None


# Lanes F and G against the control, then against each other: F - G is running the children at
# once rather than in turn, with the same kind of plan. Never against C-E, which split differently.
DELEGATION_COMPARISONS = (("B", "F"), ("B", "G"), ("G", "F"))
DELEGATION_TREATMENTS = {
    ("B", "F"): "lane plan, children in parallel",
    ("B", "G"): "lane plan, children in series",
    ("G", "F"): "children in parallel rather than in series",
}


def _true_wall(summary: dict[str, Any]) -> float:
    """A lane's measured wall time: F and G record their own; for a lane whose sessions run one at a time it is their sum."""
    delegation = summary.get("delegation")
    return delegation["wall_seconds"] if delegation else summary["efficiency"]["wall_clock_seconds"]


def lane_deltas(summaries: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Marginal contribution of each treatment: B-A, C-B, D-C, E-D, then F-B, G-B and F-G when F or G ran.

    Only adjacent lanes are compared, because that adjacency is what isolates a single
    treatment. Comparing E to A would measure four changes at once. F and G are compared with
    lane B, their control, and with each other.
    """
    by_lane = {summary["lane"]: summary for summary in summaries}
    ordered = [lane for lane in ALL_LANES if lane in by_lane]
    pairs = [(previous, current, LANE_TREATMENTS.get(current, "")) for previous, current in zip(ordered, ordered[1:])]
    pairs += [
        (previous, current, DELEGATION_TREATMENTS[(previous, current)])
        for previous, current in DELEGATION_COMPARISONS
        if previous in by_lane and current in by_lane
    ]
    deltas = []
    for previous, current, treatment in pairs:
        before, after = by_lane[previous], by_lane[current]
        reason = _exclusion_reason(before, after)
        if reason:
            deltas.append(
                {
                    "comparison": f"{current} - {previous}",
                    "treatment": treatment,
                    "status": "unavailable",
                    "reason": reason,
                }
            )
            continue
        delta = {
            "comparison": f"{current} - {previous}",
            "treatment": treatment,
            "status": VALID,
            "resolve_rate": round(after["primary"]["resolve_rate"] - before["primary"]["resolve_rate"], 4),
            "near_resolve_rate": round(after["primary"]["near_resolve_rate"] - before["primary"]["near_resolve_rate"], 4),
            "mean_pass_fraction": round(after["primary"]["mean_pass_fraction"] - before["primary"]["mean_pass_fraction"], 4),
            # The same delta under equal branch weights. It does not overrule the pooled
            # figure; it says whether the pooled figure survives a change of weighting.
            "branch_macro_pass_fraction": round(_macro(after) - _macro(before), 4),
            "agent_invocations": after["efficiency"]["agent_invocations"] - before["efficiency"]["agent_invocations"],
            "wall_clock_seconds": round(
                after["efficiency"]["wall_clock_seconds"] - before["efficiency"]["wall_clock_seconds"], 3
            ),
        }
        if current in DELEGATION_LANES:
            # wall_clock_seconds sums session times; a lane with parallel children needs its measured wall time beside it.
            delta["true_wall_seconds"] = round(_true_wall(after) - _true_wall(before), 3)
        deltas.append(delta)
    return deltas


LANE_TREATMENTS = {
    "A": "one session, raw objective",
    "B": "bounded slice context (shipped harness)",
    "C": "Research -> Plan -> Implement",
    "D": "RPI + intentional compaction",
    "E": "RPI + compaction + J-Space",
    # Opt-in (DELEGATION_LANES): compared with B and with each other, never in the A-E chain.
    "F": "lane plan, children as parallel supervised lanes",
    "G": "lane plan, children one after another",
}


def build_comparison(
    run_dir: Path,
    lanes: Sequence[str],
    repeats: int,
    telemetry: Optional[Telemetry] = None,
    include_stop_gate: bool = True,
) -> dict[str, Any]:
    """Score every cell that has eval output and reduce it to one comparison.

    With ``include_stop_gate``, a gated run's round records under ``judge/`` are summarized too.
    """
    run_dir = Path(run_dir)
    summaries = []
    for lane in lanes:
        reports = []
        for repeat in range(1, repeats + 1):
            cell_dir = run_dir / lane / f"r{repeat}"
            if not cell_dir.is_dir():
                continue
            # ProgramBench scores a <lane>/r<repeat> directory, every instance at once, after the
            # whole matrix ran, so the score span sits beside the cells rather than inside one.
            with tracing.span(telemetry, "boundroom.benchmark.score", lane=lane, repeat=repeat) as score_span:
                report = score_and_write(cell_dir)
                if tracing.enabled(telemetry):
                    administered = all(
                        record.get("treatment_validity", TREATMENT_VALID) == TREATMENT_VALID
                        for record in _load_provenance(cell_dir)
                    )
                    tracing.annotate(
                        telemetry,
                        score_span,
                        instance_count=report.instance_count,
                        resolve_rate=report.resolve_rate,
                        mean_pass_fraction=report.mean_pass_fraction,
                        treatment_validity=TREATMENT_VALID if administered else TREATMENT_INVALID,
                        report_sha256=tracing.file_sha256(cell_dir / REPORT_FILENAME),
                    )
            reports.append(report)
        if reports or (run_dir / lane).is_dir():
            summaries.append(summarize_lane(run_dir, lane, repeats, reports))
    comparison: dict[str, Any] = {
        "lanes": summaries,
        "deltas": lane_deltas(summaries),
        "note": ("Primary metric is ProgramBench correctness. A lane that saves context but loses resolve rate is worse."),
    }
    gate = summarize_rounds(run_dir, repeats) if include_stop_gate else None
    if gate is not None:
        comparison["stop_gate"] = gate
    return comparison


def render_comparison_markdown(comparison: dict[str, Any]) -> str:
    lines = ["# Lane comparison", "", "## Primary outcome (ProgramBench)", ""]
    lines.append(
        "| lane | treatment | provider | administered | resolve | near | mean pass | macro pass "
        "| executions | censored | no artifact | stdev(resolve) | agent calls | wall s |"
    )
    lines.append("|---|---|---|---|---:|---:|---:|---:|---:|---|---|---:|---:|---:|")
    for summary in comparison["lanes"]:
        primary, efficiency, stability = summary["primary"], summary["efficiency"], summary["stability"]
        measurement = summary.get("measurement") or {}
        censored = "+".join(sorted(set(measurement.get("censored_phases") or []))) or "-"
        no_artifact = "+".join(sorted(set(measurement.get("invalid_phases") or []))) or "-"
        lines.append(
            f"| {summary['lane']} | {LANE_TREATMENTS.get(summary['lane'], '')} "
            f"| {summary.get('provider_validity', VALID)} "
            f"| {summary.get('treatment_validity', TREATMENT_VALID)} "
            f"| {primary['resolve_rate']:.1%} | {primary['near_resolve_rate']:.1%} "
            f"| {primary['mean_pass_fraction']:.1%} | {measurement.get('branch_macro_pass_fraction', 0.0):.1%} "
            f"| {measurement.get('executions', 0)} | {censored} | {no_artifact} "
            f"| {stability['resolve_rate_stdev']:.3f} "
            f"| {efficiency['agent_invocations']} | {efficiency['wall_clock_seconds']:.0f} |"
        )
    lines += [
        "",
        "`mean pass` is ProgramBench's own score, pooled over test branches, and stays the primary",
        "outcome. `macro pass` weights every branch equally over the same results: where the two",
        "disagree, the lane ordering depends on how often each branch happened to run rather than",
        "on the submission. `censored` names the phases killed at their ceiling - a censored lane",
        "reports its budget as much as its treatment. `no artifact` names the phases that owed",
        "the next one a typed artifact and produced none: those lanes ran something, but not the",
        "treatment their name claims, so `administered` reads invalid and they leave the deltas.",
    ]

    invalid = [summary for summary in comparison["lanes"] if summary.get("provider_validity", VALID) != VALID]
    if invalid:
        lines += [
            "",
            "## Provider validity",
            "",
            "The provider refused to serve part or all of these lanes. Their scores are kept as",
            "diagnostics and excluded from the deltas below: a rate limit is not a treatment.",
            "",
        ]
        lines += [
            f"- {summary['lane']}: {summary['provider_validity']} "
            f"- diagnostic score {summary['primary']['mean_pass_fraction']:.1%}"
            for summary in invalid
        ]

    unadministered = [
        summary for summary in comparison["lanes"] if summary.get("treatment_validity", TREATMENT_VALID) != TREATMENT_VALID
    ]
    if unadministered:
        lines += [
            "",
            "## Treatment validity",
            "",
            "A required phase artifact never arrived in these lanes, so the phases after it had",
            "no handoff to work from and the lane stopped. Their scores are kept as diagnostics",
            "and excluded from the deltas below: this is an unrun treatment, not a weak one.",
            "",
        ]
        lines += [
            f"- {summary['lane']}: no artifact from "
            f"{'+'.join(sorted(set((summary.get('measurement') or {}).get('invalid_phases') or []))) or 'a required phase'}"
            f" - diagnostic score {summary['primary']['mean_pass_fraction']:.1%}"
            for summary in unadministered
        ]

    lines += ["", "## Marginal contribution of each treatment", ""]
    comparable = [delta for delta in comparison["deltas"] if delta.get("status", VALID) == VALID]
    if comparable:
        lines.append("| comparison | treatment added | resolve | near | mean pass | macro pass | agent calls | wall s |")
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
    else:
        lines.append("No comparison had a valid pair on both sides; this run measures nothing.")
    for delta in comparable:
        lines.append(
            f"| {delta['comparison']} | {delta['treatment']} | {delta['resolve_rate']:+.1%} "
            f"| {delta['near_resolve_rate']:+.1%} | {delta['mean_pass_fraction']:+.1%} "
            f"| {delta.get('branch_macro_pass_fraction', 0.0):+.1%} "
            f"| {delta['agent_invocations']:+d} | {delta['wall_clock_seconds']:+.0f} |"
        )

    excluded = [delta for delta in comparison["deltas"] if delta.get("status", VALID) != VALID]
    if excluded:
        lines += ["", "Comparisons excluded:", ""]
        lines += [f"- {delta['comparison']}: {delta['status']} - reason: {delta['reason']}" for delta in excluded]

    lines += _delegation_markdown(comparison)

    failures = [
        (summary["lane"], summary["process"]["phase_failures"], summary["process"]["nonzero_returncodes"])
        for summary in comparison["lanes"]
    ]
    if any(phase or rc for _, phase, rc in failures):
        lines += ["", "## Process failures", "", "| lane | phase failures | nonzero exits |", "|---|---:|---:|"]
        lines += [f"| {lane} | {phase} | {rc} |" for lane, phase, rc in failures]

    skips = [(summary["lane"], summary["skipped"]) for summary in comparison["lanes"] if summary.get("skipped")]
    if skips:
        lines += [
            "",
            "## Unrun cells",
            "",
            "A skipped cell was never administered, so its lane's rates are computed over fewer",
            "attempts. Read a skipped lane as unrun, not as a treatment that underperformed.",
            "",
            "| lane | skipped cells |",
            "|---|---:|",
        ]
        lines += [f"| {lane} | {count} |" for lane, count in skips]

    administered = [(s["lane"], s["jspace"]) for s in comparison["lanes"] if s.get("jspace")]
    if administered:
        lines += ["", "## J-Space artifact administered", ""]
        lines += [
            f"- lane {lane}: `{record['source']}` at `{record['revision']}`, `{record['artifact']}` sha256 `{record['sha256']}`"
            for lane, record in administered
        ]

    gate = comparison.get("stop_gate")
    if gate:
        settings = gate["settings"]
        lines += [
            "",
            "## Stop gate",
            "",
            f"Ran {gate['repeats_run']} of at most {gate['ceiling']} repeats; stopped by {gate['stopped_by']}. "
            f"A round stops the run when every cell passes {settings['pass_fraction']:.1%} of ProgramBench's tests "
            f"and the judge scores it at least {settings['min_score']}, from round {settings['min_repeats']} on.",
            "",
            "| round | decision | reason |",
            "|---:|---|---|",
        ]
        lines += [f"| {entry['round']} | {entry['decision']} | {entry['reason']} |" for entry in gate["rounds"]]

    lines += ["", comparison["note"], ""]
    return "\n".join(lines)


def _rate_text(rate: Optional[float]) -> str:
    return "-" if rate is None else f"{rate:.1%}"


def _delegation_markdown(comparison: dict[str, Any]) -> list[str]:
    """The section on lanes F and G, or nothing when neither ran."""
    rows = [(summary["lane"], summary["delegation"]) for summary in comparison["lanes"] if summary.get("delegation")]
    if not rows:
        return []
    lines = [
        "",
        "## Delegation (lanes F and G)",
        "",
        "| lane | plans valid | plan-valid rate | children planned | run | done | held by overlap "
        "| most at once | wall s | session s | wall ceiling s | session granted s |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    lines += [
        f"| {lane} | {record['plans_valid']}/{record['cells']} | {_rate_text(record['plan_valid_rate'])} "
        f"| {record['children_planned']} | {record['children_run']} | {record['children_done']} "
        f"| {record['children_held_by_overlap']} | {record['max_concurrent_children']} "
        f"| {record['wall_seconds']:.0f} | {record['session_seconds']:.0f} "
        f"| {record['wall_ceiling_seconds']} | {record['session_budget_seconds']} |"
        for lane, record in rows
    ]
    true_wall = [delta for delta in comparison["deltas"] if "true_wall_seconds" in delta]
    lines += [
        "",
        "`wall s` is each cell's measured wall time, added up; `session s` adds up its sessions' times, as",
        "`wall s` in the tables above does for every lane. Parallel children push session time above wall",
        "time. F and G's measured wall time includes the harness's own work between sessions (workspace",
        "copies, snapshots, landing); lane B's is its one session's time. F and G have lane B's wall-clock",
        "ceiling and may be granted more session time: that is",
        "reported, not controlled. An invalid plan is an outcome of the treatment, so its cell stays in the",
        "comparison: a low plan-valid rate is a finding.",
    ]
    if true_wall:
        lines += ["", "| comparison | measured wall s |", "|---|---:|"]
        lines += [f"| {delta['comparison']} | {delta['true_wall_seconds']:+.0f} |" for delta in true_wall]
    return lines


def write_comparison(comparison: dict[str, Any], run_dir: Path) -> Path:
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / COMPARISON_FILENAME).write_text(json.dumps(comparison, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    path = run_dir / COMPARISON_MARKDOWN
    path.write_text(render_comparison_markdown(comparison), encoding="utf-8")
    return path


def run_experiment(
    run_dir: Path,
    instances: Sequence[str],
    adapter_factory: AdapterFactory,
    repo_root: Path,
    lanes: Sequence[str] = ALL_LANES,
    repeats: int = 1,
    eval_runner: Optional[EvalRunner] = None,
    score: bool = True,
    telemetry: Optional[Telemetry] = None,
    stop_gate: Optional[StopGate] = None,
    *,
    now: Callable[[], datetime] = _utc_now,
    environ: Optional[Mapping[str, str]] = None,
    repo_sha: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Run the full matrix, optionally evaluate and score it.

    With ``stop_gate``, ``repeats`` is a ceiling: each round is evaluated as soon as it
    finishes, and the experiment stops after the first round the gate passes. It needs
    ``eval_runner``, because the gate reads ProgramBench's tests before any judge.

    ``telemetry`` traces the experiment; pass the same handle to the adapter factory, so the
    sessions nest under their cells. Absent, the run is untraced and each run.json says so.
    The caller flushes it.

    ``now`` and ``environ`` are handed to every cell. ``repo_sha`` is the commit every cell
    records; absent, ``repo_root``'s HEAD is read once, when the experiment starts, so the
    experiment span and every run.json name the same commit.
    """
    if stop_gate is not None and eval_runner is None:
        raise ValueError("the stop gate needs eval: it reads ProgramBench's tests before the judge")
    if stop_gate is not None and stop_gate.min_repeats > repeats:
        raise ValueError(f"min_repeats ({stop_gate.min_repeats}) is above the repeats ceiling ({repeats})")
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    handle = telemetry or tracing.untraced()
    traced = tracing.enabled(handle)
    sha = repo_sha if repo_sha is not None else _repo_sha(repo_root)

    with (
        tracing.recorded_run(handle),
        tracing.span(
            handle,
            "boundroom.benchmark.experiment",
            run_dir=str(run_dir),
            lanes=list(lanes),
            repeats=repeats,
            instance_count=len(instances),
            # The commit every cell records, on the span only when someone will read it.
            repo_sha=sha if traced else None,
        ) as experiment,
    ):
        # Built once and handed to every cell, so no lane can record different settings.
        settings = handle.settings.report(trace_id=telemetry_module.trace_id(experiment))
        repeats_run = 0
        # interleave orders the schedule by repeat, so each group is one round.
        for repeat, group in groupby(interleave(instances, lanes, repeats), key=attrgetter("repeat")):
            round_cells = list(group)
            for cell in round_cells:
                _attempt_cell(
                    cell, run_dir, adapter_factory, repo_root, handle, traced, settings, now=now, environ=environ, repo_sha=sha
                )
            repeats_run = repeat
            if stop_gate is None:
                continue
            assert eval_runner is not None
            for cell_dir in cell_dirs(run_dir, lanes, repeat, first=repeat):
                eval_runner.evaluate(cell_dir)
            if stop_gate.decide(run_dir, repeat, round_cells, ceiling=repeats)["decision"] == STOP:
                break

        if eval_runner is not None and stop_gate is None:
            for cell_dir in cell_dirs(run_dir, lanes, repeats):
                eval_runner.evaluate(cell_dir)

        if not score:
            return None
        # The gate's summary is read back from the round records it just wrote, as compare does.
        comparison = build_comparison(run_dir, lanes, repeats_run, telemetry=handle, include_stop_gate=stop_gate is not None)
        write_comparison(comparison, run_dir)
        return comparison


def _attempt_cell(
    cell: Cell,
    run_dir: Path,
    adapter_factory: AdapterFactory,
    repo_root: Path,
    handle: Telemetry,
    traced: bool,
    settings: dict[str, Any],
    *,
    now: Callable[[], datetime],
    environ: Optional[Mapping[str, str]],
    repo_sha: str,
) -> None:
    """Run one cell, or record why it could not run, inside its own span."""
    with tracing.span(
        handle, "boundroom.benchmark.cell", lane=cell.lane, repeat=cell.repeat, instance=cell.instance_id
    ) as cell_span:
        try:
            adapter = adapter_factory(cell.lane)
        except JSpaceUnavailable as error:
            provenance = skip_cell(
                cell, run_dir, repo_root, str(error), telemetry=settings, now=now, environ=environ, repo_sha=repo_sha
            )
        else:
            provenance = run_cell(
                cell, run_dir, adapter, repo_root, telemetry=settings, now=now, environ=environ, repo_sha=repo_sha
            )
        if traced:
            instance_dir = cell.directory(run_dir)
            tracing.annotate(
                handle,
                cell_span,
                skipped=bool(provenance.get("skipped")),
                provider_validity=provenance.get("provider_validity"),
                returncode=provenance.get("returncode"),
                run_json_sha256=tracing.file_sha256(instance_dir / PROVENANCE_FILENAME),
                submission_sha256=tracing.file_sha256(instance_dir / "submission.tar.gz"),
            )


__all__ = [
    "COMPARISON_FILENAME",
    "COMPARISON_MARKDOWN",
    "PROVIDER_DEGRADED",
    "PROVIDER_UNAVAILABLE",
    "TREATMENT_INVALID",
    "TREATMENT_VALID",
    "VALID",
    "Cell",
    "LANE_TREATMENTS",
    "PROVENANCE_FILENAME",
    "REPORT_FILENAME",
    "build_comparison",
    "classify_provider_validity",
    "cell_dirs",
    "default_adapter_factory",
    "interleave",
    "lane_deltas",
    "render_comparison_markdown",
    "run_cell",
    "skip_cell",
    "run_experiment",
    "summarize_lane",
    "write_comparison",
]
