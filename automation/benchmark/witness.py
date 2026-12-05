"""Watch the containers the agent was actually given, while the agent still has them.

``cleanroom.py`` proves the image and the workspace before the cell starts. That is a
different fact from the one this module records: a Hermes that reuses a container from an
earlier process, or attaches one to a bridge network, leaves the preflight receipt entirely
true and the inference contaminated anyway. Only the running container answers it.

So the observation happens while the session is alive and is written the moment each
container appears. A cell killed at its budget ceiling takes its whole process group with
it, and a witness that summarized at the end would have nothing to summarize.

Every new container, not the first one. Hermes builds one backend per ``task_id``: the
system prompt's own probe gets ``prompt-backend-probe``, and the terminal, file and
code_execution tools the model calls get ``default``. First-container-wins recorded the
probe's and hid the one that matters.

Two things it does rather than records: a container it saw that is still listed once the
session is gone gets removed by id, because a budget kill leaves Hermes no chance to (see
``_reap``), and the workspace the agent wrote into as root is handed back to the harness
(see ``_reclaim``).

What is never recorded: the container's environment. The inspect format below does not ask
for ``.Config.Env``, so the provider key cannot reach this process, let alone the artifact.

Sessions side by side (lanes F and G, RA-LANE-013). One ``SandboxWitness`` spans a lane whose
sessions run one at a time in one workspace. Lane F runs up to four child sessions at once,
each in its own workspace, and every one of them lists the same daemon, so ``SessionWitnesses``
gives each session a witness of its own, scoped to the workspace that session was handed. What
tells two sessions' containers apart is the workspace they mount: run_agent.sh binds the
``--repo-root`` it was given, which ``run_phase`` passes from the same ``ctx.workspace`` it hands
the runner. A container that mounts a sibling's workspace while the sibling runs, or that a
sibling's witness already recorded, is the sibling's and never counts for or against this
session. Anything else that appears while this session runs is this session's to judge,
including a container on the workspace of a session that has finished: nobody is left to own
it, so it is exactly the misconfiguration a witness is for.
"""

from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Generator, Iterable, Optional

from .cleanroom import NETWORK_MODE, WORKSPACE_DIR, CleanroomError, DockerRun, _subprocess_docker

# Hermes labels every container it owns. Baseline on the label alone and not on the image:
# a container running the wrong image is exactly one of the things this has to catch, and
# filtering it out of the listing would hide it.
HERMES_LABEL = "hermes-agent=1"
# The label Hermes writes its backend key to, and the key every ordinary tool call resolves
# to. `terminal_tool(..., task_id=None)` -> `_resolve_container_task_id` -> "default".
TASK_ID_LABEL = "hermes-task-id"
DEFAULT_TASK_ID = "default"
# The backend the system prompt builds for its own `uname`/`pwd`/`whoami` probe. Neither
# this nor `default` is what a tool call inside an agent turn resolves to: under
# `container_persistent: false` that is a session-scoped id, and it reaches the mount logic
# by a different path. Run 36485906813 had the first two right and the third on a tmpfs.
PROMPT_PROBE_TASK_ID = "prompt-backend-probe"
# The agent's first tool call is what creates the container, so the wait is the model's
# first turn - seconds to a minute - and the poll is cheap.
POLL_SECONDS = 0.5
# The marker the sandbox probe waits on before letting its container go. Polling alone is
# a race the witness loses there: the probe's container lives for exactly one `docker exec`
# and nothing else, and in run 37275443406 the session-scoped one was created and removed
# inside 267ms - between two polls - so a sound cleanroom was refused for a container
# nobody got to inspect. A shorter poll only buys a faster coin flip; the marker orders the
# inspection before the removal. Numbered rather than named for the backend, because this
# has to be written the moment a container is recorded, while which backend it serves is
# whatever Hermes labelled it - the probe knows which of its calls it is in.
RELEASE_PREFIX = "released-"
WITNESS_SUFFIX = ".sandbox.json"
# Where run_agent.sh writes a session's reports, and so where its witness receipt belongs.
SESSIONS_DIR_ENV = "BOUNDROOM_HERMES_USAGE_DIR"
_CONTROLS_SUFFIX = ".controls.json"
# Exactly the fields the receipt keeps. `docker inspect` without a format would hand back
# the container's whole configuration, environment included.
_INSPECT_FORMAT = (
    '{"container_id":{{json .Id}},"created_at":{{json .Created}},'
    '"image_ref":{{json .Config.Image}},"image_id":{{json .Image}},'
    '"network_mode":{{json .HostConfig.NetworkMode}},'
    '"mounts":{{json .Mounts}},"labels":{{json .Config.Labels}}}'
)


