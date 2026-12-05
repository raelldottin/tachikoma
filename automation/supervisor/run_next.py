from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Collection, Generator, Mapping, Optional, Sequence, TypeVar


REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from automation.context import memory
from automation.context.build_context import build_context_bundle
from automation.supervisor import (
    board_backend,
    kanban_projection,
    kanban_writer,
    local_board,
    policy,
    runner_profile,
    settings,
    telemetry,
    telemetry_metrics,
    telemetry_settings,
)

# Time a Kanban claim outlives the agent's handoff timeout, for the validation replay and the record.
CLAIM_MARGIN_SECONDS = 30 * 60
EX_USAGE = 64  # sysexits.h; the runner wrapper uses the same code for a bad runner value
EX_CONFIG = 78  # sysexits.h: required telemetry that can't be enabled


def build_parser() -> argparse.ArgumentParser:
    """The command line, shared with the settings registry's completeness tests (SPEC-008)."""
    parser = argparse.ArgumentParser(description="Run the next eligible queued slice under the automation supervisor.")
    parser.add_argument("--queue", default="automation/queue/slices.json", help="Path to the live queue JSON file.")
    parser.add_argument("--handoff-dir", default="automation/handoffs", help="Directory where handoff artifacts are expected.")
    parser.add_argument("--agent-cmd", help="Shell command template for the fresh agent run.")
    parser.add_argument("--autonomous-limit", type=int, help="Override the queue policy limit for consecutive autonomous slices.")
    parser.add_argument(
        "--single-slice",
        action="store_true",
        help="Run at most one slice. Refuses --autonomous-limit in any form, so a caller can't raise it (SPEC-002).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Select and package the next slice without launching the agent or mutating the queue.",
    )
    parser.add_argument(
        "--include-blocked",
        action="store_true",
        help="When no queued slice is eligible, report blocked/deferred slices and their recommended unblockers.",
    )
    parser.add_argument(
        "--kanban-board", "--board", dest="kanban_board", help="Take slices from this Kanban board directory instead of --queue."
    )
    parser.add_argument("--kanban-overlay", help="The approval overlay for --kanban-board.")
    parser.add_argument(
        "--board-backend",
        choices=sorted(kanban_projection.SLICE_ID_PREFIXES),
        help="The board's kind: local (no Hermes needed) or hermes. Defaults to the overlay's backend, and must match it.",
    )
    parser.add_argument("--hermes", default="hermes", help="Command that runs the Hermes CLI, for writes to a Hermes board.")
    parser.add_argument("--memory-config", help="Operator-reviewed Hindsight project-to-bank map (JSON) to recall from.")
    parser.add_argument("--memory-project", help="Project whose granted bank each context bundle recalls from.")
    parser.add_argument(
        "--report-file",
        help="Also append each report, one JSON object per line, to this file outside the repository.",
    )
    parser.add_argument(
        "--runner-profile",
        choices=runner_profile.PROFILES,
        help="Claude Code runner profile (SPEC-008): bounded by default; BOUNDROOM_CLAUDE_PERMISSION_MODE alone overrides it.",
    )
    parser.add_argument(
        "--runner-profile-ceiling",
        choices=runner_profile.CEILINGS,
        help="The most a Claude runner may get, whatever its profile asks for (SPEC-008).",
    )
    telemetry_settings.add_flags(parser)
    return parser


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    return build_parser().parse_args(argv)


class JsonQueue:
    """The JSON queue file, today's operational authority.

    ``lane_slice_ids`` names the slices that may be ``in_progress`` beside each other: none for
    ``run_next``, and the slices of the lanes in flight for ``run_lanes`` (SPEC-014).
    """

    def __init__(self, path: Path, lane_slice_ids: Callable[[], Collection[str]] = tuple) -> None:
        self.path = path
        self.lane_slice_ids = lane_slice_ids
        self.seen: Optional[bytes] = None  # the file as this store last wrote it, or last found it changed
        self.changes: list[policy.QueueChange] = []  # every change someone else made to it, in order
        self.reviewed = 0  # how many of them ``resets`` has reviewed
        self.reset_by: list[str] = []  # what those changes did that resets the run, in order

    def load(self) -> dict:
        return policy.load_queue(self.path, lane_slice_ids=self.lane_slice_ids())

    def set_status(self, slice_record: dict, status: str, reason: str = "", handoff_path: Optional[Path] = None) -> None:
        """Record *status* onto the queue as it is now, so a change someone made meanwhile is kept, and noted first.

        The write is built from the very bytes the change was noticed in, so nothing written between
        the two reads can slip into the queue unnoticed.
        """
        now = self._notice()
        if now is None:
            queue_data = self.load()  # first write, or the file is gone: as load reports it
        else:
            try:
                parsed = json.loads(now)
            except (ValueError, UnicodeDecodeError) as error:
                raise policy.ConfigError(f"invalid JSON in {self.path}: {error}") from error
            queue_data = policy.check_queue(parsed, lane_slice_ids=self.lane_slice_ids())
        self.seen = policy.write_json(self.path, policy.set_slice_status(queue_data, slice_record["slice_id"], status))

    def mark(self) -> int:
        """Where the changes noticed so far end: ``changes_since`` takes it, to see what changed after a claim."""
        return len(self.changes)

    def changes_since(self, mark: int) -> list[policy.QueueChange]:
        """The changes someone else made to the queue file since *mark*, the latest included."""
        self._notice()
        return self.changes[mark:]

    def resets(self) -> tuple[str, ...]:
        """What the changes someone else made to the queue file this run did that resets the run (``policy.run_resets``).

        Changes are only ever appended, so each is reviewed once, however often the run asks.
        """
        changes = self.changes_since(self.reviewed)
        self.reviewed += len(changes)
        self.reset_by += policy.run_resets(changes)
        return tuple(dict.fromkeys(self.reset_by))

    def own_paths(self) -> list[Path]:
        """The files this store writes: the queue file, once it has written it."""
        return [self.path] if self.seen is not None else []

    def restore(self, slice_id: str, mark: int) -> None:
        """Put back what a protected change since *mark* touched for *slice_id*, keeping every other change (SPEC-014).

        The queue as it was before the first change since *mark* is the baseline. Nothing to do when
        nothing changed.
        """
        changes = self.changes_since(mark)
        baseline = changes[0][0] if changes else None
        if baseline is None:
            return
        try:
            current = _json_or_none(self.path.read_bytes())
        except OSError:
            current = None
        self.seen = policy.write_json(self.path, policy.restore_protected(current, baseline, slice_id))

    def _notice(self) -> Optional[bytes]:
        """Note a change to the file since this store last wrote or noticed it, as the queue before and after.

        Returns the bytes it read, or None before this store's first write or when the file can't be read.
        """
        if self.seen is None:
            return None
        try:
            now: Optional[bytes] = self.path.read_bytes()
        except OSError:
            now = None
        if now != self.seen:
            self.changes.append((_json_or_none(self.seen), _json_or_none(now)))
            self.seen = now
        return now


