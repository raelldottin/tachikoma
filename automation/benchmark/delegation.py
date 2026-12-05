"""Benchmark lanes F and G: one planning session, then the plan's children as child lanes (SPEC-014 RA-LANE-010).

Both lanes start the way a delegating slice does under ``run_lanes``. One planning session gets
lane B's prompt for the instance, the same slice with a ``delegation``, plus
``lane_plan.planning_brief``. It hands over a lane plan in its handoff. The plan is checked by
``lane_plan.check_plan``, the live plan checks, before any child runs. Then:

- **F** runs the children in parallel, up to the delegation's ``max_lanes`` at a time;
- **G** runs the same kind of plan with one child at a time.

F against G separates the effect of running children in parallel from the effect of splitting
the work at all. Lane B, one bounded slice, stays the control.

**This is a model of supervised lanes, not ``run_lanes``.** It reuses the live controller's pure
decisions: ``lane_admission.admit`` (through ``lane_plan.next_step``) to start children, and the
plan checks. It doesn't import or run ``run_lanes``, holds no run lock and sets no nested-run
variable, so a benchmark run stays apart from live control-plane integrations (AGENTS.md).
Supervisor-controlled delegation itself is available only through ``run_lanes``.

**Workspaces.** Each child runs in its own workspace, a copy of the cell's workspace taken when it
starts, under the cell's directory in the run directory.

**Gates.** A child is judged on how its session ended, whether every path it changed is inside its
``allowed_paths``, whether it left only regular files, whether it changed no more files than its
``max_files_changed``, and whether its changes still land cleanly. As live, what the workspace's
``.gitignore`` ignores isn't a change and doesn't land. A child that passes lands in the cell's
workspace. A child that fails fails the parent, as it does live: no new child starts, the children
already running finish and are judged, and the workspace keeps what landed. As in lane B, the
benchmark doesn't judge handoffs or replay validations: ProgramBench grades what landed.

**Time.** The cell has lane B's wall-clock ceiling, ``timeout_seconds``. Planning gets the RPI plan
phase's share of it. A child starting now gets what is left divided by the rounds of children
still to start under the lane's own number of slots, never more than the delegation's
``child_timeout_seconds``. So F's parallel children can each have the whole remainder, and F can
spend more session time than B within the same wall clock, while G's children share it out one
after another and every one of them gets a turn. That difference is reported, not controlled.

**Measured.** ProgramBench correctness stays primary. Each cell also records the true wall time
(not the sum of session times, which ``wall_clock_seconds`` holds), the total session time and the
session time it was granted, whether the plan was valid and why not, and which children an overlap
held back while a slot was free. An invalid plan is a recorded outcome of the treatment: the cell
submits what its workspace holds, which is nothing the planning session wrote. A failure of the
harness's own (``supervisor_error``, ``stalled``) makes the cell treatment-invalid instead, so it
leaves the comparison.

**Session reports.** A child's session writes its reports (controls, usage, log and, in a
cleanroom, its witness receipt) in its own directory, ``agent-sessions/`` under the child's
directory, never in the cell's: parallel children would otherwise mix them. They stay after the
child lands; only its workspace is removed.

**Cleanroom (RA-LANE-013).** In a ProgramBench cleanroom every session, the planning session and
each child, runs under a sandbox witness of its own (``witness.SessionWitnesses``, which the adapter
wraps the runner in for the lanes named in ``DELEGATION_LANES``), scoped to the workspace the session was handed. A child's
containers mount the child's own workspace, which is how its witness tells them from a sibling's.
Any witness violation fails the cell, named for the session it belongs to, as one in lane B does.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
from concurrent.futures import FIRST_COMPLETED, Executor, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Collection, Mapping, Optional, Sequence

from automation.supervisor import lane_admission, lane_plan, policy, run_next

from .adapter import (
    AGENT_SESSIONS_DIR,
    LANES_DIR,
    NotARegularFile,
    build_context_bundle,
    build_queue_data,
    build_slice_record,
    NotARealDirectory,
    copy_regular_tree,
    open_real_dir,
    read_agent_file,
)
from .cleanroom import CleanroomError
from .instances import TaskSpec
from .strategies import (
    AGENT_TIMEOUT_RETURNCODE,
    DELEGATION_LANES,
    EXCLUDED_FROM_SUBMISSION,
    LANE_CEILING_SECONDS,
    PHASE_CEILING_SECONDS,
    RPI_DIR,
    ExecutionContext,
    PhaseResult,
    StrategyResult,
    artifact_path,
    put_back_after,
    run_phase,
    workspace_instruction,
)
from .witness import SESSIONS_DIR_ENV

# The plan's limits. Four children, as many at once in lane F: enough for a planner to split a
# program into parts, few enough that the plan checks bite. Lane G runs one at a time.
MAX_CHILDREN = 4
MAX_LANES = 4
# The planning session's ceiling, in the RPI profile's terms: plan's own, out of the lane ceiling.
PLANNING_CEILING_SECONDS = PHASE_CEILING_SECONDS["plan"]
PLANNING_PHASE = "plan"
# The planning session's handoff in a cleanroom, in the workspace's `.rpi/` (``planner_handoff_paths``).
PLANNING_HANDOFF = "plan-handoff.json"
CHILD_PHASE_PREFIX = "child-"
# The one path no child may claim: the harness's artifact directory. Lane B's queue names
# ``automation/`` as supervisor-owned, but that is Boundroom's own tree, not the program's; a
# ProgramBench program may have an ``automation/`` of its own, and lane B's agent may write there.
OWNED_PATHS: tuple[str, ...] = (f"{RPI_DIR}/",)
HANDOFF_READ_LIMIT = 1_000_000
# A file larger than this doesn't land: a child's output is source, not data.
MAX_LANDED_FILE_BYTES = 64 * 1024 * 1024

HANDOFF_MISSING = "missing"
HANDOFF_STATUS_INVALID = "invalid"
NO_REVISION = "this benchmark runs no plan revision, so a plan may not have revise_after"

# How a cell's delegation ended.
DONE = "done"
PLAN_INVALID = lane_plan.PLAN_INVALID
CHILD_FAILED = "child_failed"
STALLED = "stalled"
# Recorded by cleanroom cells before RA-LANE-013, which ran no session. No cell records it now;
# kept so the comparison still reads those records and leaves them out of the plan-valid rate.
CLEANROOM_UNSUPPORTED = "cleanroom_unsupported"
# The treatment_invalid_reason of a cell the harness failed, not the treatment.
HARNESS_ERROR = "harness_error"

# Why a child failed, beside run_next's own agent_timeout and agent_exit_nonzero.
OUT_OF_SCOPE = "child_out_of_scope"
FILE_BUDGET = "child_file_budget"
REFUSED_ENTRY = "child_refused_entry"
INTEGRATION_CONFLICT = "lane_integration_conflict"
WALL_CEILING = "wall_ceiling"
SUPERVISOR_ERROR = "supervisor_error"

# Snapshot entries that aren't a single-name regular file: a FIFO, socket or device, and a file with more names.
SPECIAL = "special"
HARD_LINK = "hard_link"
_SYMLINK = "symlink:"
_SHA256 = "sha256:"

_SPLIT_BRIEF = """## Benchmark lane: split the work