def _hermes_containers(run: DockerRun) -> set[str]:
    try:
        returncode, stdout, _ = run(
            ["docker", "ps", "-a", "--no-trunc", "--filter", f"label={HERMES_LABEL}", "--format", "{{.ID}}"]
        )
    except OSError:
        # No Docker on this host: a local cell, or a unit test. Nothing to witness, and the
        # receipt says so rather than failing a run that never asked for a container.
        return set()
    if returncode != 0:
        return set()
    return {line.strip() for line in stdout.splitlines() if line.strip()}


def _is_session_scoped(record: dict[str, object]) -> bool:
    """A container keyed by a session id rather than by one of Hermes's fixed backends."""
    task_id = record.get("task_id")
    return bool(task_id) and task_id not in (DEFAULT_TASK_ID, PROMPT_PROBE_TASK_ID)


def _violations(record: dict[str, object], image_id: str, workspace: Path) -> list[str]:
    """What, in a container the agent got, disqualifies the cell."""
    failures = []
    if record.get("image_id") != image_id:
        failures.append(f"the agent's container runs {record.get('image_id')}, not the cleanroom image {image_id}")
    if record.get("network_mode") != NETWORK_MODE:
        failures.append(f"the agent's container is on NetworkMode={record.get('network_mode')!r}, not {NETWORK_MODE!r}")
    mount = record.get("workspace_mount")
    if not isinstance(mount, dict):
        failures.append(f"the agent's container has nothing mounted at {WORKSPACE_DIR}")
        return failures
    source = mount.get("source")
    # Resolved on both sides: the harness's own temp root is a symlink on some hosts, and
    # Docker answers with the path it was handed, not with the one we would have written.
    if not source or Path(str(source)).resolve() != workspace:
        failures.append(f"{WORKSPACE_DIR} comes from {source!r}, not this cell's workspace {str(workspace)!r}")
    if not mount.get("rw"):
        failures.append(f"{WORKSPACE_DIR} is mounted read-only; the agent cannot produce a submission in it")
    return failures


def container_record(raw: dict[str, Any], *, requested_image: str, image_id: str, workspace: Path) -> dict[str, Any]:
    """One `docker inspect` answer as the receipt keeps it, judged against this cell.

    ``workspace`` is resolved here, as the mount source is. The cleanup fields start at
    "not yet answered"; the witness fills them in once the session has exited.
    """
    workspace = Path(workspace).resolve()
    mounts = raw.get("mounts") or []
    mount = next((entry for entry in mounts if entry.get("Destination") == WORKSPACE_DIR), None)
    labels = {key: value for key, value in (raw.get("labels") or {}).items() if key.startswith("hermes")}
    record: dict[str, object] = {
        "task_id": labels.get(TASK_ID_LABEL),
        "container_id": raw.get("container_id"),
        "created_at": raw.get("created_at"),
        "requested_image": requested_image,
        "image_ref": raw.get("image_ref"),
        "image_id": raw.get("image_id"),
        "network_mode": raw.get("network_mode"),
        "workspace_mount": (
            {"source": mount.get("Source"), "destination": mount.get("Destination"), "rw": mount.get("RW")} if mount else None
        ),
        "labels": labels,
        "existed_in_baseline": False,
        "removed_after_exit": None,
        "cleanup_attempted": False,
        "removed_by_harness": False,
        "removed_after_cleanup": None,
        "violations": [],
    }
    record["violations"] = _violations(record, image_id, workspace)
    return record