class KanbanQueue:
    """One Kanban board projected through its approval overlay (RA-CP-005).

    The board is the queue: nothing is written to a JSON queue. ``in_progress`` claims the task
    and every later status is recorded on that claim, all through the board's backend, which is
    the only way this class reaches the board (SPEC-004).
    """

    def __init__(self, backend: board_backend.BoardBackend, overlay_path: Path) -> None:
        self.backend = backend
        self.overlay = kanban_projection.load_overlay(overlay_path)
        if self.overlay.backend != backend.kind:
            raise kanban_projection.ProjectionError(f"overlay is for a {self.overlay.backend} board, not a {backend.kind} board")
        self.revision = ""
        self.claims: dict[str, board_backend.Claim] = {}

    def load(self) -> dict:
        projection = kanban_projection.project(self.backend.snapshot(), self.overlay)
        self.revision = projection.revision
        return projection.queue

    def set_status(self, slice_record: dict, status: str, reason: str = "", handoff_path: Optional[Path] = None) -> None:
        slice_id = slice_record["slice_id"]
        if status == "in_progress":
            parsed = kanban_projection.parse_slice_id(slice_id)
            assert parsed is not None, slice_id  # the projection only emits kanban slice ids
            # The claim can't be renewed, so it must outlast the agent and the validation replay.
            ttl = self.overlay.policy.handoff_timeout_seconds + CLAIM_MARGIN_SECONDS
            self.claims[slice_id] = self.backend.claim(parsed[1], self.revision, ttl)
            return
        self.backend.record(self.claims[slice_id], status, reason or status, handoff_path)

    def mark(self) -> int:
        return 0

    def changes_since(self, mark: int) -> list[policy.QueueChange]:
        """The board records each change itself, under its claims; there is no file for someone else to edit."""
        return []

    def resets(self) -> tuple[str, ...]:
        """Nothing resets a run from outside: the board has no file for someone else to edit."""
        return ()

    def own_paths(self) -> list[Path]:
        """The board isn't in the repository, so nothing this store writes is."""
        return []

    def restore(self, slice_id: str, mark: int) -> None:
        """Nothing to put back: the board has no file for someone else to edit."""


