"""Run queued slices in supervised lanes (SPEC-014 RA-LANE-005, RA-LANE-006, RA-LANE-007).

``run_lanes`` is ``run_next`` with each slice in its own Git worktree, and with several slices at
once when the queue allows it. ``run_next._run`` sets the run up and hands it to ``LaneRun``, the
lane controller. The controller admits slices and runs each in a ``Lane``, whose hooks put the
claimed slice in a worktree; each lane runs ``run_next``'s own steps for one slice
(``run_next.slice_steps``), so the claim, the judging and the reports are ``run_next``'s.

- **Before anything.** A run inside a supervised slice and a board are refused, the run lock is
  taken, and ``lane_recovery``'s start check refuses while a slice is ``in_progress`` or an attempt
  record is open or unreadable. A detached ``HEAD`` is refused: integration moves a branch. A queue
  whose ``max_lanes`` is above 1 must name its ``integration_validations``.
- **Admission.** ``lane_admission.admit`` picks the slices to start, each time a lane starts or
  ends, up to the ceiling, the slices admissible beside the running lanes, and what is left of the
  run's autonomous budget. With no lane running, its first slice is the one
  ``policy.select_next_slice`` returns, so with one lane the order is ``run_next``'s.
- **One process does the supervising.** Every lane's steps run in this process's main thread, one
  at a time; only waiting for a runner happens beside them, in a thread per runner. So queue writes,
  attempt records, Git and integration never race, and an interrupt lands where Python delivers it.
- **Before the claim.** A lane worktree kept from an earlier slice, or a repository worktree dirty
  outside the paths the supervisor owns, is refused. Then the attempt record is written.
- **After the claim.** ``lane_workspace`` makes the worktree at the integration head, and runs the
  queue's ``lane_setup`` commands in it. The runner runs there, in its own process group, with the
  prompt, profile and paths of that worktree. The slice is measured, replayed and judged there.
- **Integration**, one finished lane at a time, in the order they finish (SPEC-014 "Integration"):
  a verdict other than ``done`` isn't integrated; a lane that left anything uncommitted fails with
  ``lane_uncommitted_changes``; if the branch hasn't moved since the lane started it is
  fast-forwarded to the judged head; if this run's own last integration moved it, the judged head
  is merged with a merge commit the controller makes in a scratch worktree; anything else that
  moved it is refused. A conflict fails the slice with ``lane_integration_conflict``. The queue's
  ``lane_setup`` and ``integration_validations`` run in the scratch worktree at the merge commit,
  and a failure fails it with ``lane_integration_validation``. Only once they pass is the branch
  fast-forwarded to the merge commit, so a refused merge never touches it. The lane's own commits
  keep their SHAs. Then the queue records ``done``, the record is closed, the handoff is copied to
  where ``run_next`` leaves it, and the worktree and its branch are removed.
- **Stopping.** A lane that stops the run (failed, blocked, ``stop_for_review`` or refused) closes
  admission. Lanes already running finish, are judged, and a ``done`` one is still integrated
  (SPEC-014 decision 4, as proposed). A finished lane is judged against the queue with the lanes
  still running seen as not yet started, so their slices count as the queue's next ones.
- **Interrupts.** Ctrl-C, ``SIGTERM`` and ``SIGHUP`` stop every runner's process group, with one
  shared grace period, and record each lane's slice as failed (``lane_recovery``). A lane that was
  integrating stays ``in_progress`` for ``--reconcile``, and a merge it had begun is abandoned. An
  error inside the controller stops the running lanes the same way before it stops the run.
- ``--reconcile`` resolves what an interrupted run left, from the attempt records.
- **Lane plans** (RA-LANE-007, ``lane_plan``). When a lane's runner exits 0 having written a
  ``lane_plan`` into its handoff, the controller holds that exit code back from the lane's steps.
  It checks the plan; a refused plan fails the slice with ``lane_plan_invalid``. Otherwise it runs
  the plan's children as ``ChildLane``s, each a fresh runner in its own worktree, made from the
  parent's lane branch, judged by the slice gates against a queue of its own and landed on the
  parent's lane branch, in the parent's worktree. A delegating parent lends its lane slot to its
  children, and each child beyond the first takes another. A ``revise_after`` plan gets one
  revision session for the parent, in the parent's worktree. Once every child is done, or one
  failed, the lane's steps are sent the exit code and resume: they judge the parent as one slice
  with the handoff ``Lane.delegated`` returns, the composed final-check handoff or the failure,
  and integrate it as any lane, with ``integration_validations`` at its final head before a
  fast-forward. The run's budget is charged a plan's children when the plan is accepted.
- **Telemetry** (RA-LANE-009, ``lane_telemetry``). A ``boundroom.lanes.run`` span holds one
  ``boundroom.lane`` span per lane, each started in the lane's own context with its parent passed:
  the lanes span, or a child lane's parent's lane span. run_next's spans for the slice sit under
  it. Admission and lane starts record ``boundroom.lanes.admission`` and ``boundroom.lanes.active``.
  The lane root reads ``<lane-root>`` in every attribute, and a run marker in the lane root tells
  ``operator_status`` which run's attempts are in flight.

With a ceiling of one, the queue writes, decision reports and exit codes are ``run_next``'s, apart
from the fields that name the worktree (SPEC-014 invariant 6; ``test_run_lanes_parity.py``).
"""

from __future__ import annotations

import argparse
import contextvars
import json
import os
import queue
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable, Collection, Generator, Mapping, Optional, Sequence, cast

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from automation.supervisor import (  # noqa: E402
    kanban_projection,
    lane_admission,
    lane_plan,
    lane_recovery,
    lane_telemetry,
    lane_workspace,
    policy,
    run_next,
    runner_profile,
    settings,
    telemetry,
    telemetry_metrics,
)

REFUSED = 2  # refused before claiming, or a claimed slice failed under the supervisor, as run_next
EX_USAGE = 64  # sysexits.h, as run_next
EX_CONFIG = 78  # sysexits.h, as run_next
INTERRUPTED = 130  # 128 + SIGINT, what a shell reports for Ctrl-C
LANE_REPORT_KEY = "lane"
DELEGATION_REPORT_KEY = "delegation"


def build_parser() -> argparse.ArgumentParser:
    """``run_next``'s command line, plus the lane flags. The settings registry lists every option (SPEC-008)."""
    parser = run_next.build_parser()
    parser.description = (
        "Run queued slices in supervised lanes, each in its own Git worktree, several at once when the queue's "
        "policy.max_lanes allows it (SPEC-014). Works with the JSON queue only."
    )
    parser.add_argument(
        "--max-lanes",
        type=int,
        help="Lower the queue's policy.max_lanes for this run; never raise it.",
    )
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help="Resolve the slices an interrupted run left in_progress, from its lane attempt records, then stop. "
        "With --dry-run, print what it would record and change nothing.",
    )
    parser.add_argument(
        "--recover",
        action="store_true",
        help="Recover what a killed run left: keep each lane's work at refs/boundroom/checkpoints/<run_id>/<slice_id>, "
        "put each slice that never landed back in the queue, remove the lanes' worktrees, then stop; run_lanes then "
        "continues. With --dry-run, print what it would do and change nothing.",
    )
    parser.add_argument(
        "--keep-proof-files",
        action="store_true",
        help="Keep the proof files a landed lane made and didn't commit, beside its handoff, as <handoff>.proofs/, "
        "instead of removing them with its worktree. Kept only where no later run sees them as a change: under a "
        "supervisor-owned path, or where Git ignores them.",
    )
    return parser


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    return build_parser().parse_args(argv)


# ---------------------------------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Ceiling:
    """The most lanes this run runs at once."""

    lanes: int


@dataclass(frozen=True)
class CeilingRefusal:
    message: str
    exit_code: int


def resolve_ceiling(policy_max_lanes: Optional[int], requested: Optional[int]) -> Ceiling | CeilingRefusal:
    """The queue's ``max_lanes`` (1 when absent), lowered by ``--max-lanes``, never raised."""
    queue_ceiling = 1 if policy_max_lanes is None else policy_max_lanes
    if requested is not None and requested < 1:
        return CeilingRefusal(f"stop: --max-lanes must be at least 1, not {requested}.", EX_USAGE)
    if requested is not None and requested > queue_ceiling:
        return CeilingRefusal(
            f"stop: --max-lanes {requested} is above the queue's max_lanes of {queue_ceiling}. "
            "A flag may lower the ceiling, never raise it; raising it is a reviewed change to the queue.",
            EX_CONFIG,
        )
    return Ceiling(queue_ceiling if requested is None else requested)


def integration_refusal(policy_max_lanes: Optional[int], integration_validations: Sequence[str]) -> Optional[str]:
    """Refuse a queue that allows several lanes but names no validations to run at a merge commit (SPEC-014)."""
    if (policy_max_lanes or 1) <= 1 or integration_validations:
        return None
    return (
        f"stop: the queue's policy.max_lanes is {policy_max_lanes}, and its policy.integration_validations is empty. "
        "Two slices that pass alone can land broken together, so a queue that allows several lanes must name the "
        "validations to run at each merge commit, such as its test suite."
    )


def delegation_refusal(slices: Sequence[dict], integration_validations: Sequence[str]) -> Optional[str]:
    """Refuse a queue whose slices may delegate but that names no validations to run at the commit that lands (SPEC-014).

    A delegating slice's children are each judged at their own heads, and its final head, the union
    of their work and of its own sessions', is judged on validations they ran elsewhere. Only the
    integration validations run at that head.
    """
    delegating = [
        record["slice_id"] for record in slices if record.get("delegation") is not None and record.get("status") != "done"
    ]
    if not delegating or integration_validations:
        return None
    return (
        f"stop: the queue gives delegation to {', '.join(delegating)}, and its policy.integration_validations is empty. "
        "Children that pass alone can land broken together, and nothing else runs the slice's validations at the "
        "commit that lands, so a queue with delegation must name the validations to run there, such as its test suite."
    )


def admit_step(queue_data: dict, include_blocked: bool, ceiling: int) -> run_next.NothingEligible | run_next.Selected:
    """The one slice a dry run packages: the first the admission rule would start, or what to print when none can."""
    admission = lane_admission.admit(queue_data, (), lane_admission.Limits(ceiling=ceiling, budget=1))
    if not admission.start:
        return run_next.nothing_eligible(queue_data, include_blocked)
    found = policy.find_slice(queue_data, admission.start[0])
    assert found is not None, admission.start[0]  # admit only starts slices the queue has
    return run_next.Selected(found)


def admission_lines(queue_data: dict, ceiling: int, budget: int) -> list[str]:
    """What a dry run says about admission: the slices it would start, those held and why, and the worst-case session time."""
    admission = lane_admission.admit(queue_data, (), lane_admission.Limits(ceiling=ceiling, budget=budget))
    lines = [f"lanes: ceiling {ceiling}; would start {', '.join(admission.start) or 'nothing'}"]
    for hold in admission.held:
        by = f" by {hold.held_by}" if hold.held_by else ""
        lines.append(f"lanes: held {hold.slice_id} ({hold.reason}{by})")
    timeout = queue_data["policy"]["handoff_timeout_seconds"]
    worst = sum(
        session_time(timeout, lane_plan.Delegation.of(found), bool(found.get("manual_proof")))
        for found in (policy.find_slice(queue_data, slice_id) or {} for slice_id in admission.start)
    )
    lines.append(f"lanes: worst-case session time {worst}s")
    return lines


def session_time(timeout: int, delegation: Optional[lane_plan.Delegation], proofs: bool = False) -> int:
    """A slice's worst-case session time: its runner's timeout, and for a slice that delegates, every child, one
    revision and, when it requires manual proofs, the session that makes them."""
    if delegation is None:
        return timeout
    return timeout + delegation.max_children * delegation.child_timeout_seconds + timeout + (timeout if proofs else 0)


def lane_budget(limit: int, started: int) -> int:
    """How many more lanes the run may start: its autonomous limit counts every lane started."""
    return max(0, limit - started)


def run_exit_code(stops: Sequence[int]) -> int:
    """The run's exit code, from the codes of the lanes that stopped it in the order they ended: the first that isn't 0."""
    return next((code for code in stops if code != 0), 0)


def dirty_refusal(dirty_paths: Sequence[str], supervisor_owned_paths: Sequence[str]) -> Optional[str]:
    """Refuse a repository worktree dirty outside supervisor-owned paths: integration moves its branch (SPEC-014)."""
    unexpected = policy.out_of_scope_paths(list(dirty_paths), [], list(supervisor_owned_paths))
    if not unexpected:
        return None
    return (
        "stop: the repository's worktree has changes outside the supervisor's own paths, and integrating a lane "
        "moves its branch. Commit or stash them first:\n- " + "\n- ".join(unexpected)
    )


def kept_refusal(kept: Sequence[lane_workspace.LaneWorktree]) -> Optional[str]:
    """Refuse to start a lane while one kept from an earlier slice is there, for a person to recover."""
    if not kept:
        return None
    return (
        f"stop: a lane worktree is kept at {kept[0].path} (branch {kept[0].branch or 'none'}) from an earlier slice. "
        "Recover its work, then remove it with 'git worktree remove' and delete its branch."
    )


def new_attempt_id(timestamp_token: str, token: str) -> str:
    """An attempt id: the run's timestamp token and a random token, safe as a path and ref component."""
    return lane_workspace.check_component(f"{timestamp_token}-{token}", "attempt id")


def interrupted_exit_code(error: KeyboardInterrupt) -> int:
    """128 plus the signal's number, as a shell reports a process a signal stopped: 130 for Ctrl-C."""
    if isinstance(error, lane_recovery.Terminated):
        return 128 + error.signum
    return INTERRUPTED


@dataclass(frozen=True)
class FastForward:
    """The branch is where the lane started: move it to the judged head."""


@dataclass(frozen=True)
class MergeOnto:
    """The branch moved since the lane started: merge the judged head onto *head*, where it is now."""

    head: str


@dataclass(frozen=True)
class IntegrationRefused:
    problem: str


def plan_integration(
    *, integration_ref: str, branch: Optional[str], head: Optional[str], base_sha: str, integrated_head: Optional[str]
) -> FastForward | MergeOnto | IntegrationRefused:
    """How a ``done`` lane lands (SPEC-014 "Integration", steps 2 and 3).

    The branch is merged onto only where this run's own last integration left it, *integrated_head*.
    Any other move was made by something outside the supervisor, so it is refused, as RA-LANE-005
    refused every move. With one lane the run never moves the branch while a lane runs, so a run of
    one lane only ever fast-forwards.
    """
    if branch != integration_ref:
        return IntegrationRefused(f"the repository is no longer on {integration_ref}")
    if head == base_sha:
        return FastForward()
    if head is None:
        return IntegrationRefused(f"Git couldn't read where {integration_ref} is")
    if head != integrated_head:
        return IntegrationRefused(
            f"{integration_ref} moved from {base_sha} to {head} while the lane ran, by a commit this run didn't "
            "integrate, and the supervisor merges only onto its own integrations"
        )
    return MergeOnto(head)


