"""Report what Boundroom would do next in this repository, and from what (RA-PROD-101).

Usage::

    python3 -m automation.supervisor.operator_status [--json]
    python3 -m automation.supervisor.operator_status --board-dir <board-dir> --overlay <overlay.json> [--json]

It reports the Boundroom version, the consumer's sync pin, whether slices come from the JSON
queue or a board, the next eligible slice, the blocked and deferred slices, the reasons
``run_next.py`` would refuse to start, and the provenance of the report: the commit, whether
the worktree is clean, and every file it read.

The command is read-only. It writes nothing: no queue, board, handoff, lock or state file. Run
as a command, it caches no bytecode for the modules it imports; ``python3 -m`` caches the module
itself before it runs, so run it with ``PYTHONDONTWRITEBYTECODE=1`` to leave no ``__pycache__``
at all. It selects with the supervisor's own functions
(``policy.select_next_slice`` and ``policy.blocked_slice_reports``, as ``run_next.py --dry-run
--include-blocked`` does), and projects a board with ``kanban_projection``. Its only
subprocesses are the read-only ``git`` calls in ``policy.git_head`` and ``policy.git_dirty_paths``,
and ``git rev-parse --git-common-dir`` and ``git worktree list`` to place the lane root. It never
starts or advances a slice.

Its ``lanes`` block (SPEC-014 RA-LANE-009, JSON queue only) lists the lanes of a ``run_lanes`` run
in progress with their worktrees, the attempts a stopped run left unreconciled, and the slices a
lane in flight holds back. It reads the lane root's attempt records and the run marker
``run_lanes`` keeps there, and asks whether the marker's process is alive with signal 0, which
sends nothing. It takes no lock, so a run starting meanwhile is never refused. A lane root that
can't be placed is reported in the block; one that doesn't exist yet has nothing to list.

Its ``telemetry`` block says what telemetry a run started now would use (SPEC-006 RA-TEL-013):
the mode, the destination's kind, capture and runner levels, the offline switch, the operator's
resource attribute keys and any refusal. It never shows the endpoint, a header or a resource
attribute's value. It reads the operator's ``~/.config/boundroom/telemetry.json`` for that, and
says whether it did in the block rather than in ``files_read``, whose paths would otherwise name
the person whose home directory it is.

Exit codes: 0 when the report was printed; 1 when it was printed but the queue, the board or
git could not be read, so the report is incomplete; 2 for a usage error.
"""

from __future__ import annotations

import sys

if __name__ == "__main__":
    # Before the imports below: a status check run as a command leaves no __pycache__ behind.
    sys.dont_write_bytecode = True

import argparse
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Collection, Mapping, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from automation.ontology import resolver
from automation.supervisor import (
    egress,
    kanban_projection,
    lane_admission,
    lane_recovery,
    lane_workspace,
    local_board,
    policy,
    run_next,
    sync_pin,
    telemetry,
    telemetry_settings,
)
from automation.supervisor.handoff_summary import safe

SCHEMA = "boundroom.operator-status/1"
DEFAULT_QUEUE = "automation/queue/slices.json"
# The plugin manifest the release check reads first (Tools/check_plugin_version.py). A consumer's
# synced copy has no plugin directory, so there the sync pin is what identifies the copy.
VERSION_FILE = telemetry.VERSION_FILE
LOCK_FILES = sync_pin.LOCK_FILES
LOCK_FIELDS = ("commit", "remote", "repository", "imported_at")
# Refusals that mean the report itself is incomplete, rather than that run_next would stop.
INCOMPLETE = frozenset({"queue_unreadable", "board_unreadable", "git_unavailable"})
EX_INCOMPLETE = 1


def build_parser() -> argparse.ArgumentParser:
    """The command line, shared with the settings registry's completeness tests (SPEC-008)."""
    parser = argparse.ArgumentParser(
        description="Report the next slice, refusals, sync pin and provenance without running anything. Writes nothing."
    )
    parser.add_argument("--queue", default=DEFAULT_QUEUE, help="Path to the live queue JSON file, from the repository root.")
    parser.add_argument("--board-dir", type=Path, help="Take slices from this Kanban board directory instead of --queue.")
    parser.add_argument("--overlay", type=Path, help="The approval overlay for --board-dir.")
    parser.add_argument("--json", action="store_true", help="Print one versioned JSON object instead of a summary.")
    return parser