def _json_or_none(data: Optional[bytes]) -> Optional[dict]:
    """*data* as a JSON object, or None when it is missing, not JSON or not an object."""
    try:
        parsed = json.loads(data) if data is not None else None
    except (ValueError, UnicodeDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def board_inside_repository(board_dir: Path, repo_root: Path) -> bool:
    """Whether a board sits in the repository, where a board write would leave the worktree dirty."""
    resolved, root = board_dir.resolve(), repo_root.resolve()
    return resolved == root or root in resolved.parents


def board_for(args: argparse.Namespace, repo_root: Path) -> board_backend.BoardBackend:
    """The board ``--kanban-board`` names, as the backend ``--board-backend`` or the overlay picks."""
    board_dir = Path(args.kanban_board)
    if board_inside_repository(board_dir, repo_root):
        # A board write would leave the worktree dirty, and the supervisor's clean stop would fail.
        raise policy.ConfigError(f"the board {board_dir} is inside the repository; keep boards outside {repo_root.resolve()}")
    kind = kanban_projection.load_overlay(Path(args.kanban_overlay)).backend
    if args.board_backend and args.board_backend != kind:
        raise policy.ConfigError(f"--board-backend {args.board_backend} but the overlay is for a {kind} board")
    if kind == "local":
        return local_board.LocalBoard(board_dir)
    return kanban_writer.HermesBackend(board_dir, shlex.split(args.hermes))


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    repo_root: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> int:
    """Run the supervisor. ``repo_root`` defaults to ``REPO_ROOT``, read when called, and ``environ`` to
    ``os.environ``. ``environ`` reaches the removed-name check, the nested-run check, the run lock, the
    settings, telemetry and the agent's environment. Validation replays, memory recall and Hermes
    board writes still run in the process's own environment."""
    args = parse_args(argv)
    # Read when called, not when defined, so a caller (or a test) that sets REPO_ROOT is honoured.
    repo_root = REPO_ROOT if repo_root is None else repo_root
    environ = os.environ if environ is None else environ
    removed = settings.removed_env(environ)
    for warning in removed.warnings:
        print(warning, file=sys.stderr)
    if removed.refusals:
        # Before anything else: a name v0.7.0 stopped reading would otherwise be silently ignored.
        for refusal in removed.refusals:
            print(f"stop: {refusal}", file=sys.stderr)
        return EX_CONFIG
    try:
        # No worker may start the next slice (SPEC-008 PS-20): by variable, and by the run lock for
        # a runner that unset the variable.
        runner_profile.refuse_if_nested(environ, "run_next")
        if args.dry_run:
            return _run(args, repo_root=repo_root, environ=environ)
        with runner_profile.run_lock(environ):
            return _run(args, repo_root=repo_root, environ=environ)
    except runner_profile.ProfileRefused as error:
        print(f"stop: {error}", file=sys.stderr)
        return EX_CONFIG


def _run(args: argparse.Namespace, *, repo_root: Path, environ: Mapping[str, str], workspace: Optional[Workspace] = None) -> int:
    """One run under the run's root span. ``workspace`` defaults to the repository's own worktree."""
    if args.single_slice and args.autonomous_limit is not None:
        # argparse keeps only the last of repeated flags, so any value at all is refused, 1 included.
        print("stop: --single-slice runs one slice and refuses --autonomous-limit.", file=sys.stderr)
        return EX_USAGE
    handoff_dir = repo_root / args.handoff_dir
    handoff_dir.mkdir(parents=True, exist_ok=True)
    if bool(args.kanban_board) != bool(args.kanban_overlay):
        raise policy.ConfigError("--kanban-board and --kanban-overlay go together")
    if bool(args.memory_config) != bool(args.memory_project):
        raise policy.ConfigError("--memory-config and --memory-project go together")
    memory_config = memory.load_config(repo_root / args.memory_config) if args.memory_config else None
    store: JsonQueue | KanbanQueue
    if args.kanban_board:
        store = KanbanQueue(board_for(args, repo_root), Path(args.kanban_overlay))
    else:
        store = JsonQueue(repo_root / args.queue)

    queue_data = store.load()
    telemetry_settings_resolved = telemetry_settings.resolve(
        flags=vars(args), environ=environ, repository=queue_data["policy"].get("telemetry")
    )
    for message in telemetry_settings_resolved.messages:
        print(message, file=sys.stderr)
    if telemetry_settings_resolved.refusal:
        print(f"stop: {telemetry_settings_resolved.refusal}", file=sys.stderr)
        return EX_CONFIG
    telemetry_report = telemetry_settings_resolved.report()
    report_file = report_file_for(args.report_file, repo_root)
    profile = None
    if runner_profile.configured(vars(args), environ):
        profile = runner_profile.choose(vars(args), environ)
    profile_record = profile.record() if profile else None
    try:
        tracer = telemetry.configure(
            telemetry_settings_resolved,
            repo_root=repo_root,
            run_id=telemetry.new_run_id(),
            service_version=telemetry.version(repo_root),
        )
    except telemetry.TelemetryRefused as error:
        print(f"stop: {error}", file=sys.stderr)
        return EX_CONFIG
    content = telemetry_settings_resolved.capture == "content"
    for message in tracer.messages:
        print(message, file=sys.stderr)
    workspace = Workspace(repo_root) if workspace is None else workspace
    entry = workspace.entry_point  # run_next, or run_lanes for its lane controller
    with contextlib.ExitStack() as stack:
        # The flush is bounded and an exporter failure never changes the verdict or the exit code.
        stack.callback(tracer.flush)
        root = stack.enter_context(
            tracer.span("boundroom.run", entry=entry, run_id=tracer.run_id, queue_kind="board" if args.kanban_board else "json")
        )
        telemetry_report["trace_id"] = telemetry.trace_id(root)

        started = time.monotonic()
        outcome = "error"  # unless _supervise returns an exit code
        try:
            code = _supervise(
                args,
                repo_root=repo_root,
                environ=environ,
                handoff_dir=handoff_dir,
                memory_config=memory_config,
                store=store,
                queue_data=queue_data,
                tracer=tracer,
                telemetry_settings_resolved=telemetry_settings_resolved,
                telemetry_report=telemetry_report,
                content=content,
                profile=profile,
                profile_record=profile_record,
                report_file=report_file,
                workspace=workspace,
            )
            outcome = telemetry_metrics.run_outcome(code)
        finally:
            tracer.record_run(entry, outcome, time.monotonic() - started)
        tracer.annotate(root, exit_code=code)
        if code != 0:
            tracer.fail(root, "exit_nonzero")
        return code


# ---------------------------------------------------------------------------------------------------
# The functional core: what the supervisor decides, from facts the shell below gathers. Nothing here
# reads the clock, the environment, Git, the queue or the board, so each decision is tested by its
# return value alone (test_run_next_core.py). No function here returns an exit-code literal; the
# one exit code the core chooses is fail()'s default of 2, and test_operator_docs.py reads it there.
# ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class NothingEligible:
    """No queued slice can run: the lines to print, to stdout, before stopping cleanly."""

    lines: tuple[str, ...]


@dataclass(frozen=True)
class Selected:
    """The slice the queue's own order picks next."""

    slice_record: dict


@dataclass(frozen=True)
class Refuse:
    """Stop before anything is claimed, with this message on stderr."""

    message: str


@dataclass(frozen=True)
class DryRun:
    """Package the slice and report it, claiming nothing."""

    slice_record: dict


@dataclass(frozen=True)
class Claim:
    """Claim the slice and run the agent on it."""

    slice_record: dict


@dataclass(frozen=True)
class Failure:
    """A claimed slice fails: the report's reason, the decision span's reason code, the exit code."""

    reason: str
    code: str
    exit_code: int


@dataclass(frozen=True)
class HandoffMissing:
    """The agent left no handoff file."""


@dataclass(frozen=True)
class HandoffInvalid:
    """The handoff file is there but is not valid JSON, fails its schema, or can't be read back."""

    error: str


@dataclass(frozen=True)
class HandoffLoaded:
    """The handoff, validated, and its bytes as written."""

    data: dict
    raw: bytes


HandoffRead = HandoffMissing | HandoffInvalid | HandoffLoaded


@dataclass(frozen=True)
class Verdict:
    """A judged slice: the decision report, its digest for the trace, and what the store records."""

    report: dict
    report_sha256: str
    store_reason: str
    should_continue: bool


def active_refusal(queue_data: dict) -> Optional[str]:
    """Refuse to start while a slice is already in progress: a run in flight, or one that died."""
    active = policy.active_slice(queue_data)
    if active is None:
        return None
    return f"stop: queue already has in_progress slice {active['slice_id']}"


def command_refusal(agent_command_template: str, dry_run: bool) -> Optional[str]:
    """Refuse a real run with no agent command to run; a dry run needs none."""
    if dry_run or agent_command_template.strip():
        return None
    return "stop: no agent command template configured. Pass --agent-cmd or set policy.agent_command_template."


def delegation_refusal(slice_record: dict) -> Optional[str]:
    """Refuse a selected slice that has ``delegation`` (SPEC-014), or None.

    Its runner may hand the supervisor a lane plan instead of finished work, and only ``run_lanes``
    runs a plan's children and judges the parent by them. Judged here, the planning handoff would
    pass as the work. A queue that only holds a delegating slice runs as before until it is selected.
    """
    if slice_record.get("delegation") is None:
        return None
    return (
        f"stop: slice {slice_record['slice_id']} has delegation, so its runner may hand over a lane plan rather than "
        "finished work, and only run_lanes runs and judges a delegating slice (SPEC-014). Run it with "
        "python automation/supervisor/run_lanes.py, or remove delegation from the slice in a reviewed change."
    )


def autonomous_limit(resolved: Optional[int], policy_limit: int) -> int:
    """The run's slice limit. A limit of 0 has always fallen back to the policy's, so it still does."""
    return resolved or policy_limit


def select_step(queue_data: dict, include_blocked: bool) -> NothingEligible | Selected:
    """The next slice to run, or what to print when none can run."""
    next_slice = policy.select_next_slice(queue_data)
    if next_slice is not None:
        return Selected(next_slice)
    return nothing_eligible(queue_data, include_blocked)


def nothing_eligible(queue_data: dict, include_blocked: bool) -> NothingEligible:
    """What to print when no queued slice can run, with the blocked and deferred ones when asked."""
    lines = ["stop: no eligible queued slice found."]
    reports = policy.blocked_slice_reports(queue_data) if include_blocked else []
    if reports:
        lines += ["", "blocked/deferred slices:"]
        for report in reports:
            lines.append(f"- {report.status}: {report.slice_id}")
            lines.append(f"  missing entry condition: {report.entry_condition}")
            lines.append(f"  recommended unblocker: {report.recommended_unblocker or '<none recorded>'}")
    return NothingEligible(tuple(lines))


def plan_step(
    slice_record: dict, *, dirty_paths_before_run: list[str], queue_policy: dict, dry_run: bool
) -> Refuse | DryRun | Claim:
    """Refuse a worktree dirty outside the slice's scope; otherwise dry-run or claim the slice."""
    unexpected_dirty = policy.out_of_scope_paths(
        dirty_paths_before_run, slice_record["allowed_paths"], queue_policy["supervisor_owned_paths"]
    )
    if unexpected_dirty:
        return Refuse("stop: repo is dirty outside the next slice scope:\n- " + "\n- ".join(unexpected_dirty))
    if dry_run:
        return DryRun(slice_record)
    return Claim(slice_record)


def dry_run_report(
    slice_record: dict,
    *,
    handoff_path: Path,
    context_bundle: dict,
    telemetry_report: dict,
    profile_record: Optional[dict],
    queue_data: dict,
    include_blocked: bool,
) -> dict:
    """What a dry run prints: the slice, its handoff path, its validations and its context."""
    report = {
        "selected_slice": slice_record["slice_id"],
        "handoff_path": str(handoff_path),
        "required_validations": slice_record["required_validations"],
        "supervisor_replayable_validations": policy.supervisor_replayable_validations(slice_record["required_validations"]),
        "validation_ownership": context_bundle["validation_ownership"],
        "allowed_paths": slice_record["allowed_paths"],
        "context_documents": [doc["path"] for doc in context_bundle["documents"]],
        "telemetry": telemetry_report,
    }
    if profile_record:
        report["runner_profile"] = profile_record
    if include_blocked:
        report["blocked_slices"] = [
            {
                "slice_id": blocked.slice_id,
                "status": blocked.status,
                "entry_condition": blocked.entry_condition,
                "recommended_unblocker": blocked.recommended_unblocker,
            }
            for blocked in policy.blocked_slice_reports(queue_data)
        ]
    return report


def fail(reason: str, code: str, exit_code: int = 2) -> Failure:
    """A failure of the claimed slice. ``code`` is the reason code the decision span's status carries."""
    return Failure(reason, code, exit_code)


def session_error(exit_code: int) -> str:
    """The reason code for an agent session that didn't exit 0. 124 is timeout(1)'s exit code."""
    return "agent_timeout" if exit_code == 124 else "agent_exit_nonzero"


def session_failure(exit_code: int, slice_id: str) -> Optional[Failure]:
    """An agent that exited nonzero fails the slice, and its exit code becomes the run's."""
    if exit_code == 0:
        return None
    return fail(f"Agent command exited with code {exit_code} for slice {slice_id}.", session_error(exit_code), exit_code)


def handoff_failure(read: HandoffRead, slice_id: str, handoff_path: Path) -> Optional[Failure]:
    """A handoff that is missing, invalid, or for another slice fails the slice."""
    if isinstance(read, HandoffMissing):
        return fail(f"Missing handoff artifact for slice {slice_id} at {handoff_path}", "handoff_missing")
    if isinstance(read, HandoffInvalid):
        return fail(f"Invalid handoff artifact: {read.error}", "handoff_invalid")
    if read.data["slice_id"] == slice_id:
        return None
    return fail("Handoff slice_id does not match the in-progress slice.", "handoff_slice_mismatch")


def failure_report(
    failure: Failure,
    write_error: Optional[str],
    *,
    slice_record: dict,
    completed_runs: int,
    autonomous_limit: int,
    telemetry: Optional[dict],
    runner_profile: Optional[dict],
    base_sha: Optional[str],
    head_sha: Optional[str],
) -> dict:
    """The failure report. If the store refused the failed status too, it says the slice is still
    ``in_progress``, not ``failed``: both stores leave the status unchanged when a write fails."""
    reason, queue_status = failure.reason, "failed"
    if write_error is not None:
        queue_status = "in_progress"
        reason = f"{reason}\nRecording the failure also failed, so the slice is still in_progress: {write_error}"
    return make_failure_report(
        slice_record=slice_record,
        reason=reason,
        completed_runs=completed_runs,
        autonomous_limit=autonomous_limit,
        telemetry=telemetry,
        runner_profile=runner_profile,
        base_sha=base_sha,
        head_sha=head_sha,
        queue_status=queue_status,
    )


def judge_step(
    slice_record: dict,
    decision: policy.CompletionDecision,
    *,
    completed_runs: int,
    autonomous_limit: int,
    telemetry: Optional[dict],
    runner_profile: Optional[dict],
    base_sha: Optional[str],
    head_sha: Optional[str],
    queue_edits: Optional[policy.QueueEdits] = None,
) -> Verdict:
    """From the policy's decision to the decision report, its digest, and the reason the store records."""
    report = make_decision_report(
        slice_record=slice_record,
        decision=decision,
        completed_runs=completed_runs,
        autonomous_limit=autonomous_limit,
        telemetry=telemetry,
        runner_profile=runner_profile,
        base_sha=base_sha,
        head_sha=head_sha,
    )
    if queue_edits is not None and (queue_edits.notes or queue_edits.protected):
        # Only when someone else changed the queue file, so every other report keeps its shape.
        report["queue_edits"] = queue_edits.report()
    return Verdict(
        report=report,
        report_sha256=hashlib.sha256(json.dumps(report, sort_keys=True).encode("utf-8")).hexdigest(),
        store_reason=decision.stop_reason or decision.decision,
        should_continue=decision.should_continue,
    )


# ---------------------------------------------------------------------------------------------------
# The imperative shell: gathers the facts, in the order the supervisor always has, and carries out
# the core's decisions: the loop, the queue or board writes, Git, the agent, telemetry and output.
# ---------------------------------------------------------------------------------------------------


# Runs the formatted agent command: (command, working directory, environment or None for the
# process's own, timeout in seconds). Returns the command's exit code, and raises
# subprocess.TimeoutExpired when the timeout passes.
Launcher = Callable[[str, Path, Optional[Mapping[str, str]], float], int]


@dataclass(frozen=True)
class Launch:
    """The agent command a slice waits on, as a ``Launcher`` takes it."""

    command: str
    cwd: Path
    env: Optional[Mapping[str, str]]
    timeout_seconds: float


Result = TypeVar("Result")
# One slice's steps (slice_steps): they yield the agent command, are sent its exit code, and return
# the run's exit code when the slice stops the run, or None when the run may go on.
SliceSteps = Generator[Launch, int, Optional[int]]


@dataclass
class Run:
    """What a run sets up once, and every slice it runs shares. ``completed_runs`` counts the judged slices."""

    args: argparse.Namespace
    repo_root: Path
    environ: Mapping[str, str]
    handoff_dir: Path
    memory_config: Optional[memory.MemoryConfig]
    store: JsonQueue | KanbanQueue
    tracer: telemetry.Telemetry
    telemetry_settings_resolved: telemetry_settings.TelemetrySettings
    telemetry_report: dict
    content: bool
    profile: Optional[runner_profile.RunnerProfile]
    profile_record: Optional[dict]
    report_file: Optional[Path]
    agent_command_template: str
    requested_runner: str
    limit: int
    completed_runs: int = 0


def launch_in_place(command: str, cwd: Path, env: Optional[Mapping[str, str]], timeout_seconds: float) -> int:
    """How run_next has always run the agent: one shell, waited on, killed when the timeout passes."""
    return subprocess.run(command, cwd=cwd, shell=True, timeout=timeout_seconds, env=env).returncode


class Workspace:
    """Where the supervisor runs and measures a claimed slice. This one is run_next's: the repository's own worktree.

    Every hook here keeps run_next's behavior exactly as it was. ``run_lanes`` (SPEC-014) passes a
    subclass that runs each slice in a lane worktree, and run_next never imports it. ``_supervise``
    hands the run to ``supervise``, whose loop calls ``select``, then each slice's steps
    (``slice_steps``) call the hooks in this order: ``refusal``, ``root``, ``prompt``, then for a claim
    ``before_claim`` (and ``unclaimed`` if the claim's write fails), ``prepare``, the agent through
    ``launch``, ``delegated``, ``judging_queue``, ``settle`` and ``recorded``, or ``failed`` when the slice fails
    under the supervisor. ``report`` shapes each claimed slice's report.
    """

    entry_point: settings.EntryPoint = "run_next"
    launch: Launcher = staticmethod(launch_in_place)
    # run_lanes's workspaces (SPEC-014): they run lane plans, so a slice with delegation isn't refused,
    # and their runners may not push (runner_profile.lane_settings and lane_environment).
    in_lane: bool = False
    # Where manual proof files are read. None is the current directory, where they always were.
    proof_root: Optional[Path] = None

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root

    def supervise(self, run: Run) -> int:
        """Run the run's slices and return its exit code: run_next's runs them one after another."""
        return supervise_in_order(run, self)

    def select(self, queue_data: dict, include_blocked: bool) -> NothingEligible | Selected:
        return select_step(queue_data, include_blocked)

    def refusal(self, slice_record: dict, dirty_paths_before_run: list[str], queue_policy: dict) -> Optional[str]:
        """A refusal before the claim, beyond ``plan_step``'s."""
        return None

    def root(self, slice_record: dict, timestamp_token: str) -> Path:
        """The worktree the agent runs in, where its handoff goes and where its work is measured."""
        return self.repo_root

    def before_claim(self, slice_record: dict, base_sha: str, run_id: str) -> None:
        """Called just before the slice is claimed."""

    def unclaimed(self, slice_record: dict) -> None:
        """Called when the claim's own write failed, before the error stops the run with the slice still queued."""

    def prepare(self, queue_policy: dict, handoff_path: Path, dirty_paths_before_run: list[str]) -> list[str]:
        """Make the worktree ready after the claim. Returns the dirty paths the slice's own changes are measured against."""
        return dirty_paths_before_run

    def prompt(self, prompt_text: str, slice_record: dict) -> str:
        """The slice's prompt, as the agent gets it: run_next's is the one rendered. ``run_lanes`` adds a delegation brief."""
        return prompt_text

    def delegated(self, handoff: dict) -> dict | Failure:
        """The handoff the slice is judged by: run_next's is the one its agent wrote, a lane plan in it ignored.

        ``run_lanes`` (SPEC-014) returns, for a slice whose runner handed it a lane plan, the handoff
        its children's verdicts compose, or the failure of the plan or of a child.
        """
        return handoff

    def measured(self, dirty_paths: list[str]) -> None:
        """Called with the paths the slice left changed, measured before the supervisor's validation replay."""

    def judging_queue(self, queue_data: dict) -> dict:
        """The queue the verdict is judged against, once the agent has run: run_next's own copy."""
        return queue_data

    def settle(self, queue_status: str, head_sha: str, handoff_relative: str) -> Optional[Failure]:
        """Act on the verdict before the store records it. A failure fails the slice instead."""
        return None

    def recorded(self, queue_status: str, reason: str, handoff_path: Path) -> None:
        """Called once the store has recorded the verdict. It must not raise."""

    def failed(self, failure: Failure, write_error: Optional[str], handoff_path: Path) -> None:
        """Called once a slice that failed under the supervisor is recorded, or its record was refused."""

    def report(self, report: dict) -> dict:
        """A claimed slice's decision or failure report, as it is printed."""
        return report


def read_handoff(handoff_path: Path) -> HandoffRead:
    """Read the handoff the agent left. load_json raises ConfigError for invalid JSON, the schema
    check ValueError, and the read OSError."""
    if not handoff_path.exists():
        return HandoffMissing()
    try:
        handoff = policy.load_handoff(handoff_path)
        raw = handoff_path.read_bytes()
    except (ValueError, policy.ConfigError, OSError) as error:
        return HandoffInvalid(str(error))
    return HandoffLoaded(handoff, raw)


def _supervise(
    args: argparse.Namespace,
    *,
    repo_root: Path,
    environ: Mapping[str, str],
    handoff_dir: Path,
    memory_config: Optional[memory.MemoryConfig],
    store: JsonQueue | KanbanQueue,
    queue_data: dict,
    tracer: telemetry.Telemetry,
    telemetry_settings_resolved: telemetry_settings.TelemetrySettings,
    telemetry_report: dict,
    content: bool,
    profile: Optional[runner_profile.RunnerProfile],
    profile_record: Optional[dict],
    report_file: Optional[Path],
    workspace: Workspace,
) -> int:
    """Select, claim, run and judge slices under the run's root span; returns the exit code."""
    refusal = active_refusal(queue_data)
    if refusal:
        print(refusal, file=sys.stderr)
        return 2

    # Read through the settings registry (SPEC-008), which reports where each value came from.
    setting_sources = settings.Sources(
        entry_point=workspace.entry_point,
        flags=vars(args),
        environ=environ,
        repository=settings.repository_values(queue_data["policy"]),
    )
    agent_command_template = settings.resolve("agent_command", setting_sources).value
    # The runner the caller asked for. run_agent.sh resolves auto later, so auto stays auto here.
    requested_runner = settings.resolve("runner", setting_sources).value
    refusal = command_refusal(agent_command_template, args.dry_run)
    if refusal:
        print(refusal, file=sys.stderr)
        return 2

    limit = (
        1
        if args.single_slice
        else autonomous_limit(
            settings.resolve("autonomous_limit", setting_sources).value, queue_data["policy"]["consecutive_autonomous_limit"]
        )
    )
    return workspace.supervise(
        Run(
            args=args,
            repo_root=repo_root,
            environ=environ,
            handoff_dir=handoff_dir,
            memory_config=memory_config,
            store=store,
            tracer=tracer,
            telemetry_settings_resolved=telemetry_settings_resolved,
            telemetry_report=telemetry_report,
            content=content,
            profile=profile,
            profile_record=profile_record,
            report_file=report_file,
            agent_command_template=agent_command_template,
            requested_runner=requested_runner,
            limit=limit,
        )
    )


QUEUE_CHANGED = (
    "stop: the queue file was changed outside the supervisor during this run in a way that changes what it could "
    "start next, so no other slice starts in it; look at the change, then run again: the next run reads the edited queue."
)


def queue_reset(store: JsonQueue | KanbanQueue) -> Optional[str]:
    """The line that stops a run once someone else's change to the queue file during it changes what it could start, or None.

    A change that doesn't, such as a note on a done slice, lets the run go on (``policy.run_resets``,
    owner decision on #323, 2026-11-30).
    """
    resets = store.resets()
    return f"{QUEUE_CHANGED} What changed: {'; '.join(resets)}." if resets else None


def supervise_in_order(run: Run, workspace: Workspace) -> int:
    """Select and run slices one after another until one stops the run, or none is eligible.

    No slice starts once someone else's change to the queue file during the run changes what the
    run could start: the next slice would be chosen from a queue a runner may have steered (SPEC-014,
    owner decisions on #323). Any other change is noted, and the run goes on.
    """
    while True:
        reset = queue_reset(run.store)
        if reset:
            print(reset, file=sys.stderr)
            return 0
        queue_data = run.store.load()
        selection = workspace.select(queue_data, run.args.include_blocked)
        if isinstance(selection, NothingEligible):
            run.tracer.mark("boundroom.select", result="none eligible")
            for line in selection.lines:
                print(line)
            return 0
        stop = drive(slice_steps(run, workspace, selection.slice_record, queue_data), workspace.launch)
        if stop is not None:
            return stop


def drive(steps: Generator[Launch, int, Result], launch: Launcher) -> Result:
    """Run *steps* to their end, running each agent command they wait on with *launch*.

    An error from *launch* is raised in the steps where they wait, as if they had called it.
    """
    try:
        request = next(steps)
        while True:
            try:
                exit_code = launch(request.command, request.cwd, request.env, request.timeout_seconds)
            except BaseException as error:  # noqa: BLE001 - raised in the steps, which handle it or let it out
                request = steps.throw(error)
            else:
                request = steps.send(exit_code)
    except StopIteration as stop:
        return stop.value


def slice_steps(run: Run, workspace: Workspace, next_slice: dict, queue_data: dict) -> SliceSteps:
    """Claim, run and judge one selected slice. Yields the agent command to run, and is sent its exit code.

    Returns the run's exit code when this slice stops the run, or None when the run may go on.
    """
    run.tracer.mark("boundroom.select", slice_id=next_slice["slice_id"])
    refused = None if workspace.in_lane else delegation_refusal(next_slice)
    if refused:
        print(refused, file=sys.stderr)
        return EX_CONFIG
    dirty_paths_before_run = policy.git_dirty_paths(run.repo_root)
    plan = plan_step(
        next_slice, dirty_paths_before_run=dirty_paths_before_run, queue_policy=queue_data["policy"], dry_run=run.args.dry_run
    )
    if isinstance(plan, Refuse):
        print(plan.message, file=sys.stderr)
        return 2
    refusal = workspace.refusal(next_slice, dirty_paths_before_run, queue_data["policy"])
    if refusal:
        print(refusal, file=sys.stderr)
        return 2

    timestamp_token = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    handoff_filename = policy.make_handoff_filename(next_slice["slice_id"], timestamp_token)
    # The worktree the agent runs in. run_next's is the repository's own, where run.handoff_dir is.
    work_root = workspace.root(next_slice, timestamp_token)
    handoff_path = work_root / run.args.handoff_dir / handoff_filename
    context_bundle = build_context_bundle(
        repo_root=run.repo_root,
        queue_path=run.repo_root / run.args.queue,
        handoff_dir=run.handoff_dir,
        slice_id=next_slice["slice_id"],
        memory_config=run.memory_config,
        memory_project=run.args.memory_project,
        queue_data=queue_data,
    )
    bundle_text = json.dumps(context_bundle, sort_keys=True, ensure_ascii=False)
    run.tracer.mark(
        "boundroom.context",
        document_count=len(context_bundle["documents"]),
        bundle_sha256=hashlib.sha256(bundle_text.encode("utf-8")).hexdigest(),
        **({"bundle_text": bundle_text} if run.content else {}),
    )
    # Rendered before the claim, and by a dry run too. A template the supervisor can't fill, such
    # as a consumer's customized slice.md with a placeholder a release renamed, or runner rules it
    # can't read, then stops the run with the slice still queued instead of failing it.
    prompt_text = workspace.prompt(
        render_prompt(repo_root=run.repo_root, slice_record=next_slice, context_bundle=context_bundle, handoff_path=handoff_path),
        next_slice,
    )

    if isinstance(plan, DryRun):
        report = dry_run_report(
            next_slice,
            handoff_path=handoff_path,
            context_bundle=context_bundle,
            telemetry_report=run.telemetry_report,
            profile_record=run.profile_record,
            queue_data=queue_data,
            include_blocked=run.args.include_blocked,
        )
        emit(report, run.report_file)
        return 0

    # The commit the slice starts from, read before anything is claimed: its own commits are
    # measured from here, for the scope check and the git diff --check replay.
    base_commit_sha = policy.git_head(run.repo_root)
    workspace.before_claim(next_slice, base_commit_sha, run.tracer.run_id)
    before_claim = run.store.mark()
    try:
        run.store.set_status(next_slice, "in_progress")
    except Exception:
        workspace.unclaimed(next_slice)
        raise
    if run.store.mark() != before_claim:
        # The queue changed between the selection and the claim: the slice may have been chosen from a
        # queue someone else changed. It goes back to queued, unrun, for a person to look first.
        run.store.set_status(next_slice, "queued")
        workspace.unclaimed(next_slice)
        print(
            f"stop: the queue file changed outside the supervisor as slice {next_slice['slice_id']} was claimed; "
            "it is queued again, and nothing ran. Look at the change, then run again.",
            file=sys.stderr,
        )
        return 2
    # Changes someone else makes to the queue file from here on are this slice's to review.
    claim_mark = run.store.mark()

    fail_started = False

    def record_failure(failure: Failure) -> int:
        """Fail the slice in the run.store, and report it. Returns the run's exit code."""
        nonlocal fail_started
        fail_started = True
        run.tracer.mark(
            "boundroom.decision",
            error_code=failure.code,
            verdict="failed",
            reason=telemetry.without_root(failure.reason, run.repo_root),
        )
        run.tracer.metric("boundroom.slice.decisions", decision="failed", queue_status="failed")
        write_error: Optional[str] = None
        try:
            run.store.set_status(next_slice, "failed", failure.reason, handoff_path)
        except Exception as error:
            write_error = str(error)
        else:
            run.tracer.mark("boundroom.board.record", verdict="failed")
        try:
            head_sha: Optional[str] = policy.git_head(work_root)
        except Exception:  # the report must still go out if git itself is what failed
            head_sha = None
        workspace.failed(failure, write_error, handoff_path)
        report = failure_report(
            failure,
            write_error,
            slice_record=next_slice,
            completed_runs=run.completed_runs,
            autonomous_limit=run.limit,
            telemetry=run.telemetry_report,
            runner_profile=run.profile_record,
            base_sha=base_commit_sha,
            head_sha=head_sha,
        )
        emit(workspace.report(report), run.report_file)
        return failure.exit_code

    # From the claim until the verdict is recorded, any error fails the slice through record_failure().
    # Escaping would leave it in_progress with no report, and the next run would refuse to start.
    try:
        queue_data = policy.set_slice_status(queue_data, next_slice["slice_id"], "in_progress")
        run.tracer.mark("boundroom.claim", slice_id=next_slice["slice_id"], base_sha=base_commit_sha, result="claimed")
        dirty_paths_before_judging = workspace.prepare(queue_data["policy"], handoff_path, dirty_paths_before_run)
        # Owned paths already dirty, such as the queue an earlier verdict left uncommitted: their
        # names alone wouldn't show a runner's edit, so their contents are taken now and compared later.
        owned_paths = queue_data["policy"]["supervisor_owned_paths"]
        owned_before = policy.owned_digests(work_root, dirty_paths_before_judging, owned_paths)
        session_started = time.monotonic()
        session_outcome = "error"
        try:
            # What Boundroom knows for certain about the runner, under boundroom.* names. The model,
            # tokens and provider are the runner's, unseen here, so no gen_ai.* attribute is set.
            runner_attributes = {"boundroom.runner.requested": run.requested_runner}
            if run.profile is not None:
                runner_attributes["boundroom.runner.profile"] = run.profile.effective
            with run.tracer.span("boundroom.agent_session", slice_id=next_slice["slice_id"], **runner_attributes) as session:
                runner_telemetry = telemetry.runner_environment(
                    run.telemetry_settings_resolved, run.environ, session, run.tracer.run_id, next_slice["slice_id"]
                )
                if run.tracer.enabled:
                    run.telemetry_report.update(runner_telemetry.report())
                exit_code = yield from agent_steps(
                    repo_root=work_root,
                    queue_data=queue_data,
                    slice_record=next_slice,
                    prompt_text=prompt_text,
                    context_bundle=context_bundle,
                    handoff_path=handoff_path,
                    command_template=run.agent_command_template,
                    profile=run.profile,
                    extra_env=runner_telemetry.variables,
                    environ=run.environ,
                    lane=workspace.in_lane,
                )
                session_outcome = telemetry_metrics.session_outcome(exit_code)
                run.tracer.annotate(session, exit_code=exit_code)
                if exit_code != 0:
                    run.tracer.fail(session, session_error(exit_code))
        except Exception as error:  # pragma: no cover - last-resort queue recovery
            if isinstance(error, subprocess.TimeoutExpired):
                session_outcome = "timeout"
            return record_failure(fail(f"Supervisor error while running slice: {error}", "supervisor_error"))
        finally:
            run.tracer.metric(
                "boundroom.agent_session.duration",
                time.monotonic() - session_started,
                entry=workspace.entry_point,
                outcome=session_outcome,
                runner=run.requested_runner,
            )

        failure = session_failure(exit_code, next_slice["slice_id"])
        if failure:
            return record_failure(failure)

        read = read_handoff(handoff_path)
        if isinstance(read, HandoffLoaded):
            run.tracer.mark(
                "boundroom.handoff.evaluate",
                handoff_sha256=hashlib.sha256(read.raw).hexdigest(),
                status=read.data["status"],
                schema_result="valid",
                **({"handoff_text": read.raw.decode("utf-8", errors="replace")} if run.content else {}),
            )
        failure = handoff_failure(read, next_slice["slice_id"], handoff_path)
        if failure:
            return record_failure(failure)
        assert isinstance(read, HandoffLoaded)  # handoff_failure refused every other read
        judged = workspace.delegated(read.data)
        if isinstance(judged, Failure):
            return record_failure(judged)
        handoff = judged

        # Git failures get their own reason code; anything else falls to the guard below.
        try:
            dirty_paths_after_run = policy.git_dirty_paths(work_root)
            committed_paths = policy.git_committed_paths(work_root, base_commit_sha)
            post_run_commit_sha = policy.git_head(work_root)
        except (policy.ConfigError, OSError, subprocess.SubprocessError) as error:
            return record_failure(fail(f"Git error after slice {next_slice['slice_id']} ran: {error}", "git_error"))
        # An owned path dirty before the run whose contents changed is the run's change, as a newly dirty one is.
        changed_owned = policy.changed_owned_paths(owned_before, policy.owned_digests(work_root, owned_before, owned_paths))
        dirty_paths_before_judging = [path for path in dirty_paths_before_judging if path not in changed_owned]
        dirty_paths_after_run = sorted({*dirty_paths_after_run, *changed_owned})
        # Measured before the validation replay, so what the replay itself writes is never the runner's.
        workspace.measured(dirty_paths_after_run)

        validation_replays: list[policy.ValidationReplayResult] = []
        if handoff["status"] == "done":
            validation_replays = policy.replay_validation_commands(
                repo_root=work_root,
                required_validations=next_slice["required_validations"],
                validations_passed=handoff["validations_passed"],
                base_sha=base_commit_sha,
            )
        for replay in validation_replays:
            run.tracer.mark(
                "boundroom.validation.replay", command=replay.command, base_sha=base_commit_sha, success=replay.success
            )
            run.tracer.metric("boundroom.validation.replays", entry=workspace.entry_point, success=replay.success)
        handoff_relative = repo_relative(handoff_path, work_root)
        handoff_commit_parent = policy.git_handoff_commit_parent(work_root, base_commit_sha, handoff_relative)
        proof_facts = (
            None
            if workspace.proof_root is None
            else policy.observe_proof_files(workspace.proof_root, next_slice, handoff, post_run_commit_sha, handoff_commit_parent)
        )
        # The queue as it stands now: run_next's own copy, or the file, which other lanes write too.
        queue_data = workspace.judging_queue(queue_data)
        # Someone else's change to the queue file while the slice ran is noted, unless it touches what
        # this slice's verdict depends on, which makes the queue file a change the slice may not make.
        queue_edits = policy.review_queue_edits(run.store.changes_since(claim_mark), next_slice["slice_id"])
        queue_files = [repo_relative(path, run.repo_root) for path in run.store.own_paths()]
        # The queue file, in the worktree it is in: run_next's. A lane's worktree has only a copy, which
        # is the runner's. Committed, it is never the supervisor's: the supervisor commits nothing.
        supervisor_writes = [] if queue_edits.protected else [repo_relative(path, work_root) for path in run.store.own_paths()]
        if queue_edits.protected:
            dirty_paths_before_judging = [path for path in dirty_paths_before_judging if path not in queue_files]
            dirty_paths_after_run = sorted({*dirty_paths_after_run, *queue_files})
            # The slice fails, and the next run doesn't read what the change protected: put it back.
            run.store.restore(next_slice["slice_id"], claim_mark)
        decision = policy.evaluate_completion(
            queue_data=queue_data,
            slice_record=next_slice,
            handoff=handoff,
            dirty_paths_before_run=dirty_paths_before_judging,
            dirty_paths_after_run=dirty_paths_after_run,
            completed_autonomous_runs=run.completed_runs + 1,
            run_limit=run.limit,
            validation_replays=validation_replays,
            post_run_commit_sha=post_run_commit_sha,
            committed_paths=committed_paths,
            handoff_path=handoff_relative,
            handoff_commit_parent=handoff_commit_parent,
            proof_facts=proof_facts,
            supervisor_writes=supervisor_writes,
        )
        decision = policy.stop_for_queue_edits(decision, queue_edits, next_slice["slice_id"])
        failure = workspace.settle(decision.queue_status, post_run_commit_sha, handoff_relative)
        if failure:
            return record_failure(failure)
        run.completed_runs += 1

        verdict = judge_step(
            next_slice,
            decision,
            completed_runs=run.completed_runs,
            autonomous_limit=run.limit,
            telemetry=run.telemetry_report,
            runner_profile=run.profile_record,
            base_sha=base_commit_sha,
            head_sha=post_run_commit_sha,
            queue_edits=queue_edits,
        )
        run.tracer.mark(
            "boundroom.decision",
            error_code=telemetry.verdict_error(decision.decision),
            verdict=decision.decision,
            reason=telemetry.without_root(decision.stop_reason, run.repo_root),
            changed_file_count=decision.changed_file_count,
            report_sha256=verdict.report_sha256,
        )
        run.store.set_status(next_slice, decision.queue_status, verdict.store_reason, handoff_path)
    except Exception as error:
        if fail_started:
            raise  # record_failure() itself broke: calling it again could record the slice twice
        return record_failure(
            fail(f"Supervisor error while handling slice {next_slice['slice_id']}: {error}", "supervisor_error")
        )
    workspace.recorded(decision.queue_status, verdict.store_reason, handoff_path)
    run.tracer.mark("boundroom.board.record", verdict=decision.queue_status)
    run.tracer.metric("boundroom.slice.decisions", decision=decision.decision, queue_status=decision.queue_status)

    emit(workspace.report(verdict.report), run.report_file)

    return None if verdict.should_continue else 0


def agent_steps(
    repo_root: Path,
    queue_data: dict,
    slice_record: dict,
    prompt_text: str,
    context_bundle: dict,
    handoff_path: Path,
    command_template: str,
    profile: Optional[runner_profile.RunnerProfile] = None,
    extra_env: Optional[dict[str, str]] = None,
    environ: Optional[Mapping[str, str]] = None,
    lane: bool = False,
) -> Generator[Launch, int, int]:
    """Prepare the agent command on the rendered ``prompt_text``, in ``environ`` (default ``os.environ``),
    yield it to be run, and return the exit code it is sent. Its prompt and context files last until then.

    A *lane*'s runner (SPEC-014) may not push: its prompt says so, its settings are
    ``runner_profile.lane_settings`` and its environment ``runner_profile.lane_environment``, whatever its profile.
    """
    timeout_seconds = queue_data["policy"]["handoff_timeout_seconds"]
    handoff = repo_relative(handoff_path, repo_root)
    if lane:
        prompt_text = f"{prompt_text.rstrip()}\n\n{runner_profile.LANE_NOTE}"
    if profile is not None and profile.effective != "custom":
        # The same rules the settings file gives the runner, so it doesn't spend turns on denied calls (SPEC-008).
        settings = runner_profile.slice_settings(slice_record, queue_data["policy"], profile, handoff, repo_root, lane=lane)
        prompt_text = f"{prompt_text.rstrip()}\n\n{runner_profile.runner_notes(settings)}"

    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as prompt_handle:
        prompt_handle.write(prompt_text)
        prompt_handle.write("\n")
        prompt_path = Path(prompt_handle.name)

    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as context_handle:
        json.dump(context_bundle, context_handle, indent=2, ensure_ascii=False)
        context_handle.write("\n")
        context_path = Path(context_handle.name)

    formatted_command = format_agent_command(
        command_template=command_template,
        repo_root=repo_root,
        prompt_path=prompt_path,
        context_path=context_path,
        handoff_path=handoff_path,
        slice_id=slice_record["slice_id"],
    )

    try:
        # Only telemetry's trace context and, when asked for, the runner's exporter (SPEC-006 UD-9).
        base = os.environ if environ is None else environ
        # None, the process's own environment, unless something was added or another one injected.
        env = {**base, **extra_env} if extra_env else (None if base is os.environ else dict(base))
        if lane:
            # run_lanes refuses an older Git before it claims anything; this holds for any caller that didn't.
            runner_profile.require_push_guard_git(env or base)
            remotes = runner_profile.configured_remotes(repo_root, env or base)
            env = runner_profile.lane_environment(env or base, remotes)
        if profile is None:
            return (yield Launch(formatted_command, repo_root, env, timeout_seconds))
        # The profile builds on that environment, so its own variables win (SPEC-008).
        with runner_profile.runner_environment(
            slice_record, queue_data["policy"], profile, env or base, handoff=handoff, repo_root=repo_root, lane=lane
        ) as env:
            return (yield Launch(formatted_command, repo_root, env, timeout_seconds))
    finally:
        prompt_path.unlink(missing_ok=True)
        context_path.unlink(missing_ok=True)


def repo_relative(path: Path, repo_root: Path) -> str:
    """``path`` relative to the repository, or absolute when it lies outside it."""
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:  # a --handoff-dir outside the repository
        return str(path.resolve())


def format_agent_command(
    command_template: str, repo_root: Path, prompt_path: Path, context_path: Path, handoff_path: Path, slice_id: str
) -> str:
    """Render the shell command with quoted placeholder values."""
    return command_template.format(
        repo_root=shlex.quote(str(repo_root)),
        prompt_file=shlex.quote(str(prompt_path)),
        context_file=shlex.quote(str(context_path)),
        handoff_file=shlex.quote(str(handoff_path)),
        slice_id=shlex.quote(slice_id),
    )


# Scanned before substitution: injected values (notes, context JSON, handoff data) may
# legitimately contain __FOO__-shaped text, so only the raw template is checked.
PROMPT_PLACEHOLDER_PATTERN = re.compile(r"__[A-Z0-9_]+__")


# The consuming repository's own runner rules. No manifest entry ships this path, so a
# sync never writes or deletes it (test_runner_rules.py checks that).
RUNNER_RULES_PATH = "automation/runner-rules.md"
RUNNER_RULES_MAX_BYTES = 32 * 1024
RUNNER_RULES_HEADING = (
    "## Repository Rules\n\n"
    "These rules come from this repository's own `automation/runner-rules.md`. Follow them "
    "with the rules above. They never widen `allowed_paths`, the required validations, the "
    "diff budget or the stop conditions.\n\n"
)


def repository_rules(repo_root: Path) -> str:
    """Return the repository's runner rules as a prompt section, or "" when it has none."""
    path = repo_root / RUNNER_RULES_PATH
    if path.is_symlink():
        raise policy.ConfigError(f"runner_rules_symlink: {RUNNER_RULES_PATH} must be a regular file")
    if not path.exists():
        return ""
    if not path.is_file():
        raise policy.ConfigError(f"runner_rules_not_file: {RUNNER_RULES_PATH} must be a regular file")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise policy.ConfigError(f"runner_rules_unreadable: {RUNNER_RULES_PATH}: {exc.strerror or exc}") from exc
    if len(data) > RUNNER_RULES_MAX_BYTES:
        raise policy.ConfigError(
            f"runner_rules_too_large: {RUNNER_RULES_PATH} is {len(data)} bytes; the limit is {RUNNER_RULES_MAX_BYTES}"
        )
    try:
        text = data.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise policy.ConfigError(f"runner_rules_not_utf8: {RUNNER_RULES_PATH} is not UTF-8") from exc
    return RUNNER_RULES_HEADING + text if text else ""


def prompt_fragment(repo_root: Path, relative: str) -> str:
    """A prompt fragment's text; a missing or unreadable one is a ConfigError."""
    try:
        return (repo_root / relative).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        # strerror, not the OSError itself, which repeats the path, absolute; a decode error has none.
        raise policy.ConfigError(f"prompt_fragment_unreadable: {relative}: {getattr(exc, 'strerror', None) or exc}") from exc


def render_prompt(repo_root: Path, slice_record: dict, context_bundle: dict, handoff_path: Path) -> str:
    base_prompt = prompt_fragment(repo_root, "automation/prompts/base.md")
    rules = repository_rules(repo_root)
    slice_prompt = prompt_fragment(repo_root, "automation/prompts/slice.md")
    replacements = {
        "__SLICE_ID__": slice_record["slice_id"],
        "__SLICE_TITLE__": slice_record["title"],
        "__SLICE_DOMAIN__": slice_record["domain"],
        "__SLICE_PRIORITY__": str(slice_record["priority"]),
        "__ALLOWED_PATHS__": format_value_list(slice_record["allowed_paths"]),
        "__REQUIRED_VALIDATIONS__": format_value_list(slice_record["required_validations"]),
        "__VALIDATION_OWNERSHIP__": format_validation_ownership(context_bundle["validation_ownership"]),
        "__DIFF_BUDGET__": str(slice_record["max_files_changed"]),
        "__DEPENDENCIES__": format_value_list(slice_record["depends_on"], empty_message="- none"),
        "__SLICE_NOTES__": slice_record["notes"] or "None.",
        "__POLICY_SENTENCE__": context_bundle["policy_sentence"],
        "__ADJACENT_SLICE_CANDIDATES__": format_adjacent_slices(context_bundle["queue"]["adjacent_queued_slices"]),
        "__PREVIOUS_HANDOFF_SUMMARY__": context_bundle["previous_handoff_summary"],
        "__QUEUE_METADATA_JSON__": json.dumps(context_bundle["queue"], indent=2, ensure_ascii=False),
        "__EXECUTION_CONSTRAINTS__": format_plain_list(context_bundle["execution_constraints"]),
        "__CONTEXT_DOCUMENT_INDEX__": format_documents(context_bundle["documents"]),
        "__CONTEXT_JSON__": json.dumps(context_bundle, indent=2, ensure_ascii=False),
        "__HANDOFF_PATH__": str(handoff_path),
        "__HANDOFF_TEMPLATE_JSON__": json.dumps(context_bundle["handoff_template"], indent=2, ensure_ascii=False),
    }
    unknown = set(PROMPT_PLACEHOLDER_PATTERN.findall(slice_prompt)) - replacements.keys()
    if unknown:
        raise policy.ConfigError("unknown_prompt_placeholder: " + ", ".join(sorted(unknown)))
    rendered_slice_prompt = slice_prompt
    for token, value in replacements.items():
        rendered_slice_prompt = rendered_slice_prompt.replace(token, value)
    sections = [base_prompt.strip(), rules, rendered_slice_prompt.strip()]
    return "\n\n".join(section for section in sections if section) + "\n"


def format_value_list(values: list[str], empty_message: str = "- none") -> str:
    if not values:
        return empty_message
    return "\n".join(f"- `{value}`" for value in values)


def format_plain_list(values: list[str], empty_message: str = "- none") -> str:
    if not values:
        return empty_message
    return "\n".join(f"- {value}" for value in values)


def format_adjacent_slices(adjacent_slices: list[dict]) -> str:
    if not adjacent_slices:
        return "- none"
    return "\n".join(
        (
            f"- `{slice_info['slice_id']}`: {slice_info['title']} "
            f"(priority {slice_info['priority']}, domain `{slice_info['domain']}`)"
        )
        for slice_info in adjacent_slices
    )


def format_documents(documents: list[dict]) -> str:
    if not documents:
        return "- none"
    return "\n".join(f"- `{document['path']}`: {document['reason']}" for document in documents)


def format_validation_ownership(validation_ownership: list[dict]) -> str:
    if not validation_ownership:
        return "- none"
    return "\n".join((f"- `{item['command']}` -> `{item['tier']}`: {item['reason']}") for item in validation_ownership)


def make_decision_report(
    slice_record: dict,
    decision: policy.CompletionDecision,
    completed_runs: int,
    autonomous_limit: int,
    telemetry: Optional[dict] = None,
    runner_profile: Optional[dict] = None,
    base_sha: Optional[str] = None,
    head_sha: Optional[str] = None,
) -> dict:
    return (
        _with_telemetry(telemetry, runner_profile)
        | _commits(base_sha, head_sha)
        | {
            "slice_id": slice_record["slice_id"],
            "queue_status": decision.queue_status,
            "decision": decision.decision,
            "reason": decision.stop_reason,
            "recommended_next_slice": decision.recommended_next_slice,
            "next_slice_id": decision.next_slice_id,
            "changed_file_count": decision.changed_file_count,
            "required_validation_failures": decision.required_validation_failures,
            "missing_manual_proofs": decision.missing_manual_proofs,
            "missing_proof_level": decision.missing_proof_level,
            "supervisor_validation_replays": serialize_validation_replays(decision.supervisor_validation_replays),
            "dirty_paths_outside_scope": decision.dirty_paths_outside_scope,
            "files_touched_outside_scope": decision.files_touched_outside_scope,
            "completed_autonomous_runs": completed_runs,
            "autonomous_run_limit": autonomous_limit,
        }
    )


def _with_telemetry(telemetry: Optional[dict], runner_profile: Optional[dict] = None) -> dict:
    """The ``telemetry`` block (SPEC-006) and, when a profile was chosen, the ``runner_profile`` block (SPEC-008)."""
    blocks = {} if telemetry is None else {"telemetry": telemetry}
    return blocks if runner_profile is None else blocks | {"runner_profile": runner_profile}


def _commits(base_sha: Optional[str], head_sha: Optional[str]) -> dict:
    """The commit the slice started from and the one it ended at, once a slice was claimed (RA-PROD-105)."""
    return {} if base_sha is None else {"base_sha": base_sha, "head_sha": head_sha}


def emit(report: dict, report_file: Optional[Path]) -> None:
    """Print a report, and append it as one JSON line to the report file when there is one.

    The agent's own output shares stdout, so a file is the clean way to hand a report to a tool
    such as handoff_summary.py.
    """
    print(json.dumps(report, indent=2))
    if report_file is not None:
        with report_file.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(report, sort_keys=True) + "\n")