def judging_view(queue_data: dict, other_lanes: Collection[str]) -> dict:
    """The queue a finished lane is judged against: as the lanes that ended left it, with those still running not yet started.

    The next slice a handoff recommends is checked against the queue's own next slice. A slice
    another lane is running would otherwise read as no longer queued, and a recommendation of it,
    the slice a person would expect next, would stop the run for review.
    """
    return {
        **queue_data,
        "slices": [
            record | {"status": "queued"} if record["slice_id"] in other_lanes else record for record in queue_data["slices"]
        ],
    }


def merge_worktree(lane_worktree: Path) -> Path:
    """Where a lane's merge commit is made and validated: a scratch worktree beside the lane's own."""
    return lane_worktree.with_name(f"{lane_worktree.name}.merge")


def interrupt_plan(
    records: Sequence[lane_recovery.AttemptRecord],
) -> tuple[list[lane_recovery.AttemptRecord], list[lane_recovery.AttemptRecord]]:
    """Which attempts in flight an interrupt records as failed, and which it leaves ``in_progress``.

    Once integration has started, the judged head may already be on the branch, and only reconcile
    can tell, so those are left for it. Every other attempt failed, whether or not its runner started.
    A child lane lands on its parent's lane branch, never the repository's, so its record is always
    recorded: its slice's status is its parent's (``lane_recovery.record_interrupted_attempts``).
    """
    return [record for record in records if record.integration is None or record.is_child], [
        record for record in records if record.integration is not None and not record.is_child
    ]


def merge_message(slice_id: str, attempt_id: str) -> str:
    """The controller's merge commit message. It carries no trailer: the commit is the supervisor's own."""
    return f"Merge slice {slice_id} from lane {attempt_id}"


def supervisor_failure(slice_id: str, problem: str, worktree: Path) -> run_next.Failure:
    return run_next.Failure(
        f"Supervisor error integrating slice {slice_id}: {problem}. Its worktree is kept at {worktree}.",
        "supervisor_error",
        REFUSED,
    )


def merge_failure(
    slice_id: str, integration_ref: str, conflicted: Sequence[str], output: str, worktree: Path
) -> run_next.Failure:
    """A merge Git refused: a conflict when it left unmerged paths, a supervisor error otherwise."""
    if conflicted:
        return run_next.Failure(
            f"Merging slice {slice_id} onto {integration_ref} conflicts in: {', '.join(conflicted)}. Nothing was merged; "
            f"its worktree is kept at {worktree}.",
            "lane_integration_conflict",
            REFUSED,
        )
    return supervisor_failure(slice_id, f"git merge failed: {output.strip() or 'no output'}", worktree)


def validation_failure(
    slice_id: str, failed: lane_workspace.LaneSetupFailed, merge_sha: str, integration_ref: str, worktree: Path
) -> run_next.Failure:
    """An integration validation failed at the merge commit. The branch never moved, so the merge is undone."""
    detail = str(failed).removeprefix("lane setup command ")
    output = failed.output.strip()
    return run_next.Failure(
        f"Integration validation {detail} at merge commit {merge_sha} of slice {slice_id}. The merge was undone: "
        f"{integration_ref} doesn't contain it. Its worktree is kept at {worktree}."
        + (f"\nOutput, from the end:\n{output}" if output else ""),
        "lane_integration_validation",
        REFUSED,
    )


def final_check_failure(
    slice_id: str, failed: lane_workspace.LaneSetupFailed, head_sha: str, integration_ref: str, worktree: Path
) -> run_next.Failure:
    """An integration validation failed at a delegating parent's final head, before its fast-forward."""
    detail = str(failed).removeprefix("lane setup command ")
    output = failed.output.strip()
    return run_next.Failure(
        f"Integration validation {detail} at {head_sha}, the final head of slice {slice_id}'s child lanes. "
        f"{integration_ref} wasn't moved. Its worktree is kept at {worktree}."
        + (f"\nOutput, from the end:\n{output}" if output else ""),
        "lane_integration_validation",
        REFUSED,
    )


def resume(steps: Generator[run_next.Launch, int, Any], outcome: int | BaseException) -> Callable[[], run_next.Launch]:
    """Hand *steps*, waiting on a runner, its exit code, or raise in them what stopped the wait."""
    return partial(steps.throw, outcome) if isinstance(outcome, BaseException) else partial(steps.send, outcome)


def delegation_error(slice_id: str, doing: str, error: Exception) -> run_next.Failure:
    return run_next.Failure(f"Supervisor error delegating slice {slice_id}, {doing}: {error}", "supervisor_error", REFUSED)


def uncommitted_failure(what: str, left: Sequence[str], worktree: Path) -> run_next.Failure:
    """A lane, or a delegating parent's session, left changes its runner didn't commit."""
    return run_next.Failure(
        f"{what} left uncommitted changes, which integration would drop: {', '.join(left)}. Its worktree is kept at {worktree}.",
        "lane_uncommitted_changes",
        REFUSED,
    )


def plan_failure(slice_id: str, refusal: lane_plan.PlanRefusal) -> run_next.Failure:
    return run_next.Failure(refusal.reason(slice_id), lane_plan.PLAN_INVALID, REFUSED)


def child_merge_message(slice_id: str, child_id: str, attempt_id: str) -> str:
    """The controller's merge commit of a child onto its parent's lane branch. It carries no trailer."""
    return f"Merge child {child_id} of slice {slice_id} from lane {attempt_id}"


def symlinked_plan_paths(worktree: Path, raw_plan: Any) -> frozenset[str]:
    """The allowed paths in *raw_plan* that reach a symbolic link in *worktree*. A malformed plan names none."""
    children = raw_plan.get("children") if isinstance(raw_plan, dict) else None
    paths = [
        path
        for child in (children if isinstance(children, list) else [])
        if isinstance(child, dict) and isinstance(child.get("allowed_paths"), list)
        for path in child["allowed_paths"]
        if isinstance(path, str)
    ]
    return symlinked_paths(worktree, paths)


def symlinked_paths(worktree: Path, paths: Collection[str]) -> frozenset[str]:
    """The *paths* that are plain (``lane_plan.path_problem``) and reach a symbolic link in *worktree*."""
    found: set[str] = set()
    for path in paths:
        if lane_plan.path_problem(path) is not None:
            continue  # the plan check refuses it anyway, and it mustn't be walked
        current = worktree
        for component in path.rstrip("/").split("/"):
            current = current / component
            if current.is_symlink():
                found.add(path)
                break
    return frozenset(found)


# ---------------------------------------------------------------------------------------------------
# The shell: the lane controller run_next's _run hands the run to, and the lanes it runs
# ---------------------------------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


# What a runner's waiting thread hands back: its lane, and its exit code or what stopped the wait.
Finished = tuple["Lane | ChildLane", "int | BaseException"]