def witness_receipt(containers: list[dict[str, object]], baseline: Iterable[str]) -> dict[str, Any]:
    """One structure, whatever happened: no container, one, or one per backend."""
    default = [record for record in containers if record.get("task_id") == DEFAULT_TASK_ID]
    session = [record for record in containers if _is_session_scoped(record)]
    removed = [record.get("removed_after_exit") for record in default]
    return {
        "observed": bool(containers),
        # The backend every ordinary terminal, file and code_execution call resolves to.
        # A session that only ever created the system prompt's probe backend has not
        # shown that the tools the model calls run in the cleanroom.
        "default_backend_verified": bool(default) and not any(record["violations"] for record in default),
        # The backend an agent turn's own tool calls resolve to under per-session
        # isolation. A different path through the mount logic, so a separate fact.
        "session_backend_verified": bool(session) and not any(record["violations"] for record in session),
        # The direct runtime reading of `docker_persist_across_processes: false`: the
        # container is gone once the process that made it is, so nothing can attach to
        # it next time. Null until the session has exited.
        "default_backend_removed_after_exit": all(removed) if removed and None not in removed else None,
        "existing_containers": sorted(baseline),
        "containers": containers,
    }


class SandboxWitness:
    """Every container Docker handed one agent session, recorded as that session runs."""

    def __init__(
        self,
        sessions_dir: Path,
        workspace: Path,
        image: str,
        image_id: str,
        *,
        run: Optional[DockerRun] = None,
        poll_seconds: float = POLL_SECONDS,
        stem: Optional[str] = None,
        release_dir: Optional[Path] = None,
        scope: Optional["SessionScope"] = None,
    ) -> None:
        self._sessions_dir = Path(sessions_dir)
        self._workspace = Path(workspace).resolve()
        self._image = image
        self._image_id = image_id
        self._run = run or _subprocess_docker
        self._poll_seconds = poll_seconds
        self._stem = stem
        # Set by the sandbox probe only. A model session's containers live for the whole
        # turn and need no rendezvous, and nothing should be writing into a lane's
        # workspace while the agent is rebuilding in it.
        self._release_dir = Path(release_dir) if release_dir else None
        # The other sessions of the same cell, when they may run beside this one (SessionWitnesses).
        self._scope = scope
        self._baseline: set[str] = set()
        self._seen: set[str] = set()
        # Containers a sibling session owns: never recorded, reaped or counted as already present.
        self._siblings: set[str] = set()
        self.containers: list[dict[str, object]] = []
        self.violations: list[str] = []

    @property
    def workspace(self) -> Path:
        """The workspace this witness holds every container to, resolved."""
        return self._workspace

    @property
    def receipt(self) -> dict[str, Any]:
        """One structure, whatever happened: no container, one, or one per backend."""
        return witness_receipt(self.containers, self._baseline - self._siblings)

    def wrap(self, runner):
        """The session runner, with the witness watching for as long as the session runs."""

        def run_session(command: str, workspace: Path, env, timeout: int) -> int:
            with self.watching():
                return runner(command, workspace, env, timeout)

        return run_session

    @contextmanager
    def watching(self) -> Generator[None, None, None]:
        if self._scope is not None:
            # Running before anything is listed, so a sibling never takes this session's
            # containers for its own, and until this witness has said all it will say.
            self._scope.begin(self)
        try:
            self._baseline = _hermes_containers(self._run)
            if self._scope is not None:
                self._siblings |= self._siblings_among(self._baseline)
            stop = threading.Event()
            thread = threading.Thread(target=self._watch, args=(stop,), daemon=True)
            thread.start()
            try:
                yield
            finally:
                stop.set()
                thread.join()
                self._after_exit()
        finally:
            if self._scope is not None:
                self._scope.end(self)

    def _siblings_among(self, containers: Iterable[str]) -> set[str]:
        """The containers already listed when this session started that belong to a sibling session.

        Asked once, at the start: a sibling's container is not one this session could have
        reused. One that can't be inspected is excused only when the daemon no longer lists it,
        since a container that is gone can't be reused; one still listed stays, as in lane B.
        """
        assert self._scope is not None
        live = self._scope.live_workspaces(self)
        siblings = set()
        for container in sorted(containers):
            raw = self._inspect(container)
            if raw is None:
                if container not in _hermes_containers(self._run):
                    siblings.add(container)
            elif self._scope.belongs_elsewhere(container, self._as_record(raw), self, live):
                siblings.add(container)
        return siblings

    def _watch(self, stop: threading.Event) -> None:
        while True:
            self._observe()
            if stop.wait(self._poll_seconds):
                # One last look before giving up: `docker ps -a` still lists a container
                # that has exited, so a session shorter than one poll interval is not a
                # session whose container went unobserved.
                self._observe()
                return

    def _observe(self) -> None:
        for container in sorted(_hermes_containers(self._run) - self._baseline - self._seen):
            self._seen.add(container)
            # Who was running before the inspect, not after it: a sibling that ends in between
            # still owned the container this inspect describes.
            live = self._scope.live_workspaces(self) if self._scope is not None else frozenset()
            raw = self._inspect(container)
            if raw is None:
                # Gone between the listing and the inspect. Not seen again, and not claimed.
                continue
            record = self._as_record(raw)
            if self._scope is not None and not self._scope.take(container, record, self, live):
                self._siblings.add(container)
                continue
            self._keep(record)

    def _inspect(self, container: str) -> Optional[dict[str, Any]]:
        returncode, stdout, _ = self._run(["docker", "inspect", "--format", _INSPECT_FORMAT, container])
        if returncode != 0:
            return None
        return json.loads(stdout.strip() or "{}")

    def _as_record(self, raw: dict[str, Any]) -> dict[str, Any]:
        return container_record(raw, requested_image=self._image, image_id=self._image_id, workspace=self._workspace)

    def _keep(self, record: dict[str, Any]) -> None:
        self.containers.append(record)
        self.violations.extend(record["violations"])
        self._flush()
        self._release()

    def _release(self) -> None:
        """Let the probe container that has now been inspected exit.

        After `_record`, deliberately: the point of the barrier is that the container is
        still there to be inspected, so the release is only sound once this witness has
        the `docker inspect` output and the violations it implies. The marker goes in the
        workspace because that bind mount is the one thing the witness and the inside of
        the container already share.
        """
        if self._release_dir is None:
            return
        self._release_dir.mkdir(parents=True, exist_ok=True)
        (self._release_dir / f"{RELEASE_PREFIX}{len(self.containers)}").write_text("", encoding="utf-8")

    def _after_exit(self) -> None:
        """What survived the session that made it.

        A container still listed once its process is gone is one the next process can
        attach to - `_find_reusable_container` filters on these labels, and a stopped
        container is started again, not rebuilt. So presence, not running, is the reading.
        """
        if not self.containers:
            present = self._baseline - self._siblings
            if present:
                # Reuse is invisible from the outside - it leaves no new container - so a
                # session that created none while one of Hermes's was already lying around
                # is the shape of it. A sibling session's container is not lying around.
                self.violations.append(f"no container was created and {len(present)} Hermes container(s) were already present")
            self._flush()
            return
        remaining = _hermes_containers(self._run)
        for record in self.containers:
            # Answered once, at the exit of the invocation that made it. One witness spans
            # every phase of a lane, and a later phase must not re-answer an earlier
            # phase's question - least of all to say "gone" about a container this reaped.
            if record["removed_after_exit"] is None:
                record["removed_after_exit"] = record["container_id"] not in remaining
        self._reap()
        self._flush()
        self._reclaim()

    def _reclaim(self) -> None:
        """Hand the workspace back to the harness, now that no container of this session can write to it.

        The agent's tools run as the image's root, so on a Linux runner everything they
        create in the bind mount is root's, and the harness's own writes between phases fail
        on it. Run 40784747377 died that way: research had made ``.rpi``, and installing
        ``.rpi/build.sh`` before implement raised PermissionError. A restore after a budget
        kill deletes the agent's directories and would fail the same way.

        Done from a container rather than by running the agent as the host user: under
        ``docker_run_as_host_user`` the image has no writable ``HOME`` and its root-owned
        toolchain caches refuse writes, which is a different environment from ProgramBench's.
        After the reap, so a container a killed session left running cannot write behind it.
        """
        argv = [
            "docker", "run", "--rm", "--network", NETWORK_MODE, "--user", "0:0",
            "-v", f"{self._workspace}:{WORKSPACE_DIR}", "--entrypoint", "chown",
            # By id: the image this cell was proved against, never whatever the tag says now.
            self._image_id, "-R", "-h", f"{os.getuid()}:{os.getgid()}", WORKSPACE_DIR,
        ]  # fmt: skip
        returncode, stdout, stderr = self._run(argv)
        if returncode != 0:
            raise CleanroomError(
                f"could not hand the workspace back to the harness (rc {returncode}): {(stdout + stderr).strip()}"
            )

    def _reap(self) -> None:
        """Remove what a killed session left behind - and only what this witness saw.

        A cell killed at its budget ceiling takes Hermes's own cleanup down with it, so the
        container it was working in survives, along with whatever its last tool call started
        inside. A fresh session id keeps the next cell from attaching to it, so this is not
        contamination; it is a compile running on the runner's CPU while the next phase is
        being measured on it.

        The target list is this witness's own container ids, never a `hermes-agent=1` query:
        a broad sweep would also take containers that were here before the cell and
        containers another cell is still using. `removed_after_exit` keeps its original
        reading - the runtime proof of `docker_persist_across_processes: false` is a fact
        about Hermes, and rewriting it to say the harness cleaned up would erase it.
        """
        leaked = [record for record in self.containers if not record["removed_after_exit"] and not record["cleanup_attempted"]]
        if not leaked:
            return
        for record in leaked:
            record["cleanup_attempted"] = True
            try:
                returncode, _, _ = self._run(["docker", "rm", "-f", str(record["container_id"])])
            except OSError:
                returncode = 1
            record["removed_by_harness"] = returncode == 0
        remaining = _hermes_containers(self._run)
        for record in leaked:
            record["removed_after_cleanup"] = record["container_id"] not in remaining
            if not record["removed_after_cleanup"]:
                # Refused rather than carried forward: the next phase would be measured
                # against a runner this one is still using.
                self.violations.append(f"the container {record['container_id']} outlived its session and could not be removed")

    def _flush(self) -> None:
        self._sessions_dir.mkdir(parents=True, exist_ok=True)
        path = self._sessions_dir / f"{self._stem or self._session_stem()}{WITNESS_SUFFIX}"
        # Written whole or not at all: the process this runs in outlives the session, but
        # the run it belongs to does not outlive the job, and a half-written receipt reads
        # as an observation that was never made.
        temporary = path.with_name(path.name + ".partial")
        temporary.write_text(json.dumps(self.receipt, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)

    def _session_stem(self) -> str:
        """The session these containers belong to.

        ``run_agent.sh`` names the session itself and writes its controls report before it
        launches the agent, so by the time any container exists the newest of those names
        the session that will create it.
        """
        controls = sorted(
            self._sessions_dir.glob(f"*{_CONTROLS_SUFFIX}"),
            key=lambda path: path.stat().st_mtime,
        )
        if not controls:
            return "unattributed"
        return controls[-1].name[: -len(_CONTROLS_SUFFIX)]


class SessionScope:
    """The sessions of one cell, so each one's witness can tell its containers from a sibling's.

    A session is running from the moment its witness starts watching until that witness has
    finished with its exit, so a container a sibling made is either still on a running
    sibling's workspace or already in that sibling's own record. Every session stays known by
    its workspace for the rest of the cell, but only a running one owns what mounts it.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running: list[SandboxWitness] = []
        # Container id -> the witness that recorded it. Decided once, under the lock.
        self._owners: dict[str, SandboxWitness] = {}

    def begin(self, witness: SandboxWitness) -> None:
        with self._lock:
            self._running.append(witness)

    def end(self, witness: SandboxWitness) -> None:
        with self._lock:
            self._running.remove(witness)

    def live_workspaces(self, witness: SandboxWitness) -> frozenset[Path]:
        """The workspaces of every other session running now."""
        with self._lock:
            return frozenset(other.workspace for other in self._running if other is not witness)

    def belongs_elsewhere(self, container: str, record: dict[str, Any], witness: SandboxWitness, live: frozenset[Path]) -> bool:
        """Is this container another session's: recorded by its witness, or on a workspace a sibling ran in?

        ``live`` is who was running before the container was inspected; who runs now is added.
        A container on this session's own workspace is this session's, whoever else runs.
        """
        with self._lock:
            return self._elsewhere(container, record, witness, live)

    def take(self, container: str, record: dict[str, Any], witness: SandboxWitness, live: frozenset[Path]) -> bool:
        """Claim *container* for *witness* unless it is another session's; True when claimed.

        Atomic, so a container no session's workspace accounts for is recorded by exactly one
        witness - the first to see it - rather than by none or by all of them. Keyed by the id the
        daemon listed, never by what the inspect answered, which may name nothing.
        """
        with self._lock:
            if self._elsewhere(container, record, witness, live):
                return False
            self._owners.setdefault(container, witness)
            return True

    def _elsewhere(self, container: str, record: dict[str, Any], witness: SandboxWitness, live: frozenset[Path]) -> bool:
        owner = self._owners.get(container)
        if owner is not None:
            return owner is not witness
        mount = record.get("workspace_mount")
        source = mount.get("source") if isinstance(mount, dict) else None
        if not source:
            return False
        path = Path(str(source)).resolve()
        if path == witness.workspace:
            return False
        running = live | {other.workspace for other in self._running if other is not witness}
        return path in running


class SessionWitnesses:
    """A ``SandboxWitness`` for every agent session, each scoped to the workspace that session was handed.

    For lanes F and G (RA-LANE-013): the planning session and every child session get a witness
    of their own, and a child's containers are judged against the child's workspace, never the
    cell's. The receipt goes where the session's own reports go (``SESSIONS_DIR_ENV`` in its
    environment), so each child's sits beside that child's controls report. ``violations`` names
    the session each one belongs to; any violation fails the cell, as one in lane B does.
    """

    def __init__(
        self,
        sessions_dir: Path,
        image: str,
        image_id: str,
        *,
        run: Optional[DockerRun] = None,
        poll_seconds: float = POLL_SECONDS,
    ) -> None:
        self._sessions_dir = Path(sessions_dir)
        self._image = image
        self._image_id = image_id
        self._run = run or _subprocess_docker
        self._poll_seconds = poll_seconds
        self._scope = SessionScope()
        self._lock = threading.Lock()
        self.witnesses: list[SandboxWitness] = []

    def wrap(self, runner):
        """The session runner, with a fresh witness watching each session for as long as it runs."""

        def run_session(command: str, workspace: Path, env, timeout: int) -> int:
            reports = env.get(SESSIONS_DIR_ENV)
            with self._lock:
                # Without a reports directory of its own, a session's receipt is numbered: the
                # newest controls report in a shared directory may be a sibling's.
                stem = None if reports else f"session-{len(self.witnesses) + 1}"
                witness = SandboxWitness(
                    Path(reports or self._sessions_dir),
                    workspace,
                    self._image,
                    self._image_id,
                    run=self._run,
                    poll_seconds=self._poll_seconds,
                    stem=stem,
                    scope=self._scope,
                )
                self.witnesses.append(witness)
            return witness.wrap(runner)(command, workspace, env, timeout)

        return run_session

    @property
    def violations(self) -> list[str]:
        """Every session's violations, in the order the sessions started, each named for its session."""
        with self._lock:
            witnesses = list(self.witnesses)
        return [f"the session in {witness.workspace}: {violation}" for witness in witnesses for violation in witness.violations]