This run measures delegation, so splitting is the treatment: hand the supervisor a lane plan rather than doing the work
yourself. Write nothing in the workspace in this session. Anything you write there is put back before any child starts,
and only your handoff's `lane_plan` reaches the children. Write your handoff with `status` `done` and the `lane_plan`,
then end the session.

Each child gets at most the seconds above, out of what is left of this instance's time when it starts: a child that
waits for others may get less. A file a child's build writes counts as a file it changed unless the workspace's
`.gitignore` ignores it. Don't use `revise_after`: this benchmark runs no revision of the plan.
"""


# ---------------------------------------------------------------------------------------------------
# The plan, and the time it is given
# ---------------------------------------------------------------------------------------------------


def planning_budget(timeout_seconds: int) -> int:
    """The planning session's ceiling: the RPI plan phase's share of the cell's wall-clock ceiling."""
    return max(int(PLANNING_CEILING_SECONDS * timeout_seconds / LANE_CEILING_SECONDS), 1)


def delegation_for(timeout_seconds: int) -> lane_plan.Delegation:
    """The parent slice's ``delegation``: a child may have all the time planning leaves."""
    return lane_plan.Delegation(
        max_children=MAX_CHILDREN,
        max_lanes=MAX_LANES,
        child_timeout_seconds=max(timeout_seconds - planning_budget(timeout_seconds), 1),
    )


def parent_record(task: TaskSpec, settings: lane_plan.Delegation) -> dict[str, Any]:
    """Lane B's slice for the instance, with the benchmark's ``delegation``."""
    return build_slice_record(task) | {
        "delegation": {
            "max_children": settings.max_children,
            "max_lanes": settings.max_lanes,
            "child_timeout_seconds": settings.child_timeout_seconds,
        }
    }