def report_file_for(value: Optional[str], repo_root: Path) -> Optional[Path]:
    """The report file, refused inside the repository: a write there would dirty the worktree."""
    if not value:
        return None
    path = Path(value).expanduser().resolve()
    try:
        path.relative_to(repo_root.resolve())
    except ValueError:
        return path
    raise policy.ConfigError("--report-file must be outside the repository")


def make_failure_report(
    slice_record: dict,
    reason: str,
    completed_runs: int,
    autonomous_limit: int,
    telemetry: Optional[dict] = None,
    runner_profile: Optional[dict] = None,
    base_sha: Optional[str] = None,
    head_sha: Optional[str] = None,
    queue_status: str = "failed",
) -> dict:
    return (
        _with_telemetry(telemetry, runner_profile)
        | _commits(base_sha, head_sha)
        | {
            "slice_id": slice_record["slice_id"],
            "queue_status": queue_status,
            "decision": "stop_failed",
            "reason": reason,
            "recommended_next_slice": "",
            "next_slice_id": None,
            "changed_file_count": 0,
            "required_validation_failures": [],
            "missing_manual_proofs": [],
            "missing_proof_level": False,
            "supervisor_validation_replays": [],
            "dirty_paths_outside_scope": [],
            "files_touched_outside_scope": [],
            "completed_autonomous_runs": completed_runs,
            "autonomous_run_limit": autonomous_limit,
        }
    )


def serialize_validation_replays(replay_results: list[policy.ValidationReplayResult]) -> list[dict]:
    return [
        {"command": replay.command, "success": replay.success, "exit_code": replay.exit_code, "reason": replay.reason}
        for replay in replay_results
    ]


def _cli_entry(argv: Optional[Sequence[str]] = None) -> int:
    try:
        return main(argv)
    except (policy.ConfigError, kanban_projection.ProjectionError) as error:
        print(f"stop: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(_cli_entry())