class LaneRun(run_next.Workspace):
    """The lane controller (SPEC-014): admits slices and runs each in a ``Lane``, up to the ceiling."""

    entry_point: settings.EntryPoint = "run_lanes"
    in_lane = True

    def __init__(
        self,
        repo_root: Path,
        environ: Mapping[str, str],
        *,
        queue_path: Path,
        lane_root: Path,
        integration_ref: str,
        ceiling: int,
        keep_proof_files: bool = False,
    ) -> None:
        super().__init__(repo_root)
        self.environ = environ
        self.queue_path = queue_path
        self.lane_root = lane_root
        self.integration_ref = integration_ref
        self.ceiling = ceiling
        # Keep a landed lane's proof files beside its handoff, rather than removing them with its worktree.
        self.keep_proof_files = keep_proof_files
        # The lanes in flight, in the order they started: from admission until their steps end.
        self.lanes: list[Lane] = []
        self.finished: queue.Queue[Finished] = queue.Queue()
        # Where this run's last integration left the branch: the one place a lane is merged onto.
        self.integrated_head: Optional[str] = None
        self.store = run_next.JsonQueue(queue_path, self.lane_slice_ids)
        # Lanes started this run, against its autonomous budget: a plan's children count from the plan's acceptance.
        self.started = 0
        self.policy: Optional[dict] = None  # the queue's policy as the run started: every lane is judged by it
        self.run: Optional[run_next.Run] = None
        # Telemetry (RA-LANE-009): the run's lanes span, every lane's parent, and the most lanes in flight so far by kind.
        self.span: Any = None
        self.peaks: dict[str, int] = {}
        self.live = lane_telemetry.LiveCounts()
        self.marked = False  # this run's marker is in the lane root

    def lane_slice_ids(self) -> frozenset[str]:
        """The slices of the lanes in flight, which the queue may hold ``in_progress`` beside each other."""
        return frozenset(lane.slice_id for lane in self.lanes)

    def lane_paths(self) -> frozenset[Path]:
        """The worktrees of the lanes in flight and of their children: these aren't kept from an earlier slice."""
        paths = {lane.workspace.path for lane in self.lanes if lane.workspace is not None}
        paths |= {child.workspace.path for lane in self.lanes for child in lane.children() if child.workspace is not None}
        return frozenset(paths)

    # --- the run -------------------------------------------------------------------------------------

    def supervise(self, run: run_next.Run) -> int:
        """Admit and run lanes until admission closes or nothing is left, then return the run's exit code."""
        if run.args.dry_run:
            return run_next.supervise_in_order(run, Lane(self))
        run.store = self.store
        self.run = run
        # A lane's worktree is under the user's state directory, and run_next's reasons quote it.
        run.tracer.hide_path(self.lane_root, "<lane-root>")
        # The lanes in flight now, read at each live export, and the peak so far (RA-LANE-009).
        run.tracer.observe("boundroom.lanes.active", self.live.points)
        run.tracer.start_live(("boundroom.lanes.active", "boundroom.lanes.peak"))
        self.marked = self._mark_run(run.tracer.run_id)
        interrupted = False
        try:
            with run.tracer.span(lane_telemetry.LANES_SPAN, ceiling=self.ceiling) as self.span:
                try:
                    code = self._admit_and_run(run)
                except Exception:
                    # An error in one lane's steps, or in the controller, mustn't leave the others unsupervised.
                    stopped = self.running()
                    lane_recovery.stop_lanes(stopped, lane_recovery.DEFAULT_STOP_GRACE_SECONDS)
                    self.interrupted(stopped, cause="the supervisor failed")
                    raise
                finally:
                    # An interrupt or an error leaves lanes in flight: end their spans inside the run's.
                    self._end_lane_spans()
                    self.live.counts = {"slice": 0, "child": 0}  # none runs once the run's flush reads it
                run.tracer.annotate(self.span, exit_code=code)
                return code
        except KeyboardInterrupt:
            # interrupt_handling stops the runners and records the slices next; interrupted() then
            # removes the marker, so until then the status still shows the run's lanes as in flight.
            interrupted = True
            raise
        finally:
            if not interrupted:
                self._unmark()

    # --- telemetry and the run marker (RA-LANE-009) ---------------------------------------------------

    def _unmark(self) -> None:
        if self.marked and self.run is not None:
            self.marked = False
            lane_recovery.remove_run_marker(self.lane_root, self.run.tracer.run_id)

    def _mark_run(self, run_id: str) -> bool:
        """Say in the lane root which run holds its open attempts, for ``operator_status``. A failure is a warning."""
        try:
            lane_recovery.write_run_marker(
                self.lane_root,
                lane_recovery.RunMarker(
                    run_id, os.getpid(), lane_recovery.timestamp(_now()), lane_recovery.process_start(os.getpid())
                ),
            )
        except OSError as error:
            print(f"warning: couldn't write the run marker in the lane root: {error}", file=sys.stderr)
            return False
        return True

    def _record_holds(self, held: Sequence[lane_admission.Hold]) -> None:
        assert self.run is not None
        for result, count in lane_telemetry.hold_results(held).items():
            self.run.tracer.metric("boundroom.lanes.admission", count, result=result)

    def _lanes_changed(self) -> None:
        """A lane or a child lane started or ended: update the count in flight, raise the peak, and export them live.

        ``boundroom.lanes.active`` reads ``self.live`` when metrics are collected, possibly from the
        live export's thread, so its counts are replaced whole, never changed in place.
        """
        assert self.run is not None
        children = sum(1 for lane in self.lanes for child in lane.children() if child.verdict is None)
        self.live.counts = {"slice": len(self.lanes), "child": children}
        for kind, count in lane_telemetry.raised_peaks(self.peaks, self.live.counts).items():
            self.peaks[kind] = count
            self.run.tracer.metric("boundroom.lanes.peak", count, kind=kind)
        self.run.tracer.live_changed()

    def _end_lane_spans(self) -> None:
        """End the span of every lane still in flight, and of each of its children, as interrupted. Closing twice does nothing."""
        for lane in self.lanes:
            units: list[tuple[Lane | ChildLane, Optional[lane_recovery.AttemptRecord]]] = [
                *((child, child.record) for child in lane.children()),
                (lane, lane.record or lane.last_record),
            ]
            for unit, record in units:
                self._close_span(unit, lane_telemetry.lane_end(record, queue_status=lane_telemetry.INTERRUPTED))

    def _close_span(self, unit: Lane | ChildLane, end: lane_telemetry.LaneEnd) -> None:
        assert self.run is not None
        self.run.tracer.close(unit.span, end.error, **end.attributes)

    def _admit_and_run(self, run: run_next.Run) -> int:
        stops: list[int] = []
        while True:
            reset = None if stops else run_next.queue_reset(self.store)
            if reset:
                # No slice starts from a queue someone else changed during the run to alter what it starts
                # (owner decisions on #323); a change that alters nothing it could start lets admission go on.
                print(reset, file=sys.stderr)
                stops.append(0)
            if not stops:
                queue_data = self.store.load()
                if self.policy is None:
                    self.policy = queue_data["policy"]
                budget = lane_budget(run.limit, self.started)
                admission = lane_admission.admit(
                    queue_data,
                    [lane.claim for lane in self.lanes if lane.claim is not None],
                    lane_admission.Limits(ceiling=self.slice_ceiling(), budget=budget),
                )
                self._record_holds(admission.held)
                if not admission.start and not self.lanes:
                    if budget:
                        run.tracer.mark("boundroom.select", result="none eligible")
                        for line in run_next.nothing_eligible(queue_data, run.args.include_blocked).lines:
                            print(line)
                    return run_exit_code(stops)
                for number, slice_id in enumerate(admission.start):
                    self.started += 1
                    # Each lane claims from the queue as it is now, with the lanes before it claimed.
                    stop = self._start(run, slice_id, queue_data if number == 0 else self.store.load())
                    # Counted as it starts: a slice admitted beside one that stopped the run never does.
                    run.tracer.metric("boundroom.lanes.admission", result="admitted")
                    self._lanes_changed()
                    if stop is not None:
                        stops.append(stop)
                        break
            if not self.lanes:
                return run_exit_code(stops)
            unit, outcome = self.finished.get()
            stop = self._finished(unit, outcome)
            if stop is not None:
                stops.append(stop)
            # A lane that ended may have freed a slot a delegating parent's next child can take.
            stops.extend(self._drive_all())

    def _finished(self, unit: Lane | ChildLane, outcome: int | BaseException) -> Optional[int]:
        """Hand a runner's outcome to whoever waits on it: a child's steps, a revision, or a lane's steps."""
        if isinstance(unit, ChildLane):
            assert unit.steps is not None  # a child only waits once its steps have started
            verdict = self._advance_child(unit, resume(unit.steps, outcome))
            if verdict is not None:
                unit.parent.child_ended(verdict)
            return None
        lane = unit
        if lane.delegation is not None and lane.delegation.revision is not None:  # the parent's revision session ended
            self._advance_revision(lane, resume(lane.delegation.revision, outcome))
            return None
        if lane.delegation is not None and lane.delegation.proof is not None:  # the parent's manual-proof session ended
            self._advance_proof(lane, resume(lane.delegation.proof, outcome))
            return None
        if isinstance(outcome, int) and outcome == 0 and self._begin_delegation(lane):
            return None  # its children run before its steps are sent the exit code
        assert lane.steps is not None  # a lane only waits once its steps have started
        return self._advance(lane, resume(lane.steps, outcome))

    # --- delegation (SPEC-014 "A dynamic workflow inside a slice") ------------------------------------

    def occupancy(self, lane: Lane) -> int:
        """The lane slots *lane* takes: one, or as many as its children running, when it delegates."""
        state = lane.delegation.state if lane.delegation is not None and not lane.delegation.resumed else None
        return lane_plan.occupancy(0 if state is None else len(state.running))

    def slice_ceiling(self) -> int:
        """The ceiling slice admission sees: the run's, less the slots children take beyond their parents' own."""
        return lane_plan.slice_ceiling(self.ceiling, [self.occupancy(lane) for lane in self.lanes])

    def child_slots(self, parent: Lane) -> int:
        assert parent.delegation is not None and parent.delegation.state is not None
        others = sum(self.occupancy(lane) for lane in self.lanes if lane is not parent)
        return lane_plan.child_slots(self.ceiling, parent.delegation.state.delegation.max_lanes, others)

    def _begin_delegation(self, lane: Lane) -> bool:
        """When the lane's runner handed it a lane plan, check it and start delegating. False when there is no plan."""
        handoff = lane.planning_handoff()
        if handoff is None:
            return False
        assert self.run is not None and lane.workspace is not None
        delegating = Delegating(exit_code=0, sessions=[handoff])
        lane.delegation = delegating
        # A slice that requires manual proofs gets a session for them once its children land (SPEC-014).
        needs_proofs = bool(lane.slice_record.get("manual_proof"))
        try:
            left = lane.uncommitted()
            if left:
                what = f"The planning session of slice {lane.slice_id}"
                delegating.outcome = uncommitted_failure(what, left, lane.workspace.path)
                return True
            checked = lane_plan.check_plan(
                handoff["lane_plan"],
                parent=lane.slice_record,
                supervisor_owned_paths=lane.queue_policy["supervisor_owned_paths"],
                handoff_status=handoff["status"],
                budget_left=lane_budget(self.run.limit, self.started),
                queue_slice_ids=[item["slice_id"] for item in self.store.load()["slices"]],
                symlinked_paths=symlinked_plan_paths(lane.workspace.path, handoff["lane_plan"]),
                session_files=lane.planning_files(handoff),
                proof_session=needs_proofs,
            )
        except Exception as error:  # noqa: BLE001 - fails this slice, not every lane of the run
            delegating.outcome = delegation_error(lane.slice_id, "checking its lane plan", error)
            return True
        if isinstance(checked, lane_plan.PlanRefusal):
            delegating.refusal = checked
            delegating.outcome = plan_failure(lane.slice_id, checked)
            return True
        delegation = lane_plan.Delegation.of(lane.slice_record)
        assert delegation is not None  # check_plan refuses a slice without one
        # The plan's children, and the manual-proof session, are charged to the run's budget now.
        self.started += len(checked.children) + (1 if needs_proofs else 0)
        delegating.state = lane_plan.begin(delegation, checked, needs_proofs=needs_proofs)
        return True

    def _drive_all(self) -> list[int]:
        stops: list[int] = []
        for lane in list(self.lanes):
            if lane.delegation is not None and not lane.delegation.resumed:
                stop = self._drive(lane)
                if stop is not None:
                    stops.append(stop)
        return stops

    def _drive(self, lane: Lane) -> Optional[int]:
        """Start what the parent's children allow now. Once they are done or one failed, resume the parent's steps."""
        delegating = lane.delegation
        assert delegating is not None and self.run is not None
        while delegating.outcome is None:
            assert delegating.state is not None
            step = lane_plan.next_step(delegating.state, self.child_slots(lane), lane.exclusive)
            if isinstance(step, lane_plan.StartChildren):
                for child_id in step.child_ids:
                    self._start_child(lane, child_id)
                    if any(not verdict.done for verdict in delegating.state.verdicts):
                        break  # a child that failed as it started stops new children, its batch's too
            elif isinstance(step, lane_plan.StartRevision):
                self._start_revision(lane)
            elif isinstance(step, lane_plan.StartProofSession):
                self._start_proof(lane)
            elif isinstance(step, lane_plan.Wait):
                return None
            elif isinstance(step, lane_plan.AllDone) and (lost := lane.lost_children()):
                delegating.outcome = run_next.Failure(
                    f"Supervisor error judging slice {lane.slice_id}: the commits of child lanes {', '.join(lost)} are no "
                    "longer on its lane branch, which a session of its own must have rewritten. Its worktree is kept.",
                    "supervisor_error",
                    REFUSED,
                )
            elif isinstance(step, lane_plan.AllDone):
                delegating.outcome = lane_plan.final_handoff(
                    lane.slice_record,
                    delegating.sessions,
                    delegating.state,
                    lane_recovery.timestamp(_now()),
                    proof_handoff=delegating.proof_handoff,
                )
            elif isinstance(step, lane_plan.ChildFailed):
                failure = lane_plan.child_failure(lane.slice_id, step.verdict)
                delegating.outcome = run_next.Failure(failure.reason, failure.code, failure.exit_code)
            else:
                delegating.outcome = run_next.Failure(
                    f"Supervisor error delegating slice {lane.slice_id}: no child can start of {', '.join(step.child_ids)}.",
                    "supervisor_error",
                    REFUSED,
                )
        delegating.resumed = True
        assert lane.steps is not None
        return self._advance(lane, partial(lane.steps.send, delegating.exit_code))

    def _start_child(self, parent: Lane, child_id: str) -> None:
        delegating = parent.delegation
        assert delegating is not None and delegating.state is not None
        delegating.state = lane_plan.started(delegating.state, [child_id])
        child = ChildLane(self, parent, delegating.state.child(child_id))
        delegating.children.append(child)
        assert self.run is not None
        child.span = self.run.tracer.open(
            lane_telemetry.LANE_SPAN,
            child.context,
            parent.span,
            **lane_telemetry.child_lane_start(child.slice_id, child_id, child.attempt_id, parent.attempt_id),
        )
        child.steps = child.child_steps()
        verdict = self._advance_child(child, partial(next, child.steps))
        self._lanes_changed()
        if verdict is not None:
            parent.child_ended(verdict)

    def _advance_child(self, child: ChildLane, step: Callable[[], run_next.Launch]) -> Optional[lane_plan.ChildVerdict]:
        """Run a child's steps until they wait on its runner, or return its verdict when they end."""
        try:
            request = child.context.run(step)
        except StopIteration as ended:
            child.verdict = ended.value
            verdict: lane_plan.ChildVerdict = ended.value
            reason = verdict.code if verdict.queue_status != "done" else None
            self._close_span(child, lane_telemetry.lane_end(child.record, queue_status=verdict.queue_status, reason_code=reason))
            self._lanes_changed()
            return ended.value
        child.start_runner(request, self.finished)
        return None

    def _start_revision(self, lane: Lane) -> None:
        delegating = lane.delegation
        assert delegating is not None and delegating.state is not None
        delegating.state = lane_plan.revision_started(delegating.state)
        try:
            lane.keep_session_handoff()
        except OSError as error:
            delegating.outcome = delegation_error(lane.slice_id, "keeping the plan its revision replaces", error)
            return
        delegating.revision = lane.revision_steps()
        # The parent's steps wait inside its planning session's span, so the revision gets a context of its own.
        delegating.revision_context = contextvars.copy_context()
        assert self.run is not None
        self.run.tracer.adopt(delegating.revision_context, lane.span)
        self._advance_revision(lane, partial(next, delegating.revision))

    def _advance_revision(self, lane: Lane, step: Callable[[], run_next.Launch]) -> None:
        assert lane.delegation is not None
        try:
            request = (lane.delegation.revision_context or lane.context).run(step)
        except StopIteration as ended:
            self._revision_ended(lane, ended.value)
            return
        lane.start_runner(request, self.finished)

    def _start_proof(self, lane: Lane) -> None:
        """Every child landed: run the parent's manual-proof session, in its worktree, at the final head."""
        delegating = lane.delegation
        assert delegating is not None and delegating.state is not None
        delegating.state = lane_plan.proof_session_started(delegating.state)
        try:
            lane.keep_session_handoff()
        except OSError as error:
            delegating.outcome = delegation_error(lane.slice_id, "keeping the handoff its manual-proof session replaces", error)
            return
        delegating.proof_head = lane_workspace.lane_head(lane._workspace(), self.environ)
        delegating.proof = lane.proof_steps()
        # Like the revision session, the proof session's span sits under the lane span, not the planning session's.
        delegating.proof_context = contextvars.copy_context()
        assert self.run is not None
        self.run.tracer.adopt(delegating.proof_context, lane.span)
        self._advance_proof(lane, partial(next, delegating.proof))

    def _advance_proof(self, lane: Lane, step: Callable[[], run_next.Launch]) -> None:
        assert lane.delegation is not None
        try:
            request = (lane.delegation.proof_context or lane.context).run(step)
        except StopIteration as ended:
            self._proof_ended(lane, ended.value)
            return
        lane.start_runner(request, self.finished)

    def _proof_ended(self, lane: Lane, result: dict | run_next.Failure) -> None:
        """Take the manual-proof session's handoff: its proofs go to the final check, or it ends the delegation."""
        delegating = lane.delegation
        assert delegating is not None and delegating.state is not None
        delegating.proof = None
        delegating.state = lane_plan.proof_session_ended(delegating.state)
        if isinstance(result, run_next.Failure):
            delegating.outcome = result
            return
        delegating.sessions.append(result)
        moved = lane_workspace.lane_head(lane._workspace(), self.environ)
        if "lane_plan" in result:
            delegating.outcome = run_next.Failure(
                f"The manual-proof session of slice {lane.slice_id} wrote a lane_plan in its handoff, and the slice can't "
                "delegate again.",
                lane_plan.PLAN_INVALID,
                REFUSED,
            )
        elif moved != delegating.proof_head:
            # It makes proofs of the work the children landed, not more work: the final check judges that head.
            delegating.outcome = run_next.Failure(
                f"The manual-proof session of slice {lane.slice_id} moved its lane branch from {delegating.proof_head} to "
                f"{moved}. It makes proofs of the head its children landed and commits nothing. Its worktree is kept.",
                "supervisor_error",
                REFUSED,
            )
        elif result["status"] != "done":
            delegating.outcome = result  # judged as the session reported it
        else:
            delegating.proof_handoff = result

    def _revision_ended(self, lane: Lane, result: dict | run_next.Failure) -> None:
        """Take the revised plan, check it by the first plan's rules, and let it replace the children not yet started."""
        delegating = lane.delegation
        assert delegating is not None and delegating.state is not None and self.run is not None and lane.workspace
        delegating.revision = None
        if isinstance(result, run_next.Failure):
            delegating.outcome = result
            return
        delegating.sessions.append(result)
        if result["status"] != "done":
            delegating.outcome = lane_plan.without_plan(result)  # judged as the session reported it
            return
        dropped = len(delegating.state.pending)  # never started, so they no longer count against the budget
        if "lane_plan" not in result:
            self.started -= dropped
            delegating.state = lane_plan.revised(delegating.state, None)
            return
        try:
            checked = lane_plan.check_plan(
                result["lane_plan"],
                parent=lane.slice_record,
                supervisor_owned_paths=lane.queue_policy["supervisor_owned_paths"],
                handoff_status=result["status"],
                budget_left=lane_budget(self.run.limit, self.started - dropped),
                queue_slice_ids=[item["slice_id"] for item in self.store.load()["slices"]],
                already_run=delegating.state.run,
                revision=True,
                symlinked_paths=symlinked_plan_paths(lane.workspace.path, result["lane_plan"]),
                session_files=len({path for session in delegating.sessions for path in session["files_touched"]}),
            )
        except Exception as error:  # noqa: BLE001 - fails this slice, not every lane of the run
            delegating.outcome = delegation_error(lane.slice_id, "checking its revised lane plan", error)
            return
        if isinstance(checked, lane_plan.PlanRefusal):
            delegating.refusal = checked
            delegating.outcome = plan_failure(lane.slice_id, checked)
            return
        self.started += len(checked.children) - dropped
        delegating.state = lane_plan.revised(delegating.state, checked)

    def _start(self, run: run_next.Run, slice_id: str, queue_data: dict) -> Optional[int]:
        found = policy.find_slice(queue_data, slice_id)
        assert found is not None, slice_id  # admit only starts slices the queue has
        lane = Lane(self, found)
        self.lanes.append(lane)
        lane.span = run.tracer.open(
            lane_telemetry.LANE_SPAN, lane.context, self.span, **lane_telemetry.slice_lane_start(slice_id)
        )
        steps = run_next.slice_steps(run, lane, found, queue_data)
        lane.steps = steps
        return self._advance(lane, partial(next, steps))

    def _advance(self, lane: Lane, step: Callable[[], run_next.Launch]) -> Optional[int]:
        """Run the lane's steps until they wait on their runner or end. Returns the run's exit code if they stop it.

        Each lane's steps run in a context of their own, under the lane's own span, so a telemetry
        span one lane opens isn't the parent of another's.
        """
        try:
            request = lane.context.run(step)
        except StopIteration as ended:
            self.lanes.remove(lane)
            self._close_span(lane, lane_telemetry.lane_end(lane.last_record, reason_code=lane.failure_code))
            self._lanes_changed()
            return ended.value
        lane.start_runner(request, self.finished)
        return None

    # --- interrupts ------------------------------------------------------------------------------

    def running(self) -> list[lane_recovery.RunningLane]:
        """Every runner in flight: each lane's, a delegating parent's revision session, and each child lane's."""
        units: list[Lane | ChildLane] = [*self.lanes, *(child for lane in self.lanes for child in lane.children())]
        return [
            lane_recovery.RunningLane(unit.record, unit.process)
            for unit in units
            if unit.record is not None and unit.process is not None
        ]

    def interrupted(self, stopped: Sequence[lane_recovery.RunningLane], cause: str = "interrupted") -> None:
        """Record the slice of every attempt in flight as failed, whether or not its runner had started.

        Once a lane's integration has started, its judged head may already be on the branch, and
        only reconcile can tell. Its slice is then left ``in_progress`` with its record open, and a
        merge it had begun in its worktree is aborted. A child lane's record is closed with its
        parent's slice, and a merge it had begun onto its parent's lane branch is aborted.
        """
        in_flight: list[tuple[Lane | ChildLane, lane_recovery.AttemptRecord]] = [
            (lane, lane._open_record()) for lane in self.lanes if lane.record is not None
        ]
        in_flight += [(child, child.record) for lane in self.lanes for child in lane.children() if child.record is not None]
        try:
            self._record_stopped(in_flight, {item.record.attempt_id for item in stopped}, cause)
        finally:
            # Close each lane's steps where they wait, so their temporary files and the runner's
            # profile are cleaned up now, not whenever the garbage collector gets to them.
            for lane in self.lanes:
                lane.close_steps()
            self._unmark()  # the runners are stopped and their slices recorded

    def _record_stopped(
        self,
        in_flight: Sequence[tuple[Lane | ChildLane, lane_recovery.AttemptRecord]],
        runner_stopped: Collection[str],
        cause: str,
    ) -> None:
        if not in_flight:
            print(f"stop: {cause} between slices; nothing was in flight.", file=sys.stderr)
            return
        to_fail, integrating = interrupt_plan([record for _, record in in_flight])
        for unit, record in in_flight:
            if record in integrating or record.is_child:
                unit.abort_merge()
            if record in integrating:
                print(
                    f"stop: {cause} while integrating slice {record.slice_id}. It stays in_progress; "
                    f"{lane_recovery.RECONCILE_HINT}.",
                    file=sys.stderr,
                )
        if not to_fail:
            return
        for unit, record in in_flight:
            if record in to_fail:
                slice_id = unit.slice_id if isinstance(unit, ChildLane) else record.slice_id
                try:
                    checkpoint = lane_recovery.make_checkpoint(self.repo_root, record, slice_id, self.environ)
                    if checkpoint is not None:
                        lane_recovery.write_record(self.lane_root, lane_recovery.checkpointed(record, checkpoint))
                except (OSError, lane_recovery.AttemptRecordError) as error:
                    print(f"warning: couldn't keep slice {slice_id}'s commits at a checkpoint: {error}", file=sys.stderr)
        lane_recovery.record_interrupted_attempts(self.queue_path, self.lane_root, to_fail, _now())
        queue_data = lane_recovery.load_queue(self.queue_path, self.lane_root)
        for record in to_fail:
            if record.is_child:
                continue  # reported with its parent's slice
            found = policy.find_slice(queue_data, record.slice_id)
            what = "its runner was stopped, " if record.attempt_id in runner_stopped else ""
            print(
                f"stop: {cause}. Slice {record.slice_id}: {what}the queue records "
                f"{found['status'] if found else 'nothing'}, and its worktree, if any, is kept.",
                file=sys.stderr,
            )