class _Reader:
    """Records every file the report reads, for its provenance."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root
        self.paths: list[str] = []

    def display(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.repo_root.resolve()).as_posix()
        except ValueError:
            return str(path)

    def read(self, path: Path) -> None:
        if not path.exists():
            return
        shown = self.display(path)
        if shown not in self.paths:
            self.paths.append(shown)


def read_version(repo_root: Path, reader: _Reader) -> dict[str, Any]:
    path = repo_root / VERSION_FILE
    if not path.is_file():
        return {"value": None, "source": None}
    reader.read(path)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError, TypeError):
        return {"value": None, "source": VERSION_FILE, "error": "no readable version"}
    return {"value": value if isinstance(value, str) else None, "source": VERSION_FILE}


def read_sync_pin(repo_root: Path, reader: _Reader) -> Optional[dict[str, Any]]:
    """The consumer's sync pin, or None when the repository keeps no lock (as Boundroom itself)."""
    for name in LOCK_FILES:
        path = repo_root / name
        if not path.is_file():
            continue
        reader.read(path)
        pin: dict[str, Any] = {"path": name, "legacy": name != LOCK_FILES[0]}
        try:
            fields = sync_pin.parse_lock(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as error:
            fields = {}
            pin["error"] = f"unreadable lock: {error}"
        for field in LOCK_FIELDS:
            value = fields.get(field)
            pin[field] = value if isinstance(value, str) and value else None
        if pin["commit"] is None and "error" not in pin:
            pin["error"] = "the lock names no commit"
        return pin
    return None


def _refusal(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def load_work(
    repo_root: Path,
    queue: str,
    board_dir: Optional[Path],
    overlay: Optional[Path],
    reader: _Reader,
    refusals: list[dict[str, str]],
    lane_slice_ids: Collection[str] = (),
) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
    """Where slices come from, and the queue document run_next would select from.

    *lane_slice_ids* are the slices of open lane attempts, which the JSON queue may hold
    ``in_progress`` beside each other while a run of several lanes is in progress (SPEC-014).
    """
    if board_dir is None or overlay is None:
        path = repo_root / queue
        mode: dict[str, Any] = {"kind": "queue", "queue": reader.display(path)}
        reader.read(path)
        try:
            return mode, policy.load_queue(path, lane_slice_ids=lane_slice_ids)
        except (ValueError, policy.ConfigError) as error:  # load_queue reports an invalid queue as ValueError
            refusals.append(_refusal("queue_unreadable", str(error)))
            return mode, None

    mode = {"kind": "board", "board_dir": str(board_dir), "overlay": str(overlay)}
    if run_next.board_inside_repository(board_dir, repo_root):
        refusals.append(
            _refusal("board_inside_repository", f"the board {board_dir} is inside the repository; keep boards outside it")
        )
    try:
        reader.read(overlay)
        loaded = kanban_projection.load_overlay(overlay)
        mode.update(backend=loaded.backend, board=loaded.board)
        database = local_board.DB_NAME if loaded.backend == "local" else "kanban.db"
        reader.read(board_dir / database)
        projection = kanban_projection.project(kanban_projection.read_snapshot(board_dir, loaded.backend), loaded)
    except (ValueError, policy.ConfigError) as error:  # ProjectionError is a ValueError
        refusals.append(_refusal("board_unreadable", str(error)))
        return mode, None
    mode["revision"] = projection.revision
    return mode, projection.queue


def _slice_summary(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "slice_id": record["slice_id"],
        "title": record["title"],
        "priority": record["priority"],
        "allowed_paths": record["allowed_paths"],
        "required_validations": record["required_validations"],
    }


def telemetry_status(
    queue_data: Optional[dict[str, Any]],
    environ: Mapping[str, str],
    operator_file: Optional[Path] = telemetry_settings.DEFAULT_OPERATOR_FILE,
) -> dict[str, Any]:
    """What telemetry a run started now would use, with no endpoint, header or attribute value.

    Resolved as ``run_next.py`` resolves it without flags: the kill switch, the environment, the
    operator's file and the repository's reduce-only block.
    """
    repository = (queue_data or {}).get("policy", {}).get("telemetry")
    resolved = telemetry_settings.resolve(environ=environ, operator_file=operator_file, repository=repository)
    operator_path = operator_file.expanduser() if operator_file is not None else None
    if operator_path is None or not operator_path.exists():
        operator_state = "absent"
    elif any(message.startswith(f"telemetry: ignoring {operator_path}") for message in resolved.messages):
        operator_state = "ignored"
    else:
        operator_state = "read"
    return {
        "mode": resolved.mode,
        "destination_kind": resolved.mode,  # off, file or otlp: never the endpoint itself
        "source": resolved.sources["mode"],
        "capture": resolved.capture,
        "runner": resolved.runner,
        "required": resolved.required,
        "environment": resolved.environment,
        "offline": egress.offline(environ),
        "resource_attribute_keys": sorted(resolved.resource_attributes),
        "operator_file": operator_state,
        "refusal": resolved.refusal,
    }


@dataclass(frozen=True)
class LaneFacts:
    """What the lane root holds (SPEC-014 RA-LANE-009), read without a write, a lock or a Git change."""

    lane_root: Optional[Path] = None
    error: Optional[str] = None  # why the lane root couldn't be placed or read
    records: tuple[lane_recovery.LoadedAttempt, ...] = ()
    marker: Optional[lane_recovery.RunMarker] = None
    run_alive: bool = False  # the marker's process is alive
    existing: frozenset[Path] = frozenset()  # the open attempts' worktrees that exist


def read_lanes(repo_root: Path, environ: Mapping[str, str]) -> LaneFacts:
    """The lane root's attempt records and run marker. Missing is normal: a repository whose lanes never ran has none.

    It places the lane root as ``run_lanes`` does, with read-only ``git rev-parse`` and ``git
    worktree list``, and reads files. It takes no lock, so a run starting meanwhile isn't refused.
    """
    try:
        root = lane_workspace.lane_root(repo_root, environ)
    except lane_workspace.LaneWorkspaceError as error:
        return LaneFacts(error=str(error))
    try:
        # Newer Pythons read a directory they can't search as missing, which would list nothing silently.
        for directory in (root, lane_recovery.attempts_dir(root)):
            if directory.is_dir() and not os.access(directory, os.R_OK | os.X_OK):
                return LaneFacts(root, f"cannot read {directory}: permission denied")
        records = tuple(lane_recovery.read_records(root))
        marker = lane_recovery.read_run_marker(root)
        existing = frozenset(
            item.worktree
            for item in records
            if isinstance(item, lane_recovery.AttemptRecord) and item.is_open and item.worktree.is_dir()
        )
    except OSError as error:  # a lane root this user can't search
        return LaneFacts(root, f"cannot read the lane root: {error.strerror or error}")
    # The marker's pid must name a live process that started when the run did: a reused pid reads as dead.
    return LaneFacts(root, None, records, marker, marker is not None and lane_recovery.run_alive(marker), existing)


def attempt_stage(record: lane_recovery.AttemptRecord) -> str:
    """How far an open attempt got, by its record: started, judged, integrating, landed or integration_refused."""
    if record.judgement is None:
        return "started"
    if record.integration is None:
        return "judged"
    if record.integration.outcome is None:
        return "integrating"
    return "landed" if record.integration.outcome is lane_recovery.IntegrationOutcome.LANDED else "integration_refused"


# What the summary says when a run stopped and left attempts (``next_step`` is ``recover``).
RECOVER_HINT = (
    "the run that left them stopped: run 'run_lanes --recover' to keep each lane's work at a checkpoint ref "
    "and put its slice back in the queue, then 'run_lanes' to continue"
)
# The holds a lane in flight causes. A slice waiting only for a free lane or the run's budget isn't held by a lane.
LANE_HOLDS = frozenset({"overlap", "held", "exclusive"})


def lane_status(facts: LaneFacts, queue_data: Optional[dict[str, Any]]) -> dict[str, Any]:
    """The ``lanes`` block, from the lane root's facts and the queue. Pure: it reads nothing itself.

    - ``running``: the open attempts of the run in progress, the one whose marker names a live process.
    - ``in_flight``: how many lanes of each kind the run in progress has running now: its slice
      lanes, and its child lanes not yet judged. ``boundroom.lanes.active`` counts a child until
      its verdict, so a child that failed before it was judged still counts here.
    - ``unreconciled``: every other open attempt, such as one a killed run left; ``run_lanes
      --recover`` keeps their work and puts their slices back in the queue, ``run_lanes
      --reconcile`` resolves them as failed, and ``run_lanes`` refuses to start until one has.
    - ``held``: eligible slices a lane in flight holds back, with the reason ``lane_admission``
      gives and the slice that holds each.
    - ``next_step``: ``recover`` when a run stopped and left attempts, ``none`` otherwise.

    A child lane's attempt is listed under its parent's. Paths are the worktrees' own.
    """
    open_records = [item for item in facts.records if isinstance(item, lane_recovery.AttemptRecord) and item.is_open]
    parents = {record.attempt_id for record in open_records if not record.is_child}
    live = facts.marker.run_id if facts.marker is not None and facts.run_alive else None

    def attempt(record: lane_recovery.AttemptRecord) -> dict[str, Any]:
        shown: dict[str, Any] = {"slice_id": record.slice_id}
        if record.is_child:
            shown |= {"child_id": record.child_id, "parent_attempt_id": record.parent_attempt_id}
        shown |= {
            "attempt_id": record.attempt_id,
            "stage": attempt_stage(record),
            "started_at": record.started_at,
            "worktree": str(record.worktree),
            "worktree_exists": record.worktree in facts.existing,
            "branch": record.branch,
        }
        if not record.is_child:
            shown["children"] = [attempt(child) for child in open_records if child.parent_attempt_id == record.attempt_id]
        return shown

    # A child whose parent's record is closed or unreadable is listed on its own.
    listed = [record for record in open_records if not record.is_child or record.parent_attempt_id not in parents]
    held = []
    # Only lanes hold slices back: with no open lane attempt, an in_progress slice is run_next's, and
    # the refusals already say so.
    if queue_data is not None and parents:
        # Holds a lane causes don't depend on the ceiling or the budget, so any valid limits do.
        admission = lane_admission.admit(queue_data, [], lane_admission.Limits(ceiling=1, budget=0))
        held = [
            {"slice_id": hold.slice_id, "reason": hold.reason, "held_by": hold.held_by}
            for hold in admission.held
            if hold.reason in LANE_HOLDS
        ]
    live_records = [record for record in open_records if record.run_id == live]
    unreconciled = [attempt(record) for record in listed if record.run_id != live]
    return {
        "lane_root": None if facts.lane_root is None else str(facts.lane_root),
        "error": facts.error,
        "run": None
        if facts.marker is None
        else {
            "run_id": facts.marker.run_id,
            "pid": facts.marker.pid,
            "started_at": facts.marker.started_at,
            "process_start": facts.marker.process_start,
            "in_progress": facts.run_alive,
        },
        "in_flight": {
            "slice": sum(1 for record in live_records if not record.is_child),
            # A child's record stays open until its parent's slice is recorded: it runs until it is judged.
            "child": sum(1 for record in live_records if record.is_child and record.judgement is None),
        },
        "running": [attempt(record) for record in listed if record.run_id == live],
        "unreconciled": unreconciled,
        "next_step": "recover" if unreconciled and live is None else "none",
        "unreadable_records": [
            {"path": str(item.path), "error": item.error}
            for item in facts.records
            if isinstance(item, lane_recovery.UnreadableAttempt)
        ],
        "held": held,
    }


def collect(
    repo_root: Path,
    queue: str = DEFAULT_QUEUE,
    board_dir: Optional[Path] = None,
    overlay: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
    operator_file: Optional[Path] = telemetry_settings.DEFAULT_OPERATOR_FILE,
) -> dict[str, Any]:
    """The operator status document. Reads files and runs read-only git; writes nothing."""
    reader = _Reader(repo_root)
    refusals: list[dict[str, str]] = []
    environ = os.environ if environ is None else environ
    version = read_version(repo_root, reader)
    sync_pin = read_sync_pin(repo_root, reader)
    # Lanes work with the JSON queue only (SPEC-014), so a board has none to list.
    lanes = read_lanes(repo_root, environ) if board_dir is None or overlay is None else None
    lane_slices = () if lanes is None else lane_recovery.open_slice_ids(lanes.records)
    mode, queue_data = load_work(repo_root, queue, board_dir, overlay, reader, refusals, lane_slices)

    head: Optional[str] = None
    dirty: Optional[list[str]] = None
    try:
        head = policy.git_head(repo_root)
        dirty = policy.git_dirty_paths(repo_root)
    except policy.ConfigError as error:
        refusals.append(_refusal("git_unavailable", str(error)))

    next_slice: Optional[dict[str, Any]] = None
    blocked: list[dict[str, str]] = []
    waiting: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    if queue_data is not None:
        for record in queue_data["slices"]:
            counts[record["status"]] = counts.get(record["status"], 0) + 1
        active = policy.active_slice(queue_data)
        if active is not None:
            refusals.append(_refusal("active_slice", f"queue already has in_progress slice {active['slice_id']}"))
        selected = policy.select_next_slice(queue_data)
        if selected is None:
            refusals.append(_refusal("no_eligible_slice", "no eligible queued slice found."))
        else:
            next_slice = _slice_summary(selected)
            if dirty is not None:
                outside = policy.out_of_scope_paths(
                    dirty, selected["allowed_paths"], queue_data["policy"]["supervisor_owned_paths"]
                )
                if outside:
                    refusals.append(
                        _refusal("dirty_outside_scope", "repo is dirty outside the next slice scope: " + ", ".join(outside))
                    )
        if not queue_data["policy"]["agent_command_template"].strip():
            refusals.append(
                _refusal(
                    "no_agent_command",
                    "no agent command template configured. Pass --agent-cmd or set policy.agent_command_template.",
                )
            )
        blocked = [
            {
                "slice_id": report.slice_id,
                "status": report.status,
                "entry_condition": report.entry_condition,
                "recommended_unblocker": report.recommended_unblocker,
            }
            for report in policy.blocked_slice_reports(queue_data)
        ]
        for record in queue_data["slices"]:
            unmet = resolver.waiting_on(queue_data, record["depends_on"]) if record["status"] == "queued" else ()
            if unmet:  # policy.dependencies_satisfied is this test: waiting_on names none
                waiting.append({"slice_id": record["slice_id"], "waiting_on": list(unmet)})

    return {
        "schema": SCHEMA,
        "read_only": True,
        "boundroom_version": version,
        "sync_pin": sync_pin,
        "mode": mode,
        "slice_counts": dict(sorted(counts.items())),
        "next_eligible_slice": next_slice,
        "blocked_slices": blocked,
        "waiting_on_dependencies": waiting,
        "refusals": refusals,
        "lanes": None if lanes is None else lane_status(lanes, queue_data),
        "telemetry": telemetry_status(queue_data, environ, operator_file),
        "provenance": {
            "repo_root": str(repo_root),
            "git_head": head,
            "worktree_clean": None if dirty is None else not dirty,
            "dirty_paths": dirty,
            "files_read": reader.paths,
        },
    }


def render_text(status: dict[str, Any]) -> str:
    """A short summary for a person. Every value from a file or board is escaped for the terminal."""
    lines = ["Boundroom operator status (read-only)"]
    version = status["boundroom_version"]
    lines.append(
        f"version: {safe(version['value'])} ({version['source']})"
        if version["value"]
        else "version: unknown (no plugin manifest)"
    )
    pin = status["sync_pin"]
    if pin is None:
        lines.append(f"sync pin: none (no {' or '.join(LOCK_FILES)})")
    else:
        shown = ", ".join(f"{field} {safe(pin[field])}" for field in LOCK_FIELDS if pin[field])
        lines.append(f"sync pin: {pin['path']}{' (legacy name)' if pin['legacy'] else ''}: {shown or 'no fields'}")
        if pin.get("error"):
            lines.append(f"  problem: {safe(pin['error'])}")
    mode = status["mode"]
    if mode["kind"] == "queue":
        lines.append(f"mode: JSON queue {safe(mode['queue'])}")
    else:
        lines.append(
            f"mode: {safe(mode.get('backend', 'unknown'))} board {safe(mode['board_dir'])}, overlay {safe(mode['overlay'])}"
        )
    counts = status["slice_counts"]
    if counts:
        lines.append("slices: " + ", ".join(f"{count} {name}" for name, count in counts.items()))
    selected = status["next_eligible_slice"]
    lines.append(
        f"next eligible slice: {safe(selected['slice_id'])}: {safe(selected['title'])}"
        if selected
        else "next eligible slice: none"
    )
    if status["blocked_slices"]:
        lines.append("blocked/deferred slices:")
        for blocked in status["blocked_slices"]:
            lines.append(f"- {blocked['status']}: {safe(blocked['slice_id'])}")
            lines.append(f"  missing entry condition: {safe(blocked['entry_condition'])}")
            lines.append(f"  recommended unblocker: {safe(blocked['recommended_unblocker']) or '<none recorded>'}")
    for waiting in status["waiting_on_dependencies"]:
        lines.append(f"waiting: {safe(waiting['slice_id'])} on {', '.join(safe(item) for item in waiting['waiting_on'])}")
    if status["refusals"]:
        lines.append("run_next would refuse:")
        for refusal in status["refusals"]:
            first, *rest = refusal["message"].split("\n")
            lines.append(f"- {refusal['code']}: {safe(first)}")
            lines.extend(f"  {safe(line)}" for line in rest)
    else:
        lines.append("run_next would refuse: nothing")
    if status.get("lanes") is not None:  # none with a board, or in a document from before lanes
        lines.extend(render_lanes(status["lanes"]))
    lines.append(render_telemetry(status["telemetry"]))
    provenance = status["provenance"]
    clean = provenance["worktree_clean"]
    state = "unknown" if clean is None else "clean" if clean else f"dirty ({len(provenance['dirty_paths'])} paths)"
    lines.append(f"provenance: HEAD {provenance['git_head'] or 'unknown'}, worktree {state}")
    lines.append("read: " + (", ".join(safe(path) for path in provenance["files_read"]) or "nothing"))
    return "\n".join(lines) + "\n"


def render_lanes(block: dict[str, Any]) -> list[str]:
    """The lanes block for a person: a line when there is nothing to say, a few more when there is."""
    if block["error"]:
        return [f"lanes: unknown ({safe(block['error'])})"]
    run = block["run"]
    if run is None or not run["in_progress"]:
        lines = ["lanes: no run_lanes run in progress"]
    else:
        counts = block["in_flight"]
        lines = [
            f"lanes: run {safe(run['run_id'])} in progress (pid {run['pid']}), "
            f"{counts['slice']} running now, {counts['child']} child lanes"
        ]

    def attempt(item: dict[str, Any], label: str, indent: str = "") -> None:
        where = safe(item["worktree"]) + ("" if item["worktree_exists"] else " (missing)")
        name = f"child {safe(item['child_id'])} of {safe(item['slice_id'])}" if "child_id" in item else safe(item["slice_id"])
        lines.append(f"{indent}- {label}: {name}, attempt {safe(item['attempt_id'])}, {item['stage']}, worktree {where}")
        for child in item.get("children", []):
            attempt(child, label, indent + "  ")

    for item in block["running"]:
        attempt(item, "running")
    for item in block["unreconciled"]:
        attempt(item, "unreconciled")
    for item in block["unreadable_records"]:
        lines.append(f"- unreadable record: {safe(item['path'])}: {safe(item['error'])}")
    if block["unreconciled"] or block["unreadable_records"]:
        lines.append(
            f"  {RECOVER_HINT if block['next_step'] == 'recover' else lane_recovery.RECONCILE_HINT + ' once no run is in progress'}"
        )
    for hold in block["held"]:
        lines.append(f"- held: {safe(hold['slice_id'])} ({hold['reason']}, by {safe(hold['held_by'])})")
    return lines


def render_telemetry(block: dict[str, Any]) -> str:
    """One line. Every field is a fixed word or a key the settings already validated."""
    offline = "on" if block["offline"] else "off"
    if block["mode"] == "off":
        line = f"telemetry: off ({block['source']}), offline {offline}"
    else:
        line = (
            f"telemetry: {block['mode']} to a {block['destination_kind']} destination, capture {block['capture']}, "
            f"runner {block['runner']}, offline {offline}"
        )
    if block["resource_attribute_keys"]:
        line += ", resource keys " + ", ".join(safe(key) for key in block["resource_attribute_keys"])
    if block["refusal"]:
        line += f"; would refuse: {safe(block['refusal'])}"
    return line


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    repo_root: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
    operator_file: Optional[Path] = telemetry_settings.DEFAULT_OPERATOR_FILE,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if (args.board_dir is None) != (args.overlay is None):
        parser.error("--board-dir and --overlay go together")
    root = REPO_ROOT if repo_root is None else repo_root
    status = collect(root, args.queue, args.board_dir, args.overlay, environ, operator_file)
    if args.json:
        # ensure_ascii escapes every control character, so board or queue text can't drive the terminal.
        print(json.dumps(status, indent=2, ensure_ascii=True))
    else:
        print(render_text(status), end="")
    return EX_INCOMPLETE if any(refusal["code"] in INCOMPLETE for refusal in status["refusals"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