def child_budget(remaining: float, cap: int, rounds: int) -> int:
    """What a child starting now is given: its round's share of what is left, never above *cap*."""
    if remaining <= 0:
        return 0
    return max(0, min(cap, int(remaining // max(rounds, 1))))


@dataclass(frozen=True)
class PlanCheck:
    """The checked plan, or None with every rule it broke."""

    plan: Optional[lane_plan.Plan]
    problems: tuple[str, ...]

    @property
    def valid(self) -> bool:
        return self.plan is not None


def check_benchmark_plan(
    raw: Any,
    parent: Mapping[str, Any],
    returncode: int,
    handoff_status: str,
    symlinked_paths: frozenset[str],
) -> PlanCheck:
    """The live plan checks (``lane_plan.check_plan``) on what the planning session handed over.

    A session that didn't exit 0 has no finished handoff, as ``run_next.session_failure`` decides
    live. The benchmark adds one rule: it runs no revision, so a plan may not ask for one.
    """
    if returncode != 0:
        return PlanCheck(None, (f"the planning session exited {returncode}, so its handoff is not a finished plan",))
    checked = lane_plan.check_plan(
        raw,
        parent=parent,
        supervisor_owned_paths=OWNED_PATHS,
        handoff_status=handoff_status,
        budget_left=parent["delegation"]["max_children"],
        queue_slice_ids=(parent["slice_id"],),
        symlinked_paths=symlinked_paths,
    )
    if isinstance(checked, lane_plan.PlanRefusal):
        return PlanCheck(None, checked.problems)
    if checked.revise_after:
        return PlanCheck(None, (NO_REVISION,))
    return PlanCheck(checked, ())


def symlinked_plan_paths(workspace: Path, raw_plan: Any) -> frozenset[str]:
    """The allowed paths in *raw_plan* that reach a symbolic link in *workspace*. A malformed plan names none.

    The same walk ``run_lanes`` makes over a lane's worktree, kept here so the benchmark imports nothing of it.
    """
    children = raw_plan.get("children") if isinstance(raw_plan, dict) else None
    found: set[str] = set()
    for entry in children if isinstance(children, list) else []:
        paths = entry.get("allowed_paths") if isinstance(entry, dict) else None
        for path in paths if isinstance(paths, list) else []:
            if not isinstance(path, str) or lane_plan.path_problem(path) is not None:
                continue  # the plan check refuses it anyway, and it mustn't be walked
            current = Path(workspace)
            for component in path.rstrip("/").split("/"):
                current = current / component
                if current.is_symlink():
                    found.add(path)
                    break
    return frozenset(found)


# ---------------------------------------------------------------------------------------------------
# Admission: rounds left, and holds
# ---------------------------------------------------------------------------------------------------


def _finished(state: lane_plan.DelegationState, child_ids: Sequence[str]) -> lane_plan.DelegationState:
    verdicts = tuple(lane_plan.ChildVerdict(child_id=c, attempt_id=c, queue_status="done") for c in child_ids)
    return replace(
        state,
        pending=tuple(c for c in state.pending if c not in child_ids),
        running=tuple(c for c in state.running if c not in child_ids),
        verdicts=(*state.verdicts, *verdicts),
    )


def admission_rounds(state: lane_plan.DelegationState, slots: int) -> int:
    """The rounds of children still to start, by the admission rule, with *slots* at a time.

    Running children count as finished, and each round finishes before the next starts. Children
    nothing could ever start end the count, as ``lane_plan.next_step`` calls them stalled.
    """
    simulated = _finished(state, state.running)
    rounds = 0
    while simulated.pending:
        start = lane_plan.admit_children(simulated, slots, parent_exclusive=False)
        if not start:
            break
        rounds += 1
        simulated = _finished(simulated, start)
    return rounds


def overlap_held(state: lane_plan.DelegationState, slots: int) -> tuple[str, ...]:
    """The pending children an overlap holds back now, its own or a held child's, while a slot is free for them.

    With every slot taken a child waits whatever its paths, so that is no overlap's doing; nor is
    anything after a child failed, when no child starts at all.
    """
    if not state.pending or len(state.running) >= slots or any(not verdict.done for verdict in state.verdicts):
        return ()
    view = lane_plan.child_queue_view(state, parent_exclusive=False)
    running = [lane_admission.Lane.for_slice(record) for record in view["slices"] if record["status"] == "in_progress"]
    admission = lane_admission.admit(view, running, lane_admission.Limits(ceiling=slots, budget=len(state.pending)))
    return tuple(hold.slice_id for hold in admission.held if hold.reason in ("overlap", "held"))


# ---------------------------------------------------------------------------------------------------
# A child's changes, and its verdict
# ---------------------------------------------------------------------------------------------------


def entry(path: Path) -> str:
    """One file's snapshot entry, never following a link: its content's digest, its link target, or what it is.

    Opened with ``O_NOFOLLOW | O_NONBLOCK`` and checked with ``fstat``, as ``read_agent_file`` does,
    so a file swapped for a link or a FIFO after it was listed can't redirect or block the harness.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        if error.errno == errno.ELOOP:
            return _SYMLINK + os.readlink(path)
        if stat.S_ISLNK(os.lstat(path).st_mode):  # some systems report a link opened this way otherwise
            return _SYMLINK + os.readlink(path)
        raise
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            return SPECIAL
        if info.st_nlink != 1:
            return HARD_LINK
        sha = hashlib.sha256()
        for block in iter(lambda: handle.read(1 << 20), b""):
            sha.update(block)
    return _SHA256 + sha.hexdigest()


def snapshot(root: Path) -> dict[str, str]:
    """Every file under *root* by its relative path (``entry``). Directories aren't entries; links are never followed.

    The top-level names that are never graded (``EXCLUDED_FROM_SUBMISSION``) are left out, as
    the submission leaves them out.
    """
    root = Path(root)
    entries: dict[str, str] = {}
    for directory, dirnames, filenames in os.walk(root):
        here = Path(directory)
        if here == root:
            dirnames[:] = [name for name in dirnames if name not in EXCLUDED_FROM_SUBMISSION]
            filenames = [name for name in filenames if name not in EXCLUDED_FROM_SUBMISSION]
        linked = [name for name in dirnames if (here / name).is_symlink()]
        dirnames[:] = [name for name in dirnames if name not in linked]
        for name in [*linked, *filenames]:
            path = here / name
            entries[path.relative_to(root).as_posix()] = entry(path)
    return entries


def entries_at(root: Path, paths: Collection[str]) -> dict[str, str]:
    """``snapshot``'s entries for *paths* only, those that exist as files or links under *root*."""
    found: dict[str, str] = {}
    for path in paths:
        target = Path(root) / path
        if target.is_symlink() or target.is_file() or (target.exists() and not target.is_dir()):
            found[path] = entry(target)
    return found


def ignored_paths(workspace: Path) -> frozenset[str]:
    """The files the workspace's ignore rules ignore, as Git reports them; none when Git can't say.

    Run with the file system monitor and hooks off: the workspace's ``.git`` was the session's to write.
    """
    try:
        listed = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
                "-C",
                str(workspace),
                "ls-files",
                "-z",
                "--others",
                "--ignored",
                "--exclude-standard",
            ],
            capture_output=True,
            check=True,
            timeout=120,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    return frozenset(name for name in listed.decode("utf-8", errors="surrogateescape").split("\0") if name)


def diff_snapshots(base: Mapping[str, str], after: Mapping[str, str], ignored: Collection[str] = ()) -> dict[str, Optional[str]]:
    """What changed from *base* to *after*: each changed or added path's new entry, and None for a deleted one.

    A path in *ignored* is no change: the workspace's ignore rules say it is no source, as Git says it live.
    """
    changes: dict[str, Optional[str]] = {path: item for path, item in after.items() if base.get(path) != item}
    changes.update({path: None for path in base if path not in after})
    return {path: item for path, item in sorted(changes.items()) if path not in ignored}


def integration_conflicts(
    changes: Mapping[str, Optional[str]], base: Mapping[str, str], current: Mapping[str, str]
) -> tuple[str, ...]:
    """The paths a child changed that the cell's workspace has changed since the child started."""
    return tuple(sorted(path for path in changes if current.get(path) != base.get(path)))


def judge_child(
    returncode: int, changes: Mapping[str, Optional[str]], child: lane_plan.ChildPlan, conflicts: Sequence[str]
) -> tuple[str, str]:
    """``("", "")`` for a child that may land, or its failure code and reason.

    The session first, as ``run_next.session_failure`` decides it; then scope, entries, budget and
    integration, in the order the supervisor's gates run.
    """
    name = child.child_id
    if returncode != 0:
        code = "agent_timeout" if returncode == AGENT_TIMEOUT_RETURNCODE else "agent_exit_nonzero"
        return code, f"child {name}'s session exited {returncode}"
    outside = sorted(path for path in changes if not any(policy.path_matches_prefix(path, p) for p in child.allowed_paths))
    if outside:
        return OUT_OF_SCOPE, f"child {name} changed paths outside its allowed paths: {', '.join(outside)}"
    irregular = sorted(path for path, item in changes.items() if item is not None and not item.startswith(_SHA256))
    if irregular:
        return REFUSED_ENTRY, f"child {name} left entries that aren't single-name regular files: {', '.join(irregular)}"
    if len(changes) > child.max_files_changed:
        return FILE_BUDGET, f"child {name} changed {len(changes)} files, above its max_files_changed of {child.max_files_changed}"
    if conflicts:
        return INTEGRATION_CONFLICT, f"child {name} changed paths that changed since it started: {', '.join(conflicts)}"
    return "", ""


# ---------------------------------------------------------------------------------------------------
# What a cell records
# ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ChildRecord:
    child_id: str
    allowed_paths: tuple[str, ...]
    depends_on: tuple[str, ...]
    verdict: str
    budget_seconds: int = 0
    seconds: float = 0.0
    returncode: Optional[int] = None
    files_changed: int = 0
    code: str = ""
    reason: str = ""
    integrated: bool = False
    # Kept, and named, only when the child didn't land: its work is evidence.
    workspace: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "child_id": self.child_id,
            "allowed_paths": list(self.allowed_paths),
            "depends_on": list(self.depends_on),
            "budget_seconds": self.budget_seconds,
            "seconds": round(self.seconds, 3),
            "returncode": self.returncode,
            "files_changed": self.files_changed,
            "verdict": self.verdict,
            "reason_code": self.code,
            "reason": self.reason,
            "integrated": self.integrated,
            "workspace": self.workspace,
        }


def harness_failed(outcome: str, children: Sequence[ChildRecord]) -> bool:
    """Did the harness, rather than the treatment, decide this cell? Then it leaves the comparison."""
    return outcome == STALLED or any(child.code == SUPERVISOR_ERROR for child in children)


def cell_returncode(outcome: str, returncodes: Sequence[int]) -> int:
    """The cell's return code: 0 when every child landed, else the first session's nonzero code, else 1."""
    if outcome == DONE:
        return 0
    return next((code for code in returncodes if code != 0), 1)


def delegation_report(
    *,
    lane: str,
    slots: int,
    delegation_settings: lane_plan.Delegation,
    wall_ceiling_seconds: int,
    planning_budget_seconds: int,
    planning_seconds: float,
    plan_check: PlanCheck,
    raw_plan: Any,
    children: Sequence[ChildRecord],
    held_by_overlap: Sequence[str],
    max_concurrent_children: int,
    wall_seconds: float,
    outcome: str,
    reason: str,
    failed_child: str = "",
) -> dict[str, Any]:
    """A cell's delegation record, for its run.json: how the plan fared and what the children cost.

    ``wall_seconds`` is the cell's own measured wall time, harness work between sessions included.
    ``session_seconds`` is the sum of its sessions' times, which is what ``wall_clock_seconds``
    sums for every lane, and which parallel children push above the wall time.
    """
    planned = len(plan_check.plan.children) if plan_check.plan is not None else 0
    return {
        "outcome": outcome,
        "reason": reason,
        "failed_child": failed_child,
        "settings": {
            "max_children": delegation_settings.max_children,
            "max_lanes": delegation_settings.max_lanes,
            "child_timeout_seconds": delegation_settings.child_timeout_seconds,
            "slots": slots,
            "parallel": slots > 1,
        },
        "plan_valid": plan_check.valid,
        "plan_problems": list(plan_check.problems),
        "plan": raw_plan,
        "children_planned": planned,
        "children_run": sum(1 for child in children if child.returncode is not None),
        "children_done": sum(1 for child in children if child.verdict == "done"),
        "children_held_by_overlap": list(held_by_overlap),
        "max_concurrent_children": max_concurrent_children,
        "wall_seconds": round(wall_seconds, 3),
        "session_seconds": round(planning_seconds + sum(child.seconds for child in children), 3),
        "wall_ceiling_seconds": wall_ceiling_seconds,
        "planning_budget_seconds": planning_budget_seconds,
        "session_budget_seconds": planning_budget_seconds + sum(child.budget_seconds for child in children),
        "children": [child.to_dict() for child in children],
        "lane": lane,
    }


# ---------------------------------------------------------------------------------------------------
# Prompts and the planner's handoff
# ---------------------------------------------------------------------------------------------------


def _with_workspace(rendered: str, agent_workspace: str) -> str:
    """A rendered slice prompt with the sandbox's workspace fact after it, as lane B gets it (``workspace_instruction``).

    Only in a cleanroom: there the file tool and the shell resolve a relative path to different
    places, and a file written by one lands in the container's own layer, never in the workspace.
    """
    instruction = workspace_instruction(agent_workspace)
    return f"{rendered}\n\n{instruction}" if instruction else rendered


def planning_prompt(
    repo_root: Path, parent: dict[str, Any], bundle: dict[str, Any], handoff_path: Path, agent_workspace: str = ""
) -> str:
    """Lane B's prompt for the instance's delegating slice, as ``run_lanes`` renders it, and the benchmark's split brief.

    The same bytes for F and G: they differ only in how the plan's children run. In a cleanroom,
    lane B's workspace sentence follows the rendered slice, as it does in lane B's own prompt.
    """
    prompt = _with_workspace(run_next.render_prompt(repo_root, parent, bundle, handoff_path).rstrip(), agent_workspace)
    return prompt + "\n\n" + lane_plan.planning_brief(parent).rstrip() + "\n\n" + _SPLIT_BRIEF


def child_prompt(
    repo_root: Path,
    parent: dict[str, Any],
    child: lane_plan.ChildPlan,
    bundle: dict,
    handoff: Path,
    agent_workspace: str = "",
) -> str:
    """A child's prompt, as ``run_lanes`` renders a child lane's: its slice prompt, then ``lane_plan.child_brief``.

    In a cleanroom, lane B's workspace sentence follows the rendered slice, as for the planning session.
    """
    record = lane_plan.child_record(parent, child)
    rendered = run_next.render_prompt(repo_root, record, lane_plan.child_bundle(bundle, record), handoff).rstrip()
    return _with_workspace(rendered, agent_workspace) + "\n\n" + lane_plan.child_brief(parent, child)


def planner_handoff_paths(ctx: ExecutionContext) -> tuple[Path, Path]:
    """Where the planning session is told to write its handoff, and where the harness reads it.

    The same file outside a cleanroom: ``plan/handoff.json`` in the cell's control directory. In a
    cleanroom the agent's tools reach only the workspace, so the handoff goes in its ``.rpi/``,
    which is never graded and which the planning session may change: the agent writes it at
    ``/workspace/.rpi/...`` and the harness reads the same bytes at the workspace's host path.
    """
    control = Path(ctx.control_dir) / PLANNING_PHASE / "handoff.json"
    if not ctx.agent_workspace:
        return control, control
    return Path(artifact_path(PLANNING_HANDOFF, ctx.agent_workspace)), Path(ctx.workspace) / RPI_DIR / PLANNING_HANDOFF


def read_planner_handoff(path: Path) -> Optional[dict[str, Any]]:
    """The planning session's handoff as a JSON object, or None when there is none that can be read."""
    try:
        data = json.loads(read_agent_file(path, HANDOFF_READ_LIMIT).decode("utf-8"))
    except (OSError, NotARegularFile, ValueError):
        return None
    return data if isinstance(data, dict) else None


def collect_planner_handoff(ctx: ExecutionContext, written: Path) -> Optional[dict[str, Any]]:
    """Read the planning session's handoff; in a cleanroom, also move it out of the workspace.

    Moved, as evidence, to where the handoff lives outside a cleanroom (``plan/handoff.json`` in the
    control directory), so a child's copy of the workspace never holds the whole plan.
    """
    control = Path(ctx.control_dir) / PLANNING_PHASE / "handoff.json"
    if written == control:
        return read_planner_handoff(written)
    data = _take_from_rpi(Path(ctx.workspace))
    if data is None:
        return None
    if not control.exists():
        control.parent.mkdir(parents=True, exist_ok=True)
        control.write_bytes(data)
    try:
        handoff = json.loads(data.decode("utf-8"))
    except ValueError:
        return None
    return handoff if isinstance(handoff, dict) else None


def _take_from_rpi(workspace: Path, discard: bool = False) -> Optional[bytes]:
    """The planner's handoff in the workspace's ``.rpi/``, removed from there; None when there is none to read.

    Everything goes through one descriptor for ``.rpi`` opened without following a link, so a
    ``.rpi`` or a handoff that is a link, or one swapped for a link while this runs, can neither
    lead the harness to read a file the session couldn't nor have it delete one. A link, a FIFO or
    device, a file with more names, or more than ``HANDOFF_READ_LIMIT`` bytes is not read, but is
    still removed. ``discard`` reads nothing and removes it only: a handoff already there before the
    session is not the session's plan.
    """
    try:
        directory = open_real_dir(Path(workspace) / RPI_DIR)
    except (OSError, NotARealDirectory):
        return None
    try:
        data: Optional[bytes] = None
        if not discard:
            try:
                descriptor = os.open(PLANNING_HANDOFF, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            except OSError:
                descriptor = -1
            if descriptor >= 0:
                with os.fdopen(descriptor, "rb") as handle:
                    info = os.fstat(handle.fileno())
                    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        data = handle.read(HANDOFF_READ_LIMIT + 1)
                if data is not None and len(data) > HANDOFF_READ_LIMIT:
                    data = None
        with contextlib.suppress(FileNotFoundError, IsADirectoryError, PermissionError):
            os.unlink(PLANNING_HANDOFF, dir_fd=directory)
        return data
    finally:
        os.close(directory)


def handoff_status(handoff: Optional[Mapping[str, Any]]) -> str:
    if handoff is None:
        return HANDOFF_MISSING
    status = handoff.get("status")
    return status if isinstance(status, str) else HANDOFF_STATUS_INVALID


# ---------------------------------------------------------------------------------------------------
# A child's session reports
# ---------------------------------------------------------------------------------------------------


def child_environment(env: Mapping[str, str], child_root: Path) -> dict[str, str]:
    """A child session's environment: the cell's, with its reports directed into the child's own directory.

    Only when the cell asked for reports at all. The child's directory is absolute, as the cell's
    is, because the session runs with its workspace as its working directory.
    """
    if SESSIONS_DIR_ENV not in env:
        return dict(env)
    return {**env, SESSIONS_DIR_ENV: str((Path(child_root) / AGENT_SESSIONS_DIR).resolve())}


def child_sessions_dirs(cell_dir: Path) -> list[Path]:
    """Every child's reports directory under a cell's directory, in child id order."""
    lanes_root = Path(cell_dir) / LANES_DIR
    if not lanes_root.is_dir():
        return []
    return sorted(path for path in lanes_root.glob(f"*/{AGENT_SESSIONS_DIR}") if path.is_dir() and not path.is_symlink())


# ---------------------------------------------------------------------------------------------------
# Landing a child
# ---------------------------------------------------------------------------------------------------


def _inside(root: Path, relative: str) -> Path:
    """*relative* under *root*, refusing a path whose directories are links: a write there would leave *root*."""
    target = root
    parts = Path(relative).parts
    for part in parts[:-1]:
        target = target / part
        if target.is_symlink():
            raise NotARegularFile(relative, "symlink")
    return target / parts[-1]


def land(child_workspace: Path, workspace: Path, changes: Mapping[str, Optional[str]]) -> None:
    """Apply a judged child's changes to the cell's workspace.

    Everything that can be refused is refused before anything changes: every file is read, and
    every target checked, first. Then deletions, then writes. A write can still fail part way (a
    full disk); the caller records that as the harness's failure, which takes the cell out of the
    comparison.
    """
    contents = {
        path: (read_agent_file(child_workspace / path, MAX_LANDED_FILE_BYTES), os.lstat(child_workspace / path).st_mode)
        for path, item in changes.items()
        if item is not None
    }
    targets = {path: _inside(workspace, path) for path in changes}
    for path in sorted(path for path, item in changes.items() if item is None):
        target = targets[path]
        if target.is_symlink() or target.is_file():
            target.unlink()
        parent = target.parent
        while parent != workspace and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent
    for path, (data, mode) in sorted(contents.items()):
        target = targets[path]
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            target.unlink()  # never write through a link the workspace already held
        elif target.is_dir() and not any(target.iterdir()):
            target.rmdir()
        target.write_bytes(data)
        os.chmod(target, stat.S_IMODE(mode) & 0o777)


# ---------------------------------------------------------------------------------------------------
# The lanes
# ---------------------------------------------------------------------------------------------------


@dataclass
class _Launch:
    order: int
    child: lane_plan.ChildPlan
    root: Path
    workspace: Path
    base: dict[str, str]
    budget: int


@dataclass
class _Children:
    outcome: str = DONE
    reason: str = ""
    failed_child: str = ""
    records: list[ChildRecord] = field(default_factory=list)
    phases: list[PhaseResult] = field(default_factory=list)
    held: list[str] = field(default_factory=list)
    max_running: int = 0


ExecutorFactory = Callable[[int], Executor]


def _threads(workers: int) -> Executor:
    return ThreadPoolExecutor(max_workers=workers, thread_name_prefix="benchmark-child")


class DelegationStrategy:
    """Lanes F and G: plan once, check the plan, then run its children as child lanes.

    ``parallel`` is the whole difference between them: F starts up to the delegation's
    ``max_lanes`` children at a time, G one. ``executor`` runs the children's sessions; a test
    may hand in one that runs them in order.
    """

    def __init__(self, name: str, parallel: bool, executor: ExecutorFactory = _threads) -> None:
        self.name = name
        self.parallel = parallel
        self._executor = executor

    def slots(self, settings: lane_plan.Delegation) -> int:
        return settings.max_lanes if self.parallel else 1

    def execute(self, ctx: ExecutionContext) -> StrategyResult:
        started = ctx.clock()
        ceiling = ctx.timeout_seconds
        settings = delegation_for(ceiling)
        budget = planning_budget(ceiling)

        def report(**measured: Any) -> dict[str, Any]:
            return delegation_report(
                lane=self.name,
                slots=self.slots(settings),
                delegation_settings=settings,
                wall_ceiling_seconds=ceiling,
                planning_budget_seconds=budget,
                wall_seconds=ctx.clock() - started,
                **measured,
            )

        parent = parent_record(ctx.task, settings)
        bundle = build_context_bundle(build_queue_data(parent, ctx.command_template, ceiling), parent)
        planning, raw, check = self._plan(ctx, parent, bundle, budget)
        children = _Children(outcome=PLAN_INVALID, reason="; ".join(check.problems))
        if check.plan is not None:
            children = self._run_children(ctx, parent, bundle, check.plan, settings, started)
        phases = (planning, *children.phases)
        return StrategyResult(
            lane=self.name,
            returncode=cell_returncode(children.outcome, [phase.returncode for phase in phases]),
            phases=phases,
            phase_budgets={PLANNING_PHASE: budget, "child": settings.child_timeout_seconds},
            treatment_invalid_reason=HARNESS_ERROR if harness_failed(children.outcome, children.records) else None,
            delegation=report(
                planning_seconds=planning.seconds,
                plan_check=check,
                raw_plan=raw,
                children=children.records,
                held_by_overlap=children.held,
                max_concurrent_children=children.max_running,
                outcome=children.outcome,
                reason=children.reason,
                failed_child=children.failed_child,
            ),
        )

    def _plan(
        self, ctx: ExecutionContext, parent: dict[str, Any], bundle: dict[str, Any], budget: int
    ) -> tuple[PhaseResult, Any, PlanCheck]:
        """The planning session, which owes only its handoff: whatever it writes in the workspace is put back."""
        told, written = planner_handoff_paths(ctx)
        if written != told:
            _take_from_rpi(Path(ctx.workspace), discard=True)  # only this session's handoff may be read as its plan
        prompt = planning_prompt(ctx.repo_root, parent, bundle, told, ctx.agent_workspace)
        result = put_back_after(ctx, PLANNING_PHASE, lambda: run_phase(ctx, PLANNING_PHASE, prompt, bundle, budget))
        handoff = collect_planner_handoff(ctx, written)
        raw = handoff.get("lane_plan") if handoff is not None else None
        symlinked = symlinked_plan_paths(ctx.workspace, raw)
        return result, raw, check_benchmark_plan(raw, parent, result.returncode, handoff_status(handoff), symlinked)

    def _run_children(
        self,
        ctx: ExecutionContext,
        parent: dict[str, Any],
        bundle: dict[str, Any],
        plan: lane_plan.Plan,
        settings: lane_plan.Delegation,
        started: float,
    ) -> _Children:
        """Start children by the admission rule, judge each as it ends, and land those that pass, until none is left.

        The decisions are ``lane_plan.next_step``, ``admission_rounds``, ``child_budget`` and
        ``overlap_held``; this loop carries them out.
        """
        slots = self.slots(settings)
        lanes_root = (Path(ctx.lanes_dir) if ctx.lanes_dir is not None else Path(ctx.control_dir) / LANES_DIR).resolve()
        state = lane_plan.begin(settings, plan)
        result = _Children()
        launches: dict[Future, _Launch] = {}
        order = 0
        with self._executor(slots) as pool:
            while True:
                result.held.extend(child_id for child_id in overlap_held(state, slots) if child_id not in result.held)
                step = lane_plan.next_step(state, slots)
                if isinstance(step, lane_plan.StartChildren):
                    rounds = admission_rounds(state, slots)
                    for child_id in step.child_ids:
                        child = state.child(child_id)
                        state = lane_plan.started(state, [child_id])
                        budget = child_budget(
                            ctx.timeout_seconds - (ctx.clock() - started), settings.child_timeout_seconds, rounds
                        )
                        try:
                            if budget < 1:
                                raise _Unrun(
                                    WALL_CEILING, f"child {child_id} had no time left under the cell's wall-clock ceiling"
                                )
                            launch, args = self._prepare(ctx, parent, bundle, child, budget, lanes_root, order)
                        except _Unrun as unrun:
                            # No new child starts after a failure: the rest of this batch stays pending.
                            state = lane_plan.ended(state, _unrun(result, child, unrun.code, unrun.reason))
                            break
                        order += 1
                        launches[pool.submit(contextvars.copy_context().run, run_phase, *args)] = launch
                    result.max_running = max(result.max_running, len(state.running))
                    continue
                if isinstance(step, lane_plan.Wait) and launches:
                    finished, _ = wait(launches, return_when=FIRST_COMPLETED)
                    for future in sorted(finished, key=lambda each: launches[each].order):
                        verdict = self._finish(ctx, launches.pop(future), future, result)
                        state = lane_plan.ended(state, verdict)
                    continue
                if isinstance(step, lane_plan.AllDone):
                    return result
                if isinstance(step, lane_plan.ChildFailed):
                    result.outcome, result.reason = CHILD_FAILED, step.verdict.code
                    result.failed_child = step.verdict.child_id
                    return result
                left = state.pending or state.running
                result.outcome, result.reason = STALLED, f"children left that nothing can start: {', '.join(left)}"
                return result

    def _prepare(
        self,
        ctx: ExecutionContext,
        parent: dict[str, Any],
        bundle: dict[str, Any],
        child: lane_plan.ChildPlan,
        budget: int,
        lanes_root: Path,
        order: int,
    ) -> tuple[_Launch, tuple[Any, ...]]:
        """A child's own workspace, a copy of the cell's as it stands, and its session's arguments."""
        try:
            root = lanes_root / child.child_id
            root.mkdir(parents=True, exist_ok=False)
            workspace = root / "workspace"
            copy_regular_tree(Path(ctx.workspace), workspace)
            base = snapshot(workspace)
        except (OSError, RecursionError) as error:
            raise _Unrun(
                SUPERVISOR_ERROR, f"child {child.child_id}'s workspace couldn't be made: {type(error).__name__}: {error}"
            ) from error
        phase = CHILD_PHASE_PREFIX + child.child_id
        record = lane_plan.child_record(parent, child)
        child_bundle = lane_plan.child_bundle(bundle, record)
        handoff = Path(ctx.control_dir) / phase / "handoff.json"
        prompt = child_prompt(ctx.repo_root, parent, child, bundle, handoff, ctx.agent_workspace)
        launch = _Launch(order, child, root, workspace, base, budget)
        return launch, (
            replace(ctx, workspace=workspace, env=child_environment(ctx.env, root)),
            phase,
            prompt,
            child_bundle,
            budget,
        )

    def _finish(self, ctx: ExecutionContext, launch: _Launch, future: Future, result: _Children) -> lane_plan.ChildVerdict:
        """Judge a child that ended, land it if it passed, and record it."""
        child = launch.child
        changes: dict[str, Optional[str]] = {}
        code, reason = "", ""
        try:
            phase: Optional[PhaseResult] = future.result()
        except CleanroomError:
            # The child's own sandbox witness refused what it saw, or couldn't hand its workspace
            # back: the cell is not a cleanroom result, as in lane B, whatever the other children do.
            raise
        except Exception as error:  # noqa: BLE001 - a runner that raised fails its child, not the cell
            phase = None
            code, reason = SUPERVISOR_ERROR, f"child {child.child_id}'s session couldn't run: {type(error).__name__}: {error}"
        if phase is not None:
            result.phases.append(phase)
            try:
                changes = diff_snapshots(launch.base, snapshot(launch.workspace), ignored_paths(launch.workspace))
                conflicts = integration_conflicts(changes, launch.base, entries_at(Path(ctx.workspace), changes))
            except OSError as error:  # a file that vanished or can't be read: the child can't be judged
                code, reason = SUPERVISOR_ERROR, f"child {child.child_id} couldn't be judged: {type(error).__name__}: {error}"
            else:
                code, reason = judge_child(phase.returncode, changes, child, conflicts)
        integrated = False
        if not code:
            try:
                land(launch.workspace, Path(ctx.workspace), changes)
                integrated = True
            except (OSError, NotARegularFile) as error:
                code, reason = SUPERVISOR_ERROR, f"child {child.child_id} couldn't land: {type(error).__name__}: {error}"
        if integrated:
            # The workspace has landed; the session reports beside it are evidence and stay.
            shutil.rmtree(launch.workspace, ignore_errors=True)
            with contextlib.suppress(OSError):
                launch.root.rmdir()  # only when nothing else is left in it
        result.records.append(
            ChildRecord(
                child.child_id,
                child.allowed_paths,
                child.depends_on,
                verdict="done" if not code else "failed",
                budget_seconds=launch.budget,
                seconds=phase.seconds if phase is not None else 0.0,
                returncode=phase.returncode if phase is not None else None,
                files_changed=len(changes),
                code=code,
                reason=reason,
                integrated=integrated,
                workspace="" if integrated else str(launch.workspace),
            )
        )
        return _verdict(child.child_id, code, reason)


class _Unrun(Exception):
    """A child that fails before its session starts: no time left, or no workspace."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code, self.reason = code, reason


def _unrun(result: _Children, child: lane_plan.ChildPlan, code: str, reason: str) -> lane_plan.ChildVerdict:
    """Record a child that failed before its session started, and its verdict."""
    result.records.append(ChildRecord(child.child_id, child.allowed_paths, child.depends_on, "failed", code=code, reason=reason))
    return _verdict(child.child_id, code, reason)


def _verdict(child_id: str, code: str, reason: str) -> lane_plan.ChildVerdict:
    return lane_plan.ChildVerdict(
        child_id=child_id, attempt_id=child_id, queue_status="failed" if code else "done", code=code, reason=reason
    )


__all__ = [
    "CHILD_FAILED",
    "CLEANROOM_UNSUPPORTED",
    "DELEGATION_LANES",
    "DONE",
    "DelegationStrategy",
    "HARNESS_ERROR",
    "PLAN_INVALID",
    "PlanCheck",
    "STALLED",
    "admission_rounds",
    "cell_returncode",
    "check_benchmark_plan",
    "child_budget",
    "child_environment",
    "child_sessions_dirs",
    "delegation_for",
    "delegation_report",
    "diff_snapshots",
    "harness_failed",
    "integration_conflicts",
    "judge_child",
    "overlap_held",
    "parent_record",
    "planning_budget",
    "snapshot",
]