class _Runner:
    """A runner process the controller waits on in a thread: a lane's, a revision session's or a child lane's."""

    process: Optional[subprocess.Popen[Any]] = None

    def start_runner(self, request: run_next.Launch, finished: queue.Queue[Finished]) -> None:
        """Start the runner, leading its own process group, and wait for it in a thread that reports to *finished*.

        A runner that can't start, or that outlives its timeout (its whole group is then killed),
        is reported as the error, which the steps handle where they wait, as ``run_next``'s
        handle its launcher's.
        """
        unit = cast("Lane | ChildLane", self)  # only those two are runners
        try:
            process = subprocess.Popen(request.command, cwd=request.cwd, shell=True, env=request.env, start_new_session=True)
        except Exception as error:  # noqa: BLE001 - handed to the steps, which fail the slice
            finished.put((unit, error))
            return
        self.process = process
        unit.record_runner(process.pid)
        threading.Thread(target=self._wait, args=(unit, process, request.timeout_seconds, finished), daemon=True).start()

    def record_runner(self, pid: int) -> None:
        """Write the runner's process group and start time into the open attempt record (RA-LANE-009). A failure is a warning."""
        unit = cast("Lane | ChildLane", self)
        record = unit.record
        if record is None or not record.is_open:
            return
        try:
            unit._write(lane_recovery.with_runner(record, lane_recovery.Runner(pid, lane_recovery.process_start(pid))))
        except (OSError, lane_recovery.AttemptRecordError) as error:
            print(f"warning: couldn't record the runner of attempt {record.attempt_id}: {error}", file=sys.stderr)

    def _wait(
        self, unit: Lane | ChildLane, process: subprocess.Popen[Any], timeout_seconds: float, finished: queue.Queue[Finished]
    ) -> None:
        outcome: int | BaseException
        try:
            # communicate(), as subprocess.run waits, so a timeout reads as run_next's does.
            process.communicate(timeout=timeout_seconds)
            outcome = process.returncode
        except subprocess.TimeoutExpired as error:
            lane_workspace.stop_process_group(process)
            outcome = error
        except BaseException as error:  # noqa: BLE001 - reported, so the controller never waits on a lane forever
            outcome = error
        # Once its leader is reaped, its group id may be reused, so an interrupt mustn't signal it.
        self.process = None
        finished.put((unit, outcome))


@dataclass
class Delegating:
    """A parent lane whose runner handed the supervisor a lane plan (SPEC-014): its children and its final check."""

    exit_code: int  # the planning runner's, sent to the parent's steps once its children are done
    sessions: list[dict]  # the handoffs of the parent's own sessions: the planning one, then a revision's
    state: Optional[lane_plan.DelegationState] = None  # None when the plan was refused
    refusal: Optional[lane_plan.PlanRefusal] = None
    # What the parent is judged by: its final check's handoff, or why it failed.
    outcome: dict | run_next.Failure | None = None
    resumed: bool = False  # the parent's steps were sent the exit code
    children: list[ChildLane] = field(default_factory=list)
    revision: Optional[Generator[run_next.Launch, int, dict | run_next.Failure]] = None
    proof: Optional[Generator[run_next.Launch, int, dict | run_next.Failure]] = None  # the manual-proof session
    proof_handoff: Optional[dict] = None  # its handoff, once it ended done
    proof_head: Optional[str] = None  # the lane head it started at, which it may not move
    # The revision and manual-proof sessions' own contexts, under the parent's lane span rather than its planning session's.
    revision_context: Optional[contextvars.Context] = None
    proof_context: Optional[contextvars.Context] = None


class Lane(_Runner, run_next.Workspace):
    """One lane: one attempt at one slice, in its own worktree. ``run_next.slice_steps`` calls the hooks."""

    entry_point: settings.EntryPoint = "run_lanes"
    in_lane = True  # it runs lane plans, and its runners can't push (SPEC-014)

    def __init__(self, controller: LaneRun, slice_record: Optional[dict] = None) -> None:
        super().__init__(controller.repo_root)
        self.controller = controller
        self.environ = controller.environ
        self.lane_root = controller.lane_root
        self.slice_record: dict = {} if slice_record is None else slice_record
        self.slice_id = "" if slice_record is None else slice_record["slice_id"]
        self.claim = None if slice_record is None else lane_admission.Lane.for_slice(slice_record)
        self.exclusive = bool(self.claim and self.claim.exclusive)
        self.context = contextvars.copy_context()
        self.steps: Optional[run_next.SliceSteps] = None
        self.attempt_id = ""
        self.queue_policy: dict = {}
        self.record: Optional[lane_recovery.AttemptRecord] = None
        self.workspace: Optional[lane_workspace.LaneWorkspace] = None
        self.process: Optional[subprocess.Popen[Any]] = None
        self.lane_report: Optional[dict] = None
        self.merge_commit: Optional[str] = None
        self.handoff_path: Optional[Path] = None
        self.delegation: Optional[Delegating] = None
        self.checkpoint: Optional[lane_recovery.Checkpoint] = None
        self.kept_proofs: Optional[list[str]] = None  # the proof files --keep-proof-files kept, once the slice landed
        self.measured_paths: Optional[frozenset[str]] = None  # what the slice left changed, before the replay
        # Telemetry (RA-LANE-009): the lane's span, and how it ended once its record is let go.
        self.span: Optional[telemetry.OpenSpan] = None
        self.failure_code: Optional[str] = None
        self.last_record: Optional[lane_recovery.AttemptRecord] = None

    # --- delegation --------------------------------------------------------------------------------

    def children(self) -> list[ChildLane]:
        return [] if self.delegation is None else self.delegation.children

    def lost_children(self) -> list[str]:
        """The done children whose judged heads aren't on the lane branch any more, as a session of the parent's could leave it."""
        assert self.delegation is not None and self.delegation.state is not None
        head = lane_workspace.lane_head(self._workspace(), self.environ)
        return [
            verdict.child_id
            for verdict in self.delegation.state.verdicts
            if verdict.done
            and verdict.head_sha
            and not lane_workspace.is_ancestor(self.repo_root, verdict.head_sha, head, self.environ)
        ]

    def child_ended(self, verdict: lane_plan.ChildVerdict) -> None:
        assert self.delegation is not None and self.delegation.state is not None
        self.delegation.state = lane_plan.ended(self.delegation.state, verdict)

    def planning_handoff(self) -> Optional[dict]:
        """The handoff the runner left, if it is valid, for this slice, and holds a lane plan. Otherwise the steps judge it."""
        if self.handoff_path is None or self.workspace is None:
            return None
        read = run_next.read_handoff(self.handoff_path)
        if not isinstance(read, run_next.HandoffLoaded) or "lane_plan" not in read.data:
            return None
        return read.data if read.data["slice_id"] == self.slice_id else None

    def _handoff_relative(self) -> str:
        assert self.handoff_path is not None and self.workspace is not None
        return run_next.repo_relative(self.handoff_path, self.workspace.path)

    def uncommitted(self) -> list[str]:
        """What a parent session left uncommitted in the lane's worktree, where its children land, apart from its handoff."""
        return uncommitted_paths(self._workspace(), self._handoff_relative(), self.environ)

    def planning_files(self, handoff: dict) -> int:
        """How many files the planning session changed, as the final check will count them: committed or reported."""
        record, workspace = self._open_record(), self._workspace()
        committed = policy.git_committed_paths(workspace.path, record.base_sha)
        in_scope = policy.count_paths_within_scope(
            committed, self.slice_record["allowed_paths"], self.queue_policy["supervisor_owned_paths"]
        )
        return max(in_scope, len(policy.normalize_paths(handoff["files_touched"])))

    def keep_session_handoff(self) -> None:
        """Before a revision session writes over the handoff, keep the plan it revises beside it, as attempt evidence."""
        assert self.handoff_path is not None and self.workspace is not None and self.delegation is not None
        number = len(self.delegation.sessions)
        keep_evidence(self.repo_root, self.workspace.path, self.handoff_path, f".plan-{number}")

    def revision_steps(self) -> Generator[run_next.Launch, int, dict | run_next.Failure]:
        """The parent's one revision session: a fresh runner in its worktree that sees the children's verdicts so far."""
        assert self.delegation is not None and self.delegation.state is not None
        state = self.delegation.state
        return self._session_steps(
            "revision session", "revision", lambda handoff: lane_plan.revision_brief(self.slice_record, state, handoff)
        )

    def proof_steps(self) -> Generator[run_next.Launch, int, dict | run_next.Failure]:
        """The parent's manual-proof session: a fresh runner in its worktree, at the final head, after every child landed.

        Its profile is the parent's lane profile, so it can't push either, and what it changes is
        judged with the children's work by the final check: the same scope and file budget.
        """
        assert self.delegation is not None and self.delegation.state is not None
        state = self.delegation.state
        return self._session_steps(
            "manual-proof session", "proof", lambda handoff: lane_plan.proof_brief(self.slice_record, state, handoff)
        )

    def _session_steps(
        self, what: str, purpose: str, brief: Callable[[str], str]
    ) -> Generator[run_next.Launch, int, dict | run_next.Failure]:
        """One more runner session for the parent, in its worktree, with the parent's prompt and *brief* of its handoff path.

        Its session span names *purpose* (``revision`` or ``proof``).
        """
        run, delegating, workspace, handoff_path = self.controller.run, self.delegation, self._workspace(), self.handoff_path
        assert run is not None and delegating is not None and delegating.state is not None and handoff_path is not None
        try:
            bundle = run_next.build_context_bundle(
                repo_root=run.repo_root,
                queue_path=run.repo_root / run.args.queue,
                handoff_dir=run.handoff_dir,
                slice_id=self.slice_id,
                memory_config=run.memory_config,
                memory_project=run.args.memory_project,
                queue_data=self.controller.store.load(),
            )
            prompt = run_next.render_prompt(run.repo_root, self.slice_record, bundle, handoff_path).rstrip()
            prompt += "\n\n" + brief(self._handoff_relative())
        except Exception as error:  # noqa: BLE001 - fails the parent, which the controller records
            return run_next.Failure(
                f"Supervisor error preparing the {what} of slice {self.slice_id}: {error}", "supervisor_error", REFUSED
            )
        try:
            exit_code = yield from recorded_session(
                run,
                self.slice_id,
                lambda extra_env: run_next.agent_steps(
                    repo_root=workspace.path,
                    queue_data={"policy": self.queue_policy},
                    slice_record=self.slice_record,
                    prompt_text=prompt,
                    context_bundle=bundle,
                    handoff_path=handoff_path,
                    command_template=run.agent_command_template,
                    profile=run.profile,
                    extra_env=extra_env,
                    environ=run.environ,
                    lane=True,
                ),
                purpose=purpose,
            )
        except Exception as error:  # noqa: BLE001 - a timeout or a runner that can't start, as run_next records it
            return run_next.Failure(
                f"Supervisor error while running the {what} of slice {self.slice_id}: {error}",
                "supervisor_error",
                REFUSED,
            )
        failure = run_next.session_failure(exit_code, self.slice_id)
        if failure:
            return failure
        read = run_next.read_handoff(handoff_path)
        failure = run_next.handoff_failure(read, self.slice_id, handoff_path)
        if failure:
            return failure
        assert isinstance(read, run_next.HandoffLoaded)
        left = self.uncommitted()
        if left:
            return uncommitted_failure(f"The {what} of slice {self.slice_id}", left, workspace.path)
        return read.data

    def prompt(self, prompt_text: str, slice_record: dict) -> str:
        """A slice with ``delegation`` is told it may hand over a lane plan, and how (``lane_plan.planning_brief``)."""
        brief = lane_plan.planning_brief(slice_record)
        return prompt_text if not brief else f"{prompt_text.rstrip()}\n\n{brief}"

    def delegated(self, handoff: dict) -> dict | run_next.Failure:
        """The parent's final check reads its children's verdicts, not the plan its runner wrote."""
        delegating = self.delegation
        if delegating is None:
            return handoff
        assert delegating.outcome is not None, "the steps resume once the children are done"
        if isinstance(delegating.outcome, run_next.Failure):
            return delegating.outcome
        if handoff != delegating.sessions[-1]:
            return run_next.Failure(
                f"Supervisor error judging slice {self.slice_id}: its handoff changed after the supervisor read its lane plan.",
                "supervisor_error",
                REFUSED,
            )
        return delegating.outcome

    def close_steps(self) -> None:
        """Close the steps and sessions that wait, so their temporary files and runner profiles are cleaned up now."""
        if self.steps is not None:
            self.context.run(self.steps.close)
        if self.delegation is not None and self.delegation.revision is not None:
            (self.delegation.revision_context or self.context).run(self.delegation.revision.close)
        if self.delegation is not None and self.delegation.proof is not None:
            (self.delegation.proof_context or self.context).run(self.delegation.proof.close)
        for child in self.children():
            if child.steps is not None:
                child.context.run(child.steps.close)

    # --- before the claim ----------------------------------------------------------------------

    def select(self, queue_data: dict, include_blocked: bool) -> run_next.NothingEligible | run_next.Selected:
        """A dry run's slice. A real run's slices are the controller's to admit."""
        return admit_step(queue_data, include_blocked, self.controller.ceiling)

    def refusal(self, slice_record: dict, dirty_paths_before_run: list[str], queue_policy: dict) -> Optional[str]:
        kept = lane_workspace.kept_lanes(self.repo_root, self.environ, self.controller.lane_paths())
        return kept_refusal(kept) or dirty_refusal(dirty_paths_before_run, queue_policy["supervisor_owned_paths"])

    def root(self, slice_record: dict, timestamp_token: str) -> Path:
        self.attempt_id = new_attempt_id(timestamp_token, secrets.token_hex(4))
        self.proof_root = self.lane_root / self.attempt_id
        return self.proof_root

    def before_claim(self, slice_record: dict, base_sha: str, run_id: str) -> None:
        record = lane_recovery.new_attempt(
            slice_id=slice_record["slice_id"],
            attempt_id=self.attempt_id,
            run_id=run_id,
            base_sha=base_sha,
            lane_root=self.lane_root,
            integration_ref=self.controller.integration_ref,
            now=_now(),
        )
        lane_recovery.write_record(self.lane_root, record, new=True)
        self.record = record

    def unclaimed(self, slice_record: dict) -> None:
        """The claim's queue write failed and the slice is still queued: close the record written for it."""
        if self.record is not None:
            self._write(lane_recovery.closed(self.record, "queued", "The claim failed; the slice stayed queued.", _now()))
        self._finish(kept=True)

    # --- after the claim -----------------------------------------------------------------------

    def prepare(self, queue_policy: dict, handoff_path: Path, dirty_paths_before_run: list[str]) -> list[str]:
        record = self._open_record()
        self.queue_policy = queue_policy
        self.handoff_path = handoff_path
        self.workspace = lane_workspace.create(
            self.repo_root, record.slice_id, record.attempt_id, record.base_sha, self.environ, self.controller.lane_paths()
        )
        # A fresh worktree lacks an ignored handoff directory, and the runner writes its handoff there.
        handoff_path.parent.mkdir(parents=True, exist_ok=True)
        lane_workspace.provision(self.workspace, queue_policy.get("lane_setup") or [], self.environ)
        # The judged tree must be the shipped tree, so setup may leave only files Git ignores.
        left = policy.git_dirty_paths(self.workspace.path)
        if left:
            raise lane_workspace.LaneWorkspaceError(
                "lane_setup left files Git doesn't ignore, which the clean-end check would refuse: "
                + ", ".join(left)
                + ". Add them to .gitignore, or have lane_setup write them elsewhere"
            )
        return left

    def measured(self, dirty_paths: list[str]) -> None:
        self.measured_paths = frozenset(dirty_paths)

    def judging_queue(self, queue_data: dict) -> dict:
        """The queue as the lanes that ended left it, with those still running seen as not yet started.

        The queue file is the repository's, outside every lane's worktree. A change someone else
        made to it while this lane ran is reviewed by ``run_next.slice_steps`` against this slice
        (``policy.review_queue_edits``), as for ``run_next``.
        """
        others = {lane.slice_id for lane in self.controller.lanes if lane is not self}
        loaded = self.controller.store.load()
        # Judged by the policy as the run started, never one someone changed while lanes ran.
        return judging_view(loaded | {"policy": self.controller.policy or loaded["policy"]}, others)

    def settle(self, queue_status: str, head_sha: str, handoff_relative: str) -> Optional[run_next.Failure]:
        record, workspace = self._open_record(), self._workspace()
        if queue_status == "done":
            # What the supervisor's own validation replay wrote, after the slice was measured, isn't the runner's.
            left = replay_excluded(uncommitted_paths(workspace, handoff_relative, self.environ), self.measured_paths)
            if left:
                return uncommitted_failure(f"Lane for slice {record.slice_id}", left, workspace.path)
        self._write(lane_recovery.judged(record, head_sha, queue_status, _now()))
        if queue_status != "done":
            return None
        return self._integrate(head_sha)

    def _integrate(self, head_sha: str) -> Optional[run_next.Failure]:
        """Land the judged head: a fast-forward, or a validated merge (SPEC-014 "Integration")."""
        record = self._open_record()
        head = _git(self.repo_root, self.environ, "rev-parse", "--verify", "HEAD^{commit}")
        plan = plan_integration(
            integration_ref=record.integration_ref,
            branch=current_branch(self.repo_root, self.environ),
            head=head.stdout.strip() if head.returncode == 0 else None,
            base_sha=record.base_sha,
            integrated_head=self.controller.integrated_head,
        )
        method = (
            lane_recovery.IntegrationMethod.MERGE if isinstance(plan, MergeOnto) else lane_recovery.IntegrationMethod.FAST_FORWARD
        )
        record = self._write(lane_recovery.integration_started(record, method, _now()))
        failure: Optional[run_next.Failure]
        if isinstance(plan, IntegrationRefused):
            failure = supervisor_failure(record.slice_id, plan.problem, record.worktree)
        elif isinstance(plan, FastForward):
            # A delegating parent's final check runs the integration validations at its final head
            # (SPEC-014); a merge runs them at its merge commit, and a plain lane's fast-forward none.
            failure = self._validate_final(record, head_sha) if self.delegation is not None else None
            failure = failure or self._fast_forward(record, head_sha)
        else:
            failure = self._merge(record, plan.head, head_sha)
        outcome = lane_recovery.IntegrationOutcome.REFUSED if failure else lane_recovery.IntegrationOutcome.LANDED
        self._write(lane_recovery.integration_finished(record, outcome, _now()))
        if failure is None:
            landed = _git(self.repo_root, self.environ, "rev-parse", "--verify", "HEAD^{commit}")
            self.controller.integrated_head = landed.stdout.strip() if landed.returncode == 0 else None
        return failure

    def _fast_forward(self, record: lane_recovery.AttemptRecord, commit: str) -> Optional[run_next.Failure]:
        merged = _git(self.repo_root, self.environ, "merge", "--ff-only", "--quiet", commit)
        if merged.returncode != 0:
            output = (merged.stderr or merged.stdout).strip() or "no output"
            return supervisor_failure(record.slice_id, f"git merge --ff-only {commit} failed: {output}", record.worktree)
        return None

    def _validate_final(self, record: lane_recovery.AttemptRecord, head_sha: str) -> Optional[run_next.Failure]:
        """Run ``integration_validations`` at a delegating parent's final head, in a fresh scratch worktree, as a merge would."""
        commands = self.queue_policy.get("integration_validations") or []
        if not commands:
            return None
        scratch = merge_worktree(record.worktree)
        added = _git(self.repo_root, self.environ, "worktree", "add", "--quiet", "--detach", str(scratch), head_sha)
        if added.returncode != 0:
            return supervisor_failure(
                record.slice_id, f"git worktree add {scratch} failed: {added.stderr.strip()}", record.worktree
            )
        workspace = lane_workspace.LaneWorkspace(record.slice_id, record.attempt_id, head_sha, scratch, "")
        try:
            try:
                lane_workspace.provision(workspace, self.queue_policy.get("lane_setup") or [], self.environ)
            except lane_workspace.LaneSetupFailed as failed:
                return supervisor_failure(record.slice_id, f"in the final check's worktree, {failed}", record.worktree)
            try:
                lane_workspace.provision(workspace, commands, self.environ)
            except lane_workspace.LaneSetupFailed as failed:
                return final_check_failure(record.slice_id, failed, head_sha, record.integration_ref, record.worktree)
        finally:
            remove_merge_worktree(self.repo_root, scratch, self.environ)
        return None

    def _merge(self, record: lane_recovery.AttemptRecord, onto: str, head_sha: str) -> Optional[run_next.Failure]:
        """Merge the judged head onto *onto* in a scratch worktree, validate it there, then fast-forward the branch to it.

        The scratch worktree is fresh and provisioned with ``lane_setup``, so the validations see the
        merge commit's tree and nothing the lane's runner left in its own worktree, ignored files
        included. The branch moves only once they pass, so a conflict or a failed validation leaves it
        where it was: that is the merge undone. The lane's own worktree isn't touched.
        """
        if lane_workspace.is_ancestor(self.repo_root, head_sha, onto, self.environ):
            return None  # the branch already contains the judged head, such as a lane that made no commit
        scratch = merge_worktree(record.worktree)
        added = _git(self.repo_root, self.environ, "worktree", "add", "--quiet", "--detach", str(scratch), onto)
        if added.returncode != 0:
            return supervisor_failure(
                record.slice_id, f"git worktree add {scratch} failed: {added.stderr.strip()}", record.worktree
            )
        failure = self._merge_in(scratch, record, onto, head_sha)
        remove_merge_worktree(self.repo_root, scratch, self.environ)
        return failure

    def _merge_in(
        self, scratch: Path, record: lane_recovery.AttemptRecord, onto: str, head_sha: str
    ) -> Optional[run_next.Failure]:
        conflict = merge_no_ff(scratch, head_sha, merge_message(record.slice_id, record.attempt_id), self.environ)
        if conflict is not None:
            return merge_failure(record.slice_id, record.integration_ref, conflict.paths, conflict.output, record.worktree)
        merge_sha = _git(scratch, self.environ, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
        workspace = lane_workspace.LaneWorkspace(record.slice_id, record.attempt_id, onto, scratch, "")
        try:
            lane_workspace.provision(workspace, self.queue_policy.get("lane_setup") or [], self.environ)
        except lane_workspace.LaneSetupFailed as failed:
            return supervisor_failure(record.slice_id, f"in the merge's worktree, {failed}", record.worktree)
        try:
            lane_workspace.provision(workspace, self.queue_policy.get("integration_validations") or [], self.environ)
        except lane_workspace.LaneSetupFailed as failed:
            return validation_failure(record.slice_id, failed, merge_sha, record.integration_ref, record.worktree)
        if current_branch(self.repo_root, self.environ) != record.integration_ref:
            return supervisor_failure(
                record.slice_id, f"the repository is no longer on {record.integration_ref}", record.worktree
            )
        failure = self._fast_forward(record, merge_sha)
        if failure is None:
            self.merge_commit = merge_sha
        return failure

    def abort_merge(self) -> None:
        """After an interrupt: remove the scratch worktree of a merge, or of a final check, this lane had begun, if any."""
        record = self._open_record()
        if record.integration is not None:
            remove_merge_worktree(self.repo_root, merge_worktree(record.worktree), self.environ)

    def recorded(self, queue_status: str, reason: str, handoff_path: Path) -> None:
        """Copy the handoff, close the record, and remove a done lane's worktree. A failure here is a warning."""
        record, workspace = self.record, self.workspace
        kept = True
        try:
            if record is None or workspace is None:
                return
            if queue_status != "done":
                record = self._checkpoint(record)
            self._write(lane_recovery.closed(record, queue_status, reason, _now()))
            for child in self.children():
                child.close(queue_status, reason)
            carry_handoff(self.repo_root, workspace.path, handoff_path, self.environ, drop_untracked=queue_status == "done")
            if queue_status == "done":
                assert record.judgement is not None  # settle judged it
                if self.controller.keep_proof_files:
                    # Before the worktree goes: the final check has read the files, and the handoff just copied names each.
                    # Keeping them never keeps the worktree: a failure here is a warning, and the worktree still goes.
                    try:
                        self.kept_proofs, warning = keep_proof_files(
                            self.repo_root,
                            workspace.path,
                            handoff_path,
                            self.slice_id,
                            self.queue_policy.get("supervisor_owned_paths", []),
                            self.environ,
                        )
                    except Exception as error:  # noqa: BLE001 - reported; the landed slice's cleanup goes on
                        self.kept_proofs, warning = [], f"the proof files of slice {self.slice_id} weren't kept: {error}"
                    if warning:
                        print(f"warning: {warning}", file=sys.stderr)
                lane_workspace.retain_or_remove(
                    self.repo_root, workspace, self.environ, done_and_integrated=True, recorded_head=record.judgement.head
                )
                kept = False
                # The parent's integration contains every child's judged head, so their worktrees go too.
                for child in self.children():
                    child.remove()
        except Exception as error:
            print(f"warning: after recording slice {record.slice_id if record else '?'}: {error}", file=sys.stderr)
        finally:
            self._finish(kept)

    def failed(self, failure: run_next.Failure, write_error: Optional[str], handoff_path: Path) -> None:
        """Copy the handoff and close the record as failed. The worktree is kept for a person."""
        record, workspace = self.record, self.workspace
        self.failure_code = failure.code
        try:
            if record is not None:
                record = self._checkpoint(record)
            # When the queue refused the failure too, the slice stays in_progress and reconcile closes the record.
            if record is not None and record.is_open and write_error is None:
                self._write(lane_recovery.closed(record, "failed", f"{failure.code}: {failure.reason}", _now()))
                for child in self.children():
                    child.close("failed", f"{failure.code}: {failure.reason}")
            if workspace is not None:
                carry_handoff(self.repo_root, workspace.path, handoff_path, self.environ, drop_untracked=False)
        except Exception as error:
            print(f"warning: after failing slice {record.slice_id if record else '?'}: {error}", file=sys.stderr)
        finally:
            self._finish(kept=True)

    def report(self, report: dict) -> dict:
        """The decision report, with the lane that ran the slice and whether its worktree is kept (SPEC-014).

        A slice whose runner handed the supervisor a lane plan also gets a ``delegation`` block: its
        plans, every child's verdict, and the plan's refusal if it was refused.
        """
        if self.lane_report is not None:
            report = report | {LANE_REPORT_KEY: self.lane_report}
        if self.delegation is not None:
            report = report | {DELEGATION_REPORT_KEY: lane_plan.report(self.delegation.state, self.delegation.refusal)}
        return report

    # --- helpers -----------------------------------------------------------------------------------

    def _open_record(self) -> lane_recovery.AttemptRecord:
        assert self.record is not None, "no attempt in flight"
        return self.record

    def _workspace(self) -> lane_workspace.LaneWorkspace:
        assert self.workspace is not None, "no lane worktree"
        return self.workspace

    def _write(self, record: lane_recovery.AttemptRecord) -> lane_recovery.AttemptRecord:
        lane_recovery.write_record(self.lane_root, record)
        self.record = record
        return record

    def _checkpoint(self, record: lane_recovery.AttemptRecord) -> lane_recovery.AttemptRecord:
        """Keep the lane's commits at its checkpoint ref before its slice is recorded as not landed. A failure is a warning."""
        try:
            checkpoint = lane_recovery.make_checkpoint(self.repo_root, record, record.slice_id, self.environ)
        except (OSError, lane_recovery.AttemptRecordError) as error:
            print(f"warning: couldn't keep slice {record.slice_id}'s commits at a checkpoint: {error}", file=sys.stderr)
            return record
        if checkpoint is None:
            return record
        self.checkpoint = checkpoint
        return self._write(lane_recovery.checkpointed(record, checkpoint))

    def _finish(self, kept: bool) -> None:
        workspace = self.workspace
        if workspace is not None:
            self.lane_report = {
                "attempt_id": workspace.attempt_id,
                "worktree": str(workspace.path),
                "branch": workspace.branch,
                "worktree_kept": kept,
                "merge_commit": self.merge_commit,
                "checkpoint": None if self.checkpoint is None else self.checkpoint.to_json(),
                # Only with --keep-proof-files, for a slice that landed (owner decision on #323, 2026-11-30).
                **({} if self.kept_proofs is None else {"kept_proof_files": self.kept_proofs}),
            }
        self.last_record = self.record
        self.record, self.process = None, None


class ChildLane(_Runner):
    """One child lane of a delegating parent (SPEC-014): a fresh runner in its own worktree, judged by the slice gates.

    It starts at the parent's lane head, runs with the slice record the checked plan gives it, is
    judged against a queue holding only itself, and lands on the parent's lane branch, never the
    repository's. It is attempt evidence, not a queue entry: its record names its parent's attempt,
    and stays open until the parent's slice is recorded.
    """

    def __init__(self, controller: LaneRun, parent: Lane, child: lane_plan.ChildPlan) -> None:
        self.controller = controller
        self.parent = parent
        self.child = child
        self.environ = controller.environ
        self.context = contextvars.copy_context()
        self.steps: Optional[Generator[run_next.Launch, int, lane_plan.ChildVerdict]] = None
        self.attempt_id = lane_plan.child_attempt_id(parent.attempt_id, child.child_id)
        self.slice_record = lane_plan.child_record(parent.slice_record, child)
        self.slice_id: str = self.slice_record["slice_id"]
        self.record: Optional[lane_recovery.AttemptRecord] = None
        self.workspace: Optional[lane_workspace.LaneWorkspace] = None
        self.handoff_path: Optional[Path] = None
        self.process: Optional[subprocess.Popen[Any]] = None
        self.verdict: Optional[lane_plan.ChildVerdict] = None
        self.merge_commit: Optional[str] = None
        self.span: Optional[telemetry.OpenSpan] = None  # under its parent lane's (RA-LANE-009)

    def _write(self, record: lane_recovery.AttemptRecord) -> lane_recovery.AttemptRecord:
        lane_recovery.write_record(self.controller.lane_root, record)
        self.record = record
        return record

    def _head(self) -> str:
        try:
            return policy.git_head(self.workspace.path) if self.workspace is not None else ""
        except Exception:  # noqa: BLE001 - the verdict must still go out if Git is what failed
            return ""

    def _verdict(self, queue_status: str, code: str = "", reason: str = "", exit_code: int = REFUSED, **facts: Any):
        record = self.record
        if queue_status != "done" and record is not None:
            record = self._checkpoint(record)
        return lane_plan.ChildVerdict(
            child_id=self.child.child_id,
            attempt_id=self.attempt_id,
            queue_status=queue_status,
            code=code,
            reason=reason,
            exit_code=exit_code,
            base_sha=record.base_sha if record is not None else "",
            worktree=str(self.workspace.path) if self.workspace is not None else "",
            merge_commit=self.merge_commit,
            checkpoint=None if record is None or record.checkpoint is None else record.checkpoint.to_json(),
            **facts,
        )

    def _checkpoint(self, record: lane_recovery.AttemptRecord) -> lane_recovery.AttemptRecord:
        """Keep the child's commits at its checkpoint ref, ``<parent>.<child id>``. A failure is a warning."""
        try:
            checkpoint = lane_recovery.make_checkpoint(self.controller.repo_root, record, self.slice_id, self.environ)
        except (OSError, lane_recovery.AttemptRecordError) as error:
            print(f"warning: couldn't keep child lane {self.slice_id}'s commits at a checkpoint: {error}", file=sys.stderr)
            return record
        return record if checkpoint is None else self._write(lane_recovery.checkpointed(record, checkpoint))

    def _failed(self, failure: run_next.Failure, handoff: Optional[dict] = None) -> lane_plan.ChildVerdict:
        # A handoff that names another slice, or can't be read as one, isn't kept where a later run of
        # some slice would take it for its previous handoff.
        if failure.code not in ("handoff_slice_mismatch", "handoff_invalid"):
            self._carry()
        return self._verdict("failed", failure.code, failure.reason, failure.exit_code, head_sha=self._head(), handoff=handoff)

    def _carry(self) -> None:
        """Keep the child's handoff beside the parent's, in the repository's handoff directory, as attempt evidence."""
        run = self.controller.run
        if self.handoff_path is not None and run is not None:
            try:
                keep_child_handoff(self.handoff_path, run.handoff_dir)
            except OSError as error:
                print(f"warning: couldn't keep child lane {self.slice_id}'s handoff: {error}", file=sys.stderr)

    def child_steps(self) -> Generator[run_next.Launch, int, lane_plan.ChildVerdict]:
        """Start, run and judge the child. Yields its runner's command and is sent its exit code; returns its verdict.

        Every error is the child's failure, so a child can't stop the controller; the parent then
        fails with it.
        """
        run, parent, child = self.controller.run, self.parent, self.child
        assert run is not None and parent.delegation is not None and parent.delegation.state is not None
        assert parent.record is not None and parent.workspace is not None
        timeout = parent.delegation.state.delegation.child_timeout_seconds
        queue_data = lane_plan.child_queue(parent.queue_policy, self.slice_record, timeout)
        try:
            base = lane_workspace.lane_head(parent.workspace, self.environ)
            record = lane_recovery.new_child_attempt(
                parent=parent.record,
                child_id=child.child_id,
                attempt_id=self.attempt_id,
                base_sha=base,
                lane_root=self.controller.lane_root,
                now=_now(),
            )
            lane_recovery.write_record(self.controller.lane_root, record, new=True)
            self.record = record
            self.workspace = lane_workspace.create(
                self.controller.repo_root, parent.slice_id, self.attempt_id, base, self.environ, self.controller.lane_paths()
            )
            # The plan was checked against the parent's worktree before the first child; a child that
            # landed since may have committed a symbolic link along this child's paths.
            linked = symlinked_paths(self.workspace.path, child.allowed_paths)
            if linked:
                return self._failed(
                    run_next.Failure(
                        f"Child lane {self.slice_id}'s allowed paths reach a symbolic link at its start: "
                        + ", ".join(sorted(linked))
                        + ". A child path must not, so it didn't run.",
                        lane_plan.PLAN_INVALID,
                        REFUSED,
                    )
                )
            token = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            # Outside the child's worktree, so the child can't commit it: a child's handoff that landed on the
            # parent's branch would be a stray supervisor-owned path at the parent's final check.
            directory = child_handoff_dir(self.controller.lane_root, self.attempt_id)
            lane_workspace.make_private_dirs(directory)
            self.handoff_path = directory / policy.make_handoff_filename(self.slice_id, token)
            lane_workspace.provision(self.workspace, parent.queue_policy.get("lane_setup") or [], self.environ)
            left = policy.git_dirty_paths(self.workspace.path)
            if left:
                raise lane_workspace.LaneWorkspaceError("lane_setup left files Git doesn't ignore: " + ", ".join(left))
            parent_bundle = run_next.build_context_bundle(
                repo_root=run.repo_root,
                queue_path=run.repo_root / run.args.queue,
                handoff_dir=run.handoff_dir,
                slice_id=parent.slice_id,
                queue_data=self.controller.store.load(),
            )
            bundle = lane_plan.child_bundle(parent_bundle, self.slice_record)
            # The prompt fragments are the repository's reviewed ones, not whatever the parent's session left on its branch.
            prompt = run_next.render_prompt(run.repo_root, self.slice_record, bundle, self.handoff_path).rstrip()
            prompt += "\n\n" + lane_plan.child_brief(parent.slice_record, child)
        except Exception as error:  # noqa: BLE001 - fails the child, and so its parent
            return self._failed(
                run_next.Failure(f"Supervisor error starting child lane {self.slice_id}: {error}", "supervisor_error", REFUSED)
            )
        workspace, handoff_path = self.workspace, self.handoff_path
        try:
            exit_code = yield from recorded_session(
                run,
                self.slice_id,
                lambda extra_env: run_next.agent_steps(
                    repo_root=workspace.path,
                    queue_data=queue_data,
                    slice_record=self.slice_record,
                    prompt_text=prompt,
                    context_bundle=bundle,
                    handoff_path=handoff_path,
                    command_template=run.agent_command_template,
                    profile=run.profile,
                    extra_env=extra_env,
                    environ=run.environ,
                    lane=True,
                ),
            )
        except Exception as error:  # noqa: BLE001 - a timeout or a runner that can't start, as run_next records it
            return self._failed(
                run_next.Failure(
                    f"Supervisor error while running child lane {self.slice_id}: {error}", "supervisor_error", REFUSED
                )
            )
        try:
            return self._judge(exit_code, queue_data)
        except Exception as error:  # noqa: BLE001 - as run_next fails a slice it couldn't judge
            return self._failed(
                run_next.Failure(
                    f"Supervisor error while judging child lane {self.slice_id}: {error}", "supervisor_error", REFUSED
                )
            )

    def _judge(self, exit_code: int, queue_data: dict) -> lane_plan.ChildVerdict:
        """Judge the child by the slice gates, in its worktree, then land a done child on the parent's lane branch."""
        workspace, handoff_path, record = self.workspace, self.handoff_path, self.record
        assert workspace is not None and handoff_path is not None and record is not None
        failure = run_next.session_failure(exit_code, self.slice_id)
        if failure:
            return self._failed(failure)
        read = run_next.read_handoff(handoff_path)
        failure = run_next.handoff_failure(read, self.slice_id, handoff_path)
        if failure:
            return self._failed(failure)
        assert isinstance(read, run_next.HandoffLoaded)
        handoff = read.data
        if "lane_plan" in handoff:
            return self._failed(
                run_next.Failure(
                    f"Child lane {self.slice_id} wrote a lane_plan in its handoff, and a child lane can't delegate.",
                    lane_plan.PLAN_INVALID,
                    REFUSED,
                ),
                handoff,
            )
        try:
            dirty_after = policy.git_dirty_paths(workspace.path)
            committed = policy.git_committed_paths(workspace.path, record.base_sha)
            head = policy.git_head(workspace.path)
        except (policy.ConfigError, OSError, subprocess.SubprocessError) as error:
            return self._failed(run_next.fail(f"Git error after child lane {self.slice_id} ran: {error}", "git_error"))
        replays = (
            policy.replay_validation_commands(
                repo_root=workspace.path,
                required_validations=self.slice_record["required_validations"],
                validations_passed=handoff["validations_passed"],
                base_sha=record.base_sha,
            )
            if handoff["status"] == "done"
            else []
        )
        relative = run_next.repo_relative(handoff_path, workspace.path)
        handoff_parent = policy.git_handoff_commit_parent(workspace.path, record.base_sha, relative)
        decision = policy.evaluate_completion(
            queue_data=queue_data,
            slice_record=self.slice_record,
            handoff=handoff,
            dirty_paths_before_run=[],
            dirty_paths_after_run=dirty_after,
            # The run's budget counted the child when its plan was accepted; the limit here never stops it.
            completed_autonomous_runs=1,
            run_limit=2,
            validation_replays=replays,
            post_run_commit_sha=head,
            committed_paths=committed,
            handoff_path=relative,
            handoff_commit_parent=handoff_parent,
            proof_facts=policy.observe_proof_files(workspace.path, self.slice_record, handoff, head, handoff_parent),
        )
        if decision.queue_status != "done":
            self._write(lane_recovery.judged(record, head, decision.queue_status, _now()))
            self._carry()
            return self._verdict(
                decision.queue_status, decision.decision, decision.stop_reason or "", head_sha=head, handoff=handoff
            )
        # What the validation replay wrote, after the child was measured, isn't the child's.
        left = replay_excluded(uncommitted_paths(workspace, relative, self.environ), dirty_after)
        if left:
            return self._failed(uncommitted_failure(f"Child lane {self.slice_id}", left, workspace.path), handoff)
        self._write(lane_recovery.judged(record, head, "done", _now()))
        failure = self._land(head)
        if failure:
            return self._failed(failure, handoff)
        self._carry()
        return self._verdict("done", head_sha=head, handoff=handoff)

    def _land(self, head: str) -> Optional[run_next.Failure]:
        """Land the judged head on the parent's lane branch, in the parent's worktree: a fast-forward, or a merge commit."""
        parent = self.parent.workspace
        record = self.record
        assert parent is not None and record is not None
        onto = lane_workspace.lane_head(parent, self.environ)
        fast_forward = onto == record.base_sha
        method = lane_recovery.IntegrationMethod.FAST_FORWARD if fast_forward else lane_recovery.IntegrationMethod.MERGE
        record = self._write(lane_recovery.integration_started(record, method, _now()))
        failure: Optional[run_next.Failure] = None
        if fast_forward:
            merged = _git(parent.path, self.environ, "merge", "--ff-only", "--quiet", head)
            if merged.returncode != 0:
                failure = supervisor_failure(
                    self.slice_id, f"git merge --ff-only {head} failed: {(merged.stderr or merged.stdout).strip()}", parent.path
                )
        elif not lane_workspace.is_ancestor(parent.path, head, onto, self.environ):
            message = child_merge_message(self.parent.slice_id, self.child.child_id, self.attempt_id)
            conflict = merge_no_ff(parent.path, head, message, self.environ)
            if conflict is not None:
                failure = merge_failure(
                    self.slice_id, f"refs/heads/{parent.branch}", conflict.paths, conflict.output, parent.path
                )
            else:
                self.merge_commit = lane_workspace.lane_head(parent, self.environ)
        outcome = lane_recovery.IntegrationOutcome.REFUSED if failure else lane_recovery.IntegrationOutcome.LANDED
        self._write(lane_recovery.integration_finished(record, outcome, _now()))
        return failure

    def abort_merge(self) -> None:
        """After an interrupt: undo a merge onto the parent's lane branch that this child had begun, if any."""
        record, parent = self.record, self.parent.workspace
        integration = record.integration if record is not None else None
        if integration is not None and integration.outcome is None and parent is not None:
            if integration.method is lane_recovery.IntegrationMethod.MERGE:
                _git(parent.path, self.environ, "merge", "--abort")

    def close(self, queue_status: str, reason: str) -> None:
        """Close the child's record with what the queue recorded for its parent's slice."""
        if self.record is None or not self.record.is_open:
            return
        what = f"Child lane {self.child.child_id} of attempt {self.parent.attempt_id}; its slice: {reason}"
        self._write(lane_recovery.closed(self.record, queue_status, what, _now()))

    def remove(self) -> None:
        """Remove a done child's worktree and branch, once its parent's integration contains its judged head."""
        record, workspace = self.record, self.workspace
        if record is None or workspace is None or record.judgement is None or record.judgement.queue_status != "done":
            return
        lane_workspace.retain_or_remove(
            self.controller.repo_root, workspace, self.environ, done_and_integrated=True, recorded_head=record.judgement.head
        )


def recorded_session(
    run: run_next.Run,
    slice_id: str,
    start: Callable[[dict[str, str]], Generator[run_next.Launch, int, int]],
    **attributes: Any,
) -> Generator[run_next.Launch, int, int]:
    """A runner session recorded as ``run_next.slice_steps`` records a slice's (RA-LANE-009).

    A ``boundroom.agent_session`` span with the runner asked for and the profile in effect, the
    trace context for the runner (*start* is given its extra environment), its exit code and
    status, and a ``boundroom.agent_session.duration`` point under ``entry=run_lanes``. A child
    lane's session and a delegating parent's revision session are recorded through it. An error
    from the session is raised unchanged, after it is recorded.
    """
    runner_attributes: dict[str, Any] = {"boundroom.runner.requested": run.requested_runner}
    if run.profile is not None:
        runner_attributes["boundroom.runner.profile"] = run.profile.effective
    started, outcome = time.monotonic(), "error"
    try:
        with run.tracer.span("boundroom.agent_session", slice_id=slice_id, **runner_attributes, **attributes) as session:
            runner = telemetry.runner_environment(
                run.telemetry_settings_resolved, run.environ, session, run.tracer.run_id, slice_id
            )
            exit_code = yield from start(runner.variables)
            outcome = telemetry_metrics.session_outcome(exit_code)
            run.tracer.annotate(session, exit_code=exit_code)
            if exit_code != 0:
                run.tracer.fail(session, run_next.session_error(exit_code))
            return exit_code
    except subprocess.TimeoutExpired:
        outcome = "timeout"
        raise
    finally:
        run.tracer.metric(
            "boundroom.agent_session.duration",
            time.monotonic() - started,
            entry=LaneRun.entry_point,
            outcome=outcome,
            runner=run.requested_runner,
        )


def child_handoff_dir(lane_root: Path, attempt_id: str) -> Path:
    """Where a child lane writes its handoff: beside its worktree, under the lane root, never inside a worktree."""
    return lane_root / f"{lane_workspace.check_component(attempt_id, 'attempt id')}.handoff"


def keep_child_handoff(handoff_path: Path, handoff_dir: Path) -> None:
    """Copy a child's handoff, a regular file and not a symbolic link, into *handoff_dir* under its own name, unless one is there."""
    if handoff_path.is_symlink() or not handoff_path.is_file():
        return
    target = handoff_dir / handoff_path.name
    if not (target.exists() or target.is_symlink()):
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(handoff_path, target)


def keep_evidence(repo_root: Path, lane: Path, handoff_path: Path, suffix: str) -> None:
    """Copy a parent session's handoff beside where run_next leaves handoffs, as ``<name><suffix>.json``, unless one is there."""
    if handoff_path.is_symlink() or not handoff_path.is_file():
        return
    try:
        target = repo_root / handoff_path.relative_to(lane)
    except ValueError:
        target = handoff_path  # a --handoff-dir outside the repository
    target = target.with_name(f"{target.stem}{suffix}.json")
    if not (target.exists() or target.is_symlink()):
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(handoff_path, target)


def _git(cwd: Path, environ: Mapping[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, env=dict(environ), capture_output=True, text=True, check=False)


@dataclass(frozen=True)
class MergeConflict:
    """A merge Git couldn't make: the paths left conflicted, if any, and what Git said."""

    paths: list[str]
    output: str


def merge_no_ff(worktree: Path, head_sha: str, message: str, environ: Mapping[str, str]) -> Optional[MergeConflict]:
    """Merge *head_sha* into *worktree*'s branch with a merge commit (``--no-ff``), or return why it couldn't.

    A merge that fails is abandoned (``git merge --abort``), so the branch and the worktree are left
    as they were. Lanes and children with disjoint paths, which is all admission starts together,
    can't conflict: the scope gate keeps each one's changes inside its own paths and its handoff.
    """
    merged = _git(worktree, environ, "merge", "--no-ff", "--no-edit", "-m", message, head_sha)
    if merged.returncode == 0:
        return None
    conflicted = _git(worktree, environ, "diff", "--name-only", "--diff-filter=U").stdout.splitlines()
    _git(worktree, environ, "merge", "--abort")
    return MergeConflict(conflicted, merged.stderr or merged.stdout)


def remove_merge_worktree(repo_root: Path, scratch: Path, environ: Mapping[str, str]) -> bool:
    """Remove a merge's scratch worktree, which holds nothing judged. A failure is a warning; True when it was there and went."""
    if not scratch.exists():
        return False
    removed = _git(repo_root, environ, "worktree", "remove", "--force", str(scratch))
    if removed.returncode != 0:
        print(f"warning: couldn't remove the merge worktree {scratch}: {removed.stderr.strip()}", file=sys.stderr)
        return False
    return True


def current_branch(repo_root: Path, environ: Mapping[str, str]) -> Optional[str]:
    """The full ref of the branch the repository's worktree has checked out, or None when ``HEAD`` is detached."""
    result = _git(repo_root, environ, "symbolic-ref", "-q", "HEAD")
    return result.stdout.strip() if result.returncode == 0 else None


def replay_excluded(left: Sequence[str], measured: Optional[Collection[str]]) -> list[str]:
    """The uncommitted paths in *left* the slice itself made: those it had left changed when it was measured.

    The supervisor measures a slice, then replays its validations in the same worktree, and a replay
    may write files, such as a lock file or a cache Git doesn't ignore. Those aren't the runner's, and
    integration drops them with the worktree, so they don't fail the slice. Without a measurement every
    path counts.
    """
    return list(left) if measured is None else [path for path in left if path in measured]


def uncommitted_paths(workspace: lane_workspace.LaneWorkspace, handoff_relative: str, environ: Mapping[str, str]) -> list[str]:
    """What a runner left uncommitted in *workspace*, apart from its untracked handoff: integration would drop it.

    A handoff that is tracked and was edited after its commit counts, because the edit wouldn't land.
    """
    left = lane_workspace.lane_uncommitted_changes(workspace, handoff_relative, environ)
    if handoff_edited_after_commit(workspace.path, handoff_relative, environ):
        left = sorted({*left, policy.normalize_repo_path(handoff_relative)})
    return left


def handoff_edited_after_commit(lane: Path, handoff_relative: str, environ: Mapping[str, str]) -> bool:
    """Whether the handoff is tracked in the lane and has changes its runner didn't commit."""
    status = _git(lane, environ, "status", "--porcelain", "--", handoff_relative).stdout
    return any(line and not line.startswith("??") for line in status.splitlines())


def carry_handoff(repo_root: Path, lane: Path, handoff_path: Path, environ: Mapping[str, str], *, drop_untracked: bool) -> None:
    """Copy the lane's handoff to where run_next leaves it, in the repository's worktree, unless one is there.

    Only a regular file inside the lane is copied, never a symbolic link. With ``drop_untracked``,
    an untracked handoff is then deleted from the lane, so its worktree can be removed.
    """
    try:
        relative = handoff_path.relative_to(lane)
    except ValueError:
        return  # a --handoff-dir outside the repository: run_next and the lane write the same file
    if handoff_path.is_symlink() or not handoff_path.is_file() or not handoff_path.resolve().is_relative_to(lane):
        return
    target = repo_root / relative
    if not (target.exists() or target.is_symlink()):
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(handoff_path, target)
    if drop_untracked and not _git(lane, environ, "ls-files", "--", relative.as_posix()).stdout.strip():
        handoff_path.unlink()


def keep_proof_files(
    repo_root: Path,
    lane: Path,
    handoff_path: Path,
    slice_id: str,
    supervisor_owned_paths: Sequence[str],
    environ: Mapping[str, str],
) -> tuple[list[str], Optional[str]]:
    """Copy the proof files a landed lane made and didn't commit to ``<handoff>.proofs/``, beside its handoff.

    ``--keep-proof-files`` (owner decision on #323, 2026-11-30). Without it, these files go when the
    lane's worktree is removed, once they are no longer needed: the final check has read them and the
    copied handoff records each proof's path and sha256. Committed proof files land with the slice's
    commits either way, so only files Git doesn't track under ``automation/proofs/<slice id>/`` are
    copied, regular files only, never through a symbolic link.

    A file is kept beside a handoff in the repository only where no later run sees it as a change:
    under a supervisor-owned path, which the start check and the scope check allow, or where Git
    ignores it. Beside a handoff outside the repository (a ``--handoff-dir`` elsewhere), every file is
    kept. Nothing is written inside the lane's worktree, and an existing file is never overwritten.

    Returns the kept files, repository-relative, or absolute outside the repository, and a warning
    naming any file that wasn't kept.
    """
    proofs = f"automation/proofs/{slice_id}"
    listed = _git(lane, environ, "ls-files", "-z", "--others", "--", f"{proofs}/")
    if listed.returncode != 0:
        return [], f"the proof files of slice {slice_id} weren't kept: Git couldn't list them: {listed.stderr.strip()}"
    names = sorted(name for name in listed.stdout.split("\0") if name)
    if not names:
        return [], None
    source_root = lane.resolve() / proofs
    try:
        target_handoff = repo_root / handoff_path.relative_to(lane)
    except ValueError:
        target_handoff = handoff_path  # a --handoff-dir given as an absolute path, which may still be in the repository
    root, raw_dir = repo_root.resolve(), target_handoff.parent
    handoff_dir = raw_dir.resolve()
    # Inside or outside the repository by where the directory really is, not by how the path was spelled.
    inside = handoff_dir.is_relative_to(root)
    destination = handoff_dir / f"{target_handoff.stem}.proofs"
    targets = {name: destination / Path(name).relative_to(proofs) for name in names}
    refused: dict[str, str] = {}
    if (lane / proofs).resolve() != source_root:
        refused = {name: "automation/proofs is reached through a symbolic link" for name in names}
    elif raw_dir.is_relative_to(repo_root) and handoff_dir != root / raw_dir.relative_to(repo_root):
        refused = {name: "the handoff directory is reached through a symbolic link" for name in names}
    elif inside:
        relative = {name: target.relative_to(root).as_posix() for name, target in targets.items()}
        unowned = set(policy.out_of_scope_paths(list(relative.values()), [], list(supervisor_owned_paths)))
        ignored = _ignored(repo_root, [path for path in relative.values() if path in unowned], environ)
        refused = {
            name: f"{path} would be a change a later run sees: it is neither supervisor-owned nor ignored by Git"
            for name, path in relative.items()
            if path in unowned and path not in ignored
        }
    kept: list[str] = []
    for name in names:
        if name in refused:
            continue
        source, target = lane / name, targets[name]
        if source.is_symlink() or not source.is_file() or not source.resolve().is_relative_to(source_root):
            refused[name] = "it isn't a regular file inside the slice's proofs directory"
            continue
        # destination is a resolved path, so a directory on the way that is a link would send the copy elsewhere.
        linked = next((path for path in (target.parent, *target.parent.parents) if path.is_symlink()), None)
        if linked is not None:
            refused[name] = f"{linked} is a symbolic link"
            continue
        if target.exists():
            refused[name] = f"{target} is already there"
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            problem = _copy_regular(source, target)
        except OSError as error:  # a file where a directory should be, a full disk: this file isn't kept
            problem = f"it couldn't be copied: {error}"
        if problem:
            refused[name] = problem
            continue
        kept.append(target.relative_to(root).as_posix() if inside else str(target))
    if not refused:
        return kept, None
    reasons = "; ".join(f"{name}: {reason}" for name, reason in refused.items())
    verb = "weren't kept" if not kept else "weren't all kept"
    return kept, f"the proof files of slice {slice_id} {verb}, and went with the lane's worktree: {reasons}"


def _copy_regular(source: Path, target: Path) -> Optional[str]:
    """Copy *source* to a new *target*, following no symbolic link at either end; why not, or None once copied.

    The source is opened without following a link and must be a regular file, so a link swapped in
    after the checks above is refused rather than read; the target is created new, never overwritten.
    """
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        reading = os.open(source, os.O_RDONLY | nofollow)
    except OSError as error:
        return f"it can't be opened as a regular file: {error.strerror}"
    try:
        if not stat.S_ISREG(os.fstat(reading).st_mode):
            return "it isn't a regular file"
        try:
            writing = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o644)
        except OSError as error:
            return f"{target} can't be created: {error.strerror}"
        try:
            with os.fdopen(writing, "wb") as out, os.fdopen(os.dup(reading), "rb") as data:
                shutil.copyfileobj(data, out)
        except OSError:
            target.unlink(missing_ok=True)  # no half-copied file left behind, unlisted
            raise
    finally:
        os.close(reading)
    return None


def _ignored(repo_root: Path, paths: Sequence[str], environ: Mapping[str, str]) -> set[str]:
    """Which of *paths* Git ignores in the repository's worktree, from one ``git check-ignore`` call."""
    if not paths:
        return set()
    done = subprocess.run(
        ["git", "check-ignore", "-z", "--stdin"],
        cwd=repo_root,
        env=dict(environ),
        input="\0".join(paths) + "\0",
        capture_output=True,
        text=True,
        check=False,
    )
    return {path for path in done.stdout.split("\0") if path} if done.returncode in (0, 1) else set()


# ---------------------------------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------------------------------


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    repo_root: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> int:
    """Run lanes. ``repo_root`` defaults to ``REPO_ROOT``, read when called, and ``environ`` to ``os.environ``."""
    args = parse_args(argv)
    repo_root = REPO_ROOT if repo_root is None else repo_root
    environ = os.environ if environ is None else environ
    removed = settings.removed_env(environ)
    for warning in removed.warnings:
        print(warning, file=sys.stderr)
    if removed.refusals:
        # As run_next: a name v0.7.0 stopped reading is refused, not silently ignored.
        for refusal in removed.refusals:
            print(f"stop: {refusal}", file=sys.stderr)
        return EX_CONFIG
    try:
        runner_profile.refuse_if_nested(environ, "run_lanes")
        board = lane_recovery.board_refusal(args.kanban_board)
        if board:
            print(board.message, file=sys.stderr)
            return REFUSED
        if args.dry_run:
            return _start(args, repo_root=repo_root, environ=environ)
        with runner_profile.run_lock(environ):
            return _start(args, repo_root=repo_root, environ=environ)
    except runner_profile.ProfileRefused as error:
        print(f"stop: {error}", file=sys.stderr)
        return EX_CONFIG


def _start(args: argparse.Namespace, *, repo_root: Path, environ: Mapping[str, str]) -> int:
    if args.single_slice and args.autonomous_limit is not None:
        # run_next refuses this before anything else, and so does run_lanes.
        print("stop: --single-slice runs one slice and refuses --autonomous-limit.", file=sys.stderr)
        return EX_USAGE
    queue_path = repo_root / args.queue
    lane_root = lane_workspace.lane_root(repo_root, environ)
    if args.reconcile and args.recover:
        print("stop: --reconcile and --recover go one at a time: --recover reconciles too.", file=sys.stderr)
        return EX_USAGE
    if args.reconcile:
        return _reconcile(args, repo_root=repo_root, environ=environ, queue_path=queue_path, lane_root=lane_root)
    if args.recover:
        return _recover(args, repo_root=repo_root, environ=environ, queue_path=queue_path, lane_root=lane_root)
    attempts = lane_recovery.read_records(lane_root)
    queue_data = lane_recovery.load_queue_to_reconcile(queue_path)
    refusal = lane_recovery.start_refusal(queue_data, attempts)
    if refusal:
        print(refusal.message, file=sys.stderr)
        return REFUSED
    # Read through the settings registry (SPEC-008), as run_next reads its own settings.
    sources = settings.Sources(
        entry_point="run_lanes",
        flags=vars(args),
        environ=environ,
        repository=settings.repository_values(queue_data["policy"]),
    )
    policy_max_lanes = settings.resolve("max_lanes", sources).value
    ceiling = resolve_ceiling(policy_max_lanes, settings.resolve("lower_max_lanes", sources).value)
    if isinstance(ceiling, CeilingRefusal):
        print(ceiling.message, file=sys.stderr)
        return ceiling.exit_code
    validations = settings.resolve("integration_validations", sources).value or []
    refused = integration_refusal(policy_max_lanes, validations) or delegation_refusal(queue_data["slices"], validations)
    if refused:
        print(refused, file=sys.stderr)
        return EX_CONFIG
    integration_ref = current_branch(repo_root, environ)
    if integration_ref is None:
        print("stop: HEAD is detached. Lanes land on a branch: check out the branch they should land on.", file=sys.stderr)
        return REFUSED
    # Before anything is claimed, and in a dry run too, so it shows what a run would do: every runner this run
    # starts gets the push guard, which needs Git 2.46 (owner decision on #323). main reports it, exit 78.
    runner_profile.require_push_guard_git(environ)
    if args.dry_run:
        # The run's slice limit, as run_next's _supervise computes it.
        budget = (
            1
            if args.single_slice
            else run_next.autonomous_limit(
                settings.resolve("autonomous_limit", sources).value, queue_data["policy"]["consecutive_autonomous_limit"]
            )
        )
        for line in admission_lines(queue_data, ceiling.lanes, budget):
            print(line, file=sys.stderr)
    lanes = LaneRun(
        repo_root,
        environ,
        queue_path=queue_path,
        lane_root=lane_root,
        integration_ref=integration_ref,
        ceiling=ceiling.lanes,
        keep_proof_files=bool(settings.resolve("keep_proof_files", sources).value),
    )
    with lane_recovery.interrupt_handling(lanes.running, lanes.interrupted):
        return run_next._run(args, repo_root=repo_root, environ=environ, workspace=lanes)


def _reconcile(
    args: argparse.Namespace, *, repo_root: Path, environ: Mapping[str, str], queue_path: Path, lane_root: Path
) -> int:
    """Resolve every in_progress slice from the attempt records; remove a reconciled done slice's worktree."""
    if args.dry_run:
        loaded = lane_recovery.read_records(lane_root)
        queue_data = lane_recovery.load_queue_to_reconcile(queue_path)
        records = [item for item in loaded if isinstance(item, lane_recovery.AttemptRecord)]
        unreadable = [item for item in loaded if isinstance(item, lane_recovery.UnreadableAttempt)]
        plan = lane_recovery.decide_reconcile(queue_data, lane_recovery.gather_facts(repo_root, records, environ), unreadable)
        print(json.dumps({"reconcile": lane_recovery.plan_report(plan), "applied": False}, indent=2))
        return 0
    plan = lane_recovery.reconcile(repo_root, queue_path, lane_root, environ, now=_now())
    by_id = {
        item.attempt_id: item for item in lane_recovery.read_records(lane_root) if isinstance(item, lane_recovery.AttemptRecord)
    }
    removed, kept, kept_at = remove_landed(
        plan, by_id, repo_root / args.handoff_dir, args.handoff_dir, repo_root, lane_root, environ
    )
    report = {
        "reconcile": lane_recovery.plan_report(plan),
        "applied": True,
        "removed_worktrees": removed,
        "kept_worktrees": kept,
        "checkpoints": [{"slice_id": checkpoint.ref.rsplit("/", 1)[1], **checkpoint.to_json()} for _, checkpoint in kept_at],
    }
    print(json.dumps(report, indent=2))
    return 0


def remove_landed(
    plan: lane_recovery.ReconcilePlan,
    by_id: Mapping[str, lane_recovery.AttemptRecord],
    handoff_dir: Path,
    handoff_relative: str,
    repo_root: Path,
    lane_root: Path,
    environ: Mapping[str, str],
) -> tuple[list[str], list[dict[str, str]], list[tuple[lane_recovery.AttemptRecord, lane_recovery.Checkpoint]]]:
    """After reconcile: remove each resolved attempt's scratch merge worktree, and a landed slice's worktrees.

    An attempt that didn't land keeps its commits at a checkpoint (``reconcile_checkpoint``). Returns the
    worktrees removed, those kept with why, and each such attempt with its checkpoint.
    """
    removed: list[str] = []
    kept: list[dict[str, str]] = []
    checkpoints: list[tuple[lane_recovery.AttemptRecord, lane_recovery.Checkpoint]] = []
    for resolution in plan.slices:
        for attempt_id in resolution.attempt_ids:
            if attempt_id in by_id and remove_merge_worktree(repo_root, merge_worktree(by_id[attempt_id].worktree), environ):
                removed.append(str(merge_worktree(by_id[attempt_id].worktree)))
        if resolution.queue_status != "done":
            for attempt_id in resolution.attempt_ids:
                # The attempt, and its child lanes, which no parent branch holds unless they landed on it.
                for record in [by_id.get(attempt_id), *children_of(by_id.values(), attempt_id)]:
                    made = reconcile_checkpoint(repo_root, lane_root, record, environ)
                    if record is not None and made is not None:
                        checkpoints.append((record, made))
            continue
        record = by_id[resolution.attempt_ids[0]]
        if not resolution.worktrees:
            continue
        assert record.judgement is not None  # reconcile marks done only a judged head
        workspace = lane_workspace.LaneWorkspace(
            slice_id=record.slice_id,
            attempt_id=record.attempt_id,
            base_sha=record.base_sha,
            path=record.worktree,
            branch=record.branch,
        )
        try:
            pattern = policy.make_handoff_filename(record.slice_id, "*")
            for handoff in sorted((record.worktree / handoff_relative).glob(pattern)):
                carry_handoff(repo_root, record.worktree, handoff, environ, drop_untracked=True)
            lane_workspace.retain_or_remove(
                repo_root, workspace, environ, done_and_integrated=True, recorded_head=record.judgement.head
            )
        except (OSError, lane_workspace.LaneWorkspaceError) as error:
            kept.append({"worktree": str(record.worktree), "reason": str(error)})
            continue
        removed.append(str(record.worktree))
        # A delegating parent's integration contains each of its done children's judged heads, so their worktrees go too.
        for child in children_of(by_id.values(), record.attempt_id):
            try:
                if remove_child_worktree(repo_root, child, handoff_dir, environ):
                    removed.append(str(child.worktree))
            except (OSError, lane_workspace.LaneWorkspaceError) as error:
                kept.append({"worktree": str(child.worktree), "reason": str(error)})
    return removed, kept, checkpoints


def checkpoint_entry(record: lane_recovery.AttemptRecord, checkpoint: lane_recovery.Checkpoint) -> dict[str, Any]:
    """One attempt's checkpoint, as ``run_lanes --recover`` reports it."""
    return {
        "attempt_id": record.attempt_id,
        "slice_id": record.slice_id,
        **({"child_id": record.child_id} if record.is_child else {}),
        **checkpoint.to_json(),
    }


def recover_report(recovery: lane_recovery.Recovery) -> dict[str, Any]:
    """The recovery's JSON: reconcile's report, the run it recovered, the runners it stopped, and where each attempt's work is kept."""
    marker = recovery.marker
    checkpoints = [
        checkpoint_entry(record, record.checkpoint)
        | ({} if recovery.applied else {"uncommitted": record.attempt_id in recovery.uncommitted})
        for record in sorted(recovery.records.values(), key=lambda item: item.attempt_id)
        if record.checkpoint is not None
    ]
    run = None
    if marker is not None:
        run = {"run_id": marker.run_id, "pid": marker.pid, "started_at": marker.started_at, "process_start": marker.process_start}
    return lane_recovery.plan_report(recovery.plan) | {
        "run": run,
        "stopped_runners": list(recovery.stopped),
        "checkpoints": checkpoints,
    }


def _recover(args: argparse.Namespace, *, repo_root: Path, environ: Mapping[str, str], queue_path: Path, lane_root: Path) -> int:
    """Recover a stopped run: checkpoints, reconcile with slices back in the queue, then remove the lanes (RA-LANE-009)."""
    try:
        recovery = lane_recovery.recover(repo_root, queue_path, lane_root, environ, now=_now(), apply=not args.dry_run)
    except lane_recovery.RecoverRefused as error:
        print(f"stop: {error}", file=sys.stderr)
        return REFUSED
    report: dict[str, Any] = {"recover": recover_report(recovery), "applied": recovery.applied}
    if not recovery.applied:
        # A dry run names each lane branch's head; a real run adds any uncommitted change on top ("uncommitted").
        print(json.dumps(report, indent=2))
        return 0
    handoff_dir = repo_root / args.handoff_dir
    removed, kept, kept_at = remove_landed(
        recovery.plan, recovery.records, handoff_dir, args.handoff_dir, repo_root, lane_root, environ
    )
    listed = {entry["attempt_id"] for entry in report["recover"]["checkpoints"]}
    # An attempt recover didn't requeue, such as a failed one, keeps its commits as reconcile keeps them.
    report["recover"]["checkpoints"] += [
        checkpoint_entry(record, checkpoint) for record, checkpoint in kept_at if record.attempt_id not in listed
    ]
    recovered = lane_recovery.to_preserve(recovery.plan, list(recovery.records.values()))
    done = {record.attempt_id for record in recovered}
    # What an earlier recovery closed but stopped short of removing, such as one killed midway.
    recovered += [
        record
        for record in lane_recovery.recovered_leftovers(lane_recovery.read_records(lane_root))
        if record.attempt_id not in done
        and (record.worktree.exists() or lane_workspace.branch_head(repo_root, record.branch, environ) is not None)
    ]
    for record in recovered:
        try:
            if record.is_child:
                keep_child_handoffs(record, handoff_dir)
            else:
                keep_recovered_handoffs(repo_root, record, args.handoff_dir)
            if remove_merge_worktree(repo_root, merge_worktree(record.worktree), environ):
                removed.append(str(merge_worktree(record.worktree)))
            workspace = lane_workspace.LaneWorkspace(
                record.slice_id, record.attempt_id, record.base_sha, record.worktree, record.branch
            )
            end = lane_workspace.remove_preserved(
                repo_root, workspace, environ, kept_at=None if record.checkpoint is None else record.checkpoint.commit
            )
        except (OSError, lane_workspace.LaneWorkspaceError) as error:
            kept.append({"worktree": str(record.worktree), "reason": str(error)})
            continue
        if end.removed:
            removed.append(str(record.worktree))
        else:
            kept.append({"worktree": str(record.worktree), "reason": "Git doesn't list it as a worktree; remove it by hand"})
    report |= {"removed_worktrees": removed, "kept_worktrees": kept}
    report["next"] = (
        "run run_lanes to continue the queue"
        if not kept
        else "read each kept worktree's reason and deal with it, then run run_lanes to continue"
    )
    print(json.dumps(report, indent=2))
    return 0


def reconcile_checkpoint(
    repo_root: Path, lane_root: Path, record: Optional[lane_recovery.AttemptRecord], environ: Mapping[str, str]
) -> Optional[lane_recovery.Checkpoint]:
    """Keep the commits of an attempt reconcile didn't mark done, unless it already has a checkpoint. A failure is a warning."""
    if record is None or record.checkpoint is not None:
        return None if record is None else record.checkpoint
    # A child lane's checkpoint is named by its own slice id, <parent>.<child id>.
    slice_id = f"{record.slice_id}.{record.child_id}" if record.is_child else record.slice_id
    try:
        checkpoint = lane_recovery.make_checkpoint(repo_root, record, slice_id, environ)
        if checkpoint is not None:
            lane_recovery.write_record(lane_root, lane_recovery.checkpointed(record, checkpoint))
        return checkpoint
    except (OSError, lane_recovery.AttemptRecordError) as error:
        print(f"warning: couldn't keep slice {record.slice_id}'s commits at a checkpoint: {error}", file=sys.stderr)
        return None


def children_of(records: Collection[lane_recovery.AttemptRecord], parent_attempt_id: str) -> list[lane_recovery.AttemptRecord]:
    """The child lanes' records of one parent attempt, by attempt id."""
    return sorted(
        (record for record in records if record.parent_attempt_id == parent_attempt_id), key=lambda record: record.attempt_id
    )


def remove_child_worktree(
    repo_root: Path, record: lane_recovery.AttemptRecord, handoff_dir: Path, environ: Mapping[str, str]
) -> bool:
    """Remove a done child's worktree once its parent landed, as ``retain_or_remove`` checks. False when there is none.

    Only the child's own handoff, by its file name, is kept in *handoff_dir* first.
    """
    if record.judgement is None or record.judgement.queue_status != "done" or not record.worktree.is_dir():
        return False
    workspace = lane_workspace.LaneWorkspace(record.slice_id, record.attempt_id, record.base_sha, record.worktree, record.branch)
    keep_child_handoffs(record, handoff_dir)
    lane_workspace.retain_or_remove(repo_root, workspace, environ, done_and_integrated=True, recorded_head=record.judgement.head)
    return True


def keep_child_handoffs(record: lane_recovery.AttemptRecord, handoff_dir: Path) -> None:
    """Keep a child lane's own handoffs, by their file name, in *handoff_dir*."""
    own = policy.make_handoff_filename(lane_plan.child_slice_id(record.slice_id, record.child_id or ""), "*")
    for handoff in sorted(child_handoff_dir(record.worktree.parent, record.attempt_id).glob(own)):
        keep_child_handoff(handoff, handoff_dir)


def keep_recovered_handoffs(repo_root: Path, record: lane_recovery.AttemptRecord, handoff_relative: str) -> None:
    """Keep a recovered attempt's handoffs beside run_next's as ``<name>.recovered.json``: evidence, never the slice's handoff.

    Only regular files inside the lane's worktree are copied, never through a symbolic link.
    """
    lane = record.worktree
    for handoff in sorted((lane / handoff_relative).glob(policy.make_handoff_filename(record.slice_id, "*"))):
        if handoff.is_symlink() or not handoff.resolve().is_relative_to(lane.resolve()):
            continue
        keep_evidence(repo_root, lane, handoff, ".recovered")


def _cli_entry(argv: Optional[Sequence[str]] = None) -> int:
    try:
        return main(argv)
    except KeyboardInterrupt as error:
        for note in getattr(error, "__notes__", []):
            print(f"stop: {note}", file=sys.stderr)
        return interrupted_exit_code(error)
    except (
        policy.ConfigError,
        kanban_projection.ProjectionError,
        lane_workspace.LaneWorkspaceError,
        lane_recovery.AttemptRecordError,
    ) as error:
        print(f"stop: {error}", file=sys.stderr)
        return REFUSED


if __name__ == "__main__":
    raise SystemExit(_cli_entry())
